import json
from urllib.request import Request, urlopen
from uuid import uuid4

APP_1 = "http://localhost:8001"
APP_2 = "http://localhost:8002"


def _event(
    store_id: str,
    event_type: str,
    occurred_at: str,
    amount_minor: int,
    sale_id: str | None = None,
    referenced_sale_id: str | None = None,
) -> dict[str, object]:
    event: dict[str, object] = {
        "event_id": f"event-{uuid4().hex}",
        "store_id": store_id,
        "terminal_id": "terminal-1",
        "event_type": event_type,
        "occurred_at": occurred_at,
        "amount_minor": amount_minor,
    }
    if sale_id is not None:
        event["sale_id"] = sale_id
    if referenced_sale_id is not None:
        event["referenced_sale_id"] = referenced_sale_id
    return event


def _post(url: str, body: dict[str, object]) -> dict[str, object]:
    request = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def _post_event(base_url: str, event: dict[str, object]) -> dict[str, object]:
    return _post(f"{base_url}/events/batch", {"events": [event]})


def _total(base_url: str, store_id: str, day: str) -> dict[str, object]:
    with urlopen(f"{base_url}/totals/{store_id}/{day}", timeout=10) as response:
        return json.loads(response.read())


def test_orphan_void_before_sale_resolves_to_zero_net() -> None:
    store_id = f"store-{uuid4().hex}"
    sale_id = f"sale-{uuid4().hex}"
    occurred_at = "2026-11-24T11:00:00+05:30"

    parked = _post_event(
        APP_1,
        _event(
            store_id,
            "void",
            occurred_at,
            0,
            referenced_sale_id=sale_id,
        ),
    )
    assert parked["parked_count"] == 1

    sale = _post_event(
        APP_2,
        _event(store_id, "sale", occurred_at, 1250, sale_id=sale_id),
    )
    assert sale["resolved_count"] == 1
    assert _total(APP_1, store_id, "2026-11-24")["net_total_minor"] == 0


def test_orphan_return_is_parked_then_resolved() -> None:
    store_id = f"store-{uuid4().hex}"
    sale_id = f"sale-{uuid4().hex}"
    occurred_at = "2026-11-24T11:00:00+05:30"

    parked = _post_event(
        APP_2,
        _event(
            store_id,
            "return",
            occurred_at,
            300,
            referenced_sale_id=sale_id,
        ),
    )
    assert parked["parked_count"] == 1

    sale = _post_event(
        APP_1,
        _event(store_id, "sale", occurred_at, 1250, sale_id=sale_id),
    )
    assert sale["resolved_count"] == 1
    total = _total(APP_2, store_id, "2026-11-24")
    assert total["gross_sales_minor"] == 1250
    assert total["returns_minor"] == 300
    assert total["net_total_minor"] == 950


def test_late_event_after_day_close_uses_linked_adjustment() -> None:
    store_id = f"store-{uuid4().hex}"
    monday = "2026-11-23"
    occurred_at = "2026-11-23T12:00:00+05:30"

    _post_event(
        APP_1,
        _event(
            store_id,
            "sale",
            occurred_at,
            1000,
            sale_id=f"sale-{uuid4().hex}",
        ),
    )
    closed = _post(
        f"{APP_2}/day-close",
        {"store_id": store_id, "business_day": monday},
    )
    assert closed["is_closed"] is True

    late_sale = _event(
        store_id,
        "sale",
        occurred_at,
        500,
        sale_id=f"sale-{uuid4().hex}",
    )
    _post_event(APP_2, late_sale)

    monday_total = _total(APP_1, store_id, monday)
    assert monday_total["is_closed"] is True
    assert monday_total["net_total_minor"] == 1000

    tuesday_total = _total(APP_2, store_id, "2026-11-24")
    assert tuesday_total["adjustments_minor"] == 500
    assert tuesday_total["net_total_minor"] == 500
    assert tuesday_total["adjustments"][0]["source_event_id"] == late_sale["event_id"]
    assert tuesday_total["adjustments"][0]["original_business_day"] == monday
