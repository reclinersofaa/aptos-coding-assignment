from concurrent.futures import Future, ThreadPoolExecutor, wait
import json
from threading import Barrier, BrokenBarrierError, Event, Lock, Thread
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class CheckFailure(RuntimeError):
    pass


def request_json(
    base_url: str,
    path: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: float = 15,
) -> Any:
    headers = {}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    request = Request(
        f"{base_url}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise CheckFailure(
            f"{method} {path} returned HTTP {error.code}: {detail}"
        ) from error
    except (URLError, TimeoutError) as error:
        raise CheckFailure(f"{method} {path} failed: {error}") from error
    except json.JSONDecodeError as error:
        raise CheckFailure(f"{method} {path} returned invalid JSON.") from error


def _event(
    run_id: str,
    event_id: str,
    store_id: str,
    event_type: str,
    occurred_at: str,
    amount_minor: int = 0,
    **fields: Any,
) -> dict[str, Any]:
    return {
        "event_id": f"{run_id}-{event_id}",
        "store_id": store_id,
        "terminal_id": f"{run_id}-terminal",
        "event_type": event_type,
        "occurred_at": occurred_at,
        "amount_minor": amount_minor,
        **fields,
    }


def _post_events(
    base_url: str,
    events: list[dict[str, Any]],
    timeout: float = 30,
) -> dict[str, Any]:
    return request_json(
        base_url,
        "/events/batch",
        "POST",
        {"events": events},
        timeout,
    )


def _get_total(base_url: str, store_id: str, day: str) -> dict[str, Any]:
    return request_json(base_url, f"/totals/{store_id}/{day}")


def _create_card(
    base_url: str,
    card_id: str,
    balance_minor: int,
    offline_limit_minor: int = 2500,
) -> dict[str, Any]:
    return request_json(
        base_url,
        "/gift-cards",
        "POST",
        {
            "card_id": card_id,
            "balance_minor": balance_minor,
            "offline_limit_minor": offline_limit_minor,
        },
    )


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailure(message)


def check_duplicate_sale(
    replicas: tuple[str, str],
    run_id: str,
) -> str:
    store_id = f"{run_id}-duplicate-sale"
    event = _event(
        run_id,
        "duplicate-sale",
        store_id,
        "sale",
        "2026-11-28T10:00:00+05:30",
        1250,
        sale_id=f"{run_id}-duplicate-sale-id",
    )
    responses = [
        _post_events(replicas[0], [event]),
        _post_events(replicas[1], [event]),
        _post_events(replicas[0], [event]),
    ]
    _require(
        sum(response["processed_count"] for response in responses) == 1
        and sum(response["duplicate_count"] for response in responses) == 2,
        "Expected one processed event and two duplicates.",
    )
    total = _get_total(replicas[1], store_id, "2026-11-28")
    _require(
        total["net_total_minor"] == 1250,
        f"Expected net 1250; received {total['net_total_minor']}.",
    )
    return "3 submissions; net total is 1250."


def check_orphan_void(
    replicas: tuple[str, str],
    run_id: str,
) -> str:
    store_id = f"{run_id}-orphan-void"
    void = _event(
        run_id,
        "orphan-void",
        store_id,
        "void",
        "2026-11-28T09:00:00+05:30",
        referenced_sale_id=f"{run_id}-void-sale",
    )
    parked = _post_events(replicas[0], [void])
    sale = _event(
        run_id,
        "void-sale",
        store_id,
        "sale",
        "2026-11-28T10:00:00+05:30",
        1250,
        sale_id=f"{run_id}-void-sale",
    )
    resolved = _post_events(replicas[1], [sale])
    _require(parked["parked_count"] == 1, "Void was not parked.")
    _require(resolved["resolved_count"] == 1, "Orphan void was not resolved.")
    total = _get_total(replicas[0], store_id, "2026-11-28")
    _require(
        total["gross_sales_minor"] == 1250
        and total["voids_minor"] == 1250
        and total["net_total_minor"] == 0,
        "Resolved orphan void did not leave zero net sales.",
    )
    return "Orphan void resolved; net total is 0."


