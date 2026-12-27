"""UK multi-goal household cashflow and liquidity planner.

Standalone, pure standard library and strictly typed. Every monetary and rate
input is handled as :class:decimal.Decimal; float inputs are rejected with
TypeError so binary rounding never enters a calculation. Result dataclasses
expose to_dict() and serialise Decimal values as strings.

Buckets
-------
* cash - instant-access cash, including the emergency fund.
* isa - stocks & shares ISA (tax-free growth and withdrawals).
* pension - defined-contribution pension. Surplus contributions are capped by
  the annual allowance per UK tax year. It is never used to fund spending
  unless a lump-sum event lists it in funding_priority *and* the pension is
  accessible (pension_access_month); pension withdrawal tax is not modelled.
* gia - general investment account. Its cost basis is tracked; selling
  realises a proportional share of the unrealised gain and CGT is charged on
  that gain at gia_exit_cgt_rate. The annual CGT exempt amount and losses
  carried forward are not modelled (conservative).

Timing conventions (each simulation month m is 1-indexed)
---------------------------------------------------------
1. Opening balances grow by one month of nominal return,
   (1 + annual_return) ** (1/12).
2. Recurring inflows and lump-sum inflows are credited to cash.
3. Recurring outflows are paid, then lump-sum outflows in input order, each
   funded from liquid buckets in priority order (default cash, gia, isa).
   Anything unpaid is an unfunded shortfall.
4. Positive surplus (cash above emergency_fund_target_gbp) is swept through
   the waterfall: ISA up to the remaining UK tax-year allowance, then pension
   up to the remaining annual-allowance cap (reversed when
   isa_priority_over_pension is false), then GIA.
5. The month-end snapshot is recorded.

Inflation indexing uses the exact monthly compound factor
(1 + annual_inflation) ** (1/12): an indexed amount in month m is multiplied
by factor ** (m - 1), so month 1 is in today's money and the amount is exactly
(1 + annual_inflation) times larger twelve months later.

UK tax years run April to March. Simulation month 1 falls in calendar month
start_calendar_month (default 1, January). Allowances reset in April.

Terminal real net worth deflates the nominal terminal net worth by
(1 + annual_inflation) ** (horizon_months / 12).

liquid_runway_months_min is the minimum, over months with any outflow, of
month-end liquid assets (cash + ISA + GIA net of exit CGT) divided by that
month's total outflow. emergency_fund_months_min is the minimum, over months
with recurring outflows, of month-end liquid assets divided by that month's
recurring outflow (how many months of regular spending liquid assets cover).

Illustrations from the assumptions supplied; not financial or tax advice.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from decimal import ROUND_CEILING, Decimal, InvalidOperation, localcontext
from typing import Literal, cast

ZERO = Decimal(0)
ONE = Decimal(1)
PENNY = Decimal("0.01")
TWELVE = Decimal(12)
_PRECISION = 34
_MAX_HORIZON = 1200
_TOLERANCE = Decimal("0.005")

Direction = Literal["inflow", "outflow"]
ALL_BUCKETS: tuple[str, ...] = ("cash", "gia", "isa", "pension")
DEFAULT_PRIORITY: tuple[str, ...] = ("cash", "gia", "isa")


class CashflowInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal, int or str")
    if isinstance(value, bool) or value is None:
        raise CashflowInputError(f"{name} must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise CashflowInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise CashflowInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise CashflowInputError(f"{name} must be finite")
    return result


def _money(value: object, name: str, *, positive: bool = False) -> Decimal:
    result = _decimal(value, name)
    if positive:
        if result <= ZERO:
            raise CashflowInputError(f"{name} must be positive")
    elif result < ZERO:
        raise CashflowInputError(f"{name} must be non-negative")
    return result


def _rate(value: object, name: str, *, minimum: Decimal = Decimal("-0.99")) -> Decimal:
    """Annual rate as a fraction (0.045 means 4.5%); must exceed -100%."""
    result = _decimal(value, name)
    if result <= minimum:
        raise CashflowInputError(f"{name} must be greater than {minimum}")
    if result > Decimal(10):
        raise CashflowInputError(f"{name} must be a fraction no greater than 10")
    return result


def _int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CashflowInputError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise CashflowInputError(f"{name} must be between {minimum} and {maximum}")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise CashflowInputError(f"{name} must be a bool")
    return value


def _name(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CashflowInputError(f"{name} must be a non-empty string")
    return value


def _direction(value: object, name: str) -> Direction:
    if value not in ("inflow", "outflow"):
        raise CashflowInputError(f"{name} must be 'inflow' or 'outflow'")
    return cast(Direction, value)


def _priority(value: object, name: str) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise CashflowInputError(f"{name} must be a sequence of bucket names")
    items = tuple(cast(Iterable[object], value))
    if not items:
        raise CashflowInputError(f"{name} must not be empty")
    for item in items:
        if item not in ALL_BUCKETS:
            raise CashflowInputError(f"{name} contains unknown bucket {item!r}")
    if len(set(items)) != len(items):
        raise CashflowInputError(f"{name} must not repeat a bucket")
    return cast("tuple[str, ...]", items)


def _jsonable(value: object) -> object:
    to_dict = getattr(value, "to_dict", None)
    if isinstance(value, Decimal):
        return str(value)
    if callable(to_dict) and not isinstance(value, type):
        return cast(Callable[[], object], to_dict)()
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in cast("Sequence[object]", value)]
    return value


def _serialise(obj: object) -> dict[str, object]:
    return {
        f.name: _jsonable(getattr(obj, f.name))
        for f in fields(obj)  # type: ignore[arg-type]
    }


def monthly_factor(annual_rate: object) -> Decimal:
    """Exact monthly compound factor (1 + annual_rate) ** (1/12)."""
    rate = _decimal(annual_rate, "annual_rate")
    if rate <= -ONE:
        raise CashflowInputError("annual_rate must be greater than -1")
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        return (ONE + rate) ** (ONE / TWELVE)


def _pow(base: Decimal, exponent: int) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        return base**exponent


# ---------------------------------------------------------------------------
# Core data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StartingBalances:
    """Opening balances in GBP. gia_cost_basis_gbp defaults to gia_gbp."""

    cash_gbp: Decimal = ZERO
    isa_gbp: Decimal = ZERO
    pension_gbp: Decimal = ZERO
    gia_gbp: Decimal = ZERO
    gia_cost_basis_gbp: Decimal | None = None

    def __post_init__(self) -> None:
        for name in ("cash_gbp", "isa_gbp", "pension_gbp", "gia_gbp"):
            object.__setattr__(self, name, _money(getattr(self, name), name))
        if self.gia_cost_basis_gbp is None:
            object.__setattr__(self, "gia_cost_basis_gbp", self.gia_gbp)
        else:
            object.__setattr__(
                self,
                "gia_cost_basis_gbp",
                _money(self.gia_cost_basis_gbp, "gia_cost_basis_gbp"),
            )

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


@dataclass(frozen=True)
class RecurringStream:
    """A monthly income or spending stream active from start_month."""

    name: str
    monthly_amount_gbp: Decimal
    direction: Direction
    start_month: int = 1
    end_month: int | None = None
    inflation_indexed: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _name(self.name, "name"))
        object.__setattr__(
            self,
            "monthly_amount_gbp",
            _money(self.monthly_amount_gbp, "monthly_amount_gbp"),
        )
        object.__setattr__(self, "direction", _direction(self.direction, "direction"))
        object.__setattr__(
            self,
            "start_month",
            _int(self.start_month, "start_month", minimum=1, maximum=_MAX_HORIZON),
        )
        if self.end_month is not None:
            object.__setattr__(
                self,
                "end_month",
                _int(self.end_month, "end_month", minimum=1, maximum=_MAX_HORIZON),
            )
            if self.end_month < self.start_month:
                raise CashflowInputError("end_month must not be before start_month")
        object.__setattr__(
            self,
            "inflation_indexed",
            _bool(self.inflation_indexed, "inflation_indexed"),
        )

    def active(self, month: int) -> bool:
        return month >= self.start_month and (
            self.end_month is None or month <= self.end_month
        )

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


@dataclass(frozen=True)
class LumpSumEvent:
    """A one-off inflow or outflow in month (today's money if indexed)."""

    name: str
    month: int
    amount_gbp: Decimal
    direction: Direction
    inflation_indexed: bool = False
    funding_priority: tuple[str, ...] = DEFAULT_PRIORITY

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _name(self.name, "name"))
        object.__setattr__(
            self, "month", _int(self.month, "month", minimum=1, maximum=_MAX_HORIZON)
        )
        object.__setattr__(
            self, "amount_gbp", _money(self.amount_gbp, "amount_gbp", positive=True)
        )
        object.__setattr__(self, "direction", _direction(self.direction, "direction"))
        object.__setattr__(
            self,
            "inflation_indexed",
            _bool(self.inflation_indexed, "inflation_indexed"),
        )
        object.__setattr__(
            self,
            "funding_priority",
            _priority(self.funding_priority, "funding_priority"),
        )

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


