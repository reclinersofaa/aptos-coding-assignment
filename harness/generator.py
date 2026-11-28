from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import random
from typing import Any


Event = dict[str, Any]
Totals = dict[tuple[str, str], dict[str, int]]


@dataclass
class GeneratedWorkload:
    online_events: list[Event]
    outage_batches: list[list[Event]]
    outage_store_ids: list[str]
    gift_cards: list[dict[str, Any]]
    store_ids: list[str]
    unique_events: list[Event]
    expected_totals: Totals
    duplicate_count: int
    orphan_count: int

    @property
    def event_count(self) -> int:
        return len(self.online_events) + sum(map(len, self.outage_batches))


def _business_day(occurred_at: str) -> str:
    timestamp = datetime.fromisoformat(occurred_at)
    if timestamp.time().replace(tzinfo=None) < time(2, 0):
        return (timestamp.date() - timedelta(days=1)).isoformat()
    return timestamp.date().isoformat()


def _add_total(
    totals: Totals,
    store_id: str,
    business_day: str,
) -> dict[str, int]:
    key = (store_id, business_day)
    return totals.setdefault(
        key,
        {
            "gross_sales_minor": 0,
            "returns_minor": 0,
            "voids_minor": 0,
            "adjustments_minor": 0,
            "net_total_minor": 0,
        },
    )


def _compute_ground_truth(event_groups: list[list[Event]]) -> Totals:
    totals: Totals = {}
    seen: set[str] = set()
    sales: dict[str, dict[str, Any]] = {}
    parked: dict[str, list[Event]] = {}

    def apply_return_or_void(event: Event, sale_id: str) -> None:
        sale = sales[sale_id]
        if sale["status"] != "ACTIVE":
            return

        if event["event_type"] == "return":
            applied_minor = min(
                event["amount_minor"],
                sale["amount_minor"] - sale["returned_minor"],
            )
            if applied_minor == 0:
                return
            sale["returned_minor"] += applied_minor
            category = "returns_minor"
        else:
            applied_minor = sale["amount_minor"] - sale["returned_minor"]
            sale["status"] = "VOIDED"
            category = "voids_minor"

        row = _add_total(
            totals,
            event["store_id"],
            _business_day(event["occurred_at"]),
        )
        row[category] += applied_minor
        row["net_total_minor"] -= applied_minor

    for group in event_groups:
        for event in group:
            event_id = event["event_id"]
            if event_id in seen:
                continue
            seen.add(event_id)
            event_type = event["event_type"]

            if event_type == "sale":
                sale_id = event["sale_id"]
                sales[sale_id] = {
                    "amount_minor": event["amount_minor"],
                    "returned_minor": 0,
                    "status": "ACTIVE",
                }
                row = _add_total(
                    totals,
                    event["store_id"],
                    _business_day(event["occurred_at"]),
                )
                row["gross_sales_minor"] += event["amount_minor"]
                row["net_total_minor"] += event["amount_minor"]
                for orphan in sorted(
                    parked.pop(sale_id, []),
                    key=lambda item: (item["occurred_at"], item["event_id"]),
                ):
                    apply_return_or_void(orphan, sale_id)
            elif event_type in ("return", "void"):
                sale_id = event["referenced_sale_id"]
                if sale_id not in sales:
                    parked.setdefault(sale_id, []).append(event)
                else:
                    apply_return_or_void(event, sale_id)

    return totals


