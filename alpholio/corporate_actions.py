"""Decimal-exact corporate actions and cost-basis adjustment engine.

Standalone, pure-Python and strictly typed. Every numeric input must be a
:class:`decimal.Decimal` (`float` inputs raise :class:`TypeError`); other
invalid values raise :class:`CorporateActionError`, a :class:`ValueError`.

The engine models a UK Section 104 holding pool (pooled quantity and pooled
GBP cost) and adjusts it for:

* stock splits and reverse splits, optionally rounding fractional shares down
  and paying cash in lieu (the fractional share is treated as disposed, with
  proportional cost basis);
* spin-offs, apportioning cost between parent and spin-off by first-day
  market value, `A / (A + B)` (TCGA 1992 ss.127-130);
* rights issues: taking up (new shares and subscription cost added to the
  pool), selling nil-paid rights (part disposal `A / (A + B)`, with the
  HMRC small-distribution test: proceeds <= 5% of holding value or <= GBP
  3,000), or letting rights lapse.

It also backward-adjusts price/volume series for splits and replays a
chronological sequence of corporate actions with an audit trail.

Cost allocations that could produce repeating decimals are rounded to the
penny with `ROUND_HALF_UP` and the residual is assigned to the other side,
so cost basis is conserved exactly. This module is an illustration of the
rules above; it is not tax advice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Literal, cast

PENNY = Decimal("0.01")
SMALL_DISPOSAL_LIMIT_GBP = Decimal(3000)
SMALL_DISPOSAL_FRACTION = Decimal("0.05")
_ZERO = Decimal(0)

RightsAction = Literal["take_up", "sell_rights", "lapse"]
_RIGHTS_ACTIONS = ("take_up", "sell_rights", "lapse")


class CorporateActionError(ValueError):
    """Raised when a corporate action or its inputs are invalid."""


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------


def _dec(
    value: object,
    name: str,
    *,
    positive: bool = False,
    non_negative: bool = False,
) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must be a Decimal, not a float")
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise CorporateActionError(f"{name} must be a Decimal")
    if not value.is_finite():
        raise CorporateActionError(f"{name} must be finite")
    if positive and value <= 0:
        raise CorporateActionError(f"{name} must be positive")
    if non_negative and value < 0:
        raise CorporateActionError(f"{name} must not be negative")
    return value


def _symbol(value: object, name: str = "symbol") -> str:
    if not isinstance(value, str) or not value.strip():
        raise CorporateActionError(f"{name} must be a non-empty string")
    return value.strip().upper()


def _date(value: object, name: str = "effective_date") -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise CorporateActionError(f"{name} must be a datetime.date")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise CorporateActionError(f"{name} must be a bool")
    return value


def _pool(value: object, name: str = "pool") -> PositionPool:
    if not isinstance(value, PositionPool):
        raise CorporateActionError(f"{name} must be a PositionPool")
    return value


def _to_penny(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_HALF_UP)


def _serialise(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _serialise(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        items = cast(Mapping[object, object], value)
        return {str(k): _serialise(v) for k, v in items.items()}
    if isinstance(value, (list, tuple)):
        return [_serialise(v) for v in cast(Sequence[object], value)]
    return value


class _Serialisable:
    def to_dict(self) -> dict[str, object]:
        """Return a JSON-friendly dict (Decimal as str, date as ISO str)."""
        return cast(dict[str, object], _serialise(self))


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PositionPool(_Serialisable):
    """A Section 104 holding pool: quantity and pooled GBP cost."""

    symbol: str
    quantity: Decimal
    total_cost_gbp: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", _symbol(self.symbol))
        object.__setattr__(
            self, "quantity", _dec(self.quantity, "quantity", non_negative=True)
        )
        object.__setattr__(
            self,
            "total_cost_gbp",
            _dec(self.total_cost_gbp, "total_cost_gbp", non_negative=True),
        )

    @property
    def avg_cost_per_share_gbp(self) -> Decimal:
        """Pooled cost per share; `Decimal(0)` for an empty pool."""
        if self.quantity == 0:
            return _ZERO
        return self.total_cost_gbp / self.quantity


@dataclass(frozen=True)
class SplitEvent(_Serialisable):
    """A split of `numerator` new shares for `denominator` old shares.

    `symbol` may be empty for price-series adjustment of a single series.
    """

    effective_date: date
    numerator: Decimal
    denominator: Decimal
    symbol: str = ""
    cash_in_lieu_gbp: Decimal = _ZERO
    round_down_fractions: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "effective_date", _date(self.effective_date))
        object.__setattr__(
            self, "numerator", _dec(self.numerator, "numerator", positive=True)
        )
        object.__setattr__(
            self, "denominator", _dec(self.denominator, "denominator", positive=True)
        )
        if self.symbol != "":
            object.__setattr__(self, "symbol", _symbol(self.symbol))
        elif not isinstance(self.symbol, str):
            raise CorporateActionError("symbol must be a string")
        object.__setattr__(
            self,
            "cash_in_lieu_gbp",
            _dec(self.cash_in_lieu_gbp, "cash_in_lieu_gbp", non_negative=True),
        )
        _bool(self.round_down_fractions, "round_down_fractions")


@dataclass(frozen=True)
class SpinoffEvent(_Serialisable):
    symbol: str
    spinoff_symbol: str
    spinoff_shares_per_parent: Decimal
    parent_post_price_gbp: Decimal
    spinoff_post_price_gbp: Decimal
    effective_date: date

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", _symbol(self.symbol))
        object.__setattr__(
            self, "spinoff_symbol", _symbol(self.spinoff_symbol, "spinoff_symbol")
        )
        if self.symbol == self.spinoff_symbol:
            raise CorporateActionError(
                "spinoff_symbol must differ from the parent symbol"
            )
        object.__setattr__(
            self,
            "spinoff_shares_per_parent",
            _dec(
                self.spinoff_shares_per_parent,
                "spinoff_shares_per_parent",
                positive=True,
            ),
        )
        object.__setattr__(
            self,
            "parent_post_price_gbp",
            _dec(self.parent_post_price_gbp, "parent_post_price_gbp", positive=True),
        )
        object.__setattr__(
            self,
            "spinoff_post_price_gbp",
            _dec(self.spinoff_post_price_gbp, "spinoff_post_price_gbp", positive=True),
        )
        object.__setattr__(self, "effective_date", _date(self.effective_date))


@dataclass(frozen=True)
class RightsIssueEvent(_Serialisable):
    symbol: str
    new_shares_per_existing: Decimal
    subscription_price_gbp: Decimal
    action: RightsAction
    effective_date: date
    rights_sale_proceeds_gbp: Decimal = _ZERO
    ex_rights_share_price_gbp: Decimal | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", _symbol(self.symbol))
        object.__setattr__(
            self,
            "new_shares_per_existing",
            _dec(
                self.new_shares_per_existing, "new_shares_per_existing", positive=True
            ),
        )
        object.__setattr__(
            self,
            "subscription_price_gbp",
            _dec(
                self.subscription_price_gbp, "subscription_price_gbp", non_negative=True
            ),
        )
        if self.action not in _RIGHTS_ACTIONS:
            raise CorporateActionError(f"action must be one of {_RIGHTS_ACTIONS}")
        object.__setattr__(self, "effective_date", _date(self.effective_date))
        object.__setattr__(
            self,
            "rights_sale_proceeds_gbp",
            _dec(
                self.rights_sale_proceeds_gbp,
                "rights_sale_proceeds_gbp",
                non_negative=True,
            ),
        )
        if self.ex_rights_share_price_gbp is not None:
            object.__setattr__(
                self,
                "ex_rights_share_price_gbp",
                _dec(
                    self.ex_rights_share_price_gbp,
                    "ex_rights_share_price_gbp",
                    positive=True,
                ),
            )


CorporateActionEvent = SplitEvent | SpinoffEvent | RightsIssueEvent


@dataclass(frozen=True)
class PriceBar(_Serialisable):
    date: date
    close: Decimal
    volume: Decimal = _ZERO
    symbol: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "date", _date(self.date, "date"))
        object.__setattr__(self, "close", _dec(self.close, "close", non_negative=True))
        object.__setattr__(
            self, "volume", _dec(self.volume, "volume", non_negative=True)
        )
        if self.symbol != "":
            object.__setattr__(self, "symbol", _symbol(self.symbol))
        elif not isinstance(self.symbol, str):
            raise CorporateActionError("symbol must be a string")


@dataclass(frozen=True)
class AdjustedPriceBar(_Serialisable):
    date: date
    symbol: str
    close: Decimal
    volume: Decimal
    adjusted_close: Decimal
    adjusted_volume: Decimal
    cumulative_split_factor: Decimal


@dataclass(frozen=True)
class SplitResult(_Serialisable):
    effective_date: date
    numerator: Decimal
    denominator: Decimal
    original_pool: PositionPool
    remaining_pool: PositionPool
    theoretical_quantity: Decimal
    fractional_shares_disposed: Decimal
    fractional_cost_disposed_gbp: Decimal
    cash_in_lieu_gbp: Decimal
    realised_gain_loss_gbp: Decimal


@dataclass(frozen=True)
class SpinoffResult(_Serialisable):
    effective_date: date
    original_pool: PositionPool
    parent_pool: PositionPool
    spinoff_pool: PositionPool
    parent_market_value_gbp: Decimal
    spinoff_market_value_gbp: Decimal
    parent_cost_fraction: Decimal


@dataclass(frozen=True)
class RightsIssueResult(_Serialisable):
    effective_date: date | None
    action: RightsAction
    original_pool: PositionPool
    remaining_pool: PositionPool
    rights_shares: Decimal
    subscription_cost_gbp: Decimal
    proceeds_gbp: Decimal
    cost_disposed_gbp: Decimal
    realised_gain_loss_gbp: Decimal
    lapsed_rights: Decimal
    small_disposal_eligible: bool
    small_disposal_cost_reduction_gbp: Decimal


@dataclass(frozen=True)
class AuditStep(_Serialisable):
    index: int
    effective_date: date
    kind: str
    symbol: str
    realised_gain_loss_gbp: Decimal
    pools_after: tuple[PositionPool, ...]
    detail: SplitResult | SpinoffResult | RightsIssueResult


@dataclass(frozen=True)
class ReplayResult(_Serialisable):
    pools: Mapping[str, PositionPool]
    cumulative_realised_gain_loss_gbp: Decimal
    audit_trail: tuple[AuditStep, ...]


# --------------------------------------------------------------------------
# Splits
# --------------------------------------------------------------------------


def apply_split(
    pool: PositionPool,
    numerator: Decimal,
    denominator: Decimal,
    effective_date: date,
    cash_in_lieu_gbp: Decimal = _ZERO,
    round_down_fractions: bool = False,
) -> SplitResult:
    """Apply a split of `numerator` new shares for `denominator` old shares.

    Total cost is unchanged unless fractional shares are rounded down and
    disposed for cash in lieu.
    """
    _pool(pool)
    event = SplitEvent(
        effective_date=effective_date,
        numerator=numerator,
        denominator=denominator,
        cash_in_lieu_gbp=cash_in_lieu_gbp,
        round_down_fractions=round_down_fractions,
    )
    theoretical = pool.quantity * event.numerator / event.denominator
    fractional = _ZERO
    fractional_cost = _ZERO
    new_quantity = theoretical
    if event.round_down_fractions:
        new_quantity = theoretical.to_integral_value(rounding=ROUND_FLOOR)
        fractional = theoretical - new_quantity
        if fractional > 0:
            # Proportional share of cost; residual stays with the pool.
            fractional_cost = _to_penny(pool.total_cost_gbp * fractional / theoretical)
            fractional_cost = (pool.total_cost_gbp if new_quantity == 0
                               else min(fractional_cost, pool.total_cost_gbp))
    elif event.cash_in_lieu_gbp != 0:
        raise CorporateActionError(
            "cash_in_lieu_gbp requires round_down_fractions=True"
        )
    if fractional == 0 and event.cash_in_lieu_gbp != 0:
        raise CorporateActionError(
            "cash_in_lieu_gbp given but no fractional share arises"
        )
    remaining_cost = pool.total_cost_gbp - fractional_cost
    remaining = PositionPool(pool.symbol, new_quantity, remaining_cost)
    realised = event.cash_in_lieu_gbp - fractional_cost if fractional > 0 else _ZERO
    return SplitResult(
        effective_date=event.effective_date,
        numerator=event.numerator,
        denominator=event.denominator,
        original_pool=pool,
        remaining_pool=remaining,
        theoretical_quantity=theoretical,
        fractional_shares_disposed=fractional,
        fractional_cost_disposed_gbp=fractional_cost,
        cash_in_lieu_gbp=event.cash_in_lieu_gbp,
        realised_gain_loss_gbp=realised,
    )


# --------------------------------------------------------------------------
# Spin-offs
# --------------------------------------------------------------------------


def apply_spinoff(
    pool: PositionPool,
    spinoff_symbol: str,
    spinoff_shares_per_parent: Decimal,
    parent_post_price_gbp: Decimal,
    spinoff_post_price_gbp: Decimal,
    effective_date: date,
) -> SpinoffResult:
    """Apportion pool cost between parent and spin-off by market value."""
    _pool(pool)
    event = SpinoffEvent(
        symbol=pool.symbol,
        spinoff_symbol=spinoff_symbol,
        spinoff_shares_per_parent=spinoff_shares_per_parent,
        parent_post_price_gbp=parent_post_price_gbp,
        spinoff_post_price_gbp=spinoff_post_price_gbp,
        effective_date=effective_date,
    )
    spinoff_quantity = pool.quantity * event.spinoff_shares_per_parent
    value_a = pool.quantity * event.parent_post_price_gbp
    value_b = spinoff_quantity * event.spinoff_post_price_gbp
    fraction = value_a / (value_a + value_b)
    parent_cost = _to_penny(pool.total_cost_gbp * fraction)
    parent_cost = min(parent_cost, pool.total_cost_gbp)
    spinoff_cost = pool.total_cost_gbp - parent_cost
    return SpinoffResult(
        effective_date=event.effective_date,
        original_pool=pool,
        parent_pool=PositionPool(pool.symbol, pool.quantity, parent_cost),
        spinoff_pool=PositionPool(event.spinoff_symbol, spinoff_quantity, spinoff_cost),
        parent_market_value_gbp=value_a,
        spinoff_market_value_gbp=value_b,
        parent_cost_fraction=fraction,
    )


# --------------------------------------------------------------------------
# Rights issues
# --------------------------------------------------------------------------


def apply_rights_issue(
    pool: PositionPool,
    new_shares_per_existing: Decimal,
    subscription_price_gbp: Decimal,
    action: RightsAction,
    rights_sale_proceeds_gbp: Decimal = _ZERO,
    ex_rights_share_price_gbp: Decimal | None = None,
    effective_date: date | None = None,
) -> RightsIssueResult:
    """Apply a rights issue: `take_up`, `sell_rights` or `lapse`."""
    _pool(pool)
    ratio = _dec(new_shares_per_existing, "new_shares_per_existing", positive=True)
    price = _dec(subscription_price_gbp, "subscription_price_gbp", non_negative=True)
    if action not in _RIGHTS_ACTIONS:
        raise CorporateActionError(f"action must be one of {_RIGHTS_ACTIONS}")
    proceeds = _dec(
        rights_sale_proceeds_gbp, "rights_sale_proceeds_gbp", non_negative=True
    )
    ex_price = (
        None
        if ex_rights_share_price_gbp is None
        else _dec(ex_rights_share_price_gbp, "ex_rights_share_price_gbp", positive=True)
    )
    when = None if effective_date is None else _date(effective_date)
    rights_shares = pool.quantity * ratio

    remaining = pool
    subscription_cost = _ZERO
    cost_disposed = _ZERO
    realised = _ZERO
    lapsed = _ZERO
    small_eligible = False
    small_reduction = _ZERO

    if action == "take_up":
        if proceeds != 0:
            raise CorporateActionError(
                "rights_sale_proceeds_gbp only applies to sell_rights"
            )
        subscription_cost = rights_shares * price
        remaining = PositionPool(
            pool.symbol,
            pool.quantity + rights_shares,
            pool.total_cost_gbp + subscription_cost,
        )
    elif action == "sell_rights":
        if ex_price is None:
            raise CorporateActionError("sell_rights requires ex_rights_share_price_gbp")
        value_a = proceeds
        value_b = pool.quantity * ex_price
        if value_a > 0:
            cost_disposed = _to_penny(
                pool.total_cost_gbp * value_a / (value_a + value_b)
            )
            cost_disposed = min(cost_disposed, pool.total_cost_gbp)
        realised = proceeds - cost_disposed
        remaining = PositionPool(
            pool.symbol, pool.quantity, pool.total_cost_gbp - cost_disposed
        )
        small_eligible = proceeds <= SMALL_DISPOSAL_LIMIT_GBP or (
            proceeds <= SMALL_DISPOSAL_FRACTION * value_b
        )
        if small_eligible:
            small_reduction = min(proceeds, pool.total_cost_gbp)
    else:
        if proceeds != 0:
            raise CorporateActionError(
                "rights_sale_proceeds_gbp only applies to sell_rights"
            )
        lapsed = rights_shares

    return RightsIssueResult(
        effective_date=when,
        action=action,
        original_pool=pool,
        remaining_pool=remaining,
        rights_shares=rights_shares,
        subscription_cost_gbp=subscription_cost,
        proceeds_gbp=proceeds if action == "sell_rights" else _ZERO,
        cost_disposed_gbp=cost_disposed,
        realised_gain_loss_gbp=realised,
        lapsed_rights=lapsed,
        small_disposal_eligible=small_eligible,
        small_disposal_cost_reduction_gbp=small_reduction,
    )


# --------------------------------------------------------------------------
# Price series adjustment
# --------------------------------------------------------------------------


def adjust_price_series(
    bars: Sequence[PriceBar],
    splits: Sequence[SplitEvent],
) -> tuple[AdjustedPriceBar, ...]:
    """Backward-adjust closes and volumes for splits after each bar's date.

    A split with ratio `n:d` multiplies earlier closes by `d / n` and
    earlier volumes by `n / d`. Splits apply to a bar when the split has no
    symbol, the bar has no symbol, or the symbols match. Output order matches
    the input order.
    """
    for bar in bars:
        if not isinstance(bar, PriceBar):
            raise CorporateActionError("bars must contain PriceBar instances")
    for split in splits:
        if not isinstance(split, SplitEvent):
            raise CorporateActionError("splits must contain SplitEvent instances")
    out: list[AdjustedPriceBar] = []
    for bar in bars:
        factor = Decimal(1)
        for split in splits:
            if split.effective_date <= bar.date:
                continue
            if split.symbol and bar.symbol and split.symbol != bar.symbol:
                continue
            factor *= split.numerator / split.denominator
        out.append(
            AdjustedPriceBar(
                date=bar.date,
                symbol=bar.symbol,
                close=bar.close,
                volume=bar.volume,
                adjusted_close=bar.close / factor,
                adjusted_volume=bar.volume * factor,
                cumulative_split_factor=factor,
            )
        )
    return tuple(out)


# --------------------------------------------------------------------------
# Replay
# --------------------------------------------------------------------------


def _event_date(event: object) -> date:
    if isinstance(event, (SplitEvent, SpinoffEvent, RightsIssueEvent)):
        return event.effective_date
    raise CorporateActionError(
        "events must be SplitEvent, SpinoffEvent or RightsIssueEvent"
    )


def replay_corporate_actions(
    initial_pool: PositionPool,
    events: Sequence[CorporateActionEvent],
) -> ReplayResult:
    """Replay corporate actions in date order (stable for same-day events)."""
    _pool(initial_pool, "initial_pool")
    ordered = sorted(events, key=_event_date)
    pools: dict[str, PositionPool] = {initial_pool.symbol: initial_pool}
    cumulative = _ZERO
    trail: list[AuditStep] = []

    def held(symbol: str) -> PositionPool:
        pool = pools.get(symbol)
        if pool is None or pool.quantity == 0:
            raise CorporateActionError(f"no holding in {symbol} for corporate action")
        return pool

    for index, event in enumerate(ordered):
        realised = _ZERO
        detail: SplitResult | SpinoffResult | RightsIssueResult
        if isinstance(event, SplitEvent):
            symbol = event.symbol or initial_pool.symbol
            detail = apply_split(
                held(symbol),
                event.numerator,
                event.denominator,
                event.effective_date,
                event.cash_in_lieu_gbp,
                event.round_down_fractions,
            )
            pools[symbol] = detail.remaining_pool
            realised = detail.realised_gain_loss_gbp
            kind = "split"
        elif isinstance(event, SpinoffEvent):
            symbol = event.symbol
            detail = apply_spinoff(
                held(symbol),
                event.spinoff_symbol,
                event.spinoff_shares_per_parent,
                event.parent_post_price_gbp,
                event.spinoff_post_price_gbp,
                event.effective_date,
            )
            pools[symbol] = detail.parent_pool
            existing = pools.get(event.spinoff_symbol)
            if existing is None:
                pools[event.spinoff_symbol] = detail.spinoff_pool
            else:
                pools[event.spinoff_symbol] = PositionPool(
                    event.spinoff_symbol,
                    existing.quantity + detail.spinoff_pool.quantity,
                    existing.total_cost_gbp + detail.spinoff_pool.total_cost_gbp,
                )
            kind = "spinoff"
        else:
            symbol = event.symbol
            detail = apply_rights_issue(
                held(symbol),
                event.new_shares_per_existing,
                event.subscription_price_gbp,
                event.action,
                event.rights_sale_proceeds_gbp,
                event.ex_rights_share_price_gbp,
                event.effective_date,
            )
            pools[symbol] = detail.remaining_pool
            realised = detail.realised_gain_loss_gbp
            kind = "rights_issue"
        cumulative += realised
        trail.append(
            AuditStep(
                index=index,
                effective_date=event.effective_date,
                kind=kind,
                symbol=symbol,
                realised_gain_loss_gbp=realised,
                pools_after=tuple(pools[s] for s in sorted(pools)),
                detail=detail,
            )
        )
    return ReplayResult(
        pools=dict(pools),
        cumulative_realised_gain_loss_gbp=cumulative,
        audit_trail=tuple(trail),
    )