@dataclass(frozen=True)
class WaterfallConfig:
    """Surplus allocation rules and UK allowance caps."""

    emergency_fund_target_gbp: Decimal = ZERO
    annual_isa_allowance_gbp: Decimal = Decimal(20000)
    annual_pension_cap_gbp: Decimal = Decimal(60000)
    isa_priority_over_pension: bool = True

    def __post_init__(self) -> None:
        for name in (
            "emergency_fund_target_gbp",
            "annual_isa_allowance_gbp",
            "annual_pension_cap_gbp",
        ):
            object.__setattr__(self, name, _money(getattr(self, name), name))
        object.__setattr__(
            self,
            "isa_priority_over_pension",
            _bool(self.isa_priority_over_pension, "isa_priority_over_pension"),
        )

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


@dataclass(frozen=True)
class ReturnAssumptions:
    """Annual nominal returns, inflation and the GIA exit CGT rate."""

    annual_inflation: Decimal = Decimal("0.025")
    cash_nominal_return: Decimal = Decimal("0.03")
    isa_nominal_return: Decimal = Decimal("0.05")
    pension_nominal_return: Decimal = Decimal("0.05")
    gia_nominal_return: Decimal = Decimal("0.05")
    gia_exit_cgt_rate: Decimal = Decimal("0.24")

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "annual_inflation",
            _rate(self.annual_inflation, "annual_inflation", minimum=Decimal("-0.5")),
        )
        for name in (
            "cash_nominal_return",
            "isa_nominal_return",
            "pension_nominal_return",
            "gia_nominal_return",
        ):
            object.__setattr__(self, name, _rate(getattr(self, name), name))
        cgt = _decimal(self.gia_exit_cgt_rate, "gia_exit_cgt_rate")
        if cgt < ZERO or cgt >= ONE:
            raise CashflowInputError(
                "gia_exit_cgt_rate must be between 0 and 1 (exclusive)"
            )
        object.__setattr__(self, "gia_exit_cgt_rate", cgt)

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


