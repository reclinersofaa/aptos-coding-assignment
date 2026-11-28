from contextlib import asynccontextmanager
from datetime import date
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException

from app.config import REPLICA_ID
from app.db import close_pool, init_db
from app.ledger import (
    close_business_day,
    get_store_day_total,
    ingest_batch,
    list_store_totals,
)
from app.models import (
    BatchIn,
    BatchOut,
    DayCloseIn,
    DayCloseOut,
    StoreDayTotalOut,
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    try:
        init_db()
        yield
    finally:
        close_pool()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "replica_id": REPLICA_ID}


@app.post("/events/batch", response_model=BatchOut)
def post_event_batch(batch: BatchIn) -> BatchOut:
    return BatchOut(**ingest_batch(batch.events))


@app.post("/day-close", response_model=DayCloseOut)
def post_day_close(request: DayCloseIn) -> DayCloseOut:
    return close_business_day(request.store_id, request.business_day)


@app.get(
    "/totals/{store_id}/{business_day}",
    response_model=StoreDayTotalOut,
)
def get_total(store_id: str, business_day: date) -> StoreDayTotalOut:
    total = get_store_day_total(store_id, business_day)
    if total is None:
        raise HTTPException(status_code=404, detail="Store-day total not found.")
    return total


@app.get("/totals", response_model=list[StoreDayTotalOut])
def get_totals(store_id: str | None = None) -> list[StoreDayTotalOut]:
    return list_store_totals(store_id)
