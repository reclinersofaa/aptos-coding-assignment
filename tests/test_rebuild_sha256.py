import json
from urllib.request import Request, urlopen

APP_1 = "http://localhost:8001"
APP_2 = "http://localhost:8002"


def _get_json(url: str) -> dict[str, object]:
    with urlopen(url, timeout=15) as response:
        return json.loads(response.read())


def _post_json(url: str) -> dict[str, object]:
    request = Request(url, data=b"", method="POST")
    with urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def test_rebuild_preserves_totals_checksum() -> None:
    before = _get_json(f"{APP_1}/totals/checksum")["sha256"]
    rebuilt = _post_json(f"{APP_2}/admin/rebuild")
    after = _get_json(f"{APP_1}/totals/checksum")["sha256"]

    assert rebuilt["sha256"] == before
    assert after == before
    assert rebuilt["replayed_events"] >= 0