def check_orphan_return(
    replicas: tuple[str, str],
    run_id: str,
) -> str:
    store_id = f"{run_id}-orphan-return"
    returned = _event(
        run_id,
        "orphan-return",
        store_id,
        "return",
        "2026-11-28T09:00:00+05:30",
        400,
        referenced_sale_id=f"{run_id}-return-sale",
    )
    parked = _post_events(replicas[1], [returned])
    sale = _event(
        run_id,
        "return-sale",
        store_id,
        "sale",
        "2026-11-28T10:00:00+05:30",
        1000,
        sale_id=f"{run_id}-return-sale",
    )
    resolved = _post_events(replicas[0], [sale])
    _require(parked["parked_count"] == 1, "Return was not parked.")
    _require(resolved["resolved_count"] == 1, "Orphan return was not resolved.")
    total = _get_total(replicas[1], store_id, "2026-11-28")
    _require(
        total["returns_minor"] == 400 and total["net_total_minor"] == 600,
        "Resolved orphan return produced an incorrect total.",
    )
    return "Orphan return resolved; net total is 600."


def check_day_close_adjustment(
    replicas: tuple[str, str],
    run_id: str,
    suffix: str = "worked",
) -> str:
    store_id = f"{run_id}-day-close-{suffix}"
    monday = "2026-11-23"
    tuesday = "2026-11-24"
    request_json(
        replicas[0],
        "/day-close",
        "POST",
        {"store_id": store_id, "business_day": monday},
    )
    before = _get_total(replicas[1], store_id, monday)
    late_sale = _event(
        run_id,
        f"late-sale-{suffix}",
        store_id,
        "sale",
        "2026-11-23T12:00:00+05:30",
        450,
        sale_id=f"{run_id}-late-sale-{suffix}",
    )
    _post_events(replicas[1], [late_sale])
    after = _get_total(replicas[0], store_id, monday)
    next_day = _get_total(replicas[1], store_id, tuesday)
    _require(
        before["is_closed"] is True
        and after["is_closed"] is True
        and all(
            before[field] == after[field]
            for field in (
                "gross_sales_minor",
                "returns_minor",
                "voids_minor",
                "adjustments_minor",
                "net_total_minor",
            )
        ),
        "The closed Monday total changed after the late sale.",
    )
    _require(
        next_day["adjustments_minor"] == 450
        and next_day["net_total_minor"] == 450
        and any(
            adjustment["original_business_day"] == monday
            and adjustment["amount_minor"] == 450
            for adjustment in next_day["adjustments"]
        ),
        "Tuesday is missing the linked +450 Monday adjustment.",
    )
    return "Monday unchanged; Tuesday has linked +450 adjustment."


def check_offline_gift_card(
    replicas: tuple[str, str],
    run_id: str,
) -> str:
    card_id = f"{run_id}-offline-card"
    _create_card(replicas[0], card_id, 3000, 2500)
    for replica, event_id in zip(replicas, ("offline-spend-a", "offline-spend-b")):
        event = _event(
            run_id,
            event_id,
            f"{run_id}-offline-card-store",
            "giftcard_redeem",
            "2026-11-28T10:00:00+05:30",
            2500,
            card_id=card_id,
            is_offline=True,
        )
        _post_events(replica, [event])
    card = request_json(replicas[1], f"/gift-cards/{card_id}")
    _require(
        card["balance_minor"] == -2000
        and card["overspend_flagged"] is True
        and card["overspend_minor"] == 2000
        and card["overspend_minor"] <= card["offline_limit_minor"],
        "Expected flagged 2000 overspend within the 2500 limit.",
    )
    return "Balance -2000; flagged overspend 2000 <= limit 2500."


