from contextlib import asynccontextmanager
from datetime import date
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException, status

from app.config import REPLICA_ID
from app.db import close_pool, init_db
from app.giftcards import create_gift_card, get_gift_card
from app.ledger import (
    close_business_day,
    get_store_day_total,
    ingest_batch,
    list_store_totals,
)
from app.loyalty import get_loyalty_account
from app.models import (
    BatchIn,
    BatchOut,
    ChecksumOut,
    DayCloseIn,
    DayCloseOut,
    GiftCardCreateIn,
    GiftCardOut,
    LoyaltyAccountOut,
    RebuildOut,
    StoreDayTotalOut,
)
from app.rebuild import get_totals_checksum, rebuild_read_model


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


@app.post(
    "/gift-cards",
    response_model=GiftCardOut,
    status_code=status.HTTP_201_CREATED,
)
def post_gift_card(card: GiftCardCreateIn) -> GiftCardOut:
    created = create_gift_card(card)
    if created is None:
        raise HTTPException(status_code=409, detail="Gift card already exists.")
    return created


@app.get("/gift-cards/{card_id}", response_model=GiftCardOut)
def read_gift_card(card_id: str) -> GiftCardOut:
    card = get_gift_card(card_id)
    if card is None:
        raise HTTPException(status_code=404, detail="Gift card not found.")
    return card


@app.get("/loyalty/{account_id}", response_model=LoyaltyAccountOut)
def read_loyalty_account(account_id: str) -> LoyaltyAccountOut:
    account = get_loyalty_account(account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Loyalty account not found.")
    return account


@app.post("/day-close", response_model=DayCloseOut)
def post_day_close(request: DayCloseIn) -> DayCloseOut:
    return close_business_day(request.store_id, request.business_day)


@app.get("/totals/checksum", response_model=ChecksumOut)
def read_totals_checksum() -> ChecksumOut:
    return ChecksumOut(sha256=get_totals_checksum())


@app.post("/admin/rebuild", response_model=RebuildOut)
def post_rebuild() -> RebuildOut:
    return RebuildOut(**rebuild_read_model())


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
