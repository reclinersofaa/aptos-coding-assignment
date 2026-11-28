from datetime import date, datetime, time, timedelta
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.db import get_connection
from app.giftcards import apply_giftcard_redemption
from app.loyalty import apply_loyalty_event
from app.models import (
    AdjustmentOut,
    DayCloseOut,
    EventIn,
    StoreDayTotalOut,
)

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


def compute_business_day(occurred_at: datetime) -> date:
    if occurred_at.time().replace(tzinfo=None) < time(2, 0):
        return occurred_at.date() - timedelta(days=1)
    return occurred_at.date()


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
        raise RuntimeError("Could not lock the business day.")
    return row[0]


def _next_open_day(
    connection: Connection,
    store_id: str,
    closed_day: date,
) -> date:
    day = closed_day + timedelta(days=1)
    while _lock_business_day(connection, store_id, day):
        day += timedelta(days=1)
    return day


def _apply_effect(
    connection: Connection,
    event_id: str,
    store_id: str,
    business_day: date,
    event_type: str,
    delta_minor: int,
    referenced_sale_id: str | None,
) -> tuple[date, bool]:
    if _lock_business_day(connection, store_id, business_day):
        effective_day = _next_open_day(connection, store_id, business_day)
        connection.execute(
            """
            INSERT INTO adjustments (
                adjustment_id, source_event_id, store_id,
                original_business_day, effective_business_day,
                adjustment_type, amount_minor, referenced_sale_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                event_id,
                event_id,
                store_id,
                business_day,
                effective_day,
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
                    store_day_totals.adjustments_minor + EXCLUDED.adjustments_minor,
                net_total_minor =
                    store_day_totals.net_total_minor + EXCLUDED.net_total_minor
            """,
            (store_id, effective_day, delta_minor, delta_minor),
        )
        return effective_day, True

    column = {
        "sale": "gross_sales_minor",
        "return": "returns_minor",
        "void": "voids_minor",
    }[event_type]
    category_amount = delta_minor if event_type == "sale" else -delta_minor
    connection.execute(
        f"""
        INSERT INTO store_day_totals (
            store_id, business_day, {column}, net_total_minor
        )
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (store_id, business_day) DO UPDATE
        SET {column} = store_day_totals.{column} + EXCLUDED.{column},
            net_total_minor = store_day_totals.net_total_minor + EXCLUDED.net_total_minor
        """,
        (store_id, business_day, category_amount, delta_minor),
    )
    return business_day, False


def _set_event_result(
    connection: Connection,
    event_id: str,
    status: str,
    effective_day: date,
    amount_minor: int | None = None,
) -> None:
    if amount_minor is None:
        connection.execute(
            """
            UPDATE event_log
            SET status = %s, effective_business_day = %s
            WHERE event_id = %s
            """,
            (status, effective_day, event_id),
        )
    else:
        connection.execute(
            """
            UPDATE event_log
            SET status = %s, effective_business_day = %s, amount_minor = %s
            WHERE event_id = %s
            """,
            (status, effective_day, amount_minor, event_id),
        )


def _apply_return_or_void(
    connection: Connection,
    event_id: str,
    store_id: str,
    business_day: date,
    event_type: str,
    amount_minor: int,
    sale_id: str,
) -> str:
    sale = connection.execute(
        """
        SELECT amount_minor, returned_minor, status
        FROM sales_index
        WHERE sale_id = %s
        FOR UPDATE
        """,
        (sale_id,),
    ).fetchone()
    if sale is None:
        raise RuntimeError("Referenced sale was not found during resolution.")

    sale_amount, returned_minor, sale_status = sale
    if sale_status != "ACTIVE":
        _set_event_result(connection, event_id, "DECLINED", business_day)
        return "DECLINED"

    if event_type == "return":
        applied_amount = min(amount_minor, sale_amount - returned_minor)
        if applied_amount == 0:
            _set_event_result(connection, event_id, "DECLINED", business_day)
            return "DECLINED"
        connection.execute(
            """
            UPDATE sales_index
            SET returned_minor = returned_minor + %s
            WHERE sale_id = %s
            """,
            (applied_amount, sale_id),
        )
    else:
        applied_amount = sale_amount - returned_minor
        connection.execute(
            "UPDATE sales_index SET status = 'VOIDED' WHERE sale_id = %s",
            (sale_id,),
        )

    if applied_amount == 0:
        _set_event_result(connection, event_id, "APPLIED", business_day, 0)
        return "APPLIED"

    effective_day, adjusted = _apply_effect(
        connection,
        event_id,
        store_id,
        business_day,
        event_type,
        -applied_amount,
        sale_id,
    )
    status = "ADJUSTMENT_BOOKED" if adjusted else "APPLIED"
    _set_event_result(
        connection,
        event_id,
        status,
        effective_day,
        applied_amount,
    )
    return status