# ---------------------------------------------------------------------------
# Result models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MonthlySnapshot:
    month: int
    calendar_year_offset: int
    calendar_month: int
    tax_year: str
    opening_net_worth_gbp: Decimal
    growth_gbp: Decimal
    recurring_inflows_gbp: Decimal
    recurring_outflows_gbp: Decimal
    lump_inflows_gbp: Decimal
    lump_outflows_gbp: Decimal
    to_isa_gbp: Decimal
    to_pension_gbp: Decimal
    to_gia_gbp: Decimal
    cgt_paid_gbp: Decimal
    shortfall_gbp: Decimal
    cash_gbp: Decimal
    isa_gbp: Decimal
    pension_gbp: Decimal
    gia_gbp: Decimal
    gia_cost_basis_gbp: Decimal
    net_worth_gbp: Decimal
    real_net_worth_gbp: Decimal
    liquid_gbp: Decimal
    monthly_outflow_gbp: Decimal
    liquid_runway_months: Decimal | None

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


@dataclass(frozen=True)
class AnnualSummary:
    year: int
    first_month: int
    last_month: int
    inflows_gbp: Decimal
    outflows_gbp: Decimal
    growth_gbp: Decimal
    to_isa_gbp: Decimal
    to_pension_gbp: Decimal
    to_gia_gbp: Decimal
    cgt_paid_gbp: Decimal
    shortfall_gbp: Decimal
    closing_cash_gbp: Decimal
    closing_isa_gbp: Decimal
    closing_pension_gbp: Decimal
    closing_gia_gbp: Decimal
    closing_net_worth_gbp: Decimal
    closing_real_net_worth_gbp: Decimal

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


@dataclass(frozen=True)
class GoalStatus:
    name: str
    month: int
    required_gbp: Decimal
    funded_gbp: Decimal
    shortfall_gbp: Decimal
    funded: bool
    beyond_horizon: bool = False

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


@dataclass(frozen=True)
class CashflowPlanResult:
    horizon_months: int
    monthly: tuple[MonthlySnapshot, ...]
    annual: tuple[AnnualSummary, ...]
    goals: tuple[GoalStatus, ...]
    terminal_net_worth_gbp: Decimal
    terminal_real_net_worth_gbp: Decimal
    terminal_liquid_gbp: Decimal
    total_shortfall_gbp: Decimal
    first_shortfall_month: int | None
    liquid_runway_months_min: Decimal | None
    emergency_fund_months_min: Decimal | None
    total_cgt_paid_gbp: Decimal
    all_goals_funded: bool
    assumptions: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------


