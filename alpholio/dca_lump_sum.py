"""UK lump-sum vs pound-cost averaging (DCA) and windfall deployment engine.

Standalone, pure standard library, strict :class:`decimal.Decimal` arithmetic.
`float` inputs raise :class:`TypeError`; other invalid inputs raise
:class:`DeploymentInputError` (a `ValueError`). Results are frozen dataclasses
whose `to_dict()` serialises every `Decimal` as a string and every `date`
as an ISO string.

Money is in GBP. Returns, yields and APRs are percentages
(`Decimal("5")` means 5%).

Simulation conventions
----------------------
* The horizon is ``len(monthly_market_returns_pct)`` months. Month ``m``
  (0-based) runs from the start of the month to its end.
* **Lump sum**: the whole ``amount_gbp`` is invested at the start of month 0
  and earns every monthly market return.
* **DCA**: ``upfront_fraction * amount_gbp`` is invested at the start of
  month 0. The remainder is split into ``dca_months`` equal tranches; tranche
  ``k`` (``k = 0 .. dca_months - 1``) is invested at the start of month ``k``
  and earns the market return of month ``k`` and every later month. With
  ``dca_months == 1`` and no cash yield the two strategies are identical.
* Uninvested DCA cash compounds at the end of every month at the effective
  monthly rate ``(1 + after_tax_cash_annual_yield_pct / 100) ** (1 / 12) - 1``.
  A tranche leaves the cash pot at the *start* of its month, so cash earns
  interest only for the full months it has waited. Cash never earns the
  market return.
* Drawdown is measured on total wealth (invested value + uninvested cash,
  including interest) at the start (the initial ``amount_gbp``) and at each
  month end, as the largest peak-to-trough fall in percent of the peak.
* ``lump_sum_advantage_pct`` is
  ``(lump_sum_ending - dca_ending) / dca_ending * 100``; when the DCA ending
  value is zero it falls back to the difference as a percent of
  ``amount_gbp`` (or zero when ``amount_gbp`` is zero).
* Percentiles use linear interpolation between closest ranks (the same
  definition as ``statistics.quantiles(..., method="inclusive")``).

Windfall waterfall (deterministic)
---------------------------------
1. Fill ``emergency_fund_gap_gbp`` on ``start_date``.
2. Repay debts whose ``apr_pct > expected_after_tax_return_pct`` on
   ``start_date``, highest APR first (input order breaks ties).
3. Fill the current tax year's remaining ISA allowance, then SIPP allowance,
   on ``start_date``.
4. If ``reserve_next_tax_year_wrappers`` is true and the next 6 April strictly
   after ``start_date`` is at most 12 calendar months away (always true in
   practice), reserve the next tax year's ISA and then SIPP annual allowances,
   scheduled for that 6 April.
5. Deploy any overflow to a general investment account (GIA): on
   ``start_date`` when ``dca_gia_months == 1``, otherwise in
   ``dca_gia_months`` equal monthly tranches starting on ``start_date``.
   Tranches are rounded down to the penny and the final tranche takes the
   rounding remainder, so the schedule sums to ``windfall_gbp`` exactly.

Illustrations only; not financial or tax advice.
"""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation, localcontext
from typing import Literal, cast

ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
PENNY = Decimal("0.01")

UK_ISA_ANNUAL_ALLOWANCE_GBP = Decimal(20000)

Winner = Literal["lump_sum", "dca", "tie"]
Destination = Literal[
    "emergency_fund",
    "debt",
    "isa",
    "sipp",
    "isa_next_tax_year",
    "sipp_next_tax_year",
    "gia",
]

_PRECISION = 50
_MAX_MONTHS = 1200


class DeploymentInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal, int or str")
    if isinstance(value, bool) or value is None:
        raise DeploymentInputError(f"{name} must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise DeploymentInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise DeploymentInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise DeploymentInputError(f"{name} must be finite")
    return result


def _money(value: object, name: str, *, allow_zero: bool = True) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO or (result == ZERO and not allow_zero):
        kind = "non-negative" if allow_zero else "positive"
        raise DeploymentInputError(f"{name} must be {kind}")
    return result


def _bounded(
    value: object,
    name: str,
    *,
    minimum: Decimal,
    maximum: Decimal,
) -> Decimal:
    result = _decimal(value, name)
    if result < minimum or result > maximum:
        raise DeploymentInputError(
            f"{name} must be at least {minimum} and at most {maximum}"
        )
    return result


def _market_return(value: object, name: str) -> Decimal:
    return _bounded(value, name, minimum=Decimal(-100), maximum=Decimal(1000))


def _int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DeploymentInputError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise DeploymentInputError(f"{name} must be between {minimum} and {maximum}")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise DeploymentInputError(f"{name} must be a bool")
    return value


def _returns(values: object, name: str) -> tuple[Decimal, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise DeploymentInputError(f"{name} must be a sequence of percentages")
    seq = cast(Sequence[object], values)
    if not seq:
        raise DeploymentInputError(f"{name} must not be empty")
    if len(seq) > _MAX_MONTHS:
        raise DeploymentInputError(f"{name} must have at most {_MAX_MONTHS} entries")
    return tuple(_market_return(v, f"{name}[{i}]") for i, v in enumerate(seq))


def _date(value: object, name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise DeploymentInputError(f"{name} must be a datetime.date")
    return value


def _add_months(start: date, months: int) -> date:
    index = start.month - 1 + months
    year = start.year + index // 12
    month = index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def next_tax_year_start(start: date) -> date:
    """Return the first 6 April strictly after ``start``."""
    candidate = date(start.year, 4, 6)
    if candidate <= start:
        candidate = date(start.year + 1, 4, 6)
    return candidate


def _monthly_cash_rate(annual_yield_pct: Decimal) -> Decimal:
    base = ONE + annual_yield_pct / HUNDRED
    if base == ZERO:
        return -ONE
    return (base.ln() / 12).exp() - ONE


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        items = cast("list[object] | tuple[object, ...]", value)
        return [_jsonable(v) for v in items]
    return value


class _Serializable:
    def to_dict(self) -> dict[str, object]:
        """Return a JSON-ready dict (Decimal as str, date as ISO str)."""
        return cast(dict[str, object], _jsonable(self))


def _percentile(sorted_values: Sequence[Decimal], pct: Decimal) -> Decimal:
    n = len(sorted_values)
    if n == 1:
        return sorted_values[0]
    position = pct / HUNDRED * (n - 1)
    lower = int(position)
    if lower >= n - 1:
        return sorted_values[n - 1]
    fraction = position - lower
    return sorted_values[lower] + (sorted_values[lower + 1] - sorted_values[lower]) * (
        fraction
    )


def _split_pennies(total: Decimal, parts: int) -> list[Decimal]:
    """Split ``total`` into ``parts`` penny-rounded tranches summing exactly."""
    if parts == 1:
        return [total]
    base = (total / parts).quantize(PENNY, rounding=ROUND_DOWN)
    tranches = [base] * (parts - 1)
    tranches.append(total - base * (parts - 1))
    return tranches


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeploymentPeriod(_Serializable):
    """State at the end of one simulated month (``month`` is 1-based)."""

    month: int
    market_return_pct: Decimal
    lump_sum_invested_gbp: Decimal
    lump_sum_total_gbp: Decimal
    dca_contribution_gbp: Decimal
    dca_invested_gbp: Decimal
    dca_cash_gbp: Decimal
    dca_cash_interest_gbp: Decimal
    dca_total_gbp: Decimal
    lump_sum_drawdown_pct: Decimal
    dca_drawdown_pct: Decimal


@dataclass(frozen=True)
class LumpSumVsDcaResult(_Serializable):
    """Outcome of one lump-sum vs DCA comparison."""

    amount_gbp: Decimal
    horizon_months: int
    dca_months: int
    upfront_fraction: Decimal
    after_tax_cash_annual_yield_pct: Decimal
    monthly_cash_rate_pct: Decimal
    lump_sum_ending_gbp: Decimal
    dca_ending_gbp: Decimal
    lump_sum_advantage_gbp: Decimal
    lump_sum_advantage_pct: Decimal
    lump_sum_max_drawdown_pct: Decimal
    dca_max_drawdown_pct: Decimal
    drawdown_reduction_pp: Decimal
    cash_interest_earned_gbp: Decimal
    winner: Winner
    path: tuple[DeploymentPeriod, ...]


@dataclass(frozen=True)
class RollingWindow(_Serializable):
    """One rolling window of the historical comparison."""

    start_index: int
    lump_sum_ending_gbp: Decimal
    dca_ending_gbp: Decimal
    lump_sum_advantage_pct: Decimal
    drawdown_reduction_pp: Decimal
    winner: Winner


@dataclass(frozen=True)
class RollingDeploymentResult(_Serializable):
    """Aggregate lump-sum vs DCA statistics across rolling windows."""

    amount_gbp: Decimal
    horizon_months: int
    dca_months: int
    after_tax_cash_annual_yield_pct: Decimal
    window_count: int
    lump_sum_win_count: int
    dca_win_count: int
    tie_count: int
    lump_sum_win_rate_pct: Decimal
    dca_win_rate_pct: Decimal
    median_lump_sum_advantage_pct: Decimal
    p10_lump_sum_advantage_pct: Decimal
    p90_lump_sum_advantage_pct: Decimal
    median_drawdown_reduction_pp: Decimal
    worst_lump_sum_underperformance_pct: Decimal
    worst_dca_underperformance_pct: Decimal
    windows: tuple[RollingWindow, ...]


@dataclass(frozen=True)
class DebtTarget(_Serializable):
    """A debt that a windfall could repay."""

    name: str
    balance_gbp: Decimal
    apr_pct: Decimal


@dataclass(frozen=True)
class DeploymentTranche(_Serializable):
    """One scheduled movement of windfall money."""

    scheduled_date: date
    destination: Destination
    amount_gbp: Decimal
    target: str


@dataclass(frozen=True)
class WindfallDeploymentPlan(_Serializable):
    """Deterministic UK waterfall schedule for a windfall."""

    windfall_gbp: Decimal
    start_date: date
    next_tax_year_start: date
    reserved_next_tax_year_wrappers: bool
    emergency_fund_gbp: Decimal
    debt_repayment_gbp: Decimal
    isa_this_year_gbp: Decimal
    sipp_this_year_gbp: Decimal
    isa_next_tax_year_gbp: Decimal
    sipp_next_tax_year_gbp: Decimal
    gia_gbp: Decimal
    scheduled_total_gbp: Decimal
    balanced_to_penny: bool
    tranches: tuple[DeploymentTranche, ...]


# ---------------------------------------------------------------------------
# 1. Lump sum vs DCA
# ---------------------------------------------------------------------------


def compare_lump_sum_vs_dca(
    amount_gbp: Decimal,
    monthly_market_returns_pct: Sequence[Decimal],
    dca_months: int,
    after_tax_cash_annual_yield_pct: Decimal = Decimal(0),
    upfront_fraction: Decimal = Decimal(0),
) -> LumpSumVsDcaResult:
    """Simulate investing ``amount_gbp`` at once versus staging it over months.

    See the module docstring for timing, cash compounding and drawdown
    conventions. ``dca_months`` must be between 1 and the horizon length.
    """
    amount = _money(amount_gbp, "amount_gbp")
    returns = _returns(monthly_market_returns_pct, "monthly_market_returns_pct")
    horizon = len(returns)
    months = _int(dca_months, "dca_months", minimum=1, maximum=_MAX_MONTHS)
    if months > horizon:
        raise DeploymentInputError(
            "dca_months must not exceed the number of monthly returns"
        )
    cash_yield = _bounded(
        after_tax_cash_annual_yield_pct,
        "after_tax_cash_annual_yield_pct",
        minimum=Decimal(-100),
        maximum=Decimal(1000),
    )
    upfront = _bounded(upfront_fraction, "upfront_fraction", minimum=ZERO, maximum=ONE)

    with localcontext() as ctx:
        ctx.prec = _PRECISION
        cash_rate = _monthly_cash_rate(cash_yield)
        remainder = amount * (ONE - upfront)
        tranches = [remainder / months] * months
        tranches[0] += amount * upfront

        lump_invested = amount
        dca_invested = ZERO
        dca_cash = amount
        interest_total = ZERO

        lump_peak = amount
        dca_peak = amount
        lump_max_dd = ZERO
        dca_max_dd = ZERO
        path: list[DeploymentPeriod] = []

        for m, ret in enumerate(returns):
            contribution = ZERO
            if m < months:
                # A negative cash yield can consume part of the next tranche.
                contribution = min(tranches[m], dca_cash)
                dca_invested += contribution
                dca_cash -= contribution
            growth = ONE + ret / HUNDRED
            lump_invested *= growth
            dca_invested *= growth
            interest = dca_cash * cash_rate
            dca_cash += interest
            interest_total += interest
            dca_total = dca_invested + dca_cash

            lump_peak = max(lump_peak, lump_invested)
            dca_peak = max(dca_peak, dca_total)
            lump_dd = (
                (lump_peak - lump_invested) / lump_peak * HUNDRED
                if lump_peak > ZERO
                else ZERO
            )
            dca_dd = (
                (dca_peak - dca_total) / dca_peak * HUNDRED if dca_peak > ZERO else ZERO
            )
            lump_max_dd = max(lump_max_dd, lump_dd)
            dca_max_dd = max(dca_max_dd, dca_dd)
            path.append(
                DeploymentPeriod(
                    month=m + 1,
                    market_return_pct=ret,
                    lump_sum_invested_gbp=lump_invested,
                    lump_sum_total_gbp=lump_invested,
                    dca_contribution_gbp=contribution,
                    dca_invested_gbp=dca_invested,
                    dca_cash_gbp=dca_cash,
                    dca_cash_interest_gbp=interest,
                    dca_total_gbp=dca_total,
                    lump_sum_drawdown_pct=lump_dd,
                    dca_drawdown_pct=dca_dd,
                )
            )

        lump_end = lump_invested
        dca_end = dca_invested + dca_cash
        advantage = lump_end - dca_end
        if dca_end != ZERO:
            advantage_pct = advantage / dca_end * HUNDRED
        elif amount != ZERO:
            advantage_pct = advantage / amount * HUNDRED
        else:
            advantage_pct = ZERO
        winner: Winner
        if lump_end > dca_end:
            winner = "lump_sum"
        elif dca_end > lump_end:
            winner = "dca"
        else:
            winner = "tie"

        return LumpSumVsDcaResult(
            amount_gbp=amount,
            horizon_months=horizon,
            dca_months=months,
            upfront_fraction=upfront,
            after_tax_cash_annual_yield_pct=cash_yield,
            monthly_cash_rate_pct=cash_rate * HUNDRED,
            lump_sum_ending_gbp=lump_end,
            dca_ending_gbp=dca_end,
            lump_sum_advantage_gbp=advantage,
            lump_sum_advantage_pct=advantage_pct,
            lump_sum_max_drawdown_pct=lump_max_dd,
            dca_max_drawdown_pct=dca_max_dd,
            drawdown_reduction_pp=lump_max_dd - dca_max_dd,
            cash_interest_earned_gbp=interest_total,
            winner=winner,
            path=tuple(path),
        )


# ---------------------------------------------------------------------------
# 2. Rolling comparison
# ---------------------------------------------------------------------------


def rolling_lump_sum_vs_dca(
    amount_gbp: Decimal,
    historical_monthly_returns_pct: Sequence[Decimal],
    horizon_months: int,
    dca_months: int,
    after_tax_cash_annual_yield_pct: Decimal = Decimal(0),
) -> RollingDeploymentResult:
    """Run :func:`compare_lump_sum_vs_dca` on every rolling window.

    Windows start at each index ``0 .. len(history) - horizon_months``.
    Underperformance figures are reported as non-negative percentages: the
    worst lump-sum underperformance is ``max(0, -min(advantage_pct))`` and the
    worst DCA underperformance is ``max(0, max(advantage_pct))``.
    """
    history = _returns(historical_monthly_returns_pct, "historical_monthly_returns_pct")
    horizon = _int(horizon_months, "horizon_months", minimum=1, maximum=_MAX_MONTHS)
    if horizon > len(history):
        raise DeploymentInputError(
            "horizon_months must not exceed the number of historical returns"
        )
    months = _int(dca_months, "dca_months", minimum=1, maximum=_MAX_MONTHS)
    if months > horizon:
        raise DeploymentInputError("dca_months must not exceed horizon_months")

    windows: list[RollingWindow] = []
    for start in range(len(history) - horizon + 1):
        result = compare_lump_sum_vs_dca(
            amount_gbp,
            history[start : start + horizon],
            months,
            after_tax_cash_annual_yield_pct,
        )
        windows.append(
            RollingWindow(
                start_index=start,
                lump_sum_ending_gbp=result.lump_sum_ending_gbp,
                dca_ending_gbp=result.dca_ending_gbp,
                lump_sum_advantage_pct=result.lump_sum_advantage_pct,
                drawdown_reduction_pp=result.drawdown_reduction_pp,
                winner=result.winner,
            )
        )

    with localcontext() as ctx:
        ctx.prec = _PRECISION
        count = len(windows)
        lump_wins = sum(1 for w in windows if w.winner == "lump_sum")
        dca_wins = sum(1 for w in windows if w.winner == "dca")
        ties = count - lump_wins - dca_wins
        advantages = sorted(w.lump_sum_advantage_pct for w in windows)
        reductions = sorted(w.drawdown_reduction_pp for w in windows)
        return RollingDeploymentResult(
            amount_gbp=_money(amount_gbp, "amount_gbp"),
            horizon_months=horizon,
            dca_months=months,
            after_tax_cash_annual_yield_pct=_decimal(
                after_tax_cash_annual_yield_pct, "after_tax_cash_annual_yield_pct"
            ),
            window_count=count,
            lump_sum_win_count=lump_wins,
            dca_win_count=dca_wins,
            tie_count=ties,
            lump_sum_win_rate_pct=Decimal(lump_wins) / count * HUNDRED,
            dca_win_rate_pct=Decimal(dca_wins) / count * HUNDRED,
            median_lump_sum_advantage_pct=_percentile(advantages, Decimal(50)),
            p10_lump_sum_advantage_pct=_percentile(advantages, Decimal(10)),
            p90_lump_sum_advantage_pct=_percentile(advantages, Decimal(90)),
            median_drawdown_reduction_pp=_percentile(reductions, Decimal(50)),
            worst_lump_sum_underperformance_pct=max(ZERO, -advantages[0]),
            worst_dca_underperformance_pct=max(ZERO, advantages[-1]),
            windows=tuple(windows),
        )


# ---------------------------------------------------------------------------
# 3. Windfall deployment
# ---------------------------------------------------------------------------


def _debts(values: object) -> list[tuple[int, DebtTarget]]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise DeploymentInputError("debts must be a sequence of DebtTarget")
    out: list[tuple[int, DebtTarget]] = []
    for i, item in enumerate(cast(Sequence[object], values)):
        if not isinstance(item, DebtTarget):
            raise DeploymentInputError(f"debts[{i}] must be a DebtTarget")
        if not isinstance(item.name, str) or not item.name:
            raise DeploymentInputError(f"debts[{i}].name must be a non-empty string")
        balance = _money(item.balance_gbp, f"debts[{i}].balance_gbp")
        apr = _bounded(
            item.apr_pct,
            f"debts[{i}].apr_pct",
            minimum=ZERO,
            maximum=Decimal(10000),
        )
        out.append((i, DebtTarget(item.name, balance, apr)))
    return out


def plan_windfall_deployment(
    windfall_gbp: Decimal,
    start_date: date,
    emergency_fund_gap_gbp: Decimal = Decimal(0),
    debts: Sequence[DebtTarget] = (),
    isa_remaining_this_year_gbp: Decimal = Decimal(20000),
    sipp_remaining_this_year_gbp: Decimal = Decimal(0),
    isa_annual_allowance_gbp: Decimal = Decimal(20000),
    sipp_annual_allowance_gbp: Decimal = Decimal(0),
    expected_after_tax_return_pct: Decimal = Decimal("5.0"),
    dca_gia_months: int = 1,
    reserve_next_tax_year_wrappers: bool = True,
) -> WindfallDeploymentPlan:
    """Allocate a windfall through the deterministic UK waterfall.

    Order: emergency fund, debts with APR above the expected after-tax return
    (highest APR first), current tax-year ISA then SIPP, next tax-year ISA
    then SIPP reserved for the upcoming 6 April, then GIA (immediate or in
    ``dca_gia_months`` equal monthly tranches). The scheduled tranches sum to
    ``windfall_gbp`` exactly; otherwise :class:`DeploymentInputError` is
    raised.
    """
    windfall = _money(windfall_gbp, "windfall_gbp")
    start = _date(start_date, "start_date")
    emergency_gap = _money(emergency_fund_gap_gbp, "emergency_fund_gap_gbp")
    debt_list = _debts(debts)
    isa_remaining = _money(isa_remaining_this_year_gbp, "isa_remaining_this_year_gbp")
    sipp_remaining = _money(
        sipp_remaining_this_year_gbp, "sipp_remaining_this_year_gbp"
    )
    isa_allowance = _money(isa_annual_allowance_gbp, "isa_annual_allowance_gbp")
    sipp_allowance = _money(sipp_annual_allowance_gbp, "sipp_annual_allowance_gbp")
    expected = _bounded(
        expected_after_tax_return_pct,
        "expected_after_tax_return_pct",
        minimum=Decimal(-100),
        maximum=Decimal(1000),
    )
    gia_months = _int(dca_gia_months, "dca_gia_months", minimum=1, maximum=_MAX_MONTHS)
    reserve = _bool(reserve_next_tax_year_wrappers, "reserve_next_tax_year_wrappers")

    next_start = next_tax_year_start(start)
    reserve_applies = reserve and next_start <= _add_months(start, 12)

    tranches: list[DeploymentTranche] = []
    remaining = windfall
    totals: dict[str, Decimal] = {
        "emergency_fund": ZERO,
        "debt": ZERO,
        "isa": ZERO,
        "sipp": ZERO,
        "isa_next_tax_year": ZERO,
        "sipp_next_tax_year": ZERO,
        "gia": ZERO,
    }

    def allocate(
        capacity: Decimal, destination: Destination, when: date, target: str
    ) -> None:
        nonlocal remaining
        take = min(remaining, capacity)
        if take <= ZERO:
            return
        tranches.append(DeploymentTranche(when, destination, take, target))
        totals[destination] += take
        remaining -= take

    allocate(emergency_gap, "emergency_fund", start, "Emergency fund")

    eligible = [(i, d) for i, d in debt_list if d.apr_pct > expected]
    eligible.sort(key=lambda pair: (-pair[1].apr_pct, pair[0]))
    for _, debt in eligible:
        allocate(debt.balance_gbp, "debt", start, debt.name)

    allocate(isa_remaining, "isa", start, "ISA (current tax year)")
    allocate(sipp_remaining, "sipp", start, "SIPP (current tax year)")

    if reserve_applies:
        allocate(isa_allowance, "isa_next_tax_year", next_start, "ISA (next tax year)")
        allocate(
            sipp_allowance, "sipp_next_tax_year", next_start, "SIPP (next tax year)"
        )

    gia_total = remaining
    if gia_total > ZERO:
        for k, part in enumerate(_split_pennies(gia_total, gia_months)):
            if part > ZERO:
                tranches.append(
                    DeploymentTranche(_add_months(start, k), "gia", part, "GIA")
                )
        totals["gia"] = gia_total
        remaining = ZERO

    scheduled = sum((t.amount_gbp for t in tranches), ZERO)
    balanced = scheduled == windfall and abs(scheduled - windfall) < PENNY
    if not balanced:
        raise DeploymentInputError(
            "scheduled tranches do not sum to the windfall to the penny"
        )

    return WindfallDeploymentPlan(
        windfall_gbp=windfall,
        start_date=start,
        next_tax_year_start=next_start,
        reserved_next_tax_year_wrappers=reserve_applies,
        emergency_fund_gbp=totals["emergency_fund"],
        debt_repayment_gbp=totals["debt"],
        isa_this_year_gbp=totals["isa"],
        sipp_this_year_gbp=totals["sipp"],
        isa_next_tax_year_gbp=totals["isa_next_tax_year"],
        sipp_next_tax_year_gbp=totals["sipp_next_tax_year"],
        gia_gbp=totals["gia"],
        scheduled_total_gbp=scheduled,
        balanced_to_penny=balanced,
        tranches=tuple(tranches),
    )