def _resolve_orphans(
    connection: Connection,
    sale_id: str,
) -> int:
    rows = connection.execute(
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
    for event_id, event_type, amount, store_id, business_day in rows:
        _apply_return_or_void(
            connection,
            event_id,
            store_id,
            business_day,
            event_type,
            amount,
            sale_id,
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
    return resolved_count


def _apply_event(
    connection: Connection,
    event: EventIn,
    business_day: date,
) -> tuple[str, int]:
    if event.event_type == "sale":
        sale_id = event.sale_id
        if sale_id is None:
            raise ValueError("sale events require sale_id.")
        connection.execute(
            """
            INSERT INTO sales_index (
                sale_id, store_id, business_day, amount_minor, status
            )
            VALUES (%s, %s, %s, %s, 'ACTIVE')
            """,
            (sale_id, event.store_id, business_day, event.amount_minor),
        )
        effective_day, adjusted = _apply_effect(
            connection,
            event.event_id,
            event.store_id,
            business_day,
            "sale",
            event.amount_minor,
            None,
        )
        status = "ADJUSTMENT_BOOKED" if adjusted else "APPLIED"
        _set_event_result(connection, event.event_id, status, effective_day)
        return status, _resolve_orphans(connection, sale_id)

    if event.event_type in ("return", "void"):
        sale_id = event.referenced_sale_id
        if sale_id is None:
            raise ValueError("return and void events require referenced_sale_id.")
        exists = connection.execute(
            "SELECT 1 FROM sales_index WHERE sale_id = %s",
            (sale_id,),
        ).fetchone()
        if exists is None:
            connection.execute(
                """
                INSERT INTO orphan_events (
                    event_id, referenced_sale_id, event_type, occurred_at,
                    amount_minor, status, payload
                )
                VALUES (%s, %s, %s, %s, %s, 'PARKED', %s)
                """,
                (
                    event.event_id,
                    sale_id,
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
            return "PARKED", 0
        return (
            _apply_return_or_void(
                connection,
                event.event_id,
                event.store_id,
                business_day,
                event.event_type,
                event.amount_minor,
                sale_id,
            ),
            0,
        )

    if event.event_type == "giftcard_redeem":
        return apply_giftcard_redemption(connection, event, business_day), 0
    return apply_loyalty_event(connection, event, business_day), 0


def ingest_batch(events: list[EventIn]) -> dict[str, int]:
    result = {
        "processed_count": 0,
        "duplicate_count": 0,
        "parked_count": 0,
        "resolved_count": 0,
        "applied_count": 0,
        "declined_count": 0,
    }

    with get_connection() as connection:
        sale_ids: set[str] = set()
        for event in events:
            if event.event_type == "sale":
                sale_id = event.sale_id
            elif event.event_type in ("return", "void"):
                sale_id = event.referenced_sale_id
            else:
                sale_id = None
            if sale_id:
                sale_ids.add(sale_id)
        for sale_id in sorted(sale_ids):
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (sale_id,),
            )

        for event in events:
            business_day = compute_business_day(event.occurred_at)
            inserted = connection.execute(
                """
                INSERT INTO event_log (
                    event_id, store_id, terminal_id, event_type, occurred_at,
                    business_day, effective_business_day, sale_id,
                    referenced_sale_id, card_id, account_id, amount_minor,
                    points_delta, is_offline, status, payload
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
                result["duplicate_count"] += 1
                continue
            result["processed_count"] += 1
            status, resolved = _apply_event(
                connection,
                event,
                business_day,
            )
            result["resolved_count"] += resolved
            if status == "PARKED":
                result["parked_count"] += 1
            elif status == "DECLINED":
                result["declined_count"] += 1
            else:
                result["applied_count"] += 1

    return result


def close_business_day(store_id: str, business_day: date) -> DayCloseOut:
    with get_connection() as connection:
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
            UPDATE business_days
            SET is_closed = TRUE, closed_at = COALESCE(closed_at, NOW())
            WHERE store_id = %s AND business_day = %s
            RETURNING closed_at
            """,
            (store_id, business_day),
        ).fetchone()
        if row is None:
            raise RuntimeError("Could not close the business day.")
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


def _adjustments(
    connection: Connection,
    store_id: str,
    business_day: date,
) -> list[AdjustmentOut]:
    rows = connection.execute(
        """
        SELECT
            adjustment_id, source_event_id, original_business_day,
            effective_business_day, adjustment_type, amount_minor,
            referenced_sale_id
        FROM adjustments
        WHERE store_id = %s AND effective_business_day = %s
        ORDER BY created_at, adjustment_id
        """,
        (store_id, business_day),
    ).fetchall()
    return [
        AdjustmentOut(
            adjustment_id=row[0],
            source_event_id=row[1],
            original_business_day=row[2],
            effective_business_day=row[3],
            adjustment_type=row[4],
            amount_minor=row[5],
            referenced_sale_id=row[6],
        )
        for row in rows
    ]


def _total(connection: Connection, row: tuple[Any, ...]) -> StoreDayTotalOut:
    values = dict(zip(_TOTAL_FIELDS, row))
    values["adjustments"] = _adjustments(
        connection,
        values["store_id"],
        values["business_day"],
    )
    return StoreDayTotalOut(**values)


def get_store_day_total(
    store_id: str,
    business_day: date,
) -> StoreDayTotalOut | None:
    with get_connection() as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        row = connection.execute(
            """
            SELECT
                totals.store_id, totals.business_day,
                totals.gross_sales_minor, totals.returns_minor,
                totals.voids_minor, totals.adjustments_minor,
                totals.net_total_minor, COALESCE(days.is_closed, FALSE)
            FROM store_day_totals AS totals
            LEFT JOIN business_days AS days
              ON days.store_id = totals.store_id
             AND days.business_day = totals.business_day
            WHERE totals.store_id = %s AND totals.business_day = %s
            """,
            (store_id, business_day),
        ).fetchone()
        return None if row is None else _total(connection, row)


def list_store_totals(store_id: str | None = None) -> list[StoreDayTotalOut]:
    with get_connection() as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        if store_id is None:
            rows = connection.execute(
                """
                SELECT
                    totals.store_id, totals.business_day,
                    totals.gross_sales_minor, totals.returns_minor,
                    totals.voids_minor, totals.adjustments_minor,
                    totals.net_total_minor, COALESCE(days.is_closed, FALSE)
                FROM store_day_totals AS totals
                LEFT JOIN business_days AS days
                  ON days.store_id = totals.store_id
                 AND days.business_day = totals.business_day
                ORDER BY totals.store_id, totals.business_day
                """
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT
                    totals.store_id, totals.business_day,
                    totals.gross_sales_minor, totals.returns_minor,
                    totals.voids_minor, totals.adjustments_minor,
                    totals.net_total_minor, COALESCE(days.is_closed, FALSE)
                FROM store_day_totals AS totals
                LEFT JOIN business_days AS days
                  ON days.store_id = totals.store_id
                 AND days.business_day = totals.business_day
                WHERE totals.store_id = %s
                ORDER BY totals.business_day
                """,
                (store_id,),
            ).fetchall()
        return [_total(connection, row) for row in rows]
