# P2 — Offline-First POS Ledger

This project builds an offline-first point-of-sale ledger that accepts store events which may be duplicated, delayed, or received out of order. It aims to keep sales and gift-card balances correct across offline periods.

The current implementation is Phase 1: a two-replica FastAPI service, PostgreSQL event storage, idempotent sale ingestion, and store-day totals. All monetary values are integer minor units.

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

## Current API

- `GET /health` — replica health response.
- `POST /events/batch` — ingest one or more sale events in a single transaction. Repeated `event_id` values are counted as duplicates and do not change totals.
- `GET /totals/{store_id}/{business_day}` — fetch one store-day total; returns 404 if no total exists.
- `GET /totals?store_id={store_id}` — list totals, optionally filtered by store.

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

## What Works So Far

- Docker Compose runs one PostgreSQL database and two FastAPI replicas.
- Both replicas initialize the schema under a PostgreSQL transaction-scoped advisory lock.
- A bounded PostgreSQL connection pool is shared by each app process.
- Sale batches are applied atomically. `event_id` uniqueness prevents replayed events from applying twice, including across replicas.
- Sale amounts and loyalty point deltas use strict integer validation; amounts are stored as PostgreSQL `BIGINT`.
- Sales update `sales_index` and `store_day_totals`.
- Live-replica tests cover duplicate sale delivery across both replicas and the 02:00 business-day boundary. Run them with:

```powershell
py -m pip install pytest
py -m pytest tests\test_idempotency_and_order.py -v
```

The tests expect the Compose services to be running. `pytest` is a development test dependency and is not included in the minimal runtime `requirements.txt`.

## Missing / Known Limits

- Only `sale` events are accepted. Returns, voids, orphan-event parking and resolution, day-close locking, and closed-day adjustments are not implemented yet.
- Gift-card redemption protection, offline overspend handling, and loyalty earn/burn are not implemented.
- The read model rebuild and SHA-256 verification, load harness, and performance targets are not implemented.
- Events are bucketed by the 02:00 business-day boundary, but late-event behavior for already-closed days is not implemented.
- This is an assessment-stage development setup, not production-ready; it has no authentication or production secret management.
