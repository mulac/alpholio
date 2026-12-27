from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Identifier = Annotated[str, Field(min_length=1)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Position(Record):
    instrument: Identifier
    isin: str | None = None
    quantity: Decimal
    value: Decimal
    cost: Decimal | None = None
    currency: Currency


class BalancePart(Record):
    component: Identifier
    kind: Literal["cash", "accrual"]
    name: str
    amount: Decimal


class Snapshot(Record):
    observed_at: AwareDatetime
    currency: Currency
    total: Decimal
    cash: Decimal
    investments: Decimal
    # None means unavailable. An empty tuple is a confirmed empty portfolio.
    positions: tuple[Position, ...] | None = None
    parts: tuple[BalancePart, ...] = ()

    @model_validator(mode="after")
    def check_positions(self):
        seen = set()
        for position in self.positions or ():
            if position.currency != self.currency:
                raise ValueError("Position values must be in account currency")
            if position.instrument in seen:
                raise ValueError("Duplicate instrument in snapshot")
            seen.add(position.instrument)
        return self


class Event(Record):
    external_id: Identifier
    kind: Identifier
    occurred_at: AwareDatetime
    amount: Decimal
    currency: Currency
    instrument: str | None = None
    quantity: Decimal | None = None
    status: Literal["posted", "pending", "declined", "reversed"] = "posted"
    description: str | None = None
    category: str | None = None
    fx_to_base: Annotated[Decimal, Field(gt=0)] | None = None
    fx_target: Currency | None = None
    scheme: str | None = None
    counterparty: str | None = None
    reference: str | None = None


class Batch(Record):
    account: Identifier
    raw: dict[Identifier, str] = Field(min_length=1)
    snapshot: Snapshot | None = None
    events: tuple[Event, ...] = ()
    cursor: str | None = None
    statement_period: tuple[date, date] | None = None
