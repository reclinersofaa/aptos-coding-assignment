import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.request import Request, urlopen
from uuid import uuid4

APP_1 = "http://localhost:8001"
APP_2 = "http://localhost:8002"
OCCURRED_AT = "2026-11-28T10:00:00+05:30"


def _request_json(
    url: str,
    method: str = "GET",
    body: dict[str, object] | None = None,
) -> dict[str, object]:
    headers = {}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    request = Request(url, data=data, headers=headers, method=method)
    with urlopen(request, timeout=15) as response:
        return json.loads(response.read())


def _event(
    event_type: str,
    *,
    amount_minor: int = 0,
    card_id: str | None = None,
    account_id: str | None = None,
    points_delta: int = 0,
    is_offline: bool = False,
    occurred_at: str = OCCURRED_AT,
) -> dict[str, object]:
    return {
        "event_id": f"event-{uuid4().hex}",
        "store_id": "store-phase3",
        "terminal_id": "terminal-1",
        "event_type": event_type,
        "occurred_at": occurred_at,
        "amount_minor": amount_minor,
        "card_id": card_id,
        "account_id": account_id,
        "points_delta": points_delta,
        "is_offline": is_offline,
    }


def _post_batch(
    base_url: str,
    event: dict[str, object],
) -> dict[str, object]:
    return _request_json(
        f"{base_url}/events/batch",
        "POST",
        {"events": [event]},
    )


def test_concurrent_online_giftcard_redemptions_allow_only_one() -> None:
    card_id = f"card-{uuid4().hex}"
    _request_json(
        f"{APP_1}/gift-cards",
        "POST",
        {"card_id": card_id, "balance_minor": 3000},
    )
    events = [
        _event("giftcard_redeem", amount_minor=2000, card_id=card_id),
        _event("giftcard_redeem", amount_minor=2000, card_id=card_id),
    ]
    barrier = Barrier(2)

    def redeem(base_url: str, event: dict[str, object]) -> dict[str, object]:
        barrier.wait(timeout=10)
        return _post_batch(base_url, event)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(redeem, APP_1, events[0]),
            executor.submit(redeem, APP_2, events[1]),
        ]
        results = [future.result(timeout=20) for future in futures]

    assert sum(result["applied_count"] for result in results) == 1
    assert sum(result["declined_count"] for result in results) == 1
    card = _request_json(f"{APP_2}/gift-cards/{card_id}")
    assert card["balance_minor"] == 1000


def test_offline_giftcard_redemptions_flag_overspend() -> None:
    card_id = f"card-{uuid4().hex}"
    _request_json(
        f"{APP_1}/gift-cards",
        "POST",
        {
            "card_id": card_id,
            "balance_minor": 3000,
            "offline_limit_minor": 2500,
        },
    )
    for base_url in (APP_1, APP_2):
        _post_batch(
            base_url,
            _event(
                "giftcard_redeem",
                amount_minor=2500,
                card_id=card_id,
                is_offline=True,
            ),
        )

    card = _request_json(f"{APP_1}/gift-cards/{card_id}")
    assert card["balance_minor"] == -2000
    assert card["overspend_flagged"] is True
    assert card["overspend_minor"] == 2000


def test_offline_loyalty_burns_converge_below_zero() -> None:
    account_id = f"account-{uuid4().hex}"
    _post_batch(
        APP_1,
        _event(
            "loyalty_earn",
            account_id=account_id,
            points_delta=500,
            is_offline=True,
        ),
    )
    burns = [
        _event(
            "loyalty_burn",
            account_id=account_id,
            points_delta=300,
            is_offline=True,
            occurred_at="2026-11-28T11:00:00+05:30",
        ),
        _event(
            "loyalty_burn",
            account_id=account_id,
            points_delta=300,
            is_offline=True,
            occurred_at="2026-11-28T12:00:00+05:30",
        ),
    ]
    for base_url, event in zip((APP_2, APP_1), reversed(burns)):
        _post_batch(base_url, event)

    account = _request_json(f"{APP_2}/loyalty/{account_id}")
    assert account["points_balance"] == -100
    assert account["negative_balance_flagged"] is True
    assert account["online_burns_frozen"] is True
