from datetime import date, datetime, time, timedelta
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.db import get_connection
from app.models import (
    AdjustmentOut,
    DayCloseOut,
    EventIn,
    StoreDayTotalOut,
)

_SALE_LOCK_NAMESPACE = 824_731_906
_TOTAL_FIELDS = (
    "store_id",
    "business_day",
    "gross_sales_minor",
    "returns_minor",
    "voids_minor",
    "adjustments_minor",
    "net_total_minor",
    "is_closed",
)
_ADJUSTMENT_FIELDS = (
    "adjustment_id",
    "source_event_id",
    "original_business_day",
    "effective_business_day",
    "adjustment_type",
    "amount_minor",
    "referenced_sale_id",
)


def compute_business_day(occurred_at: datetime) -> date:
    event_time = occurred_at.time().replace(tzinfo=None)
    if event_time < time(2, 0):
        return occurred_at.date() - timedelta(days=1)
    return occurred_at.date()


def _lock_sale_id(connection: Connection, sale_id: str) -> None:
    connection.execute(
        "SELECT pg_advisory_xact_lock(%s::integer, hashtext(%s))",
        (_SALE_LOCK_NAMESPACE, sale_id),
    )


def _lock_business_day(
    connection: Connection,
    store_id: str,
    business_day: date,
) -> bool:
    connection.execute(
        """
        INSERT INTO business_days (store_id, business_day)
        VALUES (%s, %s)
        ON CONFLICT (store_id, business_day) DO NOTHING
        """,
        (store_id, business_day),
    )
    row = connection.execute(
        """
        SELECT is_closed
        FROM business_days
        WHERE store_id = %s AND business_day = %s
        FOR UPDATE
        """,
        (store_id, business_day),
    ).fetchone()
    if row is None:
        raise RuntimeError("Failed to lock the store business day.")
    return row[0]


def _next_open_business_day(
    connection: Connection,
    store_id: str,
    original_business_day: date,
) -> date:
    candidate = original_business_day + timedelta(days=1)
    while _lock_business_day(connection, store_id, candidate):
        candidate += timedelta(days=1)
    return candidate


def _set_event_result(
    connection: Connection,
    event_id: str,
    status: str,
    effective_business_day: date,
    amount_minor: int | None = None,
) -> None:
    if amount_minor is None:
        connection.execute(
            """
            UPDATE event_log
            SET status = %s, effective_business_day = %s
            WHERE event_id = %s
            """,
            (status, effective_business_day, event_id),
        )
    else:
        connection.execute(
            """
            UPDATE event_log
            SET status = %s,
                effective_business_day = %s,
                amount_minor = %s
            WHERE event_id = %s
            """,
            (status, effective_business_day, amount_minor, event_id),
        )


