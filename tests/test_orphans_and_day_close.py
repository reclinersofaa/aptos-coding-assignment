import json
from urllib.request import Request, urlopen
from uuid import uuid4

APP_1 = "http://localhost:8001"
APP_2 = "http://localhost:8002"


def _event(
    *,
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


def _post_json(
    url: str,
    body: dict[str, object],
) -> dict[str, object]:
    request = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def _post_event(base_url: str, event: dict[str, object]) -> dict[str, object]:
    return _post_json(f"{base_url}/events/batch", {"events": [event]})


def _get_total(
    base_url: str,
    store_id: str,
    business_day: str,
) -> dict[str, object]:
    with urlopen(
        f"{base_url}/totals/{store_id}/{business_day}",
        timeout=10,
    ) as response:
        return json.loads(response.read())


def test_orphan_void_resolves_and_reverses_sale() -> None:
    store_id = f"store-{uuid4().hex}"
    sale_id = f"sale-{uuid4().hex}"
    timestamp = "2026-11-24T11:00:00+05:30"
    void_result = _post_event(
        APP_1,
        _event(
            store_id=store_id,
            event_type="void",
            occurred_at=timestamp,
            amount_minor=1250,
            referenced_sale_id=sale_id,
        ),
    )

    assert void_result["parked_count"] == 1

    sale_result = _post_event(
        APP_2,
        _event(
            store_id=store_id,
            event_type="sale",
            occurred_at=timestamp,
            amount_minor=1250,
            sale_id=sale_id,
        ),
    )

    assert sale_result["resolved_count"] == 1
    total = _get_total(APP_1, store_id, "2026-11-24")
    assert total["net_total_minor"] == 0
    assert total["voids_minor"] == 1250


def test_orphan_return_resolves_and_updates_total() -> None:
    store_id = f"store-{uuid4().hex}"
    sale_id = f"sale-{uuid4().hex}"
    timestamp = "2026-11-24T11:00:00+05:30"
    return_result = _post_event(
        APP_2,
        _event(
            store_id=store_id,
            event_type="return",
            occurred_at=timestamp,
            amount_minor=300,
            referenced_sale_id=sale_id,
        ),
    )

    assert return_result["parked_count"] == 1

    sale_result = _post_event(
        APP_1,
        _event(
            store_id=store_id,
            event_type="sale",
            occurred_at=timestamp,
            amount_minor=1250,
            sale_id=sale_id,
        ),
    )

    assert sale_result["resolved_count"] == 1
    total = _get_total(APP_2, store_id, "2026-11-24")
    assert total["gross_sales_minor"] == 1250
    assert total["returns_minor"] == 300
    assert total["net_total_minor"] == 950


def test_late_closed_day_sale_books_linked_adjustment() -> None:
    store_id = f"store-{uuid4().hex}"
    monday = "2026-11-23"
    monday_timestamp = "2026-11-23T12:00:00+05:30"

    _post_event(
        APP_1,
        _event(
            store_id=store_id,
            event_type="sale",
            occurred_at=monday_timestamp,
            amount_minor=1000,
            sale_id=f"sale-{uuid4().hex}",
        ),
    )
    close_result = _post_json(
        f"{APP_2}/day-close",
        {"store_id": store_id, "business_day": monday},
    )
    assert close_result["is_closed"] is True

    late_sale = _event(
        store_id=store_id,
        event_type="sale",
        occurred_at=monday_timestamp,
        amount_minor=500,
        sale_id=f"sale-{uuid4().hex}",
    )
    _post_event(APP_2, late_sale)

    monday_total = _get_total(APP_1, store_id, monday)
    assert monday_total["is_closed"] is True
    assert monday_total["gross_sales_minor"] == 1000
    assert monday_total["net_total_minor"] == 1000

    tuesday_total = _get_total(APP_2, store_id, "2026-11-24")
    assert tuesday_total["adjustments_minor"] == 500
    assert tuesday_total["net_total_minor"] == 500
    assert len(tuesday_total["adjustments"]) == 1
    adjustment = tuesday_total["adjustments"][0]
    assert adjustment["source_event_id"] == late_sale["event_id"]
    assert adjustment["adjustment_id"] == late_sale["event_id"]
    assert adjustment["original_business_day"] == monday
    assert adjustment["effective_business_day"] == "2026-11-24"
    assert adjustment["adjustment_type"] == "sale"
    assert adjustment["amount_minor"] == 500


def test_late_event_skips_already_closed_next_business_day() -> None:
    store_id = f"store-{uuid4().hex}"
    monday = "2026-11-23"
    tuesday = "2026-11-24"
    _post_json(
        f"{APP_1}/day-close",
        {"store_id": store_id, "business_day": monday},
    )
    _post_json(
        f"{APP_2}/day-close",
        {"store_id": store_id, "business_day": tuesday},
    )

    _post_event(
        APP_1,
        _event(
            store_id=store_id,
            event_type="sale",
            occurred_at="2026-11-23T12:00:00+05:30",
            amount_minor=700,
            sale_id=f"sale-{uuid4().hex}",
        ),
    )

    tuesday_total = _get_total(APP_1, store_id, tuesday)
    wednesday_total = _get_total(APP_2, store_id, "2026-11-25")
    assert tuesday_total["is_closed"] is True
    assert tuesday_total["adjustments_minor"] == 0
    assert wednesday_total["adjustments_minor"] == 700
    assert wednesday_total["net_total_minor"] == 700