def check_online_gift_card_race(
    replicas: tuple[str, str],
    run_id: str,
) -> str:
    card_id = f"{run_id}-online-race-card"
    _create_card(replicas[0], card_id, 3000)
    barrier = Barrier(2)
    events = [
        _event(
            run_id,
            f"online-race-{index}",
            f"{run_id}-online-race-store",
            "giftcard_redeem",
            "2026-11-28T10:00:00+05:30",
            2000,
            card_id=card_id,
        )
        for index in range(2)
    ]

    def redeem(
        replica: str,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        barrier.wait(timeout=10)
        return _post_events(replica, [event])

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(redeem, replicas[index], events[index])
            for index in range(2)
        ]
        try:
            results = [future.result(timeout=30) for future in futures]
        except (TimeoutError, BrokenBarrierError) as error:
            raise CheckFailure(f"Online redemption race failed: {error}") from error

    card = request_json(replicas[1], f"/gift-cards/{card_id}")
    _require(
        sum(result["applied_count"] for result in results) == 1
        and sum(result["declined_count"] for result in results) == 1
        and card["balance_minor"] == 1000,
        "Expected one online approval, one decline, and a 1000 balance.",
    )
    return "One approved, one declined; balance is 1000."


def check_loyalty_merge(
    replicas: tuple[str, str],
    run_id: str,
) -> str:
    account_id = f"{run_id}-loyalty-account"
    earn = _event(
        run_id,
        "loyalty-earn",
        f"{run_id}-loyalty-store",
        "loyalty_earn",
        "2026-11-28T10:00:00+05:30",
        points_delta=500,
        account_id=account_id,
    )
    _post_events(replicas[0], [earn])
    burns = [
        _event(
            run_id,
            "loyalty-burn-early",
            f"{run_id}-loyalty-store",
            "loyalty_burn",
            "2026-11-28T11:00:00+05:30",
            points_delta=300,
            account_id=account_id,
            is_offline=True,
        ),
        _event(
            run_id,
            "loyalty-burn-late",
            f"{run_id}-loyalty-store",
            "loyalty_burn",
            "2026-11-28T12:00:00+05:30",
            points_delta=300,
            account_id=account_id,
            is_offline=True,
        ),
    ]
    _post_events(replicas[1], [burns[1]])
    _post_events(replicas[0], [burns[0]])
    account = request_json(replicas[1], f"/loyalty/{account_id}")
    _require(
        account["points_balance"] == -100
        and account["negative_balance_flagged"] is True
        and account["online_burns_frozen"] is True,
        "Offline loyalty burns did not converge to -100 with flags set.",
    )
    return "Out-of-order burns converged to -100; policy flags set."


def check_rebuild_checksum(replicas: tuple[str, str]) -> str:
    before = request_json(replicas[0], "/totals/checksum")["sha256"]
    rebuilt = request_json(replicas[1], "/admin/rebuild", "POST", timeout=60)
    after = request_json(replicas[0], "/totals/checksum")["sha256"]
    _require(
        rebuilt["sha256"] == before and after == before,
        "Totals checksum changed after rebuilding the read model.",
    )
    return f"Checksum stable; replayed {rebuilt['replayed_events']} events."


