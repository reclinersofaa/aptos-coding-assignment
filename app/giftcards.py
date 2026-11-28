from datetime import date

from psycopg import Connection

from app.db import get_connection
from app.models import EventIn, GiftCardCreateIn, GiftCardOut


def _set_event_result(
    connection: Connection,
    event_id: str,
    status: str,
    business_day: date,
) -> None:
    connection.execute(
        """
        UPDATE event_log
        SET status = %s, effective_business_day = %s
        WHERE event_id = %s
        """,
        (status, business_day, event_id),
    )


def apply_giftcard_redemption(
    connection: Connection,
    event: EventIn,
    business_day: date,
) -> str:
    card_id = event.card_id
    if card_id is None:
        raise ValueError("giftcard_redeem events require card_id.")
    card = connection.execute(
        """
        SELECT balance_minor, offline_limit_minor
        FROM gift_cards
        WHERE card_id = %s
        FOR UPDATE
        """,
        (card_id,),
    ).fetchone()
    if card is None:
        _set_event_result(connection, event.event_id, "DECLINED", business_day)
        return "DECLINED"

    balance_minor, offline_limit_minor = card
    if event.is_offline and event.amount_minor > offline_limit_minor:
        _set_event_result(connection, event.event_id, "DECLINED", business_day)
        return "DECLINED"
    if not event.is_offline and balance_minor < event.amount_minor:
        _set_event_result(connection, event.event_id, "DECLINED", business_day)
        return "DECLINED"

    new_balance = balance_minor - event.amount_minor
    if event.is_offline and new_balance < 0:
        connection.execute(
            """
            UPDATE gift_cards
            SET balance_minor = %s,
                overspend_flagged = TRUE,
                overspend_minor = %s
            WHERE card_id = %s
            """,
            (new_balance, -new_balance, card_id),
        )
    else:
        connection.execute(
            "UPDATE gift_cards SET balance_minor = %s WHERE card_id = %s",
            (new_balance, card_id),
        )
    _set_event_result(connection, event.event_id, "APPLIED", business_day)
    return "APPLIED"


def create_gift_card(card: GiftCardCreateIn) -> GiftCardOut | None:
    with get_connection() as connection:
        row = connection.execute(
            """
            INSERT INTO gift_cards (card_id, balance_minor, offline_limit_minor)
            VALUES (%s, %s, %s)
            ON CONFLICT (card_id) DO NOTHING
            RETURNING card_id, balance_minor, offline_limit_minor,
                      overspend_flagged, overspend_minor
            """,
            (card.card_id, card.balance_minor, card.offline_limit_minor),
        ).fetchone()
    return None if row is None else GiftCardOut(
        card_id=row[0],
        balance_minor=row[1],
        offline_limit_minor=row[2],
        overspend_flagged=row[3],
        overspend_minor=row[4],
    )


def get_gift_card(card_id: str) -> GiftCardOut | None:
    with get_connection() as connection:
        row = connection.execute(
            """
            SELECT card_id, balance_minor, offline_limit_minor,
                   overspend_flagged, overspend_minor
            FROM gift_cards
            WHERE card_id = %s
            """,
            (card_id,),
        ).fetchone()
    return None if row is None else GiftCardOut(
        card_id=row[0],
        balance_minor=row[1],
        offline_limit_minor=row[2],
        overspend_flagged=row[3],
        overspend_minor=row[4],
    )