def _apply_financial_effect(
    connection: Connection,
    *,
    event_id: str,
    store_id: str,
    business_day: date,
    event_type: str,
    delta_minor: int,
    referenced_sale_id: str | None,
) -> tuple[date, bool]:
    if _lock_business_day(connection, store_id, business_day):
        effective_business_day = _next_open_business_day(
            connection,
            store_id,
            business_day,
        )
        connection.execute(
            """
            INSERT INTO adjustments (
                adjustment_id,
                source_event_id,
                store_id,
                original_business_day,
                effective_business_day,
                adjustment_type,
                amount_minor,
                referenced_sale_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                event_id,
                event_id,
                store_id,
                business_day,
                effective_business_day,
                event_type,
                delta_minor,
                referenced_sale_id,
            ),
        )
        connection.execute(
            """
            INSERT INTO store_day_totals (
                store_id, business_day, adjustments_minor, net_total_minor
            )
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (store_id, business_day) DO UPDATE
            SET adjustments_minor =
                    store_day_totals.adjustments_minor
                    + EXCLUDED.adjustments_minor,
                net_total_minor =
                    store_day_totals.net_total_minor
                    + EXCLUDED.net_total_minor
            """,
            (
                store_id,
                effective_business_day,
                delta_minor,
                delta_minor,
            ),
        )
        return effective_business_day, True

    total_column = {
        "sale": "gross_sales_minor",
        "return": "returns_minor",
        "void": "voids_minor",
    }[event_type]
    category_amount = delta_minor if event_type == "sale" else -delta_minor
    connection.execute(
        f"""
        INSERT INTO store_day_totals (
            store_id, business_day, {total_column}, net_total_minor
        )
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (store_id, business_day) DO UPDATE
        SET {total_column} =
                store_day_totals.{total_column} + EXCLUDED.{total_column},
            net_total_minor =
                store_day_totals.net_total_minor + EXCLUDED.net_total_minor
        """,
        (store_id, business_day, category_amount, delta_minor),
    )
    return business_day, False


def _process_return_or_void(
    connection: Connection,
    *,
    event_id: str,
    store_id: str,
    business_day: date,
    event_type: str,
    amount_minor: int,
    referenced_sale_id: str,
) -> tuple[str, bool]:
    sale = connection.execute(
        """
        SELECT amount_minor, status, returned_minor
        FROM sales_index
        WHERE sale_id = %s
        FOR UPDATE
        """,
        (referenced_sale_id,),
    ).fetchone()
    if sale is None:
        raise RuntimeError("Referenced sale disappeared during event processing.")

    sale_amount, sale_status, returned_minor = sale
    if sale_status != "ACTIVE":
        _set_event_result(
            connection,
            event_id,
            "DECLINED",
            business_day,
        )
        return "DECLINED", False

    if event_type == "return":
        if returned_minor + amount_minor > sale_amount:
            _set_event_result(
                connection,
                event_id,
                "DECLINED",
                business_day,
            )
            return "DECLINED", False
        effect_amount = amount_minor
        connection.execute(
            """
            UPDATE sales_index
            SET returned_minor = returned_minor + %s
            WHERE sale_id = %s
            """,
            (effect_amount, referenced_sale_id),
        )
    else:
        effect_amount = sale_amount - returned_minor
        connection.execute(
            """
            UPDATE sales_index
            SET status = 'VOIDED'
            WHERE sale_id = %s
            """,
            (referenced_sale_id,),
        )

    if effect_amount == 0:
        _set_event_result(
            connection,
            event_id,
            "APPLIED",
            business_day,
            amount_minor=0,
        )
        return "APPLIED", False

    effective_business_day, was_adjusted = _apply_financial_effect(
        connection,
        event_id=event_id,
        store_id=store_id,
        business_day=business_day,
        event_type=event_type,
        delta_minor=-effect_amount,
        referenced_sale_id=referenced_sale_id,
    )
    _set_event_result(
        connection,
        event_id,
        "ADJUSTMENT_BOOKED" if was_adjusted else "APPLIED",
        effective_business_day,
        amount_minor=effect_amount,
    )
    return "ADJUSTMENT_BOOKED" if was_adjusted else "APPLIED", was_adjusted


def _park_orphan(
    connection: Connection,
    event: EventIn,
    business_day: date,
) -> None:
    referenced_sale_id = event.referenced_sale_id
    if referenced_sale_id is None:
        raise RuntimeError("A return or void event has no referenced sale.")

    connection.execute(
        """
        INSERT INTO orphan_events (
            event_id,
            referenced_sale_id,
            event_type,
            occurred_at,
            amount_minor,
            status,
            payload
        )
        VALUES (%s, %s, %s, %s, %s, 'PARKED', %s)
        """,
        (
            event.event_id,
            referenced_sale_id,
            event.event_type,
            event.occurred_at,
            event.amount_minor,
            Jsonb(event.model_dump(mode="json")),
        ),
    )
    _set_event_result(
        connection,
        event.event_id,
        "PARKED",
        business_day,
    )


def _resolve_orphans(
    connection: Connection,
    sale_id: str,
) -> tuple[int, int, int]:
    orphans = connection.execute(
        """
        SELECT
            orphan_events.event_id,
            orphan_events.event_type,
            orphan_events.amount_minor,
            event_log.store_id,
            event_log.business_day
        FROM orphan_events
        JOIN event_log ON event_log.event_id = orphan_events.event_id
        WHERE orphan_events.referenced_sale_id = %s
          AND orphan_events.status = 'PARKED'
        ORDER BY orphan_events.occurred_at, orphan_events.event_id
        FOR UPDATE OF orphan_events
        """,
        (sale_id,),
    ).fetchall()

    resolved_count = 0
    declined_count = 0
    adjustment_count = 0
    for event_id, event_type, amount_minor, store_id, business_day in orphans:
        status, was_adjusted = _process_return_or_void(
            connection,
            event_id=event_id,
            store_id=store_id,
            business_day=business_day,
            event_type=event_type,
            amount_minor=amount_minor,
            referenced_sale_id=sale_id,
        )
        connection.execute(
            """
            UPDATE orphan_events
            SET status = 'RESOLVED', resolved_at = NOW()
            WHERE event_id = %s
            """,
            (event_id,),
        )
        resolved_count += 1
        if status == "DECLINED":
            declined_count += 1
        if was_adjusted:
            adjustment_count += 1
    return resolved_count, declined_count, adjustment_count


def ingest_batch(events: list[EventIn]) -> dict[str, int]:
    processed_count = 0
    duplicate_count = 0
    parked_count = 0
    resolved_count = 0
    declined_count = 0
    adjustment_count = 0

    with get_connection() as connection:
        sale_ids: set[str] = set()
        for event in events:
            sale_id = (
                event.sale_id
                if event.event_type == "sale"
                else event.referenced_sale_id
            )
            if sale_id is not None:
                sale_ids.add(sale_id)
        for sale_id in sorted(sale_ids):
            _lock_sale_id(connection, sale_id)

        for event in events:
            business_day = compute_business_day(event.occurred_at)
            inserted = connection.execute(
                """
                INSERT INTO event_log (
                    event_id,
                    store_id,
                    terminal_id,
                    event_type,
                    occurred_at,
                    business_day,
                    effective_business_day,
                    sale_id,
                    referenced_sale_id,
                    card_id,
                    account_id,
                    amount_minor,
                    points_delta,
                    is_offline,
                    status,
                    payload
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, 'PENDING', %s
                )
                ON CONFLICT (event_id) DO NOTHING
                """,
                (
                    event.event_id,
                    event.store_id,
                    event.terminal_id,
                    event.event_type,
                    event.occurred_at,
                    business_day,
                    business_day,
                    event.sale_id,
                    event.referenced_sale_id,
                    event.card_id,
                    event.account_id,
                    event.amount_minor,
                    event.points_delta,
                    event.is_offline,
                    Jsonb(event.model_dump(mode="json")),
                ),
            )
            if inserted.rowcount == 0:
                duplicate_count += 1
                continue
            processed_count += 1

            if event.event_type == "sale":
                sale_id = event.sale_id
                if sale_id is None:
                    raise RuntimeError("A sale event has no sale_id.")
                connection.execute(
                    """
                    INSERT INTO sales_index (
                        sale_id,
                        store_id,
                        business_day,
                        amount_minor,
                        status
                    )
                    VALUES (%s, %s, %s, %s, 'ACTIVE')
                    """,
                    (
                        sale_id,
                        event.store_id,
                        business_day,
                        event.amount_minor,
                    ),
                )
                effective_day, was_adjusted = _apply_financial_effect(
                    connection,
                    event_id=event.event_id,
                    store_id=event.store_id,
                    business_day=business_day,
                    event_type="sale",
                    delta_minor=event.amount_minor,
                    referenced_sale_id=None,
                )
                _set_event_result(
                    connection,
                    event.event_id,
                    "ADJUSTMENT_BOOKED" if was_adjusted else "APPLIED",
                    effective_day,
                )
                if was_adjusted:
                    adjustment_count += 1

                resolved, declined, adjusted = _resolve_orphans(
                    connection,
                    sale_id,
                )
                resolved_count += resolved
                declined_count += declined
                adjustment_count += adjusted
                continue

            referenced_sale_id = event.referenced_sale_id
            if referenced_sale_id is None:
                raise RuntimeError("A return or void event has no referenced sale.")
            if connection.execute(
                "SELECT 1 FROM sales_index WHERE sale_id = %s",
                (referenced_sale_id,),
            ).fetchone() is None:
                _park_orphan(connection, event, business_day)
                parked_count += 1
                continue

            status, was_adjusted = _process_return_or_void(
                connection,
                event_id=event.event_id,
                store_id=event.store_id,
                business_day=business_day,
                event_type=event.event_type,
                amount_minor=event.amount_minor,
                referenced_sale_id=referenced_sale_id,
            )
            if status == "DECLINED":
                declined_count += 1
            if was_adjusted:
                adjustment_count += 1

    return {
        "processed_count": processed_count,
        "duplicate_count": duplicate_count,
        "parked_count": parked_count,
        "resolved_count": resolved_count,
        "declined_count": declined_count,
        "adjustment_count": adjustment_count,
    }


def close_business_day(store_id: str, business_day: date) -> DayCloseOut:
    with get_connection() as connection:
        _lock_business_day(connection, store_id, business_day)
        row = connection.execute(
            """
            UPDATE business_days
            SET is_closed = TRUE,
                closed_at = COALESCE(closed_at, NOW())
            WHERE store_id = %s AND business_day = %s
            RETURNING closed_at
            """,
            (store_id, business_day),
        ).fetchone()
        if row is None:
            raise RuntimeError("Failed to close the store business day.")

        connection.execute(
            """
            INSERT INTO store_day_totals (store_id, business_day)
            VALUES (%s, %s)
            ON CONFLICT (store_id, business_day) DO NOTHING
            """,
            (store_id, business_day),
        )
    return DayCloseOut(
        store_id=store_id,
        business_day=business_day,
        is_closed=True,
        closed_at=row[0],
    )


def _read_adjustments(
    connection: Connection,
    store_id: str,
    business_day: date,
) -> list[AdjustmentOut]:
    rows = connection.execute(
        """
        SELECT
            adjustment_id,
            source_event_id,
            original_business_day,
            effective_business_day,
            adjustment_type,
            amount_minor,
            referenced_sale_id
        FROM adjustments
        WHERE store_id = %s AND effective_business_day = %s
        ORDER BY created_at, adjustment_id
        """,
        (store_id, business_day),
    ).fetchall()
    return [
        AdjustmentOut(**dict(zip(_ADJUSTMENT_FIELDS, row)))
        for row in rows
    ]


def _store_day_total_from_row(
    connection: Connection,
    row: tuple[Any, ...],
) -> StoreDayTotalOut:
    fields = dict(zip(_TOTAL_FIELDS, row))
    fields["adjustments"] = _read_adjustments(
        connection,
        fields["store_id"],
        fields["business_day"],
    )
    return StoreDayTotalOut(**fields)


def get_store_day_total(
    store_id: str,
    business_day: date,
) -> StoreDayTotalOut | None:
    with get_connection() as connection:
        connection.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
        )
        row = connection.execute(
            """
            SELECT
                totals.store_id,
                totals.business_day,
                totals.gross_sales_minor,
                totals.returns_minor,
                totals.voids_minor,
                totals.adjustments_minor,
                totals.net_total_minor,
                COALESCE(business_days.is_closed, FALSE)
            FROM store_day_totals AS totals
            LEFT JOIN business_days
              ON business_days.store_id = totals.store_id
             AND business_days.business_day = totals.business_day
            WHERE totals.store_id = %s AND totals.business_day = %s
            """,
            (store_id, business_day),
        ).fetchone()
        if row is None:
            return None
        return _store_day_total_from_row(connection, row)


def list_store_totals(store_id: str | None = None) -> list[StoreDayTotalOut]:
    with get_connection() as connection:
        connection.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
        )
        if store_id is None:
            rows = connection.execute(
                """
                SELECT
                    totals.store_id,
                    totals.business_day,
                    totals.gross_sales_minor,
                    totals.returns_minor,
                    totals.voids_minor,
                    totals.adjustments_minor,
                    totals.net_total_minor,
                    COALESCE(business_days.is_closed, FALSE)
                FROM store_day_totals AS totals
                LEFT JOIN business_days
                  ON business_days.store_id = totals.store_id
                 AND business_days.business_day = totals.business_day
                ORDER BY totals.store_id, totals.business_day
                """
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT
                    totals.store_id,
                    totals.business_day,
                    totals.gross_sales_minor,
                    totals.returns_minor,
                    totals.voids_minor,
                    totals.adjustments_minor,
                    totals.net_total_minor,
                    COALESCE(business_days.is_closed, FALSE)
                FROM store_day_totals AS totals
                LEFT JOIN business_days
                  ON business_days.store_id = totals.store_id
                 AND business_days.business_day = totals.business_day
                WHERE totals.store_id = %s
                ORDER BY totals.business_day
                """,
                (store_id,),
            ).fetchall()
        return [
            _store_day_total_from_row(connection, row)
            for row in rows
        ]
