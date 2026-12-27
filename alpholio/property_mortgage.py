"""UK property purchase, transaction tax, mortgage amortization and buy-vs-rent engine.

Standalone, pure standard library and strictly typed. Every monetary and rate
input is handled as :class:`decimal.Decimal`; float inputs are rejected so
binary rounding never enters a calculation. Results expose to_dict() and
serialise Decimal values as strings.

Covered rules
-------------
* England & Northern Ireland SDLT, residential rates in force from
  1 April 2025, including first-time buyer relief, the 5% higher rates for
  additional dwellings and the 2% non-UK resident surcharge.
* Scotland LBTT residential rates, first-time buyer relief (nil-rate band
  raised to £175,000) and the 8% Additional Dwelling Supplement.
* Wales LTT main residential rates and higher residential rates.

Mortgage schedules use the nominal monthly rate (annual rate / 12) and round
interest and contractual payments to the penny (ROUND_HALF_UP), as lenders do.

The buy-vs-rent comparator works in real (inflation-adjusted) terms with
annual compounding. Illustrations only; not tax, mortgage or investment advice.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Literal, cast

ZERO = Decimal(0)
ONE = Decimal(1)
PENNY = Decimal("0.01")
TWELVE = Decimal(12)

Jurisdiction = Literal["england", "northern_ireland", "scotland", "wales"]
RepaymentType = Literal["repayment", "interest_only"]

JURISDICTIONS: tuple[str, ...] = ("england", "northern_ireland", "scotland", "wales")
_JURISDICTION_ALIASES: dict[str, str] = {
    "england": "england",
    "northern_ireland": "northern_ireland",
    "northern ireland": "northern_ireland",
    "ni": "northern_ireland",
    "scotland": "scotland",
    "wales": "wales",
}

SURCHARGE_MIN_PRICE = Decimal(40000)
SDLT_FTB_MAX_PRICE = Decimal(500000)
SDLT_ADDITIONAL_SURCHARGE = Decimal("0.05")
SDLT_NON_RESIDENT_SURCHARGE = Decimal("0.02")
LBTT_ADS_RATE = Decimal("0.08")
LBTT_FTB_NIL_BAND = Decimal(175000)

# (upper threshold of the band, or None for the top band; rate)
Band = tuple[Decimal | None, Decimal]

SDLT_STANDARD: tuple[Band, ...] = (
    (Decimal(125000), Decimal("0")),
    (Decimal(250000), Decimal("0.02")),
    (Decimal(925000), Decimal("0.05")),
    (Decimal(1500000), Decimal("0.10")),
    (None, Decimal("0.12")),
)
SDLT_FIRST_TIME_BUYER: tuple[Band, ...] = (
    (Decimal(300000), Decimal("0")),
    (Decimal(500000), Decimal("0.05")),
)
LBTT_STANDARD: tuple[Band, ...] = (
    (Decimal(145000), Decimal("0")),
    (Decimal(250000), Decimal("0.02")),
    (Decimal(325000), Decimal("0.05")),
    (Decimal(750000), Decimal("0.10")),
    (None, Decimal("0.12")),
)
LBTT_FIRST_TIME_BUYER: tuple[Band, ...] = (
    (LBTT_FTB_NIL_BAND, Decimal("0")),
    (Decimal(250000), Decimal("0.02")),
    (Decimal(325000), Decimal("0.05")),
    (Decimal(750000), Decimal("0.10")),
    (None, Decimal("0.12")),
)
LTT_MAIN: tuple[Band, ...] = (
    (Decimal(225000), Decimal("0")),
    (Decimal(400000), Decimal("0.06")),
    (Decimal(750000), Decimal("0.075")),
    (Decimal(1500000), Decimal("0.10")),
    (None, Decimal("0.12")),
)
LTT_HIGHER: tuple[Band, ...] = (
    (Decimal(180000), Decimal("0.05")),
    (Decimal(250000), Decimal("0.085")),
    (Decimal(400000), Decimal("0.10")),
    (Decimal(750000), Decimal("0.125")),
    (Decimal(1500000), Decimal("0.15")),
    (None, Decimal("0.17")),
)

MAX_TERM_YEARS = 50
MAX_HORIZON_YEARS = 100


class PropertyInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise PropertyInputError(f"{name} must be a decimal number")
    if isinstance(value, float):
        raise PropertyInputError(
            f"{name} must not be a float; pass Decimal, int or str"
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise PropertyInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise PropertyInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise PropertyInputError(f"{name} must be finite")
    return result


def _money(value: object, name: str, *, allow_zero: bool = True) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO or (result == ZERO and not allow_zero):
        kind = "non-negative" if allow_zero else "positive"
        raise PropertyInputError(f"{name} must be {kind}")
    return result


def _rate(value: object, name: str, *, minimum: Decimal = Decimal(-1)) -> Decimal:
    """A rate expressed as a fraction (0.045 means 4.5%)."""
    result = _decimal(value, name)
    if minimum == ZERO:
        if result < ZERO:
            raise PropertyInputError(f"{name} must be non-negative")
    elif result <= minimum:
        raise PropertyInputError(f"{name} must be greater than {minimum}")
    if result > ONE:
        raise PropertyInputError(f"{name} must be a fraction no greater than 1 (100%)")
    return result


def _int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PropertyInputError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise PropertyInputError(f"{name} must be between {minimum} and {maximum}")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise PropertyInputError(f"{name} must be a bool")
    return value


def _penny(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_HALF_UP)


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        items = cast("list[object] | tuple[object, ...]", value)
        return [_jsonable(v) for v in items]
    return value


def _serialise(fields: Mapping[str, object]) -> dict[str, object]:
    return {k: _jsonable(v) for k, v in fields.items()}


# ---------------------------------------------------------------------------
# 1. Property transaction tax
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaxBandSlice:
    """Tax charged on one slice of the price."""

    lower_gbp: Decimal
    upper_gbp: Decimal | None
    rate: Decimal
    taxable_gbp: Decimal
    tax_gbp: Decimal

    def to_dict(self) -> dict[str, object]:
        return _serialise(
            {
                "lower_gbp": self.lower_gbp,
                "upper_gbp": self.upper_gbp,
                "rate": self.rate,
                "taxable_gbp": self.taxable_gbp,
                "tax_gbp": self.tax_gbp,
            }
        )


@dataclass(frozen=True)
class PropertyTaxResult:
    jurisdiction: str
    price_gbp: Decimal
    total_tax_gbp: Decimal
    effective_rate: Decimal
    band_breakdown: tuple[TaxBandSlice, ...]
    notes: tuple[str, ...]
    supplement_gbp: Decimal = ZERO

    def to_dict(self) -> dict[str, object]:
        return _serialise(
            {
                "jurisdiction": self.jurisdiction,
                "price_gbp": self.price_gbp,
                "total_tax_gbp": self.total_tax_gbp,
                "effective_rate": self.effective_rate,
                "band_breakdown": [b.to_dict() for b in self.band_breakdown],
                "supplement_gbp": self.supplement_gbp,
                "notes": list(self.notes),
            }
        )


def _slice_bands(
    price: Decimal, bands: tuple[Band, ...], surcharge: Decimal
) -> tuple[TaxBandSlice, ...]:
    slices: list[TaxBandSlice] = []
    lower = ZERO
    for upper, base_rate in bands:
        if price <= lower:
            break
        top = price if upper is None else min(price, upper)
        taxable = top - lower
        rate = base_rate + surcharge
        slices.append(TaxBandSlice(lower, upper, rate, taxable, taxable * rate))
        if upper is None:
            break
        lower = upper
    return tuple(slices)


def _normalise_jurisdiction(jurisdiction: object) -> str:
    if not isinstance(jurisdiction, str):
        raise PropertyInputError("jurisdiction must be a string")
    key = jurisdiction.strip().lower().replace("-", "_")
    nation = _JURISDICTION_ALIASES.get(key)
    if nation is None:
        raise PropertyInputError(
            f"jurisdiction must be one of {', '.join(JURISDICTIONS)}"
        )
    return nation


def calculate_property_tax(
    price_gbp: object,
    jurisdiction: str = "england",
    *,
    first_time_buyer: bool = False,
    additional_property: bool = False,
    non_uk_resident: bool = False,
) -> PropertyTaxResult:
    """Residential property transaction tax for a UK purchase.

    price_gbp is the chargeable consideration. Rates are the residential
    schedules described in the module docstring.
    """
    price = _money(price_gbp, "price_gbp")
    nation = _normalise_jurisdiction(jurisdiction)
    ftb = _bool(first_time_buyer, "first_time_buyer")
    additional = _bool(additional_property, "additional_property")
    non_resident = _bool(non_uk_resident, "non_uk_resident")
    notes: list[str] = []
    supplement = ZERO
    surcharge = ZERO

    with localcontext() as ctx:
        ctx.prec = 50
        if nation in ("england", "northern_ireland"):
            notes.append("SDLT residential rates from 1 April 2025.")
            bands = SDLT_STANDARD
            if ftb and additional:
                notes.append(
                    "First-time buyer relief is not available on an additional property."
                )
            elif ftb and price > SDLT_FTB_MAX_PRICE:
                notes.append(
                    "First-time buyer relief does not apply above £500,000; "
                    "standard rates apply in full."
                )
            elif ftb:
                bands = SDLT_FIRST_TIME_BUYER
                notes.append("First-time buyer relief applied.")
            if additional:
                if price >= SURCHARGE_MIN_PRICE:
                    surcharge += SDLT_ADDITIONAL_SURCHARGE
                    notes.append(
                        "Higher rates for additional dwellings: +5% on every band."
                    )
                else:
                    notes.append(
                        "Higher rates for additional dwellings do not apply below £40,000."
                    )
            if non_resident:
                if price >= SURCHARGE_MIN_PRICE:
                    surcharge += SDLT_NON_RESIDENT_SURCHARGE
                    notes.append("Non-UK resident surcharge: +2% on every band.")
                else:
                    notes.append(
                        "Non-UK resident surcharge does not apply below £40,000."
                    )
        elif nation == "scotland":
            notes.append("LBTT residential rates.")
            bands = LBTT_STANDARD
            if ftb and additional:
                notes.append(
                    "First-time buyer relief is not available when the Additional "
                    "Dwelling Supplement applies."
                )
            elif ftb:
                bands = LBTT_FIRST_TIME_BUYER
                notes.append("First-time buyer relief applied: nil-rate band £175,000.")
            if non_resident:
                notes.append("The non-UK resident surcharge applies only to SDLT.")
        else:
            notes.append("LTT residential rates.")
            bands = LTT_MAIN
            if additional:
                if price >= SURCHARGE_MIN_PRICE:
                    bands = LTT_HIGHER
                    notes.append("Higher residential rates applied.")
                else:
                    notes.append("Higher residential rates do not apply below £40,000.")
            if ftb:
                notes.append("Wales has no first-time buyer relief for LTT.")
            if non_resident:
                notes.append("The non-UK resident surcharge applies only to SDLT.")

        breakdown = _slice_bands(price, bands, surcharge)
        band_tax = sum((b.tax_gbp for b in breakdown), ZERO)

        if nation == "scotland" and additional:
            if price >= SURCHARGE_MIN_PRICE:
                supplement = price * LBTT_ADS_RATE
                notes.append("Additional Dwelling Supplement: 8% of the full price.")
            else:
                notes.append(
                    "Additional Dwelling Supplement does not apply below £40,000."
                )

        total = band_tax + supplement
        effective = total / price if price > ZERO else ZERO

    return PropertyTaxResult(
        jurisdiction=nation,
        price_gbp=price,
        total_tax_gbp=total,
        effective_rate=effective,
        band_breakdown=breakdown,
        notes=tuple(notes),
        supplement_gbp=supplement,
    )


# ---------------------------------------------------------------------------
# 2. Mortgage amortization and overpayments
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MortgageYearRow:
    year: int
    opening_balance: Decimal
    interest_paid: Decimal
    principal_paid: Decimal
    overpayment_paid: Decimal
    closing_balance: Decimal

    def to_dict(self) -> dict[str, object]:
        return _serialise(
            {
                "year": self.year,
                "opening_balance": self.opening_balance,
                "interest_paid": self.interest_paid,
                "principal_paid": self.principal_paid,
                "overpayment_paid": self.overpayment_paid,
                "closing_balance": self.closing_balance,
            }
        )


@dataclass(frozen=True)
class MortgageScheduleResult:
    principal_gbp: Decimal
    annual_interest_rate: Decimal
    term_years: int
    repayment_type: str
    monthly_payment_gbp: Decimal
    annual_summary: tuple[MortgageYearRow, ...]
    total_interest_paid: Decimal
    total_paid: Decimal
    months_to_payoff: int
    payoff_month: int | None
    remaining_balance_at_term: Decimal
    months_saved: int
    interest_saved: Decimal
    baseline_total_interest: Decimal
    fix_years: int | None
    balance_at_fix_end: Decimal | None
    monthly_balances: tuple[Decimal, ...]

    def balance_at_month(self, month: int) -> Decimal:
        """Balance after the given number of payments (0 returns the principal)."""
        if month <= 0:
            return self.principal_gbp
        if month >= len(self.monthly_balances):
            return (
                self.monthly_balances[-1]
                if self.monthly_balances
                else self.principal_gbp
            )
        return self.monthly_balances[month - 1]

    def to_dict(self) -> dict[str, object]:
        return _serialise(
            {
                "principal_gbp": self.principal_gbp,
                "annual_interest_rate": self.annual_interest_rate,
                "term_years": self.term_years,
                "repayment_type": self.repayment_type,
                "monthly_payment_gbp": self.monthly_payment_gbp,
                "annual_summary": [r.to_dict() for r in self.annual_summary],
                "total_interest_paid": self.total_interest_paid,
                "total_paid": self.total_paid,
                "months_to_payoff": self.months_to_payoff,
                "payoff_month": self.payoff_month,
                "remaining_balance_at_term": self.remaining_balance_at_term,
                "months_saved": self.months_saved,
                "interest_saved": self.interest_saved,
                "baseline_total_interest": self.baseline_total_interest,
                "fix_years": self.fix_years,
                "balance_at_fix_end": self.balance_at_fix_end,
                "monthly_balances": list(self.monthly_balances),
            }
        )


@dataclass(frozen=True)
class _Run:
    payment: Decimal
    rows: tuple[MortgageYearRow, ...]
    balances: tuple[Decimal, ...]
    total_interest: Decimal
    total_paid: Decimal
    payoff_month: int | None


def _monthly_payment(principal: Decimal, monthly_rate: Decimal, months: int) -> Decimal:
    if monthly_rate == ZERO:
        return _penny(principal / months)
    factor = (ONE + monthly_rate) ** months
    return _penny(principal * monthly_rate * factor / (factor - ONE))


def _simulate(
    principal: Decimal,
    monthly_rate: Decimal,
    months: int,
    interest_only: bool,
    monthly_overpayment: Decimal,
    lumps: Mapping[int, Decimal],
) -> _Run:
    if interest_only:
        payment = _penny(principal * monthly_rate)
    else:
        payment = _monthly_payment(principal, monthly_rate, months)

    balance = principal
    balances: list[Decimal] = []
    rows: list[MortgageYearRow] = []
    total_interest = ZERO
    total_paid = ZERO
    payoff_month: int | None = None

    year_open = balance
    y_interest = y_principal = y_over = ZERO

    for month in range(1, months + 1):
        interest = principal_part = over = ZERO
        if balance > ZERO:
            interest = _penny(balance * monthly_rate)
            due: Decimal
            if interest_only:
                due = interest
            else:
                due = payment
                principal_part = due - interest
                if principal_part < ZERO:
                    principal_part = ZERO
                if principal_part >= balance or month == months:
                    principal_part = balance
                    due = balance + interest
            balance -= principal_part
            extra = monthly_overpayment + lumps.get(month, ZERO)
            if extra > ZERO and balance > ZERO:
                over = min(extra, balance)
                balance -= over
            total_interest += interest
            total_paid += due + over
            if balance == ZERO and payoff_month is None:
                payoff_month = month
        balances.append(balance)
        y_interest += interest
        y_principal += principal_part
        y_over += over
        if month % 12 == 0:
            rows.append(
                MortgageYearRow(
                    month // 12, year_open, y_interest, y_principal, y_over, balance
                )
            )
            year_open = balance
            y_interest = y_principal = y_over = ZERO

    return _Run(
        payment=payment,
        rows=tuple(rows),
        balances=tuple(balances),
        total_interest=total_interest,
        total_paid=total_paid,
        payoff_month=payoff_month,
    )


def build_mortgage_schedule(
    principal_gbp: object,
    annual_interest_rate: object,
    term_years: object,
    repayment_type: str = "repayment",
    monthly_overpayment_gbp: object = 0,
    lump_sum_overpayments: Mapping[int, object] | None = None,
    fix_years: int | None = None,
) -> MortgageScheduleResult:
    """Monthly amortization with optional overpayments.

    Overpayments shorten the term; the contractual monthly payment is unchanged.
    lump_sum_overpayments maps a 1-based month index to an extra payment made
    after that month's contractual payment. fix_years reports the balance after
    that many years (the remortgage point).

    annual_interest_rate is a fraction: 0.045 means 4.5%.
    """
    principal = _money(principal_gbp, "principal_gbp", allow_zero=False)
    rate = _rate(annual_interest_rate, "annual_interest_rate", minimum=ZERO)
    term = _int(term_years, "term_years", minimum=1, maximum=MAX_TERM_YEARS)
    if repayment_type not in ("repayment", "interest_only"):
        raise PropertyInputError(
            "repayment_type must be 'repayment' or 'interest_only'"
        )
    monthly_over = _money(monthly_overpayment_gbp, "monthly_overpayment_gbp")
    months = term * 12
    lumps: dict[int, Decimal] = {}
    if lump_sum_overpayments is not None:
        if not isinstance(lump_sum_overpayments, Mapping):
            raise PropertyInputError("lump_sum_overpayments must be a mapping")
        lump_items = cast(Mapping[object, object], lump_sum_overpayments)
        for key, value in lump_items.items():
            index = _int(
                key, "lump_sum_overpayments month_index", minimum=1, maximum=months
            )
            lumps[index] = lumps.get(index, ZERO) + _money(
                value, f"lump_sum_overpayments[{index}]"
            )
    fix: int | None = None
    if fix_years is not None:
        fix = _int(fix_years, "fix_years", minimum=0, maximum=term)

    with localcontext() as ctx:
        ctx.prec = 50
        monthly_rate = rate / TWELVE
        interest_only = repayment_type == "interest_only"
        run = _simulate(
            principal, monthly_rate, months, interest_only, monthly_over, lumps
        )
        has_over = monthly_over > ZERO or any(v > ZERO for v in lumps.values())
        if has_over:
            base = _simulate(principal, monthly_rate, months, interest_only, ZERO, {})
        else:
            base = run

        actual_months = run.payoff_month if run.payoff_month is not None else months
        base_months = base.payoff_month if base.payoff_month is not None else months
        fix_balance: Decimal | None = None
        if fix is not None:
            fix_balance = principal if fix == 0 else run.balances[fix * 12 - 1]

    return MortgageScheduleResult(
        principal_gbp=principal,
        annual_interest_rate=rate,
        term_years=term,
        repayment_type=repayment_type,
        monthly_payment_gbp=run.payment,
        annual_summary=run.rows,
        total_interest_paid=run.total_interest,
        total_paid=run.total_paid,
        months_to_payoff=actual_months,
        payoff_month=run.payoff_month,
        remaining_balance_at_term=run.balances[-1],
        months_saved=base_months - actual_months,
        interest_saved=base.total_interest - run.total_interest,
        baseline_total_interest=base.total_interest,
        fix_years=fix,
        balance_at_fix_end=fix_balance,
        monthly_balances=run.balances,
    )


# ---------------------------------------------------------------------------
# 3. Buy vs rent and invest
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BuyVsRentYearRow:
    year: int
    home_value: Decimal
    mortgage_balance: Decimal
    selling_cost: Decimal
    buy_net_worth: Decimal
    rent_monthly: Decimal
    owner_outflow: Decimal
    cashflow_difference: Decimal
    portfolio_value: Decimal
    portfolio_cgt: Decimal
    rent_net_worth: Decimal
    advantage_buy: Decimal

    def to_dict(self) -> dict[str, object]:
        return _serialise(
            {
                "year": self.year,
                "home_value": self.home_value,
                "mortgage_balance": self.mortgage_balance,
                "selling_cost": self.selling_cost,
                "buy_net_worth": self.buy_net_worth,
                "rent_monthly": self.rent_monthly,
                "owner_outflow": self.owner_outflow,
                "cashflow_difference": self.cashflow_difference,
                "portfolio_value": self.portfolio_value,
                "portfolio_cgt": self.portfolio_cgt,
                "rent_net_worth": self.rent_net_worth,
                "advantage_buy": self.advantage_buy,
            }
        )


@dataclass(frozen=True)
class BuyVsRentResult:
    horizon_years: int
    upfront_cash_gbp: Decimal
    monthly_mortgage_payment_gbp: Decimal
    yearly: tuple[BuyVsRentYearRow, ...]
    breakeven_year: int | None
    terminal_buy_net_worth: Decimal
    terminal_rent_net_worth: Decimal
    net_advantage_gbp: Decimal
    preferred: str
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return _serialise(
            {
                "horizon_years": self.horizon_years,
                "upfront_cash_gbp": self.upfront_cash_gbp,
                "monthly_mortgage_payment_gbp": self.monthly_mortgage_payment_gbp,
                "yearly": [r.to_dict() for r in self.yearly],
                "breakeven_year": self.breakeven_year,
                "terminal_buy_net_worth": self.terminal_buy_net_worth,
                "terminal_rent_net_worth": self.terminal_rent_net_worth,
                "net_advantage_gbp": self.net_advantage_gbp,
                "preferred": self.preferred,
                "notes": list(self.notes),
            }
        )


def compare_buy_vs_rent(
    price_gbp: object,
    deposit_gbp: object,
    monthly_rent_gbp: object,
    annual_interest_rate: object,
    term_years: object,
    horizon_years: object,
    *,
    property_tax_gbp: object = 0,
    buying_fees_gbp: object = 0,
    annual_maintenance_pct: object = "0.01",
    annual_service_charge_gbp: object = 0,
    annual_home_growth_real: object = "0.01",
    annual_portfolio_return_real: object = "0.04",
    annual_rent_growth_real: object = 0,
    selling_fee_pct: object = "0.02",
    effective_cgt_rate: object = 0,
    repayment_type: str = "repayment",
    monthly_overpayment_gbp: object = 0,
) -> BuyVsRentResult:
    """Compare buying a main residence with renting and investing the difference.

    All growth and return rates are real (inflation-adjusted) annual fractions
    and compound annually. Cash flows within a year are summed and settled at
    the year end, after that year's portfolio return.

    The mortgage cost in a year is the interest, contractual principal and
    overpayments actually paid in that year, taken from
    build_mortgage_schedule, so it stops once the loan is repaid.

    Buy net worth at each year end is the home value after selling costs less
    the outstanding mortgage (a UK main residence is exempt from CGT under
    Private Residence Relief). Rent net worth is the portfolio funded by the
    upfront cash (deposit + property_tax + buying_fees) and each year's
    cash-flow difference (owner_outflow - rent), less CGT on positive gains
    at effective_cgt_rate (0 for an ISA).

    Maintenance in a year is annual_maintenance_pct of the home value at the
    start of that year.
    """
    price = _money(price_gbp, "price_gbp", allow_zero=False)
    deposit = _money(deposit_gbp, "deposit_gbp")
    if deposit > price:
        raise PropertyInputError("deposit_gbp must not exceed price_gbp")
    rent0 = _money(monthly_rent_gbp, "monthly_rent_gbp")
    horizon = _int(horizon_years, "horizon_years", minimum=1, maximum=MAX_HORIZON_YEARS)
    tax = _money(property_tax_gbp, "property_tax_gbp")
    fees = _money(buying_fees_gbp, "buying_fees_gbp")
    maintenance = _rate(annual_maintenance_pct, "annual_maintenance_pct", minimum=ZERO)
    service = _money(annual_service_charge_gbp, "annual_service_charge_gbp")
    home_growth = _rate(annual_home_growth_real, "annual_home_growth_real")
    port_return = _rate(annual_portfolio_return_real, "annual_portfolio_return_real")
    rent_growth = _rate(annual_rent_growth_real, "annual_rent_growth_real")
    selling = _rate(selling_fee_pct, "selling_fee_pct", minimum=ZERO)
    cgt = _rate(effective_cgt_rate, "effective_cgt_rate", minimum=ZERO)
    over = _money(monthly_overpayment_gbp, "monthly_overpayment_gbp")
    term = _int(term_years, "term_years", minimum=1, maximum=MAX_TERM_YEARS)
    rate = _rate(annual_interest_rate, "annual_interest_rate", minimum=ZERO)

    loan = price - deposit
    schedule: MortgageScheduleResult | None = None
    if loan > ZERO:
        schedule = build_mortgage_schedule(
            loan,
            rate,
            term,
            repayment_type=repayment_type,
            monthly_overpayment_gbp=over,
        )
    elif repayment_type not in ("repayment", "interest_only"):
        raise PropertyInputError(
            "repayment_type must be 'repayment' or 'interest_only'"
        )

    notes = (
        "Real terms: growth and returns are inflation-adjusted.",
        "Buy net worth assumes a sale at each year end, net of selling costs.",
        "Main residence gain assumed exempt under Private Residence Relief.",
    )

    rows: list[BuyVsRentYearRow] = []
    with localcontext() as ctx:
        ctx.prec = 50
        upfront = deposit + tax + fees
        portfolio = upfront
        contributed = upfront
        home = price
        rent = rent0
        breakeven: int | None = None

        for year in range(1, horizon + 1):
            mortgage_paid = ZERO
            balance = ZERO
            if schedule is not None:
                if year <= term:
                    row = schedule.annual_summary[year - 1]
                    mortgage_paid = (
                        row.interest_paid + row.principal_paid + row.overpayment_paid
                    )
                    balance = row.closing_balance
                else:
                    balance = schedule.remaining_balance_at_term
            maintenance_cost = maintenance * home
            owner_outflow = mortgage_paid + maintenance_cost + service
            difference = owner_outflow - rent * TWELVE

            portfolio = portfolio * (ONE + port_return) + difference
            contributed += difference

            home = home * (ONE + home_growth)
            sell_cost = home * selling
            buy_nw = home - sell_cost - balance

            gain = portfolio - contributed
            cgt_due = gain * cgt if gain > ZERO else ZERO
            rent_nw = portfolio - cgt_due
            advantage = buy_nw - rent_nw
            if breakeven is None and advantage >= ZERO:
                breakeven = year
            rows.append(
                BuyVsRentYearRow(
                    year=year,
                    home_value=home,
                    mortgage_balance=balance,
                    selling_cost=sell_cost,
                    buy_net_worth=buy_nw,
                    rent_monthly=rent,
                    owner_outflow=owner_outflow,
                    cashflow_difference=difference,
                    portfolio_value=portfolio,
                    portfolio_cgt=cgt_due,
                    rent_net_worth=rent_nw,
                    advantage_buy=advantage,
                )
            )
            rent = rent * (ONE + rent_growth)

        last = rows[-1]
        if last.advantage_buy > ZERO:
            preferred = "buy"
        elif last.advantage_buy < ZERO:
            preferred = "rent_and_invest"
        else:
            preferred = "equal"

    return BuyVsRentResult(
        horizon_years=horizon,
        upfront_cash_gbp=upfront,
        monthly_mortgage_payment_gbp=schedule.monthly_payment_gbp if schedule else ZERO,
        yearly=tuple(rows),
        breakeven_year=breakeven,
        terminal_buy_net_worth=last.buy_net_worth,
        terminal_rent_net_worth=last.rent_net_worth,
        net_advantage_gbp=last.advantage_buy,
        preferred=preferred,
        notes=notes,
    )
