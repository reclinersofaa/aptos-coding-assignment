import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest

APP_1 = "http://localhost:8001"
APP_2 = "http://localhost:8002"


def _event(store_id: str, occurred_at: str) -> dict[str, object]:
    token = uuid4().hex
    return {
        "event_id": f"event-{token}",
        "store_id": store_id,
        "terminal_id": "terminal-1",
        "event_type": "sale",
        "occurred_at": occurred_at,
        "sale_id": f"sale-{token}",
        "amount_minor": 1250,
    }


def _post_batch(base_url: str, event: dict[str, object]) -> dict[str, object]:
    request = Request(
        f"{base_url}/events/batch",
        data=json.dumps({"events": [event]}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def _get_json(url: str) -> dict[str, object]:
    with urlopen(url, timeout=10) as response:
        return json.loads(response.read())


def test_sale_replay_across_replicas_changes_total_once() -> None:
    store_id = f"store-{uuid4().hex}"
    event = _event(store_id, "2026-11-24T11:00:00+05:30")

    responses = [
        _post_batch(APP_1, event),
        _post_batch(APP_2, event),
        _post_batch(APP_1, event),
    ]

    assert sum(result["processed_count"] for result in responses) == 1
    assert sum(result["duplicate_count"] for result in responses) == 2
    total = _get_json(
        f"{APP_2}/totals/{store_id}/2026-11-24"
    )
    assert total["net_total_minor"] == 1250


def test_sale_before_0200_uses_previous_business_day() -> None:
    store_id = f"store-{uuid4().hex}"
    event = _event(store_id, "2026-11-24T01:30:00+05:30")

    response = _post_batch(APP_2, event)

    assert response["processed_count"] == 1
    monday_total = _get_json(
        f"{APP_1}/totals/{store_id}/2026-11-23"
    )
    assert monday_total["net_total_minor"] == 1250

    with pytest.raises(HTTPError) as error:
        _get_json(f"{APP_1}/totals/{store_id}/2026-11-24")
    assert error.value.code == 404
