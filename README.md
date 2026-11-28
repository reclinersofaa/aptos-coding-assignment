# P2 — Offline-First POS Ledger

This project builds an offline-first point-of-sale ledger that accepts store events which may be duplicated, delayed, or received out of order. It protects sales, gift-card balances, and loyalty points across offline periods.

The current implementation covers Phases 1–4: a two-replica FastAPI service, idempotent event ingestion, orphan return/void resolution, business-day adjustments, gift cards, loyalty points, deterministic read-model rebuilding, and an evaluation harness. Money and points use integer values.

## Run

From the project directory, start the services:

```powershell
docker compose up --build -d
```

Compose starts PostgreSQL and two app replicas:

- `app-1`: http://localhost:8001
- `app-2`: http://localhost:8002

Check each replica:

```powershell
Invoke-RestMethod http://localhost:8001/health
Invoke-RestMethod http://localhost:8002/health
```

Each responds with `status: ok` and its replica ID. The database uses local development defaults from `docker-compose.yml`; set `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD` to override them. Do not use the development password in production.

Stop the services while retaining the PostgreSQL data volume:

```powershell
docker compose down
```

## Evaluation Harness and Singular Live-Replica Tests

Run from the repository root with Python 3.10 or newer installed on your host. Keep the Compose services running.

```powershell
python -m harness.run_harness --events 1000 --batch-size 100 --read-rps 10 --seed 42
```

Run the full 100k-event workload with concurrent totals reads:

```powershell
python -m harness.run_harness --events 100000 --batch-size 500 --read-rps 50 --seed 42
```

The harness checks the worked examples, compares generated store-day totals with independent ground truth, verifies atomic read visibility, and rebuilds the read model to compare SHA-256 checksums. It generates 12% duplicate events, 3% orphan returns/voids, and 20 buffered offline batches. Runs write test data to the persistent database volume.

Both runs passed all 16 checks locally. The 100k run processed 100,000 events at about 797 events/s, observed 50 RPS, reported no partial snapshots, and matched totals across 24 store-day rows. Throughput may vary by machine.

Singular Tests:
```powershell
python -m pip install pytest
python -m pytest tests\test_idempotency_and_order.py tests\test_orphans_and_day_close.py tests\test_giftcards_and_loyalty.py tests\test_rebuild_sha256.py -v
```

## Current API

- `GET /health` — replica health response.
- `POST /events/batch` — ingest sale, return, void, gift-card redemption, and loyalty earn/burn events in one transaction. Repeated `event_id` values do not apply twice. Returns and voids referencing an unseen sale are parked and resolved when the sale arrives.
- `POST /day-close` — close a store business day using `{"store_id":"store-001","business_day":"2026-11-23"}`.
- `GET /totals/{store_id}/{business_day}` — fetch totals, close state, and linked adjustments; returns 404 if no total exists.
- `GET /totals?store_id={store_id}` — list totals, optionally filtered by store.
- `POST /gift-cards` and `GET /gift-cards/{card_id}` — create a gift card and read its balance and offline limit.
- `GET /loyalty/{account_id}` — read a loyalty balance and its negative-balance/frozen-burn flags.
- `GET /totals/checksum` and `POST /admin/rebuild` — get a deterministic totals hash and rebuild the read model from the event log.

Example batch body:

```json
{
  "events": [
    {
      "event_id": "event-001",
      "store_id": "store-001",
      "terminal_id": "terminal-001",
      "event_type": "sale",
      "occurred_at": "2026-11-28T10:15:00+05:30",
      "sale_id": "sale-001",
      "amount_minor": 1250
    }
  ]
}
```

The sale is worth 1,250 minor units (for example, 12.50 in a currency with 100 minor units per major unit). Events before 02:00 belong to the previous calendar date for business-day totals.

Returns use `referenced_sale_id` and are limited to the remaining sale balance. A void reverses the remaining unreturned balance. Effects for a closed business day are recorded as linked adjustments on the next open day; the closed day's total remains unchanged. Call `/day-close` at 02:00 using an external scheduler.

## What Works So Far

- Docker Compose runs one PostgreSQL database and two FastAPI replicas.
- Both replicas initialize the schema under a PostgreSQL transaction-scoped advisory lock.
- A bounded PostgreSQL connection pool is shared by each app process.
- Sale, return, and void batches are applied atomically. `event_id` uniqueness prevents replayed events from applying twice, including across replicas.
- Sale amounts and loyalty point deltas use strict integer validation; amounts are stored as PostgreSQL `BIGINT`.
- Sales update `sales_index` and `store_day_totals`; orphan returns and voids are resolved when the matching sale arrives.
- Day closes are stored per store and date. Late effects are recorded in `adjustments` and applied on the next open business day.
- Totals include `is_closed` and linked adjustment details.
- Online gift-card redemptions lock the card and reject insufficient balances. Offline redemptions enforce the per-card limit and flag overspend.
- Loyalty earns and offline burns update integer point balances; negative balances freeze online burns until earnings restore a nonnegative balance.
- Rebuilding the totals read model is transactional and returns a deterministic SHA-256 checksum.
- Live-replica tests cover idempotency, business-day assignment, orphan resolution, day-close adjustments, gift cards, loyalty, and rebuild checksums. 

The tests expect the Compose services to be running. `pytest` is a development test dependency and is not included in the minimal runtime `requirements.txt`.

## Missing / Known Limits

- Day close is triggered through `/day-close`; automatic scheduling at 02:00 is not included. Business-day calculation uses the event timestamp's local offset; per-store timezone configuration is not implemented.
- The offline gift-card limit applies per redemption, not to cumulative offline exposure. Repeated spends across disconnected terminals can exceed the configured limit; terminal/store credit leases are not implemented.
- Rebuilding after a zero-effect void on a separate business day may create a zero-valued totals row and change the checksum. The current rebuild tests do not cover this case.
- Offline gift-card overspend has a flag and balance record, but no manual reconciliation workflow.
- This is an assessment-stage development setup, not production-ready; it has no authentication or production secret management.