class _State:
    def __init__(self, start: StartingBalances, cgt_rate: Decimal) -> None:
        self.cash = start.cash_gbp
        self.isa = start.isa_gbp
        self.pension = start.pension_gbp
        self.gia = start.gia_gbp
        self.basis = (
            start.gia_gbp
            if start.gia_cost_basis_gbp is None
            else start.gia_cost_basis_gbp
        )
        self.cgt_rate = cgt_rate
        self.cgt_paid = ZERO

    def net_worth(self) -> Decimal:
        return self.cash + self.isa + self.pension + self.gia

    def gia_net_of_cgt(self) -> Decimal:
        gain = self.gia - self.basis
        if gain <= ZERO:
            return self.gia
        return self.gia - gain * self.cgt_rate

    def liquid(self, pension_accessible: bool) -> Decimal:
        total = self.cash + self.isa + self.gia_net_of_cgt()
        if pension_accessible:
            total += self.pension
        return total

    def withdraw_gia_net(self, need: Decimal) -> Decimal:
        """Raise up to need of net cash from the GIA, paying CGT on gains."""
        if need <= ZERO or self.gia <= ZERO:
            return ZERO
        gain = self.gia - self.basis
        taxable_gain = max(ZERO, gain)
        net_all = self.gia - taxable_gain * self.cgt_rate
        if net_all <= ZERO:
            return ZERO
        if need >= net_all:
            self.cgt_paid += taxable_gain * self.cgt_rate
            self.gia = ZERO
            self.basis = ZERO
            return net_all
        fraction = need / net_all
        proceeds = fraction * self.gia
        tax = fraction * taxable_gain * self.cgt_rate
        self.basis -= fraction * self.basis
        self.gia -= proceeds
        self.cgt_paid += tax
        return need

    def fund(
        self, need: Decimal, priority: Sequence[str], pension_accessible: bool
    ) -> Decimal:
        """Pay need from buckets in priority order; return the amount paid."""
        paid = ZERO
        for bucket in priority:
            remaining = need - paid
            if remaining <= ZERO:
                break
            if bucket == "cash":
                take = min(self.cash, remaining)
                self.cash -= take
                paid += take
            elif bucket == "isa":
                take = min(self.isa, remaining)
                self.isa -= take
                paid += take
            elif bucket == "gia":
                paid += self.withdraw_gia_net(remaining)
            elif bucket == "pension" and pension_accessible:
                take = min(self.pension, remaining)
                self.pension -= take
                paid += take
        return paid


def _calendar(month: int, start_calendar_month: int) -> tuple[int, int]:
    index = start_calendar_month - 1 + month - 1
    return index // 12, index % 12 + 1


def _tax_year_key(month: int, start_calendar_month: int) -> int:
    """Integer identifying the UK tax year (April-March) containing month."""
    offset, cal = _calendar(month, start_calendar_month)
    return offset if cal >= 4 else offset - 1


def _tax_year_label(key: int) -> str:
    if key >= 0:
        return f"{key}/{str(key + 1)[-2:].zfill(2)}"
    return str(key)


def _coerce_streams(streams: Iterable[RecurringStream]) -> tuple[RecurringStream, ...]:
    result = tuple(streams)
    for s in result:
        if not isinstance(s, RecurringStream):
            raise CashflowInputError("streams must contain RecurringStream instances")
    return result


def _coerce_events(events: Iterable[LumpSumEvent]) -> tuple[LumpSumEvent, ...]:
    result = tuple(events)
    for e in result:
        if not isinstance(e, LumpSumEvent):
            raise CashflowInputError("events must contain LumpSumEvent instances")
    return result


