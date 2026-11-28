import argparse
from dataclasses import dataclass
import time
from typing import Callable
from uuid import uuid4

from harness.checker import (
    CheckFailure,
    TotalsReadMonitor,
    check_atomic_batch_visibility,
    check_day_close_adjustment,
    check_duplicate_sale,
    check_loyalty_merge,
    check_offline_card_fleet,
    check_offline_gift_card,
    check_online_gift_card_race,
    check_orphan_return,
    check_orphan_void,
    check_rebuild_checksum,
    check_totals_parity,
    request_json,
)
from harness.generator import GeneratedWorkload, generate_workload


REPLICAS = ("http://localhost:8001", "http://localhost:8002")


@dataclass
class CheckResult:
    name: str
    passed: bool
    elapsed: float
    detail: str


def _record(
    results: list[CheckResult],
    name: str,
    action: Callable[[], str],
) -> bool:
    started = time.perf_counter()
    try:
        detail = action()
    except CheckFailure as error:
        results.append(
            CheckResult(name, False, time.perf_counter() - started, str(error))
        )
        return False
    results.append(
        CheckResult(name, True, time.perf_counter() - started, detail)
    )
    return True


def _seed_gift_cards(workload: GeneratedWorkload) -> str:
    for card in workload.gift_cards:
        result = request_json(
            REPLICAS[0],
            "/gift-cards",
            "POST",
            card,
        )
        if result["card_id"] != card["card_id"]:
            raise CheckFailure(f"Could not seed gift card {card['card_id']}.")
    return f"Seeded {len(workload.gift_cards)} workload cards."


def _send_batch(
    replica: str,
    events: list[dict[str, object]],
) -> None:
    result = request_json(
        replica,
        "/events/batch",
        "POST",
        {"events": events},
        timeout=60,
    )
    accounted = result["processed_count"] + result["duplicate_count"]
    if accounted != len(events):
        raise CheckFailure(
            f"Batch accounted for {accounted} of {len(events)} submitted events."
        )


def _chunks(
    events: list[dict[str, object]],
    batch_size: int,
) -> list[list[dict[str, object]]]:
    return [
        events[start : start + batch_size]
        for start in range(0, len(events), batch_size)
    ]


def _send_workload(
    workload: GeneratedWorkload,
    batch_size: int,
) -> str:
    started = time.perf_counter()
    replica_index = 0
    for batch in _chunks(workload.online_events, batch_size):
        _send_batch(REPLICAS[replica_index % 2], batch)
        replica_index += 1
    for outage_batch in workload.outage_batches:
        for batch in _chunks(outage_batch, batch_size):
            _send_batch(REPLICAS[replica_index % 2], batch)
            replica_index += 1
    elapsed = time.perf_counter() - started
    if workload.event_count == 0:
        raise CheckFailure("Generated workload is empty.")
    rate = workload.event_count / elapsed if elapsed else 0
    return (
        f"{workload.event_count} events in {elapsed:.2f}s "
        f"({rate:.0f} events/s; {len(workload.outage_batches)} buffered outages)."
    )


def _check_read_monitor(
    monitor: TotalsReadMonitor,
    target_rps: int,
) -> str:
    stats = monitor.stats()
    if stats["errors"]:
        raise CheckFailure("; ".join(stats["errors"]))
    if stats["completed"] == 0 or stats["partial_reads"] != 0:
        raise CheckFailure(
            f"Read monitor completed {stats['completed']} reads and observed "
            f"{stats['partial_reads']} partial snapshots."
        )
    actual_rps = stats["completed"] / stats["elapsed"] if stats["elapsed"] else 0
    return (
        f"{stats['completed']} completed reads; target {target_rps} RPS, "
        f"observed {actual_rps:.1f} RPS; no partial snapshots."
    )


def _worked_examples(
    results: list[CheckResult],
    run_id: str,
) -> None:
    examples = (
        ("Worked example 1: duplicate sale", lambda: check_duplicate_sale(REPLICAS, run_id)),
        ("Worked example 2: orphan void", lambda: check_orphan_void(REPLICAS, run_id)),
        ("Worked example 3: orphan return", lambda: check_orphan_return(REPLICAS, run_id)),
        (
            "Worked example 4: day-close adjustment",
            lambda: check_day_close_adjustment(REPLICAS, run_id),
        ),
        (
            "Worked example 5: offline gift card",
            lambda: check_offline_gift_card(REPLICAS, run_id),
        ),
        (
            "Worked example 6: online gift-card race",
            lambda: check_online_gift_card_race(REPLICAS, run_id),
        ),
        ("Worked example 7: loyalty merge", lambda: check_loyalty_merge(REPLICAS, run_id)),
        ("Worked example 8: rebuild checksum", lambda: check_rebuild_checksum(REPLICAS)),
    )
    for name, action in examples:
        _record(results, name, action)


def _print_summary(results: list[CheckResult]) -> None:
    print(f"\n{'CHECK':<42} {'RESULT':<7} {'TIME':>8}  DETAILS")
    print("-" * 112)
    for result in results:
        status = "PASS" if result.passed else "FAIL"
        print(
            f"{result.name:<42} {status:<7} "
            f"{result.elapsed:>7.2f}s  {result.detail}"
        )
    passed = sum(result.passed for result in results)
    print("-" * 112)
    print(f"{passed}/{len(results)} checks passed.")


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate the offline-first POS ledger against its P2 invariants."
    )
    parser.add_argument("--events", type=int, default=100_000)
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--read-rps", type=int, default=50)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.events < 100:
        parser.error("--events must be at least 100 to generate all event types and outages.")
    if args.batch_size < 1:
        parser.error("--batch-size must be positive.")
    if args.read_rps < 1:
        parser.error("--read-rps must be positive.")
    return args


def main() -> int:
    args = _arguments()
    run_id = uuid4().hex[:12]
    results: list[CheckResult] = []
    _worked_examples(results, run_id)

    try:
        workload = generate_workload(
            num_events=args.events,
            seed=args.seed,
            run_id=run_id,
        )
    except ValueError as error:
        results.append(CheckResult("Generate workload", False, 0, str(error)))
        _print_summary(results)
        return 1

    _record(results, "Seed workload gift cards", lambda: _seed_gift_cards(workload))
    monitor = TotalsReadMonitor(
        REPLICAS,
        f"{run_id}-atomic-read-probe",
        args.read_rps,
        workload.store_ids,
    )
    monitor.start()
    _record(
        results,
        "Definition of Done: atomic read visibility",
        lambda: check_atomic_batch_visibility(
            REPLICAS,
            monitor,
            args.batch_size,
            run_id,
        ),
    )
    _record(
        results,
        "Main event ingestion",
        lambda: _send_workload(workload, args.batch_size),
    )
    monitor.stop()
    _record(
        results,
        "Definition of Done: concurrent totals reads",
        lambda: _check_read_monitor(monitor, args.read_rps),
    )

    _record(
        results,
        "Definition of Done: late closed-day event",
        lambda: check_day_close_adjustment(REPLICAS, run_id, "post-load"),
    )
    _record(
        results,
        "Definition of Done: 40 offline gift cards",
        lambda: check_offline_card_fleet(REPLICAS, run_id),
    )
    _record(
        results,
        "Definition of Done: generated totals parity",
        lambda: check_totals_parity(
            REPLICAS,
            workload.store_ids,
            workload.expected_totals,
        ),
    )
    _record(
        results,
        "Definition of Done: final rebuild checksum",
        lambda: check_rebuild_checksum(REPLICAS),
    )
    _print_summary(results)
    return 0 if all(result.passed for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