def check_offline_card_fleet(
    replicas: tuple[str, str],
    run_id: str,
) -> str:
    cards = [f"{run_id}-fleet-card-{index:02d}" for index in range(40)]
    stores = [f"{run_id}-offline-store-{index:02d}" for index in range(5)]
    for card_id in cards:
        _create_card(replicas[0], card_id, 3000, 2500)

    redemptions = []
    for index, card_id in enumerate(cards):
        for spend in range(2):
            event = _event(
                run_id,
                f"fleet-{index:02d}-spend-{spend}",
                stores[(index + spend) % len(stores)],
                "giftcard_redeem",
                "2026-11-28T10:00:00+05:30",
                2500,
                card_id=card_id,
                is_offline=True,
            )
            redemptions.append((index, event))

    def redeem(item: tuple[int, dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        index, event = item
        result = _post_events(replicas[index % len(replicas)], [event])
        return index, result

    with ThreadPoolExecutor(max_workers=20) as executor:
        results = list(executor.map(redeem, redemptions))
    _require(
        all(result["applied_count"] == 1 for _, result in results),
        "At least one offline fleet redemption was not applied.",
    )

    for card_id in cards:
        card = request_json(replicas[0], f"/gift-cards/{card_id}")
        _require(
            card["overspend_flagged"] is True
            and card["overspend_minor"] == 2000
            and card["overspend_minor"] <= card["offline_limit_minor"],
            f"{card_id} overspend was not flagged within its offline limit.",
        )
    return "40 cards across 5 stores; all overspends are flagged and bounded."


def check_totals_parity(
    replicas: tuple[str, str],
    store_ids: list[str],
    expected_totals: dict[tuple[str, str], dict[str, int]],
) -> str:
    fields = (
        "gross_sales_minor",
        "returns_minor",
        "voids_minor",
        "adjustments_minor",
        "net_total_minor",
    )
    actual: dict[tuple[str, str], dict[str, int]] = {}
    for index, store_id in enumerate(store_ids):
        rows = request_json(
            replicas[index % len(replicas)],
            f"/totals?{urlencode({'store_id': store_id})}",
        )
        for row in rows:
            actual[(row["store_id"], row["business_day"])] = {
                field: row[field] for field in fields
            }
    _require(
        actual == expected_totals,
        f"API totals differ from generated ground truth "
        f"({len(actual)} actual rows, {len(expected_totals)} expected rows).",
    )
    return f"Exact match for {len(actual)} store-day rows."


class TotalsReadMonitor:
    def __init__(
        self,
        replicas: tuple[str, str],
        probe_store_id: str,
        read_rps: int,
        read_store_ids: list[str] | None = None,
    ) -> None:
        self._replicas = replicas
        self._probe_store_id = probe_store_id
        self._read_store_ids = read_store_ids or [probe_store_id]
        self._interval = 1 / read_rps
        self._stop = Event()
        self._ready = Event()
        self._lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=min(64, max(4, read_rps)))
        self._dispatcher: Thread | None = None
        self._probe_active = False
        self._probe_expected: dict[str, tuple[int, ...]] = {}
        self._probe_futures: list[Future[None]] = []
        self._requests = 0
        self._completed = 0
        self._errors: list[str] = []
        self._probe_reads = 0
        self._partial_reads = 0
        self._stopped = False
        self._started_at = 0.0
        self._ended_at = 0.0

    def start(self) -> None:
        self._started_at = time.perf_counter()
        self._dispatcher = Thread(target=self._dispatch, daemon=True)
        self._dispatcher.start()

    def wait_ready(self, timeout: float = 15) -> None:
        if not self._ready.wait(timeout):
            raise CheckFailure("The totals read monitor received no successful response.")

    def begin_probe(self, expected: dict[str, tuple[int, ...]]) -> None:
        with self._lock:
            self._probe_expected = expected
            self._probe_active = True
            self._probe_futures = []
            future = self._executor.submit(
                self._read,
                self._replicas[0],
                self._probe_store_id,
                True,
            )
            self._requests += 1
            self._probe_futures.append(future)

    def finish_probe(self) -> None:
        with self._lock:
            self._probe_active = False
            futures = tuple(self._probe_futures)
        _, pending = wait(futures, timeout=30)
        if pending:
            raise CheckFailure("Atomic-read probe requests did not finish in time.")

    def _dispatch(self) -> None:
        next_read = time.monotonic()
        replica_index = 0
        while not self._stop.is_set():
            with self._lock:
                probe_active = self._probe_active
                is_probe_read = (
                    probe_active and replica_index % 2 == 0
                ) or not self._read_store_ids
                store_id = (
                    self._probe_store_id
                    if is_probe_read
                    else self._read_store_ids[
                        replica_index % len(self._read_store_ids)
                    ]
                )
                future = self._executor.submit(
                    self._read,
                    self._replicas[replica_index % len(self._replicas)],
                    store_id,
                    probe_active and is_probe_read,
                )
                self._requests += 1
                if probe_active and is_probe_read:
                    self._probe_futures.append(future)
            replica_index += 1
            next_read += self._interval
            self._stop.wait(max(0, next_read - time.monotonic()))

    def _read(self, replica: str, store_id: str, probe_active: bool) -> None:
        try:
            rows = request_json(
                replica,
                f"/totals?{urlencode({'store_id': store_id})}",
                timeout=10,
            )
        except CheckFailure as error:
            with self._lock:
                if len(self._errors) < 5:
                    self._errors.append(str(error))
            return

        if not isinstance(rows, list):
            with self._lock:
                if len(self._errors) < 5:
                    self._errors.append("Totals read returned a non-list response.")
            return

        try:
            snapshot = {
                row["business_day"]: (
                    row["gross_sales_minor"],
                    row["returns_minor"],
                    row["voids_minor"],
                    row["adjustments_minor"],
                    row["net_total_minor"],
                )
                for row in rows
                if row["store_id"] == store_id
            }
        except (KeyError, TypeError) as error:
            with self._lock:
                if len(self._errors) < 5:
                    self._errors.append(f"Malformed totals read: {error}")
            return

        with self._lock:
            self._completed += 1
            if probe_active:
                self._probe_reads += 1
                if snapshot not in ({}, self._probe_expected):
                    self._partial_reads += 1
        self._ready.set()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "requests": self._requests,
                "completed": self._completed,
                "errors": list(self._errors),
                "probe_reads": self._probe_reads,
                "partial_reads": self._partial_reads,
                "elapsed": max(0.0, self._ended_at - self._started_at),
            }

    def stop(self) -> dict[str, Any]:
        if self._stopped:
            return self.stats()
        self._stop.set()
        if self._dispatcher is not None:
            self._dispatcher.join(timeout=10)
        self._executor.shutdown(wait=True)
        self._ended_at = time.perf_counter()
        self._stopped = True
        return self.stats()


