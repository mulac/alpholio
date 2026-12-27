"""Decimal-exact UK platform fee, ETF TER, FX spread and compounding drag analytics.

All money and rate inputs must be Decimal (int is accepted and widened to
Decimal; float and bool raise TypeError). Invalid values raise FeeDragInputError.

Conventions
-----------
* Percentage fields (*_pct) are in percent units: Decimal("0.15") is 0.15%.
* fx_fee_bps is in basis points: Decimal("15") is 0.15%.
* Custody tiers are marginal: each tier's up_to_gbp is the upper bound of the
  slice charged at that tier's rate. Tiers must be strictly ascending and only
  the final tier may be open-ended (None). A balance above a closed final tier
  keeps paying the final tier's rate.
* The custody floor and cap apply to the custody component only. A floor is not
  charged when the portfolio value is zero.
* Projection timing: each year the balance grows at the gross return, percentage
  charges (ETF TER plus platform percentage) are taken from the grown balance,
  the flat platform fee is then deducted (never more than the balance), and the
  annual contribution is added at the end of the year.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, fields, is_dataclass
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from itertools import pairwise
from typing import Any

ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
TWELVE = Decimal(12)
BPS = Decimal(10000)
PENNY = Decimal("0.01")
PRECISION = 50
MAX_YEARS = 200


class FeeDragInputError(ValueError):
    """Raised when a fee-drag input is numeric but not a valid value."""


def _to_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, (bool, float)):
        raise TypeError(f"{name} must be a Decimal, not {type(value).__name__}")
    if isinstance(value, int):
        return Decimal(value)
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal, not {type(value).__name__}")
    if not value.is_finite():
        raise FeeDragInputError(f"{name} must be finite")
    return value


def _money(value: object, name: str) -> Decimal:
    result = _to_decimal(value, name)
    if result < ZERO:
        raise FeeDragInputError(f"{name} must not be negative")
    return result


def _rate(value: object, name: str, *, allow_negative: bool = False) -> Decimal:
    result = _to_decimal(value, name)
    if not allow_negative and result < ZERO:
        raise FeeDragInputError(f"{name} must not be negative")
    return result


def _count(
    value: object, name: str, *, minimum: int = 0, maximum: int | None = None
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if value < minimum:
        raise FeeDragInputError(f"{name} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise FeeDragInputError(f"{name} must be at most {maximum}")
    return value


def _serialize(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _serialize(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, (tuple, list)):
        return [_serialize(item) for item in value]
    if isinstance(value, dict):
        return {key: _serialize(item) for key, item in value.items()}
    return value


class _Serializable:
    def to_dict(self) -> dict[str, Any]:
        result = _serialize(self)
        if not isinstance(result, dict):
            raise TypeError("serialized dataclass must be a dict")
        return result


@dataclass(frozen=True)
class FeeTier(_Serializable):
    """Marginal custody tier. up_to_gbp=None means the tier is unbounded."""

    up_to_gbp: Decimal | None
    annual_rate_pct: Decimal

    def __post_init__(self) -> None:
        if self.up_to_gbp is not None:
            bound = _money(self.up_to_gbp, "up_to_gbp")
            if bound <= ZERO:
                raise FeeDragInputError("up_to_gbp must be positive")
            object.__setattr__(self, "up_to_gbp", bound)
        object.__setattr__(
            self, "annual_rate_pct", _rate(self.annual_rate_pct, "annual_rate_pct")
        )


@dataclass(frozen=True)
class PlatformFeeSchedule(_Serializable):
    """Annual fee terms for one UK investment platform."""

    name: str
    flat_monthly_gbp: Decimal = ZERO
    custody_tiers: tuple[FeeTier, ...] = ()
    annual_custody_cap_gbp: Decimal | None = None
    annual_custody_floor_gbp: Decimal = ZERO
    trade_commission_gbp: Decimal = ZERO
    fx_fee_bps: Decimal = ZERO

    def __post_init__(self) -> None:
        if not isinstance(self.name, str):
            raise TypeError(f"name must be a str, not {type(self.name).__name__}")
        if not self.name.strip():
            raise FeeDragInputError("name must not be empty")
        object.__setattr__(
            self, "flat_monthly_gbp", _money(self.flat_monthly_gbp, "flat_monthly_gbp")
        )
        object.__setattr__(
            self,
            "trade_commission_gbp",
            _money(self.trade_commission_gbp, "trade_commission_gbp"),
        )
        object.__setattr__(self, "fx_fee_bps", _rate(self.fx_fee_bps, "fx_fee_bps"))
        floor = _money(self.annual_custody_floor_gbp, "annual_custody_floor_gbp")
        object.__setattr__(self, "annual_custody_floor_gbp", floor)
        if self.annual_custody_cap_gbp is not None:
            cap = _money(self.annual_custody_cap_gbp, "annual_custody_cap_gbp")
            if cap < floor:
                raise FeeDragInputError(
                    "annual_custody_cap_gbp must not be below the floor"
                )
            object.__setattr__(self, "annual_custody_cap_gbp", cap)
        if isinstance(self.custody_tiers, (str, bytes)) or not isinstance(
            self.custody_tiers, (tuple, list)
        ):
            raise TypeError("custody_tiers must be a tuple of FeeTier")
        tiers = tuple(self.custody_tiers)
        previous = ZERO
        for index, tier in enumerate(tiers):
            if not isinstance(tier, FeeTier):
                raise TypeError("custody_tiers must contain FeeTier values")
            if tier.up_to_gbp is None:
                if index != len(tiers) - 1:
                    raise FeeDragInputError(
                        "only the final custody tier may be unbounded"
                    )
                continue
            if tier.up_to_gbp <= previous:
                raise FeeDragInputError(
                    "custody tier bounds must be strictly ascending"
                )
            previous = tier.up_to_gbp
        object.__setattr__(self, "custody_tiers", tiers)


@dataclass(frozen=True)
class AnnualPlatformCost(_Serializable):
    schedule_name: str
    portfolio_gbp: Decimal
    annual_trades: int
    annual_fx_volume_gbp: Decimal
    flat_fee_gbp: Decimal
    custody_fee_gbp: Decimal
    trading_fee_gbp: Decimal
    fx_fee_gbp: Decimal
    total_annual_cost_gbp: Decimal
    effective_fee_bps: Decimal | None


@dataclass(frozen=True)
class RankedPlatform(_Serializable):
    rank: int
    schedule_name: str
    cost: AnnualPlatformCost
    annual_savings_vs_most_expensive_gbp: Decimal
    annual_extra_vs_cheapest_gbp: Decimal


@dataclass(frozen=True)
class PlatformComparison(_Serializable):
    portfolio_gbp: Decimal
    annual_trades: int
    annual_fx_volume_gbp: Decimal
    ranked: tuple[RankedPlatform, ...]
    cheapest_name: str
    most_expensive_name: str
    second_cheapest_name: str | None
    annual_savings_vs_most_expensive_gbp: Decimal
    annual_savings_vs_second_cheapest_gbp: Decimal | None

    @staticmethod
    def find_crossover_portfolio_gbp(
        schedule_a: PlatformFeeSchedule,
        schedule_b: PlatformFeeSchedule,
        annual_trades: int = 0,
        annual_fx_volume_gbp: Decimal = ZERO,
        max_gbp: Decimal = Decimal(10000000),
    ) -> Decimal | None:
        return find_crossover_portfolio_gbp(
            schedule_a,
            schedule_b,
            annual_trades=annual_trades,
            annual_fx_volume_gbp=annual_fx_volume_gbp,
            max_gbp=max_gbp,
        )


@dataclass(frozen=True)
class FeeDragYear(_Serializable):
    year: int
    gross_value_gbp: Decimal
    net_value_gbp: Decimal
    percentage_fee_gbp: Decimal
    flat_fee_gbp: Decimal
    fees_paid_gbp: Decimal
    contribution_gbp: Decimal


@dataclass(frozen=True)
class FeeDragProjection(_Serializable):
    initial_gbp: Decimal
    annual_contribution_gbp: Decimal
    years: int
    gross_annual_return_pct: Decimal
    etf_ter_pct: Decimal
    platform_annual_pct: Decimal
    platform_flat_annual_gbp: Decimal
    total_contributions_gbp: Decimal
    gross_final_gbp: Decimal
    net_final_gbp: Decimal
    gross_gain_gbp: Decimal
    total_direct_fees_paid_gbp: Decimal
    lost_compounding_gbp: Decimal
    total_wealth_drag_gbp: Decimal
    wealth_drag_pct_of_gross_gain: Decimal | None
    effective_net_cagr_pct: Decimal | None
    yearly: tuple[FeeDragYear, ...]


def _marginal_custody(tiers: tuple[FeeTier, ...], portfolio: Decimal) -> Decimal:
    fee = ZERO
    lower = ZERO
    for tier in tiers:
        upper = portfolio if tier.up_to_gbp is None else min(portfolio, tier.up_to_gbp)
        if upper > lower:
            fee += (upper - lower) * tier.annual_rate_pct / HUNDRED
        if tier.up_to_gbp is None or portfolio <= tier.up_to_gbp:
            return fee
        lower = tier.up_to_gbp
    if tiers and portfolio > lower:
        fee += (portfolio - lower) * tiers[-1].annual_rate_pct / HUNDRED
    return fee


def _custody_fee(schedule: PlatformFeeSchedule, portfolio: Decimal) -> Decimal:
    fee = _marginal_custody(schedule.custody_tiers, portfolio)
    if portfolio > ZERO and fee < schedule.annual_custody_floor_gbp:
        fee = schedule.annual_custody_floor_gbp
    if (
        schedule.annual_custody_cap_gbp is not None
        and fee > schedule.annual_custody_cap_gbp
    ):
        fee = schedule.annual_custody_cap_gbp
    return fee


def _require_schedule(schedule: object) -> PlatformFeeSchedule:
    if not isinstance(schedule, PlatformFeeSchedule):
        raise TypeError("schedule must be a PlatformFeeSchedule")
    return schedule


def compute_annual_platform_cost(
    schedule: PlatformFeeSchedule,
    portfolio_gbp: Decimal,
    annual_trades: int = 0,
    annual_fx_volume_gbp: Decimal = ZERO,
) -> AnnualPlatformCost:
    """Exact annual platform cost for a portfolio value, trade count and FX volume."""
    schedule = _require_schedule(schedule)
    portfolio = _money(portfolio_gbp, "portfolio_gbp")
    trades = _count(annual_trades, "annual_trades")
    fx_volume = _money(annual_fx_volume_gbp, "annual_fx_volume_gbp")
    with localcontext() as ctx:
        ctx.prec = PRECISION
        flat = schedule.flat_monthly_gbp * TWELVE
        custody = _custody_fee(schedule, portfolio)
        trading = schedule.trade_commission_gbp * trades
        fx = fx_volume * schedule.fx_fee_bps / BPS
        total = flat + custody + trading + fx
        effective = total / portfolio * BPS if portfolio > ZERO else None
    return AnnualPlatformCost(
        schedule_name=schedule.name,
        portfolio_gbp=portfolio,
        annual_trades=trades,
        annual_fx_volume_gbp=fx_volume,
        flat_fee_gbp=flat,
        custody_fee_gbp=custody,
        trading_fee_gbp=trading,
        fx_fee_gbp=fx,
        total_annual_cost_gbp=total,
        effective_fee_bps=effective,
    )


def compare_uk_platforms(
    schedules: Sequence[PlatformFeeSchedule],
    portfolio_gbp: Decimal,
    annual_trades: int = 0,
    annual_fx_volume_gbp: Decimal = ZERO,
) -> PlatformComparison:
    """Rank platform schedules from cheapest to most expensive for one scenario."""
    if isinstance(schedules, (str, bytes)) or not isinstance(schedules, Sequence):
        raise TypeError("schedules must be a sequence of PlatformFeeSchedule")
    if not schedules:
        raise FeeDragInputError("schedules must not be empty")
    costs = [
        compute_annual_platform_cost(
            schedule, portfolio_gbp, annual_trades, annual_fx_volume_gbp
        )
        for schedule in schedules
    ]
    names = [cost.schedule_name for cost in costs]
    if len(set(names)) != len(names):
        raise FeeDragInputError("schedule names must be unique")
    ordered = sorted(
        costs, key=lambda cost: (cost.total_annual_cost_gbp, cost.schedule_name)
    )
    cheapest = ordered[0].total_annual_cost_gbp
    dearest = ordered[-1].total_annual_cost_gbp
    second = ordered[1].total_annual_cost_gbp if len(ordered) > 1 else None
    ranked = tuple(
        RankedPlatform(
            rank=index + 1,
            schedule_name=cost.schedule_name,
            cost=cost,
            annual_savings_vs_most_expensive_gbp=dearest - cost.total_annual_cost_gbp,
            annual_extra_vs_cheapest_gbp=cost.total_annual_cost_gbp - cheapest,
        )
        for index, cost in enumerate(ordered)
    )
    return PlatformComparison(
        portfolio_gbp=ordered[0].portfolio_gbp,
        annual_trades=ordered[0].annual_trades,
        annual_fx_volume_gbp=ordered[0].annual_fx_volume_gbp,
        ranked=ranked,
        cheapest_name=ordered[0].schedule_name,
        most_expensive_name=ordered[-1].schedule_name,
        second_cheapest_name=ordered[1].schedule_name if len(ordered) > 1 else None,
        annual_savings_vs_most_expensive_gbp=dearest - cheapest,
        annual_savings_vs_second_cheapest_gbp=None
        if second is None
        else second - cheapest,
    )


def _difference(
    a: PlatformFeeSchedule,
    b: PlatformFeeSchedule,
    portfolio: Decimal,
    trades: int,
    fx_volume: Decimal,
) -> Decimal:
    return (
        compute_annual_platform_cost(
            a, portfolio, trades, fx_volume
        ).total_annual_cost_gbp
        - compute_annual_platform_cost(
            b, portfolio, trades, fx_volume
        ).total_annual_cost_gbp
    )


def _binding_points(
    schedule: PlatformFeeSchedule, left: Decimal, right: Decimal
) -> list[Decimal]:
    found: list[Decimal] = []
    for level in (schedule.annual_custody_floor_gbp, schedule.annual_custody_cap_gbp):
        if level is None or level == ZERO:
            continue
        raw_left = _marginal_custody(schedule.custody_tiers, left)
        raw_right = _marginal_custody(schedule.custody_tiers, right)
        d_left = raw_left - level
        d_right = raw_right - level
        if d_left != ZERO and d_right != ZERO and d_left * d_right < ZERO:
            point = left + (right - left) * (-d_left) / (d_right - d_left)
            if left < point < right:
                found.append(point)
    return found


def _outward_sign(
    a: PlatformFeeSchedule,
    b: PlatformFeeSchedule,
    start: Decimal,
    direction: int,
    bound: Decimal,
    trades: int,
    fx_volume: Decimal,
) -> Decimal:
    """Sign of the cost difference just to one side of start, skipping equal stretches."""
    step = PENNY
    probe = start
    for _ in range(80):
        probe = probe + step if direction > 0 else probe - step
        if direction > 0 and probe > bound:
            probe = bound
        if direction < 0 and probe < bound:
            probe = bound
        # The custody floor is discontinuous at zero, so never probe exactly zero
        # when looking left from a positive point; approach from above instead.
        if direction < 0 and probe <= ZERO:
            probe = min(start / 2, PENNY) if start > ZERO else ZERO
            if probe <= ZERO or probe >= start:
                return _difference(a, b, start, trades, fx_volume)
        value = _difference(a, b, probe, trades, fx_volume)
        if value != ZERO:
            return value
        if probe == bound:
            return ZERO
        step *= 2
    return ZERO


def _tied_down_to_zero(
    a: PlatformFeeSchedule,
    b: PlatformFeeSchedule,
    root: Decimal,
    trades: int,
    fx_volume: Decimal,
) -> bool:
    probe = root
    for _ in range(60):
        probe = probe / 2
        if probe < Decimal("0.000000001"):
            return True
        if _difference(a, b, probe, trades, fx_volume) != ZERO:
            return False
    return True


def _penny_if_needed(value: Decimal) -> Decimal:
    penny = value.quantize(PENNY, rounding=ROUND_HALF_EVEN)
    if value == penny:
        return penny
    # Preserve an exact sub-penny root only when it terminates within 6 dp.
    if value == value.quantize(Decimal("0.000001")):
        return value
    return penny


def find_crossover_portfolio_gbp(
    schedule_a: PlatformFeeSchedule,
    schedule_b: PlatformFeeSchedule,
    annual_trades: int = 0,
    annual_fx_volume_gbp: Decimal = ZERO,
    max_gbp: Decimal = Decimal(10000000),
) -> Decimal | None:
    """Smallest portfolio in (0, max_gbp] where the cheaper schedule changes.

    Annual platform cost is piecewise linear in portfolio value, so each linear
    piece is solved exactly. Returns None when the ordering never reverses in
    the range, including when the two schedules cost the same everywhere.
    """
    schedule_a = _require_schedule(schedule_a)
    schedule_b = _require_schedule(schedule_b)
    trades = _count(annual_trades, "annual_trades")
    fx_volume = _money(annual_fx_volume_gbp, "annual_fx_volume_gbp")
    limit = _money(max_gbp, "max_gbp")
    if limit <= ZERO:
        raise FeeDragInputError("max_gbp must be positive")

    with localcontext() as ctx:
        ctx.prec = PRECISION
        knots = {ZERO, limit}
        for schedule in (schedule_a, schedule_b):
            for tier in schedule.custody_tiers:
                if tier.up_to_gbp is not None and ZERO < tier.up_to_gbp < limit:
                    knots.add(tier.up_to_gbp)
        base = sorted(knots)
        extra: set[Decimal] = set()
        for left, right in pairwise(base):
            extra.update(_binding_points(schedule_a, left, right))
            extra.update(_binding_points(schedule_b, left, right))
        points = sorted(knots | extra)

        candidates: set[Decimal] = set()
        for left, right in pairwise(points):
            # Sample just inside the segment so a discontinuity at zero is ignored.
            inner_left = left if left > ZERO else min(right, PENNY) / 2
            if inner_left >= right:
                inner_left = (left + right) / 2
            d_left = _difference(schedule_a, schedule_b, inner_left, trades, fx_volume)
            d_right = _difference(schedule_a, schedule_b, right, trades, fx_volume)
            if d_left == ZERO and left > ZERO:
                candidates.add(left)
            if d_right == ZERO:
                candidates.add(right)
            if d_left != ZERO and d_right != ZERO and d_left * d_right < ZERO:
                root = inner_left + (right - inner_left) * (-d_left) / (
                    d_right - d_left
                )
                if ZERO < root <= limit:
                    candidates.add(root)

        for root in sorted(candidates):
            if root <= ZERO or root > limit:
                continue
            before = _outward_sign(
                schedule_a, schedule_b, root, -1, ZERO, trades, fx_volume
            )
            after = _outward_sign(
                schedule_a, schedule_b, root, 1, limit, trades, fx_volume
            )
            # A switch is a sign reversal, or leaving / entering a tie. When the
            # schedules are tied all the way down to zero, the tie ends at the
            # first point where one becomes strictly cheaper.
            if before == ZERO and after == ZERO:
                continue
            if before * after < ZERO or before == ZERO or after == ZERO:
                if (
                    before == ZERO
                    and _tied_down_to_zero(
                        schedule_a, schedule_b, root, trades, fx_volume
                    )
                    is False
                ):
                    continue
                return _penny_if_needed(root)
    return None


def _simulate(
    initial: Decimal,
    contribution: Decimal,
    years: int,
    gross_rate: Decimal,
    pct_charge: Decimal,
    flat: Decimal,
) -> tuple[Decimal, Decimal, list[tuple[Decimal, Decimal, Decimal, Decimal, Decimal]]]:
    gross = initial
    net = initial
    rows: list[tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = []
    growth = ONE + gross_rate / HUNDRED
    for _ in range(years):
        gross = gross * growth + contribution
        grown = net * growth
        pct_fee = grown * pct_charge / HUNDRED
        after_pct = grown - pct_fee
        flat_fee = min(flat, after_pct) if after_pct > ZERO else ZERO
        net = after_pct - flat_fee + contribution
        fees = pct_fee + flat_fee
        rows.append((gross, net, pct_fee, flat_fee, fees))
    return gross, net, rows


def _net_terminal(
    initial: Decimal, contribution: Decimal, years: int, rate_pct: Decimal
) -> Decimal:
    growth = ONE + rate_pct / HUNDRED
    value = initial
    for _ in range(years):
        value = value * growth + contribution
    return value


def _effective_cagr(
    initial: Decimal, contribution: Decimal, years: int, target: Decimal
) -> Decimal | None:
    invested = initial + contribution * years
    if invested <= ZERO or (initial == ZERO and years == 1):
        return None
    if target <= ZERO:
        return -HUNDRED
    low = Decimal("-99.999999")
    high = HUNDRED
    while _net_terminal(initial, contribution, years, high) < target:
        high *= 2
        if high > Decimal("1e12"):
            return None
    for _ in range(220):
        mid = (low + high) / 2
        if _net_terminal(initial, contribution, years, mid) < target:
            low = mid
        else:
            high = mid
    return ((low + high) / 2).quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)


def project_fee_drag_over_horizon(
    initial_gbp: Decimal,
    annual_contribution_gbp: Decimal,
    years: int,
    gross_annual_return_pct: Decimal,
    etf_ter_pct: Decimal,
    platform_annual_pct: Decimal = ZERO,
    platform_flat_annual_gbp: Decimal = ZERO,
) -> FeeDragProjection:
    """Compare a gross portfolio with the same portfolio after TER and platform fees."""
    initial = _money(initial_gbp, "initial_gbp")
    contribution = _money(annual_contribution_gbp, "annual_contribution_gbp")
    horizon = _count(years, "years", minimum=1, maximum=MAX_YEARS)
    gross_return = _rate(
        gross_annual_return_pct, "gross_annual_return_pct", allow_negative=True
    )
    if gross_return <= -HUNDRED:
        raise FeeDragInputError("gross_annual_return_pct must be greater than -100")
    ter = _rate(etf_ter_pct, "etf_ter_pct")
    platform_pct = _rate(platform_annual_pct, "platform_annual_pct")
    flat = _money(platform_flat_annual_gbp, "platform_flat_annual_gbp")
    if ter + platform_pct > HUNDRED:
        raise FeeDragInputError(
            "combined annual percentage charges must not exceed 100"
        )

    with localcontext() as ctx:
        ctx.prec = PRECISION
        gross_final, net_final, rows = _simulate(
            initial, contribution, horizon, gross_return, ter + platform_pct, flat
        )
        direct = sum((row[4] for row in rows), ZERO)
        drag = gross_final - net_final
        lost = drag - direct
        contributed = initial + contribution * horizon
        gross_gain = gross_final - contributed
        drag_pct = drag / gross_gain * HUNDRED if gross_gain > ZERO else None
        cagr = _effective_cagr(initial, contribution, horizon, net_final)
        yearly = tuple(
            FeeDragYear(
                year=index + 1,
                gross_value_gbp=row[0],
                net_value_gbp=row[1],
                percentage_fee_gbp=row[2],
                flat_fee_gbp=row[3],
                fees_paid_gbp=row[4],
                contribution_gbp=contribution,
            )
            for index, row in enumerate(rows)
        )
    return FeeDragProjection(
        initial_gbp=initial,
        annual_contribution_gbp=contribution,
        years=horizon,
        gross_annual_return_pct=gross_return,
        etf_ter_pct=ter,
        platform_annual_pct=platform_pct,
        platform_flat_annual_gbp=flat,
        total_contributions_gbp=contributed,
        gross_final_gbp=gross_final,
        net_final_gbp=net_final,
        gross_gain_gbp=gross_gain,
        total_direct_fees_paid_gbp=direct,
        lost_compounding_gbp=lost,
        total_wealth_drag_gbp=drag,
        wealth_drag_pct_of_gross_gain=drag_pct,
        effective_net_cagr_pct=cagr,
        yearly=yearly,
    )
