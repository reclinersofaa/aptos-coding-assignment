from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(strict=True, min_length=1)
    store_id: str = Field(strict=True, min_length=1)
    terminal_id: str = Field(strict=True, min_length=1)
    event_type: Literal["sale"]
    occurred_at: datetime
    sale_id: str = Field(strict=True, min_length=1)
    referenced_sale_id: str | None = None
    card_id: str | None = None
    account_id: str | None = None
    amount_minor: int = Field(strict=True, ge=0)
    points_delta: int = Field(default=0, strict=True)
    is_offline: bool = Field(default=False, strict=True)


class BatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[EventIn] = Field(min_length=1)


class BatchOut(BaseModel):
    processed_count: int
    duplicate_count: int
    parked_count: int = 0


class StoreDayTotalOut(BaseModel):
    store_id: str
    business_day: date
    gross_sales_minor: int
    returns_minor: int
    voids_minor: int
    adjustments_minor: int
    net_total_minor: int
