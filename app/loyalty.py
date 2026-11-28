from datetime import date

from psycopg import Connection

from app.db import get_connection
from app.models import EventIn, LoyaltyAccountOut


def apply_loyalty_event(
    connection: Connection,
    event: EventIn,
    business_day: date,
) -> str:
    account_id = event.account_id
    if account_id is None:
        raise ValueError("Loyalty events require account_id.")
    connection.execute(
        "INSERT INTO loyalty_accounts (account_id) VALUES (%s) ON CONFLICT DO NOTHING",
        (account_id,),
    )
    account = connection.execute(
        """
        SELECT points_balance, online_burns_frozen
        FROM loyalty_accounts
        WHERE account_id = %s
        FOR UPDATE
        """,
        (account_id,),
    ).fetchone()
    if account is None:
        raise RuntimeError("Could not lock the loyalty account.")

    points_balance, burns_frozen = account
    points_delta = abs(event.points_delta)
    if event.event_type == "loyalty_burn":
        points_delta = -points_delta
        if not event.is_offline and (
            burns_frozen or points_balance + points_delta < 0
        ):
            connection.execute(
                """
                UPDATE event_log
                SET status = 'DECLINED',
                    points_delta = 0,
                    effective_business_day = %s
                WHERE event_id = %s
                """,
                (business_day, event.event_id),
            )
            return "DECLINED"

    new_balance = points_balance + points_delta
    connection.execute(
        """
        UPDATE loyalty_accounts
        SET points_balance = %s,
            negative_balance_flagged =
                negative_balance_flagged OR %s,
            online_burns_frozen = CASE
                WHEN %s THEN TRUE
                WHEN %s THEN FALSE
                ELSE online_burns_frozen
            END
        WHERE account_id = %s
        """,
        (
            new_balance,
            new_balance < 0,
            new_balance < 0,
            event.event_type == "loyalty_earn" and new_balance >= 0,
            account_id,
        ),
    )
    connection.execute(
        """
        UPDATE event_log
        SET status = 'APPLIED',
            points_delta = %s,
            effective_business_day = %s
        WHERE event_id = %s
        """,
        (points_delta, business_day, event.event_id),
    )
    return "APPLIED"


def get_loyalty_account(account_id: str) -> LoyaltyAccountOut | None:
    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT account_id, points_balance,
                   negative_balance_flagged, online_burns_frozen
            FROM loyalty_accounts
            WHERE account_id = %s
            """,
            (account_id,),
        ).fetchone()
    return None if row is None else LoyaltyAccountOut(
        account_id=row[0],
        points_balance=row[1],
        negative_balance_flagged=row[2],
        online_burns_frozen=row[3],
    )
