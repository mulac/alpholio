"""UK equity compensation, share option and private tender modeller.

Standalone, pure standard library and strictly typed. Every monetary, share
and rate input is handled as decimal.Decimal; float inputs are
rejected with TypeError so binary rounding never enters a
calculation. Result dataclasses expose to_dict() and serialise Decimal
values as strings and dates as ISO strings.

Covered rules (illustrations only; not tax or investment advice)
---------------------------------------------------------------
* RSUs (model_rsu_grant): employment income at vest equal to market value,
  Income Tax and employee Class 1 NIC, optional transfer of employer
  (secondary Class 1) NIC to the employee. Employer NIC borne by the employee
  is deductible for Income Tax (ITEPA 2003 s428A) but not for NIC. The CGT
  base cost is the market value at vest; TCGA 1992 s119A(4)(b) disregards the
  s428A relief, so the transfer does not reduce it. Sell-to-cover rounds up to
  whole shares or sells a fractional amount.
* Options (model_option_exercise): unapproved options (Income Tax and, for
  readily convertible assets, NIC on the spread at exercise), EMI (no Income
  Tax/NIC when granted at or above market value; a discounted EMI option is
  charged on the discount at grant; CGT base cost is max(strike, grant FMV);
  BADR optional) and CSOP (qualifying exercise at least three and no more than
  ten years after grant with strike >= grant FMV is free of Income Tax/NIC
  with base cost = strike; otherwise unapproved treatment).
* Private tenders (model_tender_offer): lot selection by highest CGT base
  cost, lowest estimated tax drag, or FIFO, subject to a tender cap.
* Concentration glidepath (plan_diversification_glidepath): yearly projection
  of liquidity events that bring a single-stock weight down to a target.
"""

from __future__ import annotations

import calendar
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime
from decimal import (
    ROUND_CEILING,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)
from typing import cast

ZERO = Decimal(0)
ONE = Decimal(1)
PENNY = Decimal("0.01")

DEFAULT_EMPLOYEE_NIC_RATE = Decimal("0.02")
DEFAULT_EMPLOYER_NIC_RATE = Decimal("0.15")
DEFAULT_CGT_RATE = Decimal("0.24")
DEFAULT_BADR_RATE = Decimal("0.18")
BADR_RATES: tuple[Decimal, ...] = (Decimal("0.10"), Decimal("0.14"), Decimal("0.18"))
CSOP_MIN_MONTHS = 36
CSOP_MAX_MONTHS = 120

_CADENCE_MONTHS: dict[str, int] = {"monthly": 1, "quarterly": 3, "annual": 12}
SCHEMES: tuple[str, ...] = ("unapproved", "emi", "csop")
SELECTION_STRATEGIES: tuple[str, ...] = ("highest_base_cost", "lowest_tax_drag", "fifo")
ACQUISITION_TYPES: tuple[str, ...] = (
    "rsu",
    "emi_exercise",
    "csop_exercise",
    "unapproved_exercise",
    "purchase",
    "unapproved_option_unexercised",
)


class EquityCompInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal, int or str")
    if isinstance(value, bool) or value is None:
        raise EquityCompInputError(f"{name} must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise EquityCompInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise EquityCompInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise EquityCompInputError(f"{name} must be finite")
    return result


def _money(value: object, name: str, *, allow_zero: bool = True) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO or (result == ZERO and not allow_zero):
        kind = "non-negative" if allow_zero else "positive"
        raise EquityCompInputError(f"{name} must be {kind}")
    return result


def _rate(value: object, name: str) -> Decimal:
    """A rate expressed as a fraction (0.24 means 24%)."""
    result = _decimal(value, name)
    if result < ZERO:
        raise EquityCompInputError(f"{name} must be non-negative")
    if result > ONE:
        raise EquityCompInputError(f"{name} must be a fraction no greater than 1")
    return result


def _int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EquityCompInputError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise EquityCompInputError(f"{name} must be between {minimum} and {maximum}")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise EquityCompInputError(f"{name} must be a bool")
    return value


def _date(value: object, name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise EquityCompInputError(
                f"{name} must be an ISO date (YYYY-MM-DD)"
            ) from exc
    raise EquityCompInputError(f"{name} must be a date or ISO date string")


def _choice(value: object, name: str, choices: tuple[str, ...]) -> str:
    if not isinstance(value, str):
        raise EquityCompInputError(f"{name} must be one of {', '.join(choices)}")
    key = value.strip().lower()
    if key not in choices:
        raise EquityCompInputError(f"{name} must be one of {', '.join(choices)}")
    return key


def _penny(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_HALF_UP)


def _add_months(start: date, months: int) -> date:
    index = start.month - 1 + months
    year = start.year + index // 12
    month = index % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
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


class _Serialisable:
    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], _jsonable(self))