def simulate_cashflow_plan(
    starting: StartingBalances,
    streams: Iterable[RecurringStream] = (),
    events: Iterable[LumpSumEvent] = (),
    waterfall: WaterfallConfig | None = None,
    returns: ReturnAssumptions | None = None,
    horizon_months: int = 12,
    *,
    start_calendar_month: int = 1,
    pension_access_month: int | None = None,
    deficit_priority: Sequence[str] = DEFAULT_PRIORITY,
) -> CashflowPlanResult:
    """Simulate a household plan month by month. See the module docstring."""
    if not isinstance(starting, StartingBalances):
        raise CashflowInputError("starting must be a StartingBalances")
    waterfall = WaterfallConfig() if waterfall is None else waterfall
    returns = ReturnAssumptions() if returns is None else returns
    if not isinstance(waterfall, WaterfallConfig):
        raise CashflowInputError("waterfall must be a WaterfallConfig")
    if not isinstance(returns, ReturnAssumptions):
        raise CashflowInputError("returns must be a ReturnAssumptions")
    horizon = _int(horizon_months, "horizon_months", minimum=1, maximum=_MAX_HORIZON)
    start_cal = _int(
        start_calendar_month, "start_calendar_month", minimum=1, maximum=12
    )
    if pension_access_month is not None:
        pension_access_month = _int(
            pension_access_month,
            "pension_access_month",
            minimum=1,
            maximum=_MAX_HORIZON + 1,
        )
    deficit_order = _priority(deficit_priority, "deficit_priority")
    stream_list = _coerce_streams(streams)
    event_list = _coerce_events(events)

    with localcontext() as ctx:
        ctx.prec = _PRECISION
        return _simulate(
            starting,
            stream_list,
            event_list,
            waterfall,
            returns,
            horizon,
            start_cal,
            pension_access_month,
            deficit_order,
        )


