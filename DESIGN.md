# P2 Design

## Overview and assumptions

This service receives POS events that may be retried, arrive out of order, or be delayed while a store is offline. The two FastAPI replicas share PostgreSQL, which is the authority for event processing and balances. Money is stored as integer minor units, and loyalty points as integers.

The design assumes each event has a stable, unique `event_id`, and that POS clients retain and resend buffered events until accepted. Timestamps should include their local UTC offset. An external scheduler calls `/day-close` at 02:00; scheduling and the POS clients themselves are outside this service.

## Components

```text
 POS clients / day-close scheduler       Evaluation harness
       (external)                         (tests both replicas)
             \                                  /
              \  event batches, reads, checks  /
               v                              v
          +-------------+                 +-------------+
          | FastAPI     |                 | FastAPI     |
          | app-1       |                 | app-2       |
          +------+------+                 +------+------+
                 \                              /
                  \     SQL transactions       /
                   v                          v
              +-----------------------------------+
              | PostgreSQL                        |
              | event log, ledger, balances, totals|
              +-----------------------------------+
```

Both replicas run the same API and business logic. PostgreSQL provides shared durable state and coordinates concurrent requests; correctness does not depend on either replica's in-memory state. The harness sends traffic to both replicas and checks the resulting behavior.

## Data model

- `event_log` records submitted events, their processing status, and business-day details. A unique `event_id` lets the service recognize retries.
- `sales_index` tracks each sale and the returns or voids applied against it. `orphan_events` holds returns or voids until their sale arrives.
- `business_days` records whether a store's day is closed. `adjustments` links a late event to its original day and the next open day where its effect is recorded.
- `store_day_totals` is the read model used for totals queries. Keeping it separate avoids recalculating totals from the event history on every read.
- `gift_cards` and `loyalty_accounts` hold current balances and policy flags.

The rebuild endpoint reconstructs the POS totals, sales index, orphan events, and adjustments from sale, return, and void events. It does not rebuild gift-card or loyalty balances.

## Consistency and failure handling

Each `/events/batch` request is processed in one database transaction. A repeated `event_id` is skipped; a new event and its effects either commit together or roll back together. This gives at-least-once delivery exactly-once effects for stable event IDs. Sale-related operations are coordinated across replicas, and row locks protect concurrent gift-card and loyalty updates. Online gift-card redemptions are declined if the locked balance is insufficient.

If a return or void arrives before its sale, it is parked and resolved when the sale is received. If an event targets a closed business day, the closed total is left unchanged and a linked adjustment is applied to the next open day. Totals reads use a consistent database snapshot, so they do not expose a partly applied batch. Rebuilding the read model is transactional and returns a SHA-256 checksum for comparison.

If PostgreSQL is unavailable or a transaction fails, the request fails rather than reporting success; the client can retry, and event-ID deduplication makes that retry safe. Offline POS clients are expected to buffer events locally and resend them after reconnecting; this service does not implement that local queue.

## Deliberate exclusions and known limits

- Day close must be triggered by an external scheduler. Per-store timezone configuration is not included; business-day calculation uses the event timestamp's offset.
- The gift-card offline limit is per redemption, not a cumulative exposure bound. Store or terminal credit leases (escrow) and manual overspend reconciliation are not implemented.
- A zero-effect void on a separate business day may cause a rebuild to create a zero-valued totals row and change the checksum; this edge case is not covered by the current rebuild tests.
- The project has no authentication or production secret management and is an assessment-stage implementation, not a production deployment.