# ---------------------------------------------------------------------------
# 1. RSU vesting and sell-to-cover
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RsuTranche(_Serialisable):
    tranche: int
    vest_date: date
    months_from_grant: int
    is_cliff: bool
    shares_vested: Decimal
    share_price_gbp: Decimal
    gross_value_gbp: Decimal
    income_tax_gbp: Decimal
    employee_nic_gbp: Decimal
    transferred_employer_nic_gbp: Decimal
    total_tax_gbp: Decimal
    shares_sold_to_cover: Decimal
    net_shares_kept: Decimal
    cash_residual_gbp: Decimal
    cgt_base_cost_per_share_gbp: Decimal
    tax_shortfall_gbp: Decimal = ZERO


@dataclass(frozen=True)
class RsuGrantResult(_Serialisable):
    grant_date: date
    total_shares: Decimal
    vesting_cadence: str
    sell_to_cover_rounding: str
    employer_nic_transfer: bool
    tranches: tuple[RsuTranche, ...]
    total_gross_value_gbp: Decimal
    total_income_tax_gbp: Decimal
    total_employee_nic_gbp: Decimal
    total_transferred_employer_nic_gbp: Decimal
    total_tax_gbp: Decimal
    total_shares_sold_to_cover: Decimal
    total_net_shares_kept: Decimal
    total_cash_residual_gbp: Decimal
    notes: tuple[str, ...] = field(default_factory=tuple)


def _vesting_events(
    cliff_months: int,
    cliff_fraction: Decimal,
    total_months: int,
    step: int,
) -> list[tuple[int, bool, Decimal]]:
    """Return (months_from_grant, is_cliff, fraction_of_grant) events."""
    events: list[tuple[int, bool, Decimal]] = []
    start = cliff_months
    if cliff_months > 0 or cliff_fraction > ZERO:
        events.append((cliff_months, True, cliff_fraction))
    remaining_fraction = ONE - cliff_fraction
    offsets: list[int] = []
    m = start + step
    while m < total_months:
        offsets.append(m)
        m += step
    if total_months > start:
        offsets.append(total_months)
    if remaining_fraction > ZERO and offsets:
        with localcontext() as ctx:
            ctx.prec = 28
            each = remaining_fraction / Decimal(len(offsets))
        fractions = [each] * (len(offsets) - 1)
        fractions.append(remaining_fraction - each * Decimal(len(offsets) - 1))
        events.extend(
            (off, False, frac) for off, frac in zip(offsets, fractions, strict=True)
        )
    elif remaining_fraction > ZERO:
        # Cliff at the end of the schedule with fraction below 1: vest the rest then.
        last_month, last_cliff, last_fraction = events[-1]
        events[-1] = (last_month, last_cliff, last_fraction + remaining_fraction)
    elif not events:
        events.append((total_months, False, ONE))
    return events


