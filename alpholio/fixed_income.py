"""Decimal-exact UK Gilt, index-linked Gilt and fixed-income analytics.

Pure calculation module: no I/O, no network, no stored holdings. All numeric
inputs must be Decimal (plain int is accepted and promoted); float and other
types raise TypeError. Values that are the right type but out of range raise
FixedIncomeInputError.

Conventions
-----------
* Coupon dates are generated backwards from maturity_date in steps of
  12 // payments_per_year months, keeping the maturity day-of-month (clamped
  to the end of shorter months). UK Gilts pay semi-annually.
* Accrued interest is Actual/Actual (ICMA): the coupon per period times the
  fraction of the current coupon period elapsed. A coupon paid on the
  settlement date belongs to the seller, so accrued interest is zero and that
  coupon is excluded from the buyer's cashflows.
* Yields are nominal annual rates compounded payments_per_year times a year
  (semi-annual for Gilts), solved on the dirty price with a fractional first
  period: dirty = sum(cf_k / (1 + y/f) ** (w + k)).
* Macaulay duration is in years; modified duration = Macaulay / (1 + y/f);
  convexity is the annual convexity
  sum(t_k (t_k + 1/f) cf_k v_k) / (dirty (1 + y/f)^2);
  dv01_per_100 is modified duration x dirty price x 0.0001.
* Index-linked Gilts: clean_price_per_100 is the real (unindexed) clean price
  quoted by the DMO. Cash amounts (accrued interest, dirty price, coupons,
  redemption) are multiplied by index_ratio. The index ratio is held constant
  to maturity (no inflation forecast), so yields, durations and convexity of a
  linker are real measures.

UK tax treatment (illustration, not tax advice)
----------------------------------------------
* Coupons are savings income taxed at marginal_income_tax_pct.
  psa_remaining_gbp is applied on a per-UK-tax-year basis: coupons paid in the
  same UK tax year (6 April to 5 April) share one allowance of that size,
  consumed in payment-date order. The allowance is assumed to be available in
  every tax year spanned by the remaining coupons.
* Pull-to-par gain = redemption proceeds - clean cost (accrued interest paid
  is recovered through the coupons and is not part of the capital cost).
  Qualifying UK Gilts (is_uk_gilt=True) are exempt from CGT for UK
  individuals, so the gain is untaxed; otherwise a positive gain is taxed at
  cgt_rate_pct. Capital losses give no tax credit.
* after_tax_ytm_pct is the internal rate of return, on the same compounding
  convention, of paying the dirty cost and receiving after-tax coupons and
  the after-tax redemption.
* gross_equivalent_savings_rate_pct = after-tax YTM / (1 - t), the taxable
  savings rate needed to match the Gilt after income tax.
* tax_saved_vs_savings_gbp: a savings deposit of the same dirty cost, growing
  at the gross-equivalent rate (compounded payments_per_year times a year)
  for the time to maturity, earns gross interest I. Its tax is
  t x max(0, I - PSA x number of UK tax years touched). tax_saved is that tax
  minus the tax actually due on the bond (coupon tax + CGT).
"""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import date, datetime
from decimal import ROUND_FLOOR, Decimal, localcontext
from typing import Literal

__all__ = [
    "BondAnalytics",
    "Cashflow",
    "FixedIncomeInputError",
    "GiltLadderResult",
    "GiltSpec",
    "LadderRung",
    "LinkerAnalytics",
    "build_gilt_ladder",
    "linker_real_yield",
    "price_and_risk",
]

PRECISION = 50
_TOL = Decimal("1e-40")
_HUNDRED = Decimal(100)
_BP = Decimal("0.0001")
AllocationMode = Literal["equal_cost", "equal_maturity_proceeds"]


class FixedIncomeInputError(ValueError):
    """An input has the right type but an invalid value."""


# ---------------------------------------------------------------------------
# Validation and serialisation helpers
# ---------------------------------------------------------------------------