def check_atomic_batch_visibility(
    replicas: tuple[str, str],
    monitor: TotalsReadMonitor,
    batch_size: int,
    run_id: str,
) -> str:
    store_id = monitor._probe_store_id
    days = ("2026-11-26", "2026-11-27")
    event_count = max(100, min(2000, batch_size * 4))
    day_counts = [event_count // 2, event_count - event_count // 2]
    expected = {
        day: (count, 0, 0, 0, count)
        for day, count in zip(days, day_counts)
    }
    events = []
    event_number = 0
    for day, count in zip(days, day_counts):
        for _ in range(count):
            events.append(
                _event(
                    run_id,
                    f"atomic-probe-{event_number}",
                    store_id,
                    "sale",
                    f"{day}T10:00:00+00:00",
                    1,
                    sale_id=f"{run_id}-atomic-sale-{event_number}",
                )
            )
            event_number += 1

    monitor.wait_ready()
    monitor.begin_probe(expected)
    try:
        response = _post_events(replicas[0], events, timeout=90)
    finally:
        monitor.finish_probe()
    _require(
        response["processed_count"] == event_count,
        "Atomic probe did not process the complete batch.",
    )
    stats = monitor.stats()
    _require(
        stats["probe_reads"] > 0 and stats["partial_reads"] == 0,
        "Concurrent totals reads observed a partially applied atomic probe batch.",
    )
    return (
        f"{stats['probe_reads']} overlapping reads; "
        f"{stats['partial_reads']} partial snapshots."
    )