def _simulate(
    starting: StartingBalances,
    streams: tuple[RecurringStream, ...],
    events: tuple[LumpSumEvent, ...],
    waterfall: WaterfallConfig,
    returns: ReturnAssumptions,
    horizon: int,
    start_cal: int,
    pension_access_month: int | None,
    deficit_order: tuple[str, ...],
) -> CashflowPlanResult:
    state = _State(starting, returns.gia_exit_cgt_rate)
    infl = monthly_factor(returns.annual_inflation)
    growth = {
        "cash": monthly_factor(returns.cash_nominal_return),
        "isa": monthly_factor(returns.isa_nominal_return),
        "pension": monthly_factor(returns.pension_nominal_return),
        "gia": monthly_factor(returns.gia_nominal_return),
    }
    events_by_month: dict[int, list[LumpSumEvent]] = {}
    for e in events:
        events_by_month.setdefault(e.month, []).append(e)

    isa_used = ZERO
    pension_used = ZERO
    tax_key = _tax_year_key(1, start_cal)
    snapshots: list[MonthlySnapshot] = []
    goals: list[GoalStatus] = []
    total_shortfall = ZERO
    first_shortfall: int | None = None
    runway_min: Decimal | None = None
    emergency_min: Decimal | None = None

    def escal(amount: Decimal, indexed: bool, month: int) -> Decimal:
        return amount * _pow(infl, month - 1) if indexed else amount

    for m in range(1, horizon + 1):
        key = _tax_year_key(m, start_cal)
        if key != tax_key:
            tax_key = key
            isa_used = ZERO
            pension_used = ZERO
        accessible = pension_access_month is not None and m >= pension_access_month
        opening = state.net_worth()

        state.cash *= growth["cash"]
        state.isa *= growth["isa"]
        state.pension *= growth["pension"]
        state.gia *= growth["gia"]
        grown = state.net_worth() - opening

        rec_in = ZERO
        rec_out = ZERO
        for s in streams:
            if s.active(m):
                amount = escal(s.monthly_amount_gbp, s.inflation_indexed, m)
                if s.direction == "inflow":
                    rec_in += amount
                else:
                    rec_out += amount
        lump_in = ZERO
        lump_out = ZERO
        month_events = events_by_month.get(m, [])
        for e in month_events:
            if e.direction == "inflow":
                lump_in += escal(e.amount_gbp, e.inflation_indexed, m)
        state.cash += rec_in + lump_in

        cgt_before = state.cgt_paid
        shortfall = ZERO
        if rec_out > ZERO:
            paid = state.fund(rec_out, deficit_order, accessible)
            shortfall += rec_out - paid
        for e in month_events:
            if e.direction != "outflow":
                continue
            required = escal(e.amount_gbp, e.inflation_indexed, m)
            lump_out += required
            paid = state.fund(required, e.funding_priority, accessible)
            gap = required - paid
            shortfall += gap
            goals.append(
                GoalStatus(
                    name=e.name,
                    month=m,
                    required_gbp=required,
                    funded_gbp=paid,
                    shortfall_gbp=gap,
                    funded=gap <= _TOLERANCE,
                )
            )

        # Waterfall on surplus cash above the emergency fund target.
        to_isa = ZERO
        to_pension = ZERO
        to_gia = ZERO
        surplus = state.cash - waterfall.emergency_fund_target_gbp
        if surplus > ZERO:
            order = (
                ("isa", "pension")
                if waterfall.isa_priority_over_pension
                else ("pension", "isa")
            )
            for bucket in order:
                if surplus <= ZERO:
                    break
                if bucket == "isa":
                    room = waterfall.annual_isa_allowance_gbp - isa_used
                    put = min(surplus, room) if room > ZERO else ZERO
                    state.isa += put
                    isa_used += put
                    to_isa += put
                else:
                    room = waterfall.annual_pension_cap_gbp - pension_used
                    put = min(surplus, room) if room > ZERO else ZERO
                    state.pension += put
                    pension_used += put
                    to_pension += put
                surplus -= put
                state.cash -= put
            if surplus > ZERO:
                state.gia += surplus
                state.basis += surplus
                to_gia += surplus
                state.cash -= surplus

        if shortfall > _TOLERANCE:
            total_shortfall += shortfall
            if first_shortfall is None:
                first_shortfall = m
        else:
            shortfall = ZERO

        outflow = rec_out + lump_out
        liquid = state.liquid(accessible)
        runway: Decimal | None = None
        if outflow > ZERO:
            runway = liquid / outflow
            runway_min = runway if runway_min is None else min(runway_min, runway)
        if rec_out > ZERO:
            em = liquid / rec_out
            emergency_min = em if emergency_min is None else min(emergency_min, em)

        offset, cal = _calendar(m, start_cal)
        net = state.net_worth()
        snapshots.append(
            MonthlySnapshot(
                month=m,
                calendar_year_offset=offset,
                calendar_month=cal,
                tax_year=_tax_year_label(key),
                opening_net_worth_gbp=opening,
                growth_gbp=grown,
                recurring_inflows_gbp=rec_in,
                recurring_outflows_gbp=rec_out,
                lump_inflows_gbp=lump_in,
                lump_outflows_gbp=lump_out,
                to_isa_gbp=to_isa,
                to_pension_gbp=to_pension,
                to_gia_gbp=to_gia,
                cgt_paid_gbp=state.cgt_paid - cgt_before,
                shortfall_gbp=shortfall,
                cash_gbp=state.cash,
                isa_gbp=state.isa,
                pension_gbp=state.pension,
                gia_gbp=state.gia,
                gia_cost_basis_gbp=state.basis,
                net_worth_gbp=net,
                real_net_worth_gbp=net / _pow(infl, m),
                liquid_gbp=liquid,
                monthly_outflow_gbp=outflow,
                liquid_runway_months=runway,
            )
        )

    for e in events:
        if e.direction == "outflow" and e.month > horizon:
            required = escal(e.amount_gbp, e.inflation_indexed, e.month)
            goals.append(
                GoalStatus(
                    e.name,
                    e.month,
                    required,
                    ZERO,
                    required,
                    False,
                    beyond_horizon=True,
                )
            )

    annual: list[AnnualSummary] = []
    for start in range(0, horizon, 12):
        chunk = snapshots[start : start + 12]
        last = chunk[-1]
        annual.append(
            AnnualSummary(
                year=start // 12 + 1,
                first_month=chunk[0].month,
                last_month=last.month,
                inflows_gbp=sum(
                    (c.recurring_inflows_gbp + c.lump_inflows_gbp for c in chunk), ZERO
                ),
                outflows_gbp=sum(
                    (c.recurring_outflows_gbp + c.lump_outflows_gbp for c in chunk),
                    ZERO,
                ),
                growth_gbp=sum((c.growth_gbp for c in chunk), ZERO),
                to_isa_gbp=sum((c.to_isa_gbp for c in chunk), ZERO),
                to_pension_gbp=sum((c.to_pension_gbp for c in chunk), ZERO),
                to_gia_gbp=sum((c.to_gia_gbp for c in chunk), ZERO),
                cgt_paid_gbp=sum((c.cgt_paid_gbp for c in chunk), ZERO),
                shortfall_gbp=sum((c.shortfall_gbp for c in chunk), ZERO),
                closing_cash_gbp=last.cash_gbp,
                closing_isa_gbp=last.isa_gbp,
                closing_pension_gbp=last.pension_gbp,
                closing_gia_gbp=last.gia_gbp,
                closing_net_worth_gbp=last.net_worth_gbp,
                closing_real_net_worth_gbp=last.real_net_worth_gbp,
            )
        )

    final = snapshots[-1]
    return CashflowPlanResult(
        horizon_months=horizon,
        monthly=tuple(snapshots),
        annual=tuple(annual),
        goals=tuple(goals),
        terminal_net_worth_gbp=final.net_worth_gbp,
        terminal_real_net_worth_gbp=final.real_net_worth_gbp,
        terminal_liquid_gbp=final.liquid_gbp,
        total_shortfall_gbp=total_shortfall,
        first_shortfall_month=first_shortfall,
        liquid_runway_months_min=runway_min,
        emergency_fund_months_min=emergency_min,
        total_cgt_paid_gbp=state.cgt_paid,
        all_goals_funded=all(g.funded for g in goals),
        assumptions={
            "returns": returns,
            "waterfall": waterfall,
            "start_calendar_month": start_cal,
            "pension_access_month": pension_access_month,
            "inflation_indexing": "monthly compound (1+annual_inflation)**((m-1)/12)",
        },
    )


