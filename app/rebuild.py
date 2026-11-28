import hashlib
import json

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.db import get_connection


def _totals_sha256(connection: Connection) -> str:
    rows = connection.execute(
        """
        SELECT
            store_id, business_day, gross_sales_minor, returns_minor,
            voids_minor, adjustments_minor, net_total_minor
        FROM store_day_totals
        ORDER BY store_id, business_day
        """
    ).fetchall()
    totals = [
        {
            "store_id": row[0],
            "business_day": row[1].isoformat(),
            "gross_sales_minor": row[2],
            "returns_minor": row[3],
            "voids_minor": row[4],
            "adjustments_minor": row[5],
            "net_total_minor": row[6],
        }
        for row in rows
    ]
    serialized = json.dumps(totals, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def get_totals_checksum() -> str:
    with get_connection() as connection:
        return _totals_sha256(connection)


def rebuild_read_model() -> dict[str, int | str]:
    with get_connection() as connection:
        connection.execute(
            """
            TRUNCATE TABLE
                store_day_totals,
                sales_index,
                orphan_events,
                adjustments
            """
        )
        connection.execute(
            """
            INSERT INTO store_day_totals (store_id, business_day)
            SELECT store_id, business_day
            FROM business_days
            ON CONFLICT (store_id, business_day) DO NOTHING
            """
        )
        rows = connection.execute(
            """
            SELECT
                event_id, event_type, store_id, business_day,
                effective_business_day, sale_id, referenced_sale_id,
                amount_minor, status, occurred_at, payload
            FROM event_log
            WHERE event_type IN ('sale', 'return', 'void')
            ORDER BY occurred_at, event_id
            """
        ).fetchall()
        for row in rows:
            if row[1] == "sale":
                connection.execute(
                    """
                    INSERT INTO sales_index (
                        sale_id, store_id, business_day, amount_minor, status
                    )
                    VALUES (%s, %s, %s, %s, 'ACTIVE')
                    """,
                    (row[5], row[2], row[3], row[7]),
                )

        for (
            event_id,
            event_type,
            store_id,
            business_day,
            effective_day,
            _sale_id,
            referenced_sale_id,
            amount_minor,
            event_status,
            occurred_at,
            payload,
        ) in rows:
            if event_status == "PARKED":
                connection.execute(
                    """
                    INSERT INTO orphan_events (
                        event_id, referenced_sale_id, event_type, occurred_at,
                        amount_minor, status, payload
                    )
                    VALUES (%s, %s, %s, %s, %s, 'PARKED', %s)
                    """,
                    (
                        event_id,
                        referenced_sale_id,
                        event_type,
                        occurred_at,
                        amount_minor,
                        Jsonb(payload),
                    ),
                )
                continue
            if event_status not in ("APPLIED", "ADJUSTMENT_BOOKED"):
                continue

            if event_type == "return":
                connection.execute(
                    """
                    UPDATE sales_index
                    SET returned_minor = returned_minor + %s
                    WHERE sale_id = %s
                    """,
                    (amount_minor, referenced_sale_id),
                )
            elif event_type == "void":
                connection.execute(
                    "UPDATE sales_index SET status = 'VOIDED' WHERE sale_id = %s",
                    (referenced_sale_id,),
                )

            delta_minor = amount_minor if event_type == "sale" else -amount_minor
            if event_status == "ADJUSTMENT_BOOKED":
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
            else:
                column = {
                    "sale": "gross_sales_minor",
                    "return": "returns_minor",
                    "void": "voids_minor",
                }[event_type]
                connection.execute(
                    f"""
                    INSERT INTO store_day_totals (
                        store_id, business_day, {column}, net_total_minor
                    )
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (store_id, business_day) DO UPDATE
                    SET {column} = store_day_totals.{column} + EXCLUDED.{column},
                        net_total_minor =
                            store_day_totals.net_total_minor + EXCLUDED.net_total_minor
                    """,
                    (store_id, effective_day, amount_minor, delta_minor),
                )
        result = {
            "sha256": _totals_sha256(connection),
            "replayed_events": len(rows),
        }
    return result
