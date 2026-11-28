from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(strict=True, min_length=1)
    store_id: str = Field(strict=True, min_length=1)
    terminal_id: str = Field(strict=True, min_length=1)
    event_type: Literal[
        "sale",
        "return",
        "void",
        "giftcard_redeem",
        "loyalty_earn",
        "loyalty_burn",
    ]
    occurred_at: datetime
    sale_id: str | None = Field(default=None, strict=True, min_length=1)
    referenced_sale_id: str | None = Field(default=None, strict=True, min_length=1)
    card_id: str | None = Field(default=None, strict=True, min_length=1)
    account_id: str | None = Field(default=None, strict=True, min_length=1)
    amount_minor: int = Field(strict=True, ge=0)
    points_delta: int = Field(default=0, strict=True)
    is_offline: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_sale_reference(self) -> "EventIn":
        if self.event_type == "sale" and self.sale_id is None:
            raise ValueError("sale events require sale_id.")
        if self.event_type != "sale" and self.referenced_sale_id is None:
            if self.event_type in ("return", "void"):
                raise ValueError(f"{self.event_type} events require referenced_sale_id.")
        if self.event_type == "return" and self.amount_minor == 0:
            raise ValueError("return events require a positive amount_minor.")
        if self.event_type == "giftcard_redeem":
            if self.card_id is None:
                raise ValueError("giftcard_redeem events require card_id.")
            if self.amount_minor == 0:
                raise ValueError("giftcard_redeem events require a positive amount_minor.")
        if self.event_type in ("loyalty_earn", "loyalty_burn"):
            if self.account_id is None:
                raise ValueError(f"{self.event_type} events require account_id.")
            if self.points_delta == 0:
                raise ValueError(f"{self.event_type} events require nonzero points_delta.")
        return self


class BatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[EventIn] = Field(min_length=1)


class BatchOut(BaseModel):
    processed_count: int
    duplicate_count: int
    parked_count: int = 0
    resolved_count: int = 0
    applied_count: int = 0
    declined_count: int = 0


class GiftCardCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_id: str = Field(strict=True, min_length=1)
    balance_minor: int = Field(strict=True, ge=0)
    offline_limit_minor: int = Field(default=2500, strict=True, ge=0)


class GiftCardOut(BaseModel):
    card_id: str
    balance_minor: int
    offline_limit_minor: int
    overspend_flagged: bool
    overspend_minor: int


class LoyaltyAccountOut(BaseModel):
    account_id: str
    points_balance: int
    negative_balance_flagged: bool
    online_burns_frozen: bool


class ChecksumOut(BaseModel):
    sha256: str


class RebuildOut(BaseModel):
    sha256: str
    replayed_events: int


class DayCloseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store_id: str = Field(strict=True, min_length=1)
    business_day: date


class DayCloseOut(BaseModel):
    store_id: str
    business_day: date
    is_closed: bool
    closed_at: datetime


class AdjustmentOut(BaseModel):
    adjustment_id: str
    source_event_id: str
    original_business_day: date
    effective_business_day: date
    adjustment_type: Literal["sale", "return", "void"]
    amount_minor: int
    referenced_sale_id: str | None


class StoreDayTotalOut(BaseModel):
    store_id: str
    business_day: date
    gross_sales_minor: int
    returns_minor: int
    voids_minor: int
    adjustments_minor: int
    net_total_minor: int
    is_closed: bool = False
    adjustments: list[AdjustmentOut] = Field(default_factory=list)
