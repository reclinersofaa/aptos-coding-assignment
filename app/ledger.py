from datetime import date, datetime, time, timedelta
from typing import Any

from psycopg.types.json import Jsonb

from app.db import get_connection
from app.models import EventIn, StoreDayTotalOut

_TOTAL_FIELDS = (
    "store_id",
    "business_day",
    "gross_sales_minor",
    "returns_minor",
    "voids_minor",
    "adjustments_minor",
    "net_total_minor",
)


def compute_business_day(occurred_at: datetime) -> date:
    event_time = occurred_at.time().replace(tzinfo=None)
    if event_time < time(2, 0):
        return occurred_at.date() - timedelta(days=1)
    return occurred_at.date()


def ingest_batch(events: list[EventIn]) -> dict[str, int]:
    processed_count = 0
    duplicate_count = 0

    with get_connection() as connection:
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
                    %s, %s, %s, %s, %s, %s, %s, %s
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
                    "APPLIED",
                    Jsonb(event.model_dump(mode="json")),
                ),
            )
            if inserted.rowcount == 0:
                duplicate_count += 1
                continue

            connection.execute(
                """
                INSERT INTO sales_index (
                    sale_id, store_id, business_day, amount_minor, status
                )
                VALUES (%s, %s, %s, %s, 'ACTIVE')
                """,
                (
                    event.sale_id,
                    event.store_id,
                    business_day,
                    event.amount_minor,
                ),
            )
            connection.execute(
                """
                INSERT INTO store_day_totals (
                    store_id, business_day, gross_sales_minor, net_total_minor
                )
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (store_id, business_day) DO UPDATE
                SET gross_sales_minor =
                        store_day_totals.gross_sales_minor
                        + EXCLUDED.gross_sales_minor,
                    net_total_minor =
                        store_day_totals.net_total_minor
                        + EXCLUDED.net_total_minor
                """,
                (
                    event.store_id,
                    business_day,
                    event.amount_minor,
                    event.amount_minor,
                ),
            )
            processed_count += 1

    return {
        "processed_count": processed_count,
        "duplicate_count": duplicate_count,
        "parked_count": 0,
    }


def _store_day_total_from_row(row: tuple[Any, ...]) -> StoreDayTotalOut:
    return StoreDayTotalOut(**dict(zip(_TOTAL_FIELDS, row)))


def get_store_day_total(
    store_id: str,
    business_day: date,
) -> StoreDayTotalOut | None:
    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT
                store_id,
                business_day,
                gross_sales_minor,
                returns_minor,
                voids_minor,
                adjustments_minor,
                net_total_minor
            FROM store_day_totals
            WHERE store_id = %s AND business_day = %s
            """,
            (store_id, business_day),
        ).fetchone()

    if row is None:
        return None
    return _store_day_total_from_row(row)


def list_store_totals(store_id: str | None = None) -> list[StoreDayTotalOut]:
    with get_connection() as connection:
        if store_id is None:
            rows = connection.execute(
                """
                SELECT
                    store_id,
                    business_day,
                    gross_sales_minor,
                    returns_minor,
                    voids_minor,
                    adjustments_minor,
                    net_total_minor
                FROM store_day_totals
                ORDER BY store_id, business_day
                """
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT
                    store_id,
                    business_day,
                    gross_sales_minor,
                    returns_minor,
                    voids_minor,
                    adjustments_minor,
                    net_total_minor
                FROM store_day_totals
                WHERE store_id = %s
                ORDER BY business_day
                """,
                (store_id,),
            ).fetchall()
    return [_store_day_total_from_row(row) for row in rows]