def model_rsu_grant(
    total_shares: object,
    grant_date: object,
    cliff_months: object,
    cliff_fraction: object,
    total_vesting_months: object,
    vesting_cadence: object,
    share_price: object,
    marginal_income_tax_rate: object,
    employee_nic_rate: object = DEFAULT_EMPLOYEE_NIC_RATE,
    *,
    fx_rate_to_gbp: object = ONE,
    employer_nic_transfer: object = False,
    employer_nic_rate: object = DEFAULT_EMPLOYER_NIC_RATE,
    sell_to_cover_rounding: object = "ceil",
) -> RsuGrantResult:
    """Model an RSU grant tranche by tranche with sell-to-cover withholding.

    share_price is in the award currency; fx_rate_to_gbp converts one unit of
    that currency into GBP (default 1). Tax is computed on the GBP value of
    each tranche.
    """
    shares = _money(total_shares, "total_shares", allow_zero=False)
    granted = _date(grant_date, "grant_date")
    total_months = _int(
        total_vesting_months, "total_vesting_months", minimum=1, maximum=240
    )
    cliff = _int(cliff_months, "cliff_months", minimum=0, maximum=total_months)
    cliff_frac = _rate(cliff_fraction, "cliff_fraction")
    cadence = _choice(vesting_cadence, "vesting_cadence", tuple(_CADENCE_MONTHS))
    price = _money(share_price, "share_price")
    fx = _money(fx_rate_to_gbp, "fx_rate_to_gbp", allow_zero=False)
    it_rate = _rate(marginal_income_tax_rate, "marginal_income_tax_rate")
    ee_rate = _rate(employee_nic_rate, "employee_nic_rate")
    er_rate = _rate(employer_nic_rate, "employer_nic_rate")
    transfer = _bool(employer_nic_transfer, "employer_nic_transfer")
    rounding = _choice(
        sell_to_cover_rounding, "sell_to_cover_rounding", ("ceil", "fractional")
    )

    price_gbp = price * fx
    events = _vesting_events(cliff, cliff_frac, total_months, _CADENCE_MONTHS[cadence])

    allocated: list[Decimal] = []
    running = ZERO
    for i, (_, _, frac) in enumerate(events):
        if i == len(events) - 1:
            allocated.append(shares - running)
        else:
            part = shares * frac
            allocated.append(part)
            running += part

    tranches: list[RsuTranche] = []
    for i, ((months, is_cliff, _), vested) in enumerate(
        zip(events, allocated, strict=True)
    ):
        gross = _penny(vested * price_gbp)
        transferred = _penny(gross * er_rate) if transfer else ZERO
        income_tax = _penny((gross - transferred) * it_rate)
        employee_nic = _penny(gross * ee_rate)
        total_tax = income_tax + employee_nic + transferred
        shortfall = ZERO
        residual = ZERO
        sold = ZERO
        if vested > ZERO and price_gbp > ZERO:
            if rounding == "ceil":
                sold = (total_tax / price_gbp).to_integral_value(rounding=ROUND_CEILING)
                if sold > vested:
                    sold = vested
                residual = _penny(sold * price_gbp - total_tax)
                if residual < ZERO:
                    shortfall = -residual
            else:
                sold = total_tax / price_gbp
                if sold > vested:
                    sold = vested
                    shortfall = _penny(total_tax - sold * price_gbp)
        else:
            shortfall = total_tax
        kept = vested - sold
        tranches.append(
            RsuTranche(
                tranche=i + 1,
                vest_date=_add_months(granted, months),
                months_from_grant=months,
                is_cliff=is_cliff,
                shares_vested=vested,
                share_price_gbp=price_gbp,
                gross_value_gbp=gross,
                income_tax_gbp=income_tax,
                employee_nic_gbp=employee_nic,
                transferred_employer_nic_gbp=transferred,
                total_tax_gbp=total_tax,
                shares_sold_to_cover=sold,
                net_shares_kept=kept,
                cash_residual_gbp=residual,
                cgt_base_cost_per_share_gbp=price_gbp,
                tax_shortfall_gbp=shortfall,
            )
        )

    notes = [
        "Employment income at vest equals market value; sell-to-cover assumes a sale at the vest price.",
        "CGT base cost of kept shares is the market value at vest (TCGA 1992 s119A).",
    ]
    if transfer:
        notes.append(
            "Transferred employer NIC is deductible for Income Tax (ITEPA 2003 s428A) "
            "but not for employee NIC, and does not reduce the CGT base cost."
        )
    return RsuGrantResult(
        grant_date=granted,
        total_shares=shares,
        vesting_cadence=cadence,
        sell_to_cover_rounding=rounding,
        employer_nic_transfer=transfer,
        tranches=tuple(tranches),
        total_gross_value_gbp=sum((t.gross_value_gbp for t in tranches), ZERO),
        total_income_tax_gbp=sum((t.income_tax_gbp for t in tranches), ZERO),
        total_employee_nic_gbp=sum((t.employee_nic_gbp for t in tranches), ZERO),
        total_transferred_employer_nic_gbp=sum(
            (t.transferred_employer_nic_gbp for t in tranches), ZERO
        ),
        total_tax_gbp=sum((t.total_tax_gbp for t in tranches), ZERO),
        total_shares_sold_to_cover=sum(
            (t.shares_sold_to_cover for t in tranches), ZERO
        ),
        total_net_shares_kept=sum((t.net_shares_kept for t in tranches), ZERO),
        total_cash_residual_gbp=sum((t.cash_residual_gbp for t in tranches), ZERO),
        notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# 2. Stock options
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OptionExerciseResult(_Serialisable):
    scheme: str
    treatment: str
    shares: Decimal
    exercise_cost_gbp: Decimal
    income_taxable_amount_gbp: Decimal
    income_tax_gbp: Decimal
    employee_nic_gbp: Decimal
    tax_at_exercise_gbp: Decimal
    sold_on_exercise: bool
    sale_proceeds_gbp: Decimal | None
    cgt_base_cost_per_share_gbp: Decimal
    capital_gain_gbp: Decimal
    cgt_exempt_amount_used_gbp: Decimal
    cgt_rate_applied: Decimal
    cgt_gbp: Decimal
    total_tax_gbp: Decimal
    net_cash_proceeds_gbp: Decimal | None
    net_cash_required_gbp: Decimal | None
    pre_tax_gain_gbp: Decimal
    post_tax_gain_gbp: Decimal
    effective_tax_rate: Decimal
    notes: tuple[str, ...] = field(default_factory=tuple)


def model_option_exercise(
    shares: object,
    strike_price: object,
    grant_fmv: object,
    exercise_fmv: object,
    scheme: object = "unapproved",
    *,
    sale_fmv: object = None,
    marginal_income_tax_rate: object = Decimal("0.40"),
    employee_nic_rate: object = DEFAULT_EMPLOYEE_NIC_RATE,
    readily_convertible_asset: object = True,
    cgt_rate: object = DEFAULT_CGT_RATE,
    qualifies_for_badr: object = False,
    badr_rate: object = DEFAULT_BADR_RATE,
    annual_cgt_exempt_amount: object = ZERO,
    months_held: object = None,
    fx_rate_to_gbp: object = ONE,
) -> OptionExerciseResult:
    """Model exercising UK share options, with optional sale.

    sale_fmv=None means exercise-and-hold. months_held is the months between
    grant and exercise, used for the CSOP three-to-ten-year test; when omitted
    for CSOP the qualifying holding period is assumed to be met. Prices are
    per share in the award currency and converted with fx_rate_to_gbp.
    """
    n = _money(shares, "shares", allow_zero=False)
    strike = _money(strike_price, "strike_price")
    g_fmv = _money(grant_fmv, "grant_fmv")
    x_fmv = _money(exercise_fmv, "exercise_fmv")
    s_fmv = None if sale_fmv is None else _money(sale_fmv, "sale_fmv")
    kind = _choice(scheme, "scheme", SCHEMES)
    it_rate = _rate(marginal_income_tax_rate, "marginal_income_tax_rate")
    nic_rate = _rate(employee_nic_rate, "employee_nic_rate")
    rca = _bool(readily_convertible_asset, "readily_convertible_asset")
    cgt = _rate(cgt_rate, "cgt_rate")
    badr = _bool(qualifies_for_badr, "qualifies_for_badr")
    badr_r = _rate(badr_rate, "badr_rate")
    exempt = _money(annual_cgt_exempt_amount, "annual_cgt_exempt_amount")
    held = (
        None
        if months_held is None
        else _int(months_held, "months_held", minimum=0, maximum=1200)
    )
    fx = _money(fx_rate_to_gbp, "fx_rate_to_gbp", allow_zero=False)

    strike, g_fmv, x_fmv = strike * fx, g_fmv * fx, x_fmv * fx
    if s_fmv is not None:
        s_fmv = s_fmv * fx

    notes: list[str] = []
    spread = max(ZERO, x_fmv - strike) * n
    discount = max(ZERO, g_fmv - strike) * n

    if kind == "unapproved":
        treatment = "unapproved"
        taxable = spread
        base = max(strike, x_fmv)
    elif kind == "emi":
        if strike >= g_fmv:
            treatment = "emi_granted_at_market_value"
            taxable = ZERO
        else:
            treatment = "emi_discounted"
            taxable = discount
            notes.append("Discounted EMI option: Income Tax on the discount at grant.")
        base = max(strike, g_fmv)
    else:
        period_ok = held is None or CSOP_MIN_MONTHS <= held <= CSOP_MAX_MONTHS
        if held is None:
            notes.append(
                "CSOP holding period not supplied; assumed within three to ten years."
            )
        if strike >= g_fmv and period_ok:
            treatment = "csop_qualifying"
            taxable = ZERO
            base = strike
        else:
            treatment = "csop_disqualifying"
            taxable = spread
            base = max(strike, x_fmv)
            if strike < g_fmv:
                notes.append("CSOP granted below market value: unapproved treatment.")
            if not period_ok:
                notes.append(
                    "CSOP exercised outside three to ten years: unapproved treatment."
                )

    income_tax = _penny(taxable * it_rate)
    employee_nic = _penny(taxable * nic_rate) if rca else ZERO
    if not rca and taxable > ZERO:
        notes.append(
            "Shares are not readily convertible assets: no employee NIC at exercise."
        )
    tax_at_exercise = income_tax + employee_nic
    exercise_cost = _penny(strike * n)

    sold = s_fmv is not None
    proceeds: Decimal | None = None
    gain = ZERO
    exempt_used = ZERO
    cgt_due = ZERO
    badr_applied = badr and kind == "emi"
    applied_rate = badr_r if badr_applied else cgt
    if badr_applied and badr_r not in BADR_RATES:
        notes.append("BADR rate is not one of the historic 10%, 14% or 18% rates.")
    elif badr and kind != "emi":
        notes.append(
            "BADR requested but only applied to EMI shares; standard CGT rate used."
        )

    net_proceeds: Decimal | None
    net_required: Decimal | None
    if s_fmv is not None:
        proceeds = _penny(s_fmv * n)
        gain = _penny((s_fmv - base) * n)
        if gain > ZERO:
            exempt_used = min(exempt, gain)
            cgt_due = _penny((gain - exempt_used) * applied_rate)
        pre_tax = (s_fmv - strike) * n
        net_proceeds = proceeds - exercise_cost - tax_at_exercise - cgt_due
        net_required = None
        post_tax = net_proceeds
    else:
        pre_tax = (x_fmv - strike) * n
        net_proceeds = None
        net_required = exercise_cost + tax_at_exercise
        post_tax = _penny(x_fmv * n) - net_required
        applied_rate = ZERO
        notes.append("Exercise-and-hold: no disposal, so no CGT arises now.")

    total_tax = tax_at_exercise + cgt_due
    pre_tax = _penny(pre_tax)
    effective = ZERO if pre_tax <= ZERO else total_tax / pre_tax
    return OptionExerciseResult(
        scheme=kind,
        treatment=treatment,
        shares=n,
        exercise_cost_gbp=exercise_cost,
        income_taxable_amount_gbp=_penny(taxable),
        income_tax_gbp=income_tax,
        employee_nic_gbp=employee_nic,
        tax_at_exercise_gbp=tax_at_exercise,
        sold_on_exercise=sold,
        sale_proceeds_gbp=proceeds,
        cgt_base_cost_per_share_gbp=base,
        capital_gain_gbp=gain,
        cgt_exempt_amount_used_gbp=exempt_used,
        cgt_rate_applied=applied_rate,
        cgt_gbp=cgt_due,
        total_tax_gbp=total_tax,
        net_cash_proceeds_gbp=net_proceeds,
        net_cash_required_gbp=net_required,
        pre_tax_gain_gbp=pre_tax,
        post_tax_gain_gbp=post_tax,
        effective_tax_rate=effective,
        notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# 3. Private secondary tender offers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TenderLot(_Serialisable):
    """A vested lot that may be tendered.

    cost_basis_per_share is the CGT base cost (market value at vest for RSUs,
    strike plus any amount charged to Income Tax for exercised options).
    unapproved_option_unexercised lots have not yet been taxed: exercising into
    the tender triggers Income Tax (and NIC if readily convertible) on
    tender price - strike_price.
    """

    lot_id: str
    shares: Decimal
    cost_basis_per_share: Decimal
    acquisition_type: str = "rsu"
    acquired_on: date | None = None
    strike_price: Decimal | None = None


@dataclass(frozen=True)
class TenderLotSale(_Serialisable):
    lot_id: str
    acquisition_type: str
    shares_sold: Decimal
    gross_proceeds_gbp: Decimal
    income_taxable_amount_gbp: Decimal
    capital_gain_gbp: Decimal
    estimated_tax_gbp: Decimal


@dataclass(frozen=True)
class TenderOfferResult(_Serialisable):
    selection_strategy: str
    tender_price_gbp: Decimal
    tender_cap_shares: Decimal
    shares_sold: Decimal
    lots_sold: tuple[TenderLotSale, ...]
    gross_proceeds_gbp: Decimal
    fees_gbp: Decimal
    income_tax_gbp: Decimal
    employee_nic_gbp: Decimal
    net_capital_gain_gbp: Decimal
    cgt_exempt_amount_used_gbp: Decimal
    cgt_gbp: Decimal
    total_tax_gbp: Decimal
    net_cash_proceeds_gbp: Decimal
    remaining_shares: Decimal
    remaining_position_value_gbp: Decimal
    remaining_single_stock_weight: Decimal
    notes: tuple[str, ...] = field(default_factory=tuple)


def _lot(value: object, index: int) -> TenderLot:
    if isinstance(value, TenderLot):
        lot = value
    elif isinstance(value, Mapping):
        m = cast(Mapping[str, object], value)
        if "lot_id" not in m or "shares" not in m:
            raise EquityCompInputError(f"lot {index} needs lot_id and shares")
        acquired = m.get("acquired_on")
        strike = m.get("strike_price")
        acquisition = str(m.get("acquisition_type", "rsu"))
        basis = m.get("cost_basis_per_share", m.get("cost_basis"))
        if basis is None and acquisition != "unapproved_option_unexercised":
            raise EquityCompInputError(f"lot {index} needs cost_basis_per_share")
        lot = TenderLot(
            lot_id=str(m["lot_id"]),
            shares=cast(Decimal, m["shares"]),
            cost_basis_per_share=cast(Decimal, basis if basis is not None else ZERO),
            acquisition_type=acquisition,
            acquired_on=None
            if acquired is None
            else _date(acquired, f"lot {index} acquired_on"),
            strike_price=None if strike is None else cast(Decimal, strike),
        )
    else:
        raise EquityCompInputError(f"lot {index} must be a TenderLot or mapping")
    kind = _choice(
        lot.acquisition_type, f"lot {lot.lot_id} acquisition_type", ACQUISITION_TYPES
    )
    shares = _money(lot.shares, f"lot {lot.lot_id} shares")
    basis_d = _money(lot.cost_basis_per_share, f"lot {lot.lot_id} cost_basis_per_share")
    strike_d: Decimal | None = None
    if kind == "unapproved_option_unexercised":
        if lot.strike_price is None:
            raise EquityCompInputError(f"lot {lot.lot_id} needs strike_price")
        strike_d = _money(lot.strike_price, f"lot {lot.lot_id} strike_price")
    elif lot.strike_price is not None:
        strike_d = _money(lot.strike_price, f"lot {lot.lot_id} strike_price")
    acquired_on = (
        None if lot.acquired_on is None else _date(lot.acquired_on, "acquired_on")
    )
    return TenderLot(lot.lot_id, shares, basis_d, kind, acquired_on, strike_d)


def _untaxed(lot: TenderLot) -> bool:
    return lot.acquisition_type == "unapproved_option_unexercised"


def model_tender_offer(
    lots: Iterable[object],
    tender_price: object,
    tender_cap_percentage: object = ONE,
    *,
    selection_strategy: object = "highest_base_cost",
    fee_percentage: object = ZERO,
    marginal_income_tax_rate: object = Decimal("0.40"),
    employee_nic_rate: object = DEFAULT_EMPLOYEE_NIC_RATE,
    readily_convertible_asset: object = True,
    cgt_rate: object = DEFAULT_CGT_RATE,
    annual_cgt_exempt_amount: object = ZERO,
    shares_to_tender: object = None,
    other_portfolio_value: object = ZERO,
    reinvest_proceeds: object = True,
) -> TenderOfferResult:
    """Select lots for a private secondary tender and compute tax and cash.

    The tender cap is a fraction of total vested shares across lots.
    shares_to_tender optionally requests fewer shares than the cap. Remaining
    single-stock weight is the remaining position divided by the remaining
    position plus other portfolio value (plus net proceeds when
    reinvest_proceeds is true).
    """
    price = _money(tender_price, "tender_price")
    cap = _rate(tender_cap_percentage, "tender_cap_percentage")
    strategy = _choice(selection_strategy, "selection_strategy", SELECTION_STRATEGIES)
    fee_rate = _rate(fee_percentage, "fee_percentage")
    it_rate = _rate(marginal_income_tax_rate, "marginal_income_tax_rate")
    nic_rate = _rate(employee_nic_rate, "employee_nic_rate")
    rca = _bool(readily_convertible_asset, "readily_convertible_asset")
    cgt = _rate(cgt_rate, "cgt_rate")
    exempt = _money(annual_cgt_exempt_amount, "annual_cgt_exempt_amount")
    other = _money(other_portfolio_value, "other_portfolio_value")
    reinvest = _bool(reinvest_proceeds, "reinvest_proceeds")
    parsed = [_lot(v, i) for i, v in enumerate(lots)]
    if not parsed:
        raise EquityCompInputError("at least one lot is required")
    ids = [lot.lot_id for lot in parsed]
    if len(set(ids)) != len(ids):
        raise EquityCompInputError("lot_id values must be unique")

    total_shares = sum((lot.shares for lot in parsed), ZERO)
    cap_shares = total_shares * cap
    target = cap_shares
    if shares_to_tender is not None:
        requested = _money(shares_to_tender, "shares_to_tender")
        target = min(cap_shares, requested)

    income_rate = it_rate + (nic_rate if rca else ZERO)

    def tax_drag(lot: TenderLot) -> Decimal:
        if _untaxed(lot):
            return max(ZERO, price - cast(Decimal, lot.strike_price)) * income_rate
        return max(ZERO, price - lot.cost_basis_per_share) * cgt

    order = list(enumerate(parsed))
    if strategy == "highest_base_cost":
        order.sort(
            key=lambda p: (
                _untaxed(p[1]),
                -(
                    p[1].cost_basis_per_share
                    if not _untaxed(p[1])
                    else cast(Decimal, p[1].strike_price)
                ),
                p[0],
            )
        )
    elif strategy == "lowest_tax_drag":
        order.sort(key=lambda p: (tax_drag(p[1]), p[0]))
    else:
        order.sort(
            key=lambda p: (p[1].acquired_on is None, p[1].acquired_on or date.min, p[0])
        )

    remaining_to_sell = target
    sales: list[TenderLotSale] = []
    income_taxable = ZERO
    gains = ZERO
    for _, lot in order:
        if remaining_to_sell <= ZERO:
            break
        take = min(lot.shares, remaining_to_sell)
        if take <= ZERO:
            continue
        remaining_to_sell -= take
        gross = take * price
        if _untaxed(lot):
            strike = cast(Decimal, lot.strike_price)
            taxable = max(ZERO, price - strike) * take
            capital = (price - max(strike, price)) * take
            income_taxable += taxable
        else:
            taxable = ZERO
            capital = (price - lot.cost_basis_per_share) * take
        gains += capital
        est = _penny(taxable * income_rate + max(ZERO, capital) * cgt)
        sales.append(
            TenderLotSale(
                lot_id=lot.lot_id,
                acquisition_type=lot.acquisition_type,
                shares_sold=take,
                gross_proceeds_gbp=_penny(gross),
                income_taxable_amount_gbp=_penny(taxable),
                capital_gain_gbp=_penny(capital),
                estimated_tax_gbp=est,
            )
        )

    sold = sum((s.shares_sold for s in sales), ZERO)
    gross_total = _penny(sold * price)
    fees = _penny(gross_total * fee_rate)
    income_tax = _penny(income_taxable * it_rate)
    employee_nic = _penny(income_taxable * nic_rate) if rca else ZERO
    net_gain = _penny(gains - fees)
    exempt_used = ZERO
    cgt_due = ZERO
    if net_gain > ZERO:
        exempt_used = min(exempt, net_gain)
        cgt_due = _penny((net_gain - exempt_used) * cgt)
    total_tax = income_tax + employee_nic + cgt_due
    net_cash = gross_total - fees - total_tax
    remaining_shares = total_shares - sold
    remaining_value = _penny(remaining_shares * price)
    denominator = remaining_value + other + (net_cash if reinvest else ZERO)
    weight = ZERO if denominator <= ZERO else remaining_value / denominator

    notes = [
        "Capital losses on tendered lots offset gains on other tendered lots.",
        "Fees are deducted in computing the capital gain.",
    ]
    if strategy == "fifo" and any(lot.acquired_on is None for lot in parsed):
        notes.append("Lots without acquired_on are placed after dated lots for FIFO.")
    return TenderOfferResult(
        selection_strategy=strategy,
        tender_price_gbp=price,
        tender_cap_shares=cap_shares,
        shares_sold=sold,
        lots_sold=tuple(sales),
        gross_proceeds_gbp=gross_total,
        fees_gbp=fees,
        income_tax_gbp=income_tax,
        employee_nic_gbp=employee_nic,
        net_capital_gain_gbp=net_gain,
        cgt_exempt_amount_used_gbp=exempt_used,
        cgt_gbp=cgt_due,
        total_tax_gbp=total_tax,
        net_cash_proceeds_gbp=net_cash,
        remaining_shares=remaining_shares,
        remaining_position_value_gbp=remaining_value,
        remaining_single_stock_weight=weight,
        notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# 4. Diversification glidepath
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GlidepathYear(_Serialisable):
    year: int
    opening_position_value_gbp: Decimal
    position_value_before_sale_gbp: Decimal
    diversified_value_before_sale_gbp: Decimal
    weight_before_sale: Decimal
    value_sold_gbp: Decimal
    shares_sold: Decimal | None
    realised_gain_gbp: Decimal
    tax_paid_gbp: Decimal
    net_proceeds_gbp: Decimal
    closing_position_value_gbp: Decimal
    closing_diversified_value_gbp: Decimal
    closing_single_stock_weight: Decimal
    share_price_gbp: Decimal | None


@dataclass(frozen=True)
class GlidepathResult(_Serialisable):
    target_max_single_stock_weight: Decimal
    starting_single_stock_weight: Decimal
    years_to_target: int | None
    target_reached: bool
    total_value_sold_gbp: Decimal
    total_tax_paid_gbp: Decimal
    years: tuple[GlidepathYear, ...]
    notes: tuple[str, ...] = field(default_factory=tuple)


def plan_diversification_glidepath(
    concentrated_position_value: object,
    other_liquid_portfolio_value: object,
    target_max_single_stock_weight: object,
    annual_liquidity_cap: object,
    *,
    annual_liquidity_cap_is_fraction: object = True,
    concentrated_growth_rate: object = ZERO,
    diversified_growth_rate: object = ZERO,
    cost_basis_fraction: object = ZERO,
    cgt_rate: object = DEFAULT_CGT_RATE,
    annual_cgt_exempt_amount: object = ZERO,
    share_price: object = None,
    max_years: object = 40,
) -> GlidepathResult:
    """Project yearly liquidity events that reduce single-stock concentration.

    Each year the concentrated position grows at concentrated_growth_rate and
    the diversified portfolio at diversified_growth_rate; a liquidity event
    then sells up to the annual cap (a fraction of the pre-sale concentrated
    position, or a GBP amount). cost_basis_fraction is the base cost as a
    fraction of the current position value; basis is allocated pro rata to the
    value sold. Net proceeds are added to the diversified portfolio.
    """
    position = _money(concentrated_position_value, "concentrated_position_value")
    diversified = _money(other_liquid_portfolio_value, "other_liquid_portfolio_value")
    target = _rate(target_max_single_stock_weight, "target_max_single_stock_weight")
    if target == ZERO:
        raise EquityCompInputError("target_max_single_stock_weight must be positive")
    cap_fraction = _bool(
        annual_liquidity_cap_is_fraction, "annual_liquidity_cap_is_fraction"
    )
    cap = (
        _rate(annual_liquidity_cap, "annual_liquidity_cap")
        if cap_fraction
        else _money(annual_liquidity_cap, "annual_liquidity_cap")
    )
    g_conc = _decimal(concentrated_growth_rate, "concentrated_growth_rate")
    g_div = _decimal(diversified_growth_rate, "diversified_growth_rate")
    if g_conc <= -ONE or g_div <= -ONE:
        raise EquityCompInputError("growth rates must be greater than -1")
    basis_fraction = _rate(cost_basis_fraction, "cost_basis_fraction")
    cgt = _rate(cgt_rate, "cgt_rate")
    exempt = _money(annual_cgt_exempt_amount, "annual_cgt_exempt_amount")
    price = (
        None
        if share_price is None
        else _money(share_price, "share_price", allow_zero=False)
    )
    horizon = _int(max_years, "max_years", minimum=1, maximum=100)

    def weight(c: Decimal, d: Decimal) -> Decimal:
        total = c + d
        return ZERO if total <= ZERO else c / total

    start_weight = weight(position, diversified)
    basis = position * basis_fraction
    shares = None if price is None else position / price
    rows: list[GlidepathYear] = []
    reached_year: int | None = 0 if start_weight <= target + Decimal("1e-8") else None
    total_sold = ZERO
    total_tax = ZERO

    if reached_year is None:
        for year in range(1, horizon + 1):
            opening = position
            position = position * (ONE + g_conc)
            diversified = diversified * (ONE + g_div)
            if price is not None:
                price = price * (ONE + g_conc)
            before_c, before_d = position, diversified
            w_before = weight(position, diversified)
            sold = ZERO
            tax = ZERO
            gain = ZERO
            sold_shares: Decimal | None = None if shares is None else ZERO
            if w_before > target and position > ZERO:
                limit = position * cap if cap_fraction else min(cap, position)
                gain_fraction = max(ZERO, ONE - basis / position)
                e = cgt * gain_fraction
                denom = ONE - target * e
                needed = (position * (ONE - target) - target * diversified) / denom
                sold = max(ZERO, min(limit, needed, position))
                basis_sold = basis * (sold / position)
                gain = max(ZERO, sold - basis_sold)
                taxable = max(ZERO, gain - exempt)
                tax = _penny(taxable * cgt)
                if exempt > ZERO and sold < limit:
                    # The exempt amount lowers tax, so slightly less needs to be
                    # sold. Re-solve with the exempt amount treated as a credit.
                    credit = min(exempt, gain) * cgt
                    total_before = position + diversified
                    adjusted = (position - target * (total_before + credit)) / denom
                    if ZERO <= adjusted < sold:
                        sold = adjusted
                        basis_sold = basis * (sold / position)
                        gain = max(ZERO, sold - basis_sold)
                        taxable = max(ZERO, gain - exempt)
                        tax = _penny(taxable * cgt)
                basis -= basis_sold
                position -= sold
                if price is not None and shares is not None and before_c != ZERO:
                    sold_shares = shares * (sold / before_c)
                    shares -= sold_shares
            net = sold - tax
            diversified += net
            rows.append(
                GlidepathYear(
                    year=year,
                    opening_position_value_gbp=_penny(opening),
                    position_value_before_sale_gbp=_penny(before_c),
                    diversified_value_before_sale_gbp=_penny(before_d),
                    weight_before_sale=w_before,
                    value_sold_gbp=_penny(sold),
                    shares_sold=sold_shares,
                    realised_gain_gbp=_penny(gain),
                    tax_paid_gbp=tax,
                    net_proceeds_gbp=_penny(net),
                    closing_position_value_gbp=_penny(position),
                    closing_diversified_value_gbp=_penny(diversified),
                    closing_single_stock_weight=weight(position, diversified),
                    share_price_gbp=price,
                )
            )
            total_sold += _penny(sold)
            total_tax += tax
            if weight(position, diversified) <= target + Decimal("1e-8"):
                reached_year = year
                break

    notes = [
        "Each year applies growth first, then one liquidity event.",
        "Tax is CGT on the realised gain above the annual exempt amount.",
    ]
    if reached_year is None:
        notes.append("Target concentration not reached within max_years.")
    return GlidepathResult(
        target_max_single_stock_weight=target,
        starting_single_stock_weight=start_weight,
        years_to_target=reached_year,
        target_reached=reached_year is not None,
        total_value_sold_gbp=total_sold,
        total_tax_paid_gbp=total_tax,
        years=tuple(rows),
        notes=tuple(notes),
    )


__all__: Sequence[str] = (
    "EquityCompInputError",
    "GlidepathResult",
    "GlidepathYear",
    "OptionExerciseResult",
    "RsuGrantResult",
    "RsuTranche",
    "TenderLot",
    "TenderLotSale",
    "TenderOfferResult",
    "model_option_exercise",
    "model_rsu_grant",
    "model_tender_offer",
    "plan_diversification_glidepath",
)