def generate_workload(
    num_events: int = 100_000,
    seed: int = 42,
    run_id: str | None = None,
) -> GeneratedWorkload:
    """Generate reproducible events under a repeatable or caller-supplied ID namespace."""
    if num_events < 100:
        raise ValueError("num_events must be at least 100.")

    rng = random.Random(seed)
    duplicate_count = int(num_events * 0.12)
    unique_count = num_events - duplicate_count
    orphan_count = max(1, round(unique_count * 0.03))
    sale_count = max(orphan_count + 1, int(unique_count * 0.35))
    normal_return_count = max(1, int(unique_count * 0.07))
    giftcard_count = max(1, int(unique_count * 0.15))
    loyalty_count = (
        unique_count
        - orphan_count
        - sale_count
        - normal_return_count
        - giftcard_count
    )
    if loyalty_count < 2:
        raise ValueError("num_events is too small to generate all event types.")

    namespace = run_id if run_id is not None else f"seed-{seed}"
    prefix = f"load-{namespace}"
    store_ids = [f"{prefix}-store-{index:02d}" for index in range(8)]
    terminals = [f"{prefix}-terminal-{index:02d}" for index in range(5)]
    cards = [
        {
            "card_id": f"{prefix}-card-{index:03d}",
            "balance_minor": 10_000_000,
            "offline_limit_minor": 2500,
        }
        for index in range(50)
    ]
    account_ids = [f"{prefix}-account-{index:03d}" for index in range(100)]
    base_time = datetime(2026, 11, 26, tzinfo=timezone.utc)
    event_number = 0

    def make_event(
        event_type: str,
        store_id: str,
        amount_minor: int = 0,
        **fields: Any,
    ) -> Event:
        nonlocal event_number
        occurred_at = base_time + timedelta(
            seconds=rng.randrange(48 * 60 * 60)
        )
        event = {
            "event_id": f"{prefix}-event-{event_number:07d}",
            "store_id": store_id,
            "terminal_id": rng.choice(terminals),
            "event_type": event_type,
            "occurred_at": occurred_at.isoformat(timespec="seconds"),
            "amount_minor": amount_minor,
            **fields,
        }
        event_number += 1
        return event

    sales: list[Event] = []
    for index in range(sale_count):
        sales.append(
            make_event(
                "sale",
                store_ids[index % len(store_ids)],
                rng.randint(100, 100_000),
                sale_id=f"{prefix}-sale-{index:07d}",
            )
        )

    orphan_events: list[Event] = []
    for index in range(orphan_count):
        sale = sales[index]
        event_type = "return" if index % 2 == 0 else "void"
        amount = rng.randint(1, sale["amount_minor"]) if event_type == "return" else 0
        orphan_events.append(
            make_event(
                event_type,
                sale["store_id"],
                amount,
                referenced_sale_id=sale["sale_id"],
            )
        )

    normal_financial_events: list[Event] = []
    for index in range(normal_return_count):
        sale = rng.choice(sales)
        event_type = "return" if index % 2 == 0 else "void"
        amount = rng.randint(1, sale["amount_minor"]) if event_type == "return" else 0
        normal_financial_events.append(
            make_event(
                event_type,
                sale["store_id"],
                amount,
                referenced_sale_id=sale["sale_id"],
            )
        )

    gift_events = [
        make_event(
            "giftcard_redeem",
            store_ids[index % len(store_ids)],
            rng.randint(1, 2500),
            card_id=rng.choice(cards)["card_id"],
        )
        for index in range(giftcard_count)
    ]
    loyalty_events = [
        make_event(
            "loyalty_earn" if index % 2 == 0 else "loyalty_burn",
            store_ids[index % len(store_ids)],
            points_delta=rng.randint(1, 500),
            account_id=rng.choice(account_ids),
        )
        for index in range(loyalty_count)
    ]

    candidates = gift_events + loyalty_events
    outage_event_count = min(
        len(candidates),
        max(20, int(len(candidates) * 0.2)),
    )
    outage_store_ids = [
        store_ids[index % len(store_ids)]
        for index in range(20)
    ]
    outage_batches: list[list[Event]] = [[] for _ in outage_store_ids]
    candidates_by_store = {
        store_id: [event for event in candidates if event["store_id"] == store_id]
        for store_id in store_ids
    }
    buffered: list[Event] = []
    for index, store_id in enumerate(outage_store_ids):
        event = rng.choice(candidates_by_store[store_id])
        candidates_by_store[store_id].remove(event)
        outage_batches[index].append(event)
        buffered.append(event)

    buffered_ids = {event["event_id"] for event in buffered}
    remaining = [
        event
        for event in candidates
        if event["event_id"] not in buffered_ids
    ]
    additional = rng.sample(remaining, outage_event_count - len(buffered))
    for event in additional:
        group_indexes = [
            index
            for index, store_id in enumerate(outage_store_ids)
            if store_id == event["store_id"]
        ]
        outage_batches[rng.choice(group_indexes)].append(event)
        buffered.append(event)
        buffered_ids.add(event["event_id"])
    for event in buffered:
        event["is_offline"] = True

    online_nonfinancial = [
        event for event in candidates if event["event_id"] not in buffered_ids
    ]
    rng.shuffle(orphan_events)
    rng.shuffle(sales)
    rng.shuffle(normal_financial_events)
    rng.shuffle(online_nonfinancial)
    online_unique = (
        orphan_events + sales + normal_financial_events + online_nonfinancial
    )

    for batch in outage_batches:
        rng.shuffle(batch)

    all_unique = online_unique + [
        event for batch in outage_batches for event in batch
    ]
    duplicate_targets = rng.sample(all_unique, duplicate_count)
    online_duplicates: list[Event] = []
    outage_duplicates: list[list[Event]] = [[] for _ in outage_batches]
    outage_for_event = {
        event["event_id"]: index
        for index, batch in enumerate(outage_batches)
        for event in batch
    }
    online_ids = {event["event_id"] for event in online_unique}
    for event in duplicate_targets:
        duplicate = event.copy()
        if event["event_id"] in online_ids:
            online_duplicates.append(duplicate)
        else:
            outage_duplicates[outage_for_event[event["event_id"]]].append(duplicate)
    rng.shuffle(online_duplicates)
    online_events = online_unique + online_duplicates
    outage_batches = [
        batch + outage_duplicates[index]
        for index, batch in enumerate(outage_batches)
    ]

    expected_totals = _compute_ground_truth(
        [online_events, *outage_batches]
    )
    return GeneratedWorkload(
        online_events=online_events,
        outage_batches=outage_batches,
        outage_store_ids=outage_store_ids,
        gift_cards=cards,
        store_ids=store_ids,
        unique_events=all_unique,
        expected_totals=expected_totals,
        duplicate_count=duplicate_count,
        orphan_count=orphan_count,
    )