# ---------------------------------------------------------------------------
# Goal feasibility
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScenarioOutcome:
    scenario: str
    returns: ReturnAssumptions
    funded: bool
    required_gbp: Decimal
    funded_gbp: Decimal
    shortfall_gbp: Decimal
    extra_monthly_savings_gbp: Decimal | None
    terminal_net_worth_gbp: Decimal
    first_shortfall_month: int | None

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


@dataclass(frozen=True)
class GoalFeasibilityResult:
    goal_name: str
    goal_month: int
    scenarios: Mapping[str, ScenarioOutcome]
    feasible_in_all_scenarios: bool

    def to_dict(self) -> dict[str, object]:
        return _serialise(self)


def _shift_returns(
    base: ReturnAssumptions, return_delta: Decimal, inflation_delta: Decimal
) -> ReturnAssumptions:
    floor = Decimal("-0.98")

    def adj(value: Decimal) -> Decimal:
        return max(floor, value + return_delta)

    return ReturnAssumptions(
        annual_inflation=max(Decimal("-0.49"), base.annual_inflation + inflation_delta),
        cash_nominal_return=adj(base.cash_nominal_return),
        isa_nominal_return=adj(base.isa_nominal_return),
        pension_nominal_return=adj(base.pension_nominal_return),
        gia_nominal_return=adj(base.gia_nominal_return),
        gia_exit_cgt_rate=base.gia_exit_cgt_rate,
    )


def _goal_status(result: CashflowPlanResult, name: str, month: int) -> GoalStatus:
    matches = [g for g in result.goals if g.name == name and g.month == month]
    if not matches:
        raise CashflowInputError(f"goal {name!r} in month {month} was not simulated")
    return matches[-1]