def _dec(value: object, name: str) -> Decimal:
    if isinstance(value, (bool, float)):
        raise TypeError(f"{name} must be a Decimal, not {type(value).__name__}")
    if isinstance(value, int):
        return Decimal(value)
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal, not {type(value).__name__}")
    if not value.is_finite():
        raise FixedIncomeInputError(f"{name} must be finite")
    return value


def _int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, not {type(value).__name__}")
    return value


def _date(value: object, name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise TypeError(f"{name} must be a datetime.date, not {type(value).__name__}")
    return value


def _str(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, not {type(value).__name__}")
    if not value.strip():
        raise FixedIncomeInputError(f"{name} must not be empty")
    return value


def _positive(value: Decimal, name: str) -> Decimal:
    if value <= 0:
        raise FixedIncomeInputError(f"{name} must be positive")
    return value


def _non_negative(value: Decimal, name: str) -> Decimal:
    if value < 0:
        raise FixedIncomeInputError(f"{name} must not be negative")
    return value


def _rate_pct(value: Decimal, name: str) -> Decimal:
    if value < 0 or value > 100:
        raise FixedIncomeInputError(f"{name} must be between 0 and 100")
    return value


def _frequency(value: object, name: str = "payments_per_year") -> int:
    freq = _int(value, name)
    if freq not in (1, 2, 4, 12):
        raise FixedIncomeInputError(f"{name} must be one of 1, 2, 4 or 12")
    return freq


def _plain(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    return value


class _Serialisable:
    def to_dict(self) -> dict[str, object]:
        """Return a JSON-ready dict: Decimals as strings, dates as ISO strings."""
        result = _plain(self)
        assert isinstance(result, dict)
        return result


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GiltSpec(_Serialisable):
    """A fixed-coupon bond (UK Gilt by default) quoted per 100 nominal."""

    isin_or_code: str
    name: str
    coupon_rate_pct: Decimal
    maturity_date: date
    clean_price_per_100: Decimal
    face_value_gbp: Decimal = Decimal(100)
    payments_per_year: int = 2
    is_uk_gilt: bool = True
    is_index_linked: bool = False
    index_ratio: Decimal = Decimal(1)

    def __post_init__(self) -> None:
        _str(self.isin_or_code, "isin_or_code")
        _str(self.name, "name")
        _non_negative(_dec(self.coupon_rate_pct, "coupon_rate_pct"), "coupon_rate_pct")
        _date(self.maturity_date, "maturity_date")
        _positive(
            _dec(self.clean_price_per_100, "clean_price_per_100"), "clean_price_per_100"
        )
        _positive(_dec(self.face_value_gbp, "face_value_gbp"), "face_value_gbp")
        _frequency(self.payments_per_year)
        _bool(self.is_uk_gilt, "is_uk_gilt")
        _bool(self.is_index_linked, "is_index_linked")
        _positive(_dec(self.index_ratio, "index_ratio"), "index_ratio")


@dataclass(frozen=True)
class Cashflow(_Serialisable):
    """A remaining bond cashflow, amounts in GBP for the holding."""

    payment_date: date
    years_from_settlement: Decimal
    coupon_gbp: Decimal
    redemption_gbp: Decimal
    tax_gbp: Decimal
    after_tax_amount_gbp: Decimal


@dataclass(frozen=True)
class BondAnalytics(_Serialisable):
    isin_or_code: str
    name: str
    settlement_date: date
    maturity_date: date
    previous_coupon_date: date
    next_coupon_date: date
    remaining_coupons: int
    clean_price_per_100: Decimal
    accrued_interest_per_100: Decimal
    dirty_price_per_100: Decimal
    face_value_gbp: Decimal
    total_cost_gbp: Decimal
    redemption_gbp: Decimal
    ytm_pct: Decimal
    macaulay_duration_years: Decimal
    modified_duration_years: Decimal
    convexity: Decimal
    dv01_per_100: Decimal
    after_tax_ytm_pct: Decimal
    gross_equivalent_savings_rate_pct: Decimal | None
    total_coupon_gbp: Decimal
    total_tax_on_coupons_gbp: Decimal
    pull_to_par_gain_gbp: Decimal
    cgt_on_pull_to_par_gbp: Decimal
    total_tax_gbp: Decimal
    tax_saved_vs_savings_gbp: Decimal | None
    cashflows: tuple[Cashflow, ...]


@dataclass(frozen=True)
class LadderRung(_Serialisable):
    isin_or_code: str
    name: str
    maturity_date: date
    face_value_gbp: Decimal
    dirty_price_per_100: Decimal
    total_cost_gbp: Decimal
    allocation_pct: Decimal
    maturity_payout_gbp: Decimal
    coupon_income_gbp: Decimal
    tax_gbp: Decimal
    ytm_pct: Decimal
    after_tax_ytm_pct: Decimal
    modified_duration_years: Decimal


@dataclass(frozen=True)
class GiltLadderResult(_Serialisable):
    settlement_date: date
    allocation_mode: str
    total_investment_gbp: Decimal
    total_cost_gbp: Decimal
    total_maturity_payout_gbp: Decimal
    total_coupon_income_gbp: Decimal
    total_tax_gbp: Decimal
    weighted_average_ytm_pct: Decimal
    weighted_after_tax_ytm_pct: Decimal
    gross_equivalent_savings_rate_pct: Decimal | None
    weighted_modified_duration_years: Decimal
    rungs: tuple[LadderRung, ...]


@dataclass(frozen=True)
class LinkerAnalytics(_Serialisable):
    clean_price_per_100: Decimal
    real_accrued_interest_per_100: Decimal
    real_dirty_price_per_100: Decimal
    index_ratio: Decimal
    inflation_adjusted_dirty_price_per_100: Decimal
    inflation_adjusted_redemption_per_100: Decimal
    years_to_maturity: Decimal
    remaining_coupons: int
    real_ytm_pct: Decimal
    nominal_ytm_pct: Decimal | None
    breakeven_inflation_pct: Decimal | None


# ---------------------------------------------------------------------------
# Schedule and solver
# ---------------------------------------------------------------------------


def _shift_months(anchor: date, months: int) -> date:
    index = anchor.year * 12 + (anchor.month - 1) + months
    year, month0 = divmod(index, 12)
    month = month0 + 1
    if year < 1:
        raise FixedIncomeInputError("coupon schedule goes before year 1")
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _coupon_dates(
    maturity: date, settlement: date, freq: int
) -> tuple[date, date, list[date]]:
    """Return (previous coupon date, next coupon date, remaining coupon dates)."""
    step = 12 // freq
    remaining: list[date] = []
    k = 0
    while True:
        d = _shift_months(maturity, -step * k)
        if d <= settlement:
            previous = d
            break
        remaining.append(d)
        k += 1
    remaining.reverse()
    return previous, remaining[0], remaining


def _price_from_yield(
    amounts: Sequence[Decimal], times: Sequence[Decimal], y: Decimal, freq: int
) -> Decimal:
    base = 1 + y / freq
    total = Decimal(0)
    for cf, t in zip(amounts, times, strict=True):
        total += cf / base ** (t * freq)
    return total


def _solve_yield(
    amounts: Sequence[Decimal], times: Sequence[Decimal], target: Decimal, freq: int
) -> Decimal:
    """Bisection for the annual nominal yield (fraction) compounded freq times."""
    f = Decimal(freq)
    lo = -(f - Decimal("1e-9"))
    hi = Decimal(1)
    while _price_from_yield(amounts, times, hi, freq) > target:
        hi *= 2
        if hi > Decimal(10) ** 12:
            raise FixedIncomeInputError("yield cannot be solved for these cashflows")
    for _ in range(400):
        mid = (lo + hi) / 2
        if _price_from_yield(amounts, times, mid, freq) > target:
            lo = mid
        else:
            hi = mid
        if hi - lo < _TOL:
            break
    return (lo + hi) / 2


def _tax_year_start(d: date) -> int:
    return d.year if (d.month, d.day) >= (4, 6) else d.year - 1


def _gross_equivalent(after_tax_pct: Decimal, tax_pct: Decimal) -> Decimal | None:
    if tax_pct >= 100:
        return None
    return after_tax_pct / (1 - tax_pct / 100)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def price_and_risk(
    bond: GiltSpec,
    settlement_date: date,
    marginal_income_tax_pct: Decimal = Decimal(45),
    cgt_rate_pct: Decimal = Decimal(24),
    psa_remaining_gbp: Decimal = Decimal(0),
) -> BondAnalytics:
    """Price, yield, risk and UK tax-equivalent analytics for one bond."""
    if not isinstance(bond, GiltSpec):
        raise TypeError("bond must be a GiltSpec")
    settlement = _date(settlement_date, "settlement_date")
    tax_pct = _rate_pct(
        _dec(marginal_income_tax_pct, "marginal_income_tax_pct"),
        "marginal_income_tax_pct",
    )
    cgt_pct = _rate_pct(_dec(cgt_rate_pct, "cgt_rate_pct"), "cgt_rate_pct")
    psa = _non_negative(
        _dec(psa_remaining_gbp, "psa_remaining_gbp"), "psa_remaining_gbp"
    )
    if settlement >= bond.maturity_date:
        raise FixedIncomeInputError("settlement_date must be before maturity_date")

    with localcontext() as ctx:
        ctx.prec = PRECISION
        freq = bond.payments_per_year
        f = Decimal(freq)
        previous, next_coupon, dates = _coupon_dates(
            bond.maturity_date, settlement, freq
        )
        period_days = Decimal((next_coupon - previous).days)
        elapsed = Decimal((settlement - previous).days)
        w = (period_days - elapsed) / period_days

        scale = bond.index_ratio if bond.is_index_linked else Decimal(1)
        coupon_rate = Decimal(bond.coupon_rate_pct)
        coupon_per_100 = coupon_rate / f * scale
        accrued = coupon_per_100 * elapsed / period_days
        clean = Decimal(bond.clean_price_per_100)
        dirty = clean * scale + accrued
        redemption_per_100 = _HUNDRED * scale

        n = len(dates)
        per_100 = [coupon_per_100] * n
        per_100[-1] += redemption_per_100
        times = [(w + k) / f for k in range(n)]
        y = _solve_yield(per_100, times, dirty, freq)

        base = 1 + y / f
        weighted = Decimal(0)
        convex_sum = Decimal(0)
        for cf, t in zip(per_100, times, strict=True):
            pv = cf / base ** (t * f)
            weighted += t * pv
            convex_sum += t * (t + 1 / f) * pv
        macaulay = weighted / dirty
        modified = macaulay / base
        convexity = convex_sum / (dirty * base * base)
        dv01 = modified * dirty * _BP

        face = Decimal(bond.face_value_gbp)
        unit = face / _HUNDRED
        total_cost = dirty * unit
        redemption = redemption_per_100 * unit
        coupon_cash = coupon_per_100 * unit

        # Coupon income tax with a per-tax-year PSA.
        t_rate = tax_pct / 100
        allowance: dict[int, Decimal] = {}
        flows: list[Cashflow] = []
        total_coupon = Decimal(0)
        total_coupon_tax = Decimal(0)
        after_tax_amounts: list[Decimal] = []
        clean_cost = clean * scale * unit
        pull_to_par = redemption - clean_cost
        cgt_rate = Decimal(0) if bond.is_uk_gilt else cgt_pct / 100
        cgt = cgt_rate * pull_to_par if pull_to_par > 0 else Decimal(0)
        for k, d in enumerate(dates):
            ty = _tax_year_start(d)
            left = allowance.get(ty, psa)
            sheltered = min(left, coupon_cash)
            allowance[ty] = left - sheltered
            coupon_tax = (coupon_cash - sheltered) * t_rate
            redemption_part = redemption if k == n - 1 else Decimal(0)
            tax = coupon_tax + (cgt if k == n - 1 else Decimal(0))
            net = coupon_cash + redemption_part - tax
            total_coupon += coupon_cash
            total_coupon_tax += coupon_tax
            after_tax_amounts.append(net)
            flows.append(
                Cashflow(
                    payment_date=d,
                    years_from_settlement=+times[k],
                    coupon_gbp=+coupon_cash,
                    redemption_gbp=+redemption_part,
                    tax_gbp=+tax,
                    after_tax_amount_gbp=+net,
                )
            )

        after_tax_y = _solve_yield(after_tax_amounts, times, total_cost, freq)
        gross_eq = _gross_equivalent(after_tax_y * 100, tax_pct)

        tax_saved: Decimal | None = None
        if gross_eq is not None:
            horizon = times[-1]
            growth = (1 + (gross_eq / 100) / f) ** (f * horizon)
            savings_interest = total_cost * (growth - 1)
            years_touched = Decimal(
                _tax_year_start(bond.maturity_date) - _tax_year_start(settlement) + 1
            )
            savings_taxable = max(Decimal(0), savings_interest - psa * years_touched)
            savings_tax = savings_taxable * t_rate
            tax_saved = savings_tax - (total_coupon_tax + cgt)

        return BondAnalytics(
            isin_or_code=bond.isin_or_code,
            name=bond.name,
            settlement_date=settlement,
            maturity_date=bond.maturity_date,
            previous_coupon_date=previous,
            next_coupon_date=next_coupon,
            remaining_coupons=n,
            clean_price_per_100=+clean,
            accrued_interest_per_100=+accrued,
            dirty_price_per_100=+dirty,
            face_value_gbp=+face,
            total_cost_gbp=+total_cost,
            redemption_gbp=+redemption,
            ytm_pct=+(y * 100),
            macaulay_duration_years=+macaulay,
            modified_duration_years=+modified,
            convexity=+convexity,
            dv01_per_100=+dv01,
            after_tax_ytm_pct=+(after_tax_y * 100),
            gross_equivalent_savings_rate_pct=None if gross_eq is None else +gross_eq,
            total_coupon_gbp=+total_coupon,
            total_tax_on_coupons_gbp=+total_coupon_tax,
            pull_to_par_gain_gbp=+pull_to_par,
            cgt_on_pull_to_par_gbp=+cgt,
            total_tax_gbp=+(total_coupon_tax + cgt),
            tax_saved_vs_savings_gbp=None if tax_saved is None else +tax_saved,
            cashflows=tuple(flows),
        )


def build_gilt_ladder(
    candidates: Sequence[GiltSpec],
    settlement_date: date,
    total_investment_gbp: Decimal,
    marginal_income_tax_pct: Decimal = Decimal(45),
    allocation_mode: AllocationMode = "equal_cost",
    cgt_rate_pct: Decimal = Decimal(24),
    psa_remaining_gbp: Decimal = Decimal(0),
) -> GiltLadderResult:
    """Allocate an investment across bonds ordered by maturity.

    equal_cost gives every rung the same dirty cost.
    equal_maturity_proceeds gives every rung the same cash received on its
    maturity date (redemption plus the final coupon, before tax).
    Portfolio yields and duration are weighted by rung cost.
    """
    if isinstance(candidates, (str, bytes)) or not isinstance(candidates, Sequence):
        raise TypeError("candidates must be a sequence of GiltSpec")
    if not candidates:
        raise FixedIncomeInputError("candidates must not be empty")
    for c in candidates:
        if not isinstance(c, GiltSpec):
            raise TypeError("candidates must contain only GiltSpec")
    settlement = _date(settlement_date, "settlement_date")
    investment = _positive(
        _dec(total_investment_gbp, "total_investment_gbp"), "total_investment_gbp"
    )
    if not isinstance(allocation_mode, str):
        raise TypeError("allocation_mode must be a str")
    if allocation_mode not in ("equal_cost", "equal_maturity_proceeds"):
        raise FixedIncomeInputError(
            "allocation_mode must be 'equal_cost' or 'equal_maturity_proceeds'"
        )

    with localcontext() as ctx:
        ctx.prec = PRECISION
        ordered = sorted(candidates, key=lambda c: c.maturity_date)
        n = len(ordered)
        unit_face = Decimal(100)
        analytics: list[BondAnalytics] = []
        payout_per_cost: list[Decimal] = []
        for c in ordered:
            unit = replace(c, face_value_gbp=unit_face)
            a = price_and_risk(unit, settlement, marginal_income_tax_pct, cgt_rate_pct)
            analytics.append(a)
            last = a.cashflows[-1]
            payout_per_cost.append(
                (last.coupon_gbp + last.redemption_gbp) / a.dirty_price_per_100
            )

        costs: list[Decimal]
        if allocation_mode == "equal_cost":
            costs = [investment / n] * n
        else:
            per_rung_payout = investment / sum(
                (1 / p for p in payout_per_cost), Decimal(0)
            )
            costs = [per_rung_payout / p for p in payout_per_cost]

        # Size gross coupons first. Simultaneous coupons share any residual
        # allowance pro rata, independently of the input order.
        psa = _non_negative(_dec(psa_remaining_gbp, "psa_remaining_gbp"), "psa_remaining_gbp")
        tax_rate = _dec(marginal_income_tax_pct, "marginal_income_tax_pct") / 100
        ratios = [cost / a.total_cost_gbp for cost, a in zip(costs, analytics, strict=True)]
        coupons: dict[date, Decimal] = {}
        for a, ratio in zip(analytics, ratios, strict=True):
            for cf in a.cashflows:
                coupons[cf.payment_date] = coupons.get(cf.payment_date, Decimal(0)) + cf.coupon_gbp * ratio
        remaining: dict[int, Decimal] = {}
        rates: dict[date, Decimal] = {}
        for day, coupon in sorted(coupons.items()):
            year = _tax_year_start(day)
            available = remaining.get(year, psa)
            used = min(coupon, available)
            remaining[year] = available - used
            rates[day] = tax_rate * (coupon - used) / coupon if coupon else Decimal(0)

        rungs: list[LadderRung] = []
        for c, a, cost, ratio in zip(ordered, analytics, costs, ratios, strict=True):
            taxes = [cf.coupon_gbp * ratio * rates[cf.payment_date] for cf in a.cashflows]
            taxes[-1] += a.cgt_on_pull_to_par_gbp * ratio
            net = [(cf.coupon_gbp + cf.redemption_gbp) * ratio - tax
                   for cf, tax in zip(a.cashflows, taxes, strict=True)]
            after_tax = _solve_yield(net, [cf.years_from_settlement for cf in a.cashflows],
                                     cost, c.payments_per_year)
            last = a.cashflows[-1]
            rungs.append(
                LadderRung(
                    isin_or_code=c.isin_or_code,
                    name=c.name,
                    maturity_date=c.maturity_date,
                    face_value_gbp=+(unit_face * ratio),
                    dirty_price_per_100=a.dirty_price_per_100,
                    total_cost_gbp=+cost,
                    allocation_pct=+(cost / investment * 100),
                    maturity_payout_gbp=+(
                        (last.coupon_gbp + last.redemption_gbp) * ratio
                    ),
                    coupon_income_gbp=+(a.total_coupon_gbp * ratio),
                    tax_gbp=sum(taxes, Decimal(0)),
                    ytm_pct=a.ytm_pct,
                    after_tax_ytm_pct=after_tax * 100,
                    modified_duration_years=a.modified_duration_years,
                )
            )

        total_cost = sum((r.total_cost_gbp for r in rungs), Decimal(0))

        def wavg(values: Sequence[Decimal]) -> Decimal:
            return (
                sum(
                    (v * r.total_cost_gbp for v, r in zip(values, rungs, strict=True)),
                    Decimal(0),
                )
                / total_cost
            )

        w_ytm = wavg([r.ytm_pct for r in rungs])
        w_after = wavg([r.after_tax_ytm_pct for r in rungs])
        tax_pct = _rate_pct(
            _dec(marginal_income_tax_pct, "marginal_income_tax_pct"),
            "marginal_income_tax_pct",
        )
        gross_eq = _gross_equivalent(w_after, tax_pct)
        return GiltLadderResult(
            settlement_date=settlement,
            allocation_mode=allocation_mode,
            total_investment_gbp=+investment,
            total_cost_gbp=+total_cost,
            total_maturity_payout_gbp=+sum(
                (r.maturity_payout_gbp for r in rungs), Decimal(0)
            ),
            total_coupon_income_gbp=+sum(
                (r.coupon_income_gbp for r in rungs), Decimal(0)
            ),
            total_tax_gbp=+sum((r.tax_gbp for r in rungs), Decimal(0)),
            weighted_average_ytm_pct=+w_ytm,
            weighted_after_tax_ytm_pct=+w_after,
            gross_equivalent_savings_rate_pct=None if gross_eq is None else +gross_eq,
            weighted_modified_duration_years=+wavg(
                [r.modified_duration_years for r in rungs]
            ),
            rungs=tuple(rungs),
        )


def linker_real_yield(
    clean_price_per_100: Decimal,
    real_coupon_pct: Decimal,
    years_to_maturity: Decimal,
    payments_per_year: int = 2,
    index_ratio: Decimal = Decimal(1),
    nominal_ytm_pct: Decimal | None = None,
) -> LinkerAnalytics:
    """Real yield of an index-linked bond from its real clean price.

    years_to_maturity may be fractional. The elapsed fraction of the current
    coupon period is inferred from it, and real accrued interest is the real
    coupon per period times that elapsed fraction (Actual/Actual with
    equal-length periods). Cash values are scaled by index_ratio. Break-even
    inflation uses the Fisher equation (1 + nom) / (1 + real) - 1.
    """
    clean = _positive(
        _dec(clean_price_per_100, "clean_price_per_100"), "clean_price_per_100"
    )
    coupon = _non_negative(_dec(real_coupon_pct, "real_coupon_pct"), "real_coupon_pct")
    years = _positive(_dec(years_to_maturity, "years_to_maturity"), "years_to_maturity")
    freq = _frequency(payments_per_year)
    ratio = _positive(_dec(index_ratio, "index_ratio"), "index_ratio")
    nominal: Decimal | None = None
    if nominal_ytm_pct is not None:
        nominal = _dec(nominal_ytm_pct, "nominal_ytm_pct")
        if nominal <= -100:
            raise FixedIncomeInputError("nominal_ytm_pct must be above -100")

    with localcontext() as ctx:
        ctx.prec = PRECISION
        f = Decimal(freq)
        periods = years * f
        whole = periods.to_integral_value(rounding=ROUND_FLOOR)
        frac = periods - whole
        if frac == 0:
            n = int(whole)
            w = Decimal(1)
        else:
            n = int(whole) + 1
            w = frac
        if n < 1:
            raise FixedIncomeInputError("years_to_maturity is too small")
        coupon_per_period = coupon / f
        accrued = coupon_per_period * (1 - w)
        dirty = clean + accrued
        amounts = [coupon_per_period] * n
        amounts[-1] += _HUNDRED
        times = [(w + k) / f for k in range(n)]
        real_y = _solve_yield(amounts, times, dirty, freq) * 100
        breakeven: Decimal | None = None
        if nominal is not None:
            if real_y <= -100:
                raise FixedIncomeInputError("real yield must be above -100")
            breakeven = ((1 + nominal / 100) / (1 + real_y / 100) - 1) * 100
        return LinkerAnalytics(
            clean_price_per_100=+clean,
            real_accrued_interest_per_100=+accrued,
            real_dirty_price_per_100=+dirty,
            index_ratio=+ratio,
            inflation_adjusted_dirty_price_per_100=+(dirty * ratio),
            inflation_adjusted_redemption_per_100=+(_HUNDRED * ratio),
            years_to_maturity=+years,
            remaining_coupons=n,
            real_ytm_pct=+real_y,
            nominal_ytm_pct=None if nominal is None else +nominal,
            breakeven_inflation_pct=None if breakeven is None else +breakeven,
        )