def check_goal_feasibility(
    starting: StartingBalances,
    streams: Iterable[RecurringStream] = (),
    events: Iterable[LumpSumEvent] = (),
    waterfall: WaterfallConfig | None = None,
    returns: ReturnAssumptions | None = None,
    horizon_months: int | None = None,
    *,
    goal: LumpSumEvent | None = None,
    goal_name: str | None = None,
    downside: ReturnAssumptions | None = None,
    upside: ReturnAssumptions | None = None,
    start_calendar_month: int = 1,
    pension_access_month: int | None = None,
    deficit_priority: Sequence[str] = DEFAULT_PRIORITY,
    savings_inflation_indexed: bool = False,
) -> GoalFeasibilityResult:
    """Test a major purchase goal under base, downside and upside assumptions.

    goal is an extra lump-sum outflow appended to events; alternatively
    goal_name selects an existing lump-sum outflow. The horizon defaults to
    the goal month. Default downside: every nominal return 2 percentage points
    lower and inflation 1 point higher. Default upside: returns 2 points higher
    and inflation 1 point lower.

    When a scenario leaves a shortfall, extra_monthly_savings_gbp is the
    smallest additional monthly inflow (from month 1 to the goal month,
    rounded up to the penny) that funds the goal; None if no amount does.
    """
    stream_list = _coerce_streams(streams)
    event_list = _coerce_events(events)
    returns = ReturnAssumptions() if returns is None else returns
    if not isinstance(returns, ReturnAssumptions):
        raise CashflowInputError("returns must be a ReturnAssumptions")
    _bool(savings_inflation_indexed, "savings_inflation_indexed")
    if goal is not None:
        if not isinstance(goal, LumpSumEvent) or goal.direction != "outflow":
            raise CashflowInputError("goal must be a lump-sum outflow LumpSumEvent")
        event_list = event_list + (goal,)
        target = goal
    else:
        candidates = [
            e
            for e in event_list
            if e.direction == "outflow" and (goal_name is None or e.name == goal_name)
        ]
        if not candidates:
            raise CashflowInputError("no lump-sum outflow goal found")
        if goal_name is None and len(candidates) > 1:
            raise CashflowInputError(
                "several lump-sum outflows; pass goal or goal_name"
            )
        target = candidates[0]
    horizon = target.month if horizon_months is None else horizon_months
    horizon = _int(horizon, "horizon_months", minimum=1, maximum=_MAX_HORIZON)
    if target.month > horizon:
        raise CashflowInputError("goal month is beyond the horizon")

    scenarios: dict[str, ReturnAssumptions] = {
        "base": returns,
        "downside": downside
        if downside is not None
        else _shift_returns(returns, Decimal("-0.02"), Decimal("0.01")),
        "upside": upside
        if upside is not None
        else _shift_returns(returns, Decimal("0.02"), Decimal("-0.01")),
    }
    for label, assumption in scenarios.items():
        if not isinstance(assumption, ReturnAssumptions):
            raise CashflowInputError(f"{label} must be a ReturnAssumptions")

    def run(
        assumption: ReturnAssumptions, extra: Decimal
    ) -> tuple[CashflowPlanResult, GoalStatus]:
        extra_streams = stream_list
        if extra > ZERO:
            extra_streams = stream_list + (
                RecurringStream(
                    name="extra_monthly_savings",
                    monthly_amount_gbp=extra,
                    direction="inflow",
                    start_month=1,
                    end_month=target.month,
                    inflation_indexed=savings_inflation_indexed,
                ),
            )
        result = simulate_cashflow_plan(
            starting,
            extra_streams,
            event_list,
            waterfall,
            assumption,
            horizon,
            start_calendar_month=start_calendar_month,
            pension_access_month=pension_access_month,
            deficit_priority=deficit_priority,
        )
        return result, _goal_status(result, target.name, target.month)

    outcomes: dict[str, ScenarioOutcome] = {}
    for label, assumption in scenarios.items():
        result, status = run(assumption, ZERO)

        def funded_with(
            extra: Decimal, assumption: ReturnAssumptions = assumption
        ) -> bool:
            return run(assumption, extra)[1].funded

        extra_needed: Decimal | None = ZERO
        if not status.funded:
            extra_needed = _solve_extra(funded_with, status.shortfall_gbp)
        outcomes[label] = ScenarioOutcome(
            scenario=label,
            returns=assumption,
            funded=status.funded,
            required_gbp=status.required_gbp,
            funded_gbp=status.funded_gbp,
            shortfall_gbp=status.shortfall_gbp,
            extra_monthly_savings_gbp=extra_needed,
            terminal_net_worth_gbp=result.terminal_net_worth_gbp,
            first_shortfall_month=result.first_shortfall_month,
        )
    return GoalFeasibilityResult(
        goal_name=target.name,
        goal_month=target.month,
        scenarios=outcomes,
        feasible_in_all_scenarios=all(o.funded for o in outcomes.values()),
    )


def _solve_extra(
    funded_with: Callable[[Decimal], bool], shortfall: Decimal
) -> Decimal | None:
    high = max(shortfall, PENNY)
    for _ in range(80):
        if funded_with(high):
            break
        high *= 2
    else:
        return None
    low = ZERO
    while high - low > PENNY / 1000:
        mid = (low + high) / 2
        if funded_with(mid):
            high = mid
        else:
            low = mid
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        candidate = (high / PENNY).to_integral_value(rounding=ROUND_CEILING) * PENNY
    for _ in range(5):
        if funded_with(candidate):
            previous = candidate - PENNY
            if previous <= ZERO or not funded_with(previous):
                return candidate
            candidate = previous
        else:
            candidate += PENNY
    return candidate


__all__ = [
    "AnnualSummary",
    "CashflowInputError",
    "CashflowPlanResult",
    "GoalFeasibilityResult",
    "GoalStatus",
    "LumpSumEvent",
    "MonthlySnapshot",
    "RecurringStream",
    "ReturnAssumptions",
    "ScenarioOutcome",
    "StartingBalances",
    "WaterfallConfig",
    "check_goal_feasibility",
    "monthly_factor",
    "simulate_cashflow_plan",
]
