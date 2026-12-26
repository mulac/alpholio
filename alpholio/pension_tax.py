"""UK income tax, National Insurance, pension allowance and wrapper comparison.

Standalone, pure standard library and strictly typed. Every monetary and rate
input is handled as decimal.Decimal; float inputs are rejected so binary
rounding never enters a calculation. Results are frozen dataclasses exposing
to_dict(), which serialises Decimal values as strings.

Covered rules
-------------
* Income tax for tax years 2025/26 and 2026/27, for the rest of the UK
  (England, Wales and Northern Ireland) and for Scotland. Personal Allowance
  12,570 pounds, tapered by 1 pound for every 2 pounds of adjusted net income
  above 100,000 pounds and fully withdrawn at 125,140 pounds.
* Class 1 employee NIC (8% between the 12,570 pound Primary Threshold and the
  50,270 pound Upper Earnings Limit, 2% above) and employer NIC (15% above the
  5,000 pound Secondary Threshold). NIC thresholds are annualised.
* Pension Annual Allowance (60,000 pounds), the tapered Annual Allowance
  (threshold income above 200,000 and adjusted income above 260,000 pounds,
  10,000 pound floor), three-year carry-forward, salary sacrifice versus
  relief-at-source / net-pay contributions, and the Personal Allowance
  taper ("60% trap") contribution optimiser.
* SIPP vs ISA vs GIA comparison of a gross pre-tax amount over a horizon,
  including the 25% tax-free lump sum capped by the 268,275 pound Lump Sum
  Allowance, dividend tax drag and exit CGT.

Simplifications: non-savings, non-dividend income only for income tax; no
Marriage Allowance, Blind Person's Allowance or other reliefs; the Money
Purchase Annual Allowance and the 2029 salary-sacrifice NIC cap are not
modelled. Illustrations only; not tax or investment advice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import cast

ZERO = Decimal(0)
ONE = Decimal(1)
PENNY = Decimal("0.01")
RATE_PLACES = Decimal("0.000001")

TAX_YEARS: tuple[str, ...] = ("2025/26", "2026/27")
REGIONS: tuple[str, ...] = ("rUK", "scotland")
CONTRIBUTION_METHODS: tuple[str, ...] = (
    "salary_sacrifice",
    "relief_at_source",
    "net_pay",
)

PERSONAL_ALLOWANCE = Decimal(12570)
PA_TAPER_START = Decimal(100000)
PA_TAPER_END = Decimal(125140)
BASIC_RATE_LIMIT = Decimal(37700)  # taxable income
ADDITIONAL_RATE_THRESHOLD = Decimal(125140)  # taxable income

NIC_PRIMARY_THRESHOLD = Decimal(12570)
NIC_UPPER_EARNINGS_LIMIT = Decimal(50270)
NIC_SECONDARY_THRESHOLD = Decimal(5000)
NIC_EMPLOYEE_MAIN_RATE = Decimal("0.08")
NIC_EMPLOYEE_UPPER_RATE = Decimal("0.02")
NIC_EMPLOYER_RATE = Decimal("0.15")

ANNUAL_ALLOWANCE = Decimal(60000)
AA_THRESHOLD_INCOME_LIMIT = Decimal(200000)
AA_ADJUSTED_INCOME_LIMIT = Decimal(260000)
AA_MINIMUM = Decimal(10000)
CARRY_FORWARD_YEARS = 3
RELIEF_AT_SOURCE_BASIC_RATE = Decimal("0.20")
MINIMUM_RELIEVABLE_CONTRIBUTION = Decimal(3600)

LUMP_SUM_ALLOWANCE = Decimal(268275)
TAX_FREE_LUMP_SUM_FRACTION = Decimal("0.25")
CGT_ANNUAL_EXEMPT = Decimal(3000)
DIVIDEND_ALLOWANCE = Decimal(500)
ISA_ALLOWANCE = Decimal(20000)

# (upper limit of taxable income, or None for the top band; rate, name)
Band = tuple[Decimal | None, Decimal, str]

RUK_BANDS: tuple[Band, ...] = (
    (BASIC_RATE_LIMIT, Decimal("0.20"), "basic"),
    (ADDITIONAL_RATE_THRESHOLD, Decimal("0.40"), "higher"),
    (None, Decimal("0.45"), "additional"),
)

# Scottish bands as cumulative taxable-income limits (published gross
# thresholds less the standard 12,570 pound Personal Allowance).
SCOTTISH_BANDS: dict[str, tuple[Band, ...]] = {
    "2025/26": (
        (Decimal(2827), Decimal("0.19"), "starter"),
        (Decimal(14921), Decimal("0.20"), "basic"),
        (Decimal(31092), Decimal("0.21"), "intermediate"),
        (Decimal(62430), Decimal("0.42"), "higher"),
        (ADDITIONAL_RATE_THRESHOLD, Decimal("0.45"), "advanced"),
        (None, Decimal("0.48"), "top"),
    ),
    "2026/27": (
        (Decimal(3967), Decimal("0.19"), "starter"),
        (Decimal(16956), Decimal("0.20"), "basic"),
        (Decimal(31092), Decimal("0.21"), "intermediate"),
        (Decimal(62430), Decimal("0.42"), "higher"),
        (ADDITIONAL_RATE_THRESHOLD, Decimal("0.45"), "advanced"),
        (None, Decimal("0.48"), "top"),
    ),
}

# Dividends are taxed at UK-wide rates for Scottish taxpayers too.
DIVIDEND_RATES: dict[str, dict[str, Decimal]] = {
    "2025/26": {
        "basic": Decimal("0.0875"),
        "higher": Decimal("0.3375"),
        "additional": Decimal("0.3935"),
    },
    "2026/27": {
        "basic": Decimal("0.1075"),
        "higher": Decimal("0.3575"),
        "additional": Decimal("0.3935"),
    },
}
CGT_RATES: dict[str, Decimal] = {
    "basic": Decimal("0.18"),
    "higher": Decimal("0.24"),
    "additional": Decimal("0.24"),
}

_REGION_ALIASES = {
    "ruk": "rUK",
    "england": "rUK",
    "wales": "rUK",
    "northern_ireland": "rUK",
    "northern ireland": "rUK",
    "ni": "rUK",
    "scotland": "scotland",
}


class PensionTaxInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise PensionTaxInputError(f"{name} must be a decimal number")
    if isinstance(value, float):
        raise PensionTaxInputError(
            f"{name} must not be a float; pass Decimal, int or str"
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise PensionTaxInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise PensionTaxInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise PensionTaxInputError(f"{name} must be finite")
    return result


def _money(value: object, name: str, *, allow_zero: bool = True) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO or (result == ZERO and not allow_zero):
        kind = "non-negative" if allow_zero else "positive"
        raise PensionTaxInputError(f"{name} must be {kind}")
    return result


def _fraction(
    value: object,
    name: str,
    *,
    allow_negative: bool = False,
) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO and not allow_negative:
        raise PensionTaxInputError(f"{name} must be non-negative")
    if result <= Decimal(-1):
        raise PensionTaxInputError(f"{name} must be greater than -1")
    if result > ONE:
        raise PensionTaxInputError(f"{name} must be a fraction no greater than 1")
    return result


def _int(value: object, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PensionTaxInputError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise PensionTaxInputError(f"{name} must be between {minimum} and {maximum}")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise PensionTaxInputError(f"{name} must be a bool")
    return value


def _tax_year(value: object) -> str:
    key = str(value).strip() if value is not None else ""
    if key not in TAX_YEARS:
        raise PensionTaxInputError(
            f"tax_year must be one of {', '.join(TAX_YEARS)}; got {value!r}"
        )
    return key


def _region(value: object) -> str:
    key = str(value).strip().lower() if value is not None else ""
    if key not in _REGION_ALIASES:
        raise PensionTaxInputError(f"region must be 'rUK' or 'scotland'; got {value!r}")
    return _REGION_ALIASES[key]


def _method(value: object) -> str:
    key = str(value).strip().lower() if value is not None else ""
    if key not in CONTRIBUTION_METHODS:
        raise PensionTaxInputError(
            "method must be salary_sacrifice, relief_at_source or net_pay; "
            f"got {value!r}"
        )
    return key


def _penny(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_HALF_UP)


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator == ZERO:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        return (numerator / denominator).quantize(RATE_PLACES, ROUND_HALF_UP)


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        items = cast("list[object] | tuple[object, ...]", value)
        return [_jsonable(v) for v in items]
    return value


class _Result:
    def to_dict(self) -> dict[str, object]:
        payload = _jsonable(self)
        return cast(dict[str, object], payload)


# ---------------------------------------------------------------------------
# 1. Income tax and NIC
# ---------------------------------------------------------------------------


def personal_allowance(adjusted_net_income: object) -> Decimal:
    """Personal Allowance after the 1-for-2 taper above 100,000 pounds."""
    ani = _money(adjusted_net_income, "adjusted_net_income")
    if ani <= PA_TAPER_START:
        return PERSONAL_ALLOWANCE
    reduction = (ani - PA_TAPER_START) / 2
    return max(ZERO, PERSONAL_ALLOWANCE - reduction)


def _bands_for(tax_year: str, region: str, extension: Decimal) -> tuple[Band, ...]:
    """Bands on taxable income, with the basic-rate band extended by relief at
    source gross contributions (and Gift Aid)."""
    if region == "rUK":
        source = RUK_BANDS
        extend_from = 0
    else:
        source = SCOTTISH_BANDS[tax_year]
        extend_from = 1  # bands above the Scottish basic rate band shift up
    bands: list[Band] = []
    for index, (upper, rate, name) in enumerate(source):
        if upper is not None and index >= extend_from:
            upper = upper + extension
        bands.append((upper, rate, name))
    return tuple(bands)


@dataclass(frozen=True)
class TaxBandSlice(_Result):
    """Income tax charged within one band (limits are taxable income)."""

    band: str
    rate: Decimal
    lower_gbp: Decimal
    upper_gbp: Decimal | None
    taxable_gbp: Decimal
    tax_gbp: Decimal


def _slice_bands(taxable: Decimal, bands: tuple[Band, ...]) -> tuple[TaxBandSlice, ...]:
    slices: list[TaxBandSlice] = []
    lower = ZERO
    for upper, rate, name in bands:
        if taxable <= lower:
            break
        top = taxable if upper is None else min(taxable, upper)
        amount = top - lower
        if amount > ZERO:
            slices.append(
                TaxBandSlice(
                    band=name,
                    rate=rate,
                    lower_gbp=lower,
                    upper_gbp=upper,
                    taxable_gbp=amount,
                    tax_gbp=amount * rate,
                )
            )
        lower = top if upper is None else upper
    return tuple(slices)


def _employee_nic_exact(earnings: Decimal) -> Decimal:
    main = max(ZERO, min(earnings, NIC_UPPER_EARNINGS_LIMIT) - NIC_PRIMARY_THRESHOLD)
    upper = max(ZERO, earnings - NIC_UPPER_EARNINGS_LIMIT)
    return main * NIC_EMPLOYEE_MAIN_RATE + upper * NIC_EMPLOYEE_UPPER_RATE


def _employer_nic(earnings: Decimal) -> Decimal:
    return _penny(max(ZERO, earnings - NIC_SECONDARY_THRESHOLD) * NIC_EMPLOYER_RATE)


def _income_tax_core(
    gross: Decimal,
    ani: Decimal,
    extension: Decimal,
    tax_year: str,
    region: str,
) -> tuple[Decimal, Decimal, tuple[TaxBandSlice, ...], Decimal]:
    allowance = personal_allowance(ani)
    taxable = max(ZERO, gross - allowance)
    slices = _slice_bands(taxable, _bands_for(tax_year, region, extension))
    exact = sum((s.tax_gbp for s in slices), ZERO)
    return allowance, taxable, slices, exact


@dataclass(frozen=True)
class IncomeTaxResult(_Result):
    tax_year: str
    region: str
    gross_income_gbp: Decimal
    adjusted_net_income_gbp: Decimal
    personal_allowance_gbp: Decimal
    taxable_income_gbp: Decimal
    basic_rate_band_extension_gbp: Decimal
    band_breakdown: tuple[TaxBandSlice, ...]
    income_tax_gbp: Decimal
    employee_nic_gbp: Decimal
    employer_nic_gbp: Decimal
    net_take_home_gbp: Decimal
    total_deductions_gbp: Decimal
    effective_tax_rate: Decimal | None
    marginal_income_tax_rate: Decimal
    marginal_employee_nic_rate: Decimal
    marginal_combined_rate: Decimal
    notes: tuple[str, ...]


def _marginal_rates(
    gross: Decimal,
    ani: Decimal,
    nic_base: Decimal,
    extension: Decimal,
    tax_year: str,
    region: str,
) -> tuple[Decimal, Decimal]:
    step = ONE
    base = _income_tax_core(gross, ani, extension, tax_year, region)[3]
    nxt = _income_tax_core(gross + step, ani + step, extension, tax_year, region)[3]
    nic_delta = _employee_nic_exact(nic_base + step) - _employee_nic_exact(nic_base)
    with localcontext() as ctx:
        ctx.prec = 28
        tax_rate = ((nxt - base) / step).quantize(RATE_PLACES, ROUND_HALF_UP)
        nic_rate = (nic_delta / step).quantize(RATE_PLACES, ROUND_HALF_UP)
    return tax_rate, nic_rate


def calculate_uk_income_tax(
    gross_income: object,
    tax_year: object = "2026/27",
    region: object = "rUK",
    *,
    adjusted_net_income: object = None,
    relief_at_source_gross: object = 0,
    nic_earnings: object = None,
) -> IncomeTaxResult:
    """Income tax and Class 1 NIC on non-savings, non-dividend income.

    gross_income is income subject to income tax (after any salary sacrifice
    or net-pay pension deduction). adjusted_net_income defaults to gross
    income less relief_at_source_gross. Relief-at-source gross contributions
    extend the basic-rate band. nic_earnings defaults to gross_income; pass
    the pre-deduction salary for net-pay arrangements, where NIC remains due
    on the pension deduction.
    """
    year = _tax_year(tax_year)
    reg = _region(region)
    gross = _money(gross_income, "gross_income")
    ras = _money(relief_at_source_gross, "relief_at_source_gross")
    if adjusted_net_income is None:
        ani = max(ZERO, gross - ras)
    else:
        ani = _money(adjusted_net_income, "adjusted_net_income")
    nic_base = gross if nic_earnings is None else _money(nic_earnings, "nic_earnings")

    allowance, taxable, slices, exact = _income_tax_core(gross, ani, ras, year, reg)
    rounded_slices = tuple(
        TaxBandSlice(
            band=s.band,
            rate=s.rate,
            lower_gbp=s.lower_gbp,
            upper_gbp=s.upper_gbp,
            taxable_gbp=s.taxable_gbp,
            tax_gbp=_penny(s.tax_gbp),
        )
        for s in slices
    )
    income_tax = _penny(exact)
    employee_nic = _penny(_employee_nic_exact(nic_base))
    employer_nic = _employer_nic(nic_base)
    take_home = gross - income_tax - employee_nic
    deductions = income_tax + employee_nic
    tax_rate, nic_rate = _marginal_rates(gross, ani, nic_base, ras, year, reg)

    notes: list[str] = []
    if PA_TAPER_START < ani < PA_TAPER_END:
        notes.append(
            "Adjusted net income is between 100,000 and 125,140 pounds, so the "
            "Personal Allowance is tapered and the marginal income tax rate is "
            "1.5 times the headline rate."
        )
    if ras > ZERO:
        notes.append(
            "Relief-at-source contributions extend the basic-rate band by the "
            "gross contribution."
        )
    return IncomeTaxResult(
        tax_year=year,
        region=reg,
        gross_income_gbp=gross,
        adjusted_net_income_gbp=ani,
        personal_allowance_gbp=allowance,
        taxable_income_gbp=taxable,
        basic_rate_band_extension_gbp=ras,
        band_breakdown=rounded_slices,
        income_tax_gbp=income_tax,
        employee_nic_gbp=employee_nic,
        employer_nic_gbp=employer_nic,
        net_take_home_gbp=take_home,
        total_deductions_gbp=deductions,
        effective_tax_rate=_ratio(deductions, gross),
        marginal_income_tax_rate=tax_rate,
        marginal_employee_nic_rate=nic_rate,
        marginal_combined_rate=tax_rate + nic_rate,
        notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# 2. Pension contributions by method
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContributionMethodResult(_Result):
    method: str
    gross_contribution_gbp: Decimal
    employee_net_payment_gbp: Decimal
    income_tax_saving_gbp: Decimal
    employee_nic_saving_gbp: Decimal
    employer_nic_saving_gbp: Decimal
    employer_nic_passed_through_gbp: Decimal
    pension_pot_added_gbp: Decimal
    net_cost_gbp: Decimal
    effective_relief_rate: Decimal | None
    pot_per_pound_of_net_cost: Decimal | None
    notes: tuple[str, ...]


def _contribution_method(
    gross_income: Decimal,
    contribution: Decimal,
    method: str,
    pass_through: Decimal,
    tax_year: str,
    region: str,
    ani: Decimal | None = None,
) -> ContributionMethodResult:
    base = calculate_uk_income_tax(
        gross_income, tax_year, region, adjusted_net_income=ani
    )
    notes: list[str] = []
    er_saving = ZERO
    passed = ZERO
    if method == "salary_sacrifice":
        after_ani = None if ani is None else max(ZERO, ani - contribution)
        after = calculate_uk_income_tax(
            gross_income - contribution,
            tax_year,
            region,
            adjusted_net_income=after_ani,
        )
        tax_saving = base.income_tax_gbp - after.income_tax_gbp
        ee_saving = base.employee_nic_gbp - after.employee_nic_gbp
        er_saving = base.employer_nic_gbp - after.employer_nic_gbp
        passed = _penny(er_saving * pass_through)
        net_payment = contribution - tax_saving - ee_saving
        notes.append(
            "Salary sacrifice reduces salary, saving income tax and employee NIC."
        )
    elif method == "relief_at_source":
        # ANI falls by the gross contribution; the basic-rate band is extended.
        after_ani = max(ZERO, (gross_income if ani is None else ani) - contribution)
        after = calculate_uk_income_tax(
            gross_income,
            tax_year,
            region,
            adjusted_net_income=after_ani,
            relief_at_source_gross=contribution,
        )
        tax_saving = base.income_tax_gbp - after.income_tax_gbp
        ee_saving = ZERO
        net_payment = _penny(contribution * (ONE - RELIEF_AT_SOURCE_BASIC_RATE))
        notes.append(
            "Relief at source: the member pays 80% and the provider claims 20% "
            "basic-rate relief; further higher-rate relief is reclaimed from HMRC."
        )
    else:
        after_ani = None if ani is None else max(ZERO, ani - contribution)
        after = calculate_uk_income_tax(
            gross_income - contribution,
            tax_year,
            region,
            adjusted_net_income=after_ani,
            nic_earnings=gross_income,
        )
        tax_saving = base.income_tax_gbp - after.income_tax_gbp
        ee_saving = ZERO
        net_payment = contribution - tax_saving
        notes.append(
            "Net pay: the contribution is deducted before income tax but NIC is "
            "still due on it."
        )
    net_cost = net_payment - tax_saving if method == "relief_at_source" else net_payment
    if method != "salary_sacrifice" and pass_through > ZERO:
        notes.append(
            "Employer NIC pass-through applies only to salary sacrifice; ignored "
            f"for {method}."
        )
    pot = contribution + passed
    return ContributionMethodResult(
        method=method,
        gross_contribution_gbp=contribution,
        employee_net_payment_gbp=net_payment,
        income_tax_saving_gbp=tax_saving,
        employee_nic_saving_gbp=ee_saving,
        employer_nic_saving_gbp=er_saving,
        employer_nic_passed_through_gbp=passed,
        pension_pot_added_gbp=pot,
        net_cost_gbp=net_cost,
        effective_relief_rate=_ratio(pot - net_cost, pot),
        pot_per_pound_of_net_cost=_ratio(pot, net_cost),
        notes=tuple(notes),
    )


@dataclass(frozen=True)
class ContributionComparisonResult(_Result):
    tax_year: str
    region: str
    gross_income_gbp: Decimal
    gross_contribution_gbp: Decimal
    employer_nic_pass_through: Decimal
    methods: tuple[ContributionMethodResult, ...]
    best_method: str
    notes: tuple[str, ...]


def compare_contribution_methods(
    gross_income: object,
    gross_contribution: object,
    tax_year: object = "2026/27",
    region: object = "rUK",
    *,
    employer_nic_pass_through: object = 0,
) -> ContributionComparisonResult:
    """Compare salary sacrifice, relief at source and net pay for one gross
    pension contribution. employer_nic_pass_through is the fraction of the
    employer NIC saved by salary sacrifice that the employer adds to the pension.
    """
    year = _tax_year(tax_year)
    reg = _region(region)
    income = _money(gross_income, "gross_income")
    contribution = _money(gross_contribution, "gross_contribution")
    if contribution > income:
        raise PensionTaxInputError("gross_contribution cannot exceed gross_income")
    passthrough = _fraction(employer_nic_pass_through, "employer_nic_pass_through")
    results = tuple(
        _contribution_method(income, contribution, m, passthrough, year, reg)
        for m in CONTRIBUTION_METHODS
    )
    best = max(results, key=lambda r: r.pension_pot_added_gbp - r.net_cost_gbp)
    return ContributionComparisonResult(
        tax_year=year,
        region=reg,
        gross_income_gbp=income,
        gross_contribution_gbp=contribution,
        employer_nic_pass_through=passthrough,
        methods=results,
        best_method=best.method,
        notes=(
            (
                "Personal contributions receive tax relief only up to 100% of "
                "relevant UK earnings (minimum 3,600 pounds gross)."
            ),
        ),
    )


# ---------------------------------------------------------------------------
# 3. Annual allowance, taper and carry-forward
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CarryForwardYear(_Result):
    tax_year: str
    unused_allowance_gbp: Decimal
    scheme_member: bool
    eligible_gbp: Decimal
    used_gbp: Decimal


@dataclass(frozen=True)
class PensionAllowanceResult(_Result):
    tax_year: str
    threshold_income_gbp: Decimal
    adjusted_income_gbp: Decimal
    tapered: bool
    taper_reduction_gbp: Decimal
    annual_allowance_gbp: Decimal
    carry_forward_available_gbp: Decimal
    total_available_allowance_gbp: Decimal
    pension_input_gbp: Decimal
    current_year_used_gbp: Decimal
    carry_forward_used_gbp: Decimal
    carry_forward_years: tuple[CarryForwardYear, ...]
    excess_over_allowance_gbp: Decimal
    unused_current_year_gbp: Decimal
    relevant_uk_earnings_gbp: Decimal | None
    tax_relieved_personal_limit_gbp: Decimal | None
    notes: tuple[str, ...]


def tapered_annual_allowance(
    threshold_income: object, adjusted_income: object
) -> tuple[Decimal, Decimal, bool]:
    """Return (annual allowance, taper reduction, tapered flag)."""
    threshold = _money(threshold_income, "threshold_income")
    adjusted = _money(adjusted_income, "adjusted_income")
    if threshold > AA_THRESHOLD_INCOME_LIMIT and adjusted > AA_ADJUSTED_INCOME_LIMIT:
        reduction = ((adjusted - AA_ADJUSTED_INCOME_LIMIT) / 2).quantize(
            ONE, rounding=ROUND_DOWN
        )
        allowance = max(AA_MINIMUM, ANNUAL_ALLOWANCE - reduction)
        return allowance, ANNUAL_ALLOWANCE - allowance, True
    return ANNUAL_ALLOWANCE, ZERO, False


def _prior_year(item: object, index: int) -> tuple[str, Decimal, bool]:
    label = f"prior_years[{index}]"
    if isinstance(item, Mapping):
        mapping = cast(Mapping[str, object], item)
        year = str(mapping.get("tax_year", f"prior-{index + 1}"))
        unused = mapping.get("unused_allowance", mapping.get("unused_allowance_gbp"))
        member = mapping.get("scheme_member", True)
    elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
        seq = list(cast(Sequence[object], item))
        if len(seq) not in (2, 3):
            raise PensionTaxInputError(
                f"{label} must be (tax_year, unused_allowance[, scheme_member])"
            )
        year = str(seq[0])
        unused = seq[1]
        member = seq[2] if len(seq) == 3 else True
    else:
        raise PensionTaxInputError(f"{label} must be a mapping or tuple")
    return (
        year,
        _money(unused, f"{label}.unused_allowance"),
        _bool(member, f"{label}.scheme_member"),
    )


def calculate_pension_allowance(
    threshold_income: object,
    adjusted_income: object,
    pension_input: object = 0,
    tax_year: object = "2026/27",
    *,
    prior_years: Sequence[object] = (),
    relevant_uk_earnings: object = None,
) -> PensionAllowanceResult:
    """Annual Allowance after taper, plus three-year carry-forward.

    prior_years lists up to three earlier years, oldest first. Each item is a
    mapping with tax_year, unused_allowance and optional scheme_member
    (default True), or a tuple (tax_year, unused_allowance[, scheme_member]).
    The current year's allowance is used first, then carry-forward from the
    oldest eligible year.
    """
    year = _tax_year(tax_year)
    threshold = _money(threshold_income, "threshold_income")
    adjusted = _money(adjusted_income, "adjusted_income")
    pension = _money(pension_input, "pension_input")
    if isinstance(prior_years, (str, bytes)) or not isinstance(prior_years, Sequence):
        raise PensionTaxInputError("prior_years must be a sequence")
    if len(prior_years) > CARRY_FORWARD_YEARS:
        raise PensionTaxInputError("prior_years can include at most three tax years")
    allowance, reduction, tapered = tapered_annual_allowance(threshold, adjusted)

    parsed = [_prior_year(item, i) for i, item in enumerate(prior_years)]
    current_used = min(pension, allowance)
    remaining = pension - current_used
    years: list[CarryForwardYear] = []
    cf_available = ZERO
    cf_used = ZERO
    for label, unused, member in parsed:
        eligible = unused if member else ZERO
        used = min(remaining, eligible)
        remaining -= used
        cf_available += eligible
        cf_used += used
        years.append(
            CarryForwardYear(
                tax_year=label,
                unused_allowance_gbp=unused,
                scheme_member=member,
                eligible_gbp=eligible,
                used_gbp=used,
            )
        )
    excess = remaining
    notes: list[str] = []
    if tapered:
        notes.append(
            "Annual Allowance tapered by 1 pound for every 2 pounds of adjusted "
            "income above 260,000 pounds, to a minimum of 10,000 pounds."
        )
    if any(not member for _, _, member in parsed):
        notes.append(
            "Carry-forward is unavailable for years in which the member was not "
            "in a UK registered pension scheme."
        )
    earnings_limit: Decimal | None = None
    earnings: Decimal | None = None
    if relevant_uk_earnings is not None:
        earnings = _money(relevant_uk_earnings, "relevant_uk_earnings")
        earnings_limit = max(earnings, MINIMUM_RELIEVABLE_CONTRIBUTION)
        notes.append(
            "Personal contributions attract tax relief only up to the higher of "
            "relevant UK earnings and 3,600 pounds gross; carry-forward does not "
            "raise this relief limit. Employer contributions are not limited by "
            "earnings but count towards the Annual Allowance."
        )
    if excess > ZERO:
        notes.append(
            "Pension input exceeds the available allowance; the excess may "
            "incur an Annual Allowance charge at the member's marginal rate."
        )
    return PensionAllowanceResult(
        tax_year=year,
        threshold_income_gbp=threshold,
        adjusted_income_gbp=adjusted,
        tapered=tapered,
        taper_reduction_gbp=reduction,
        annual_allowance_gbp=allowance,
        carry_forward_available_gbp=cf_available,
        total_available_allowance_gbp=allowance + cf_available,
        pension_input_gbp=pension,
        current_year_used_gbp=current_used,
        carry_forward_used_gbp=cf_used,
        carry_forward_years=tuple(years),
        excess_over_allowance_gbp=excess,
        unused_current_year_gbp=allowance - current_used,
        relevant_uk_earnings_gbp=earnings,
        tax_relieved_personal_limit_gbp=earnings_limit,
        notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# 4. Personal Allowance taper optimiser
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaperTrapResult(_Result):
    tax_year: str
    region: str
    method: str
    gross_income_gbp: Decimal
    adjusted_net_income_gbp: Decimal
    target_adjusted_net_income_gbp: Decimal
    gross_contribution_needed_gbp: Decimal
    in_taper_zone: bool
    contribution: ContributionMethodResult | None
    income_tax_before_gbp: Decimal
    income_tax_after_gbp: Decimal
    marginal_income_tax_rate_before: Decimal
    notes: tuple[str, ...]


def optimize_pa_taper_contribution(
    gross_income: object,
    tax_year: object = "2026/27",
    region: object = "rUK",
    *,
    adjusted_net_income: object = None,
    method: object = "salary_sacrifice",
    employer_nic_pass_through: object = 0,
) -> TaperTrapResult:
    """Gross pension contribution that brings adjusted net income to 100,000.

    A gross pension contribution reduces adjusted net income pound for pound
    under salary sacrifice, net pay and relief at source.
    """
    year = _tax_year(tax_year)
    reg = _region(region)
    income = _money(gross_income, "gross_income")
    ani = (
        income
        if adjusted_net_income is None
        else _money(adjusted_net_income, "adjusted_net_income")
    )
    chosen = _method(method)
    passthrough = _fraction(employer_nic_pass_through, "employer_nic_pass_through")
    needed = max(ZERO, ani - PA_TAPER_START)
    if needed > income:
        raise PensionTaxInputError(
            "contribution needed exceeds gross_income; check adjusted_net_income"
        )
    before = calculate_uk_income_tax(income, year, reg, adjusted_net_income=ani)
    notes: list[str] = []
    contribution: ContributionMethodResult | None = None
    tax_after = before.income_tax_gbp
    if needed == ZERO:
        notes.append("Adjusted net income is already at or below 100,000 pounds.")
    else:
        contribution = _contribution_method(
            income, needed, chosen, passthrough, year, reg, ani=ani
        )
        tax_after = before.income_tax_gbp - contribution.income_tax_saving_gbp
        if ani > PA_TAPER_END:
            notes.append(
                "Adjusted net income is above 125,140 pounds; only the slice "
                "between 125,140 and 100,000 pounds restores the Personal "
                "Allowance."
            )
        notes.append(
            "The contribution brings adjusted net income down to 100,000 pounds "
            "and restores the full Personal Allowance."
        )
    return TaperTrapResult(
        tax_year=year,
        region=reg,
        method=chosen,
        gross_income_gbp=income,
        adjusted_net_income_gbp=ani,
        target_adjusted_net_income_gbp=PA_TAPER_START,
        gross_contribution_needed_gbp=needed,
        in_taper_zone=PA_TAPER_START < ani <= PA_TAPER_END,
        contribution=contribution,
        income_tax_before_gbp=before.income_tax_gbp,
        income_tax_after_gbp=tax_after,
        marginal_income_tax_rate_before=before.marginal_income_tax_rate,
        notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# 5. SIPP vs ISA vs GIA
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WrapperResult(_Result):
    wrapper: str
    initial_investment_gbp: Decimal
    net_out_of_pocket_gbp: Decimal
    gross_terminal_gbp: Decimal
    tax_on_exit_gbp: Decimal
    terminal_net_gbp: Decimal
    multiplier_on_net_cost: Decimal | None
    rank: int
    details: dict[str, object]


@dataclass(frozen=True)
class WrapperComparisonResult(_Result):
    tax_year: str
    region: str
    gross_amount_gbp: Decimal
    gross_income_gbp: Decimal
    years: int
    annual_return: Decimal
    dividend_yield: Decimal
    sipp_method: str
    wrappers: tuple[WrapperResult, ...]
    ranking: tuple[str, ...]
    recommended: str
    notes: tuple[str, ...]


def _grow_gia(
    principal: Decimal,
    years: int,
    total_return: Decimal,
    dividend_yield: Decimal,
    dividend_rate: Decimal,
) -> tuple[Decimal, Decimal]:
    capital_rate = total_return - dividend_yield
    value = principal
    tax_paid = ZERO
    with localcontext() as ctx:
        ctx.prec = 28
        for _ in range(years):
            dividends = value * dividend_yield
            div_tax = _penny(max(ZERO, dividends - DIVIDEND_ALLOWANCE) * dividend_rate)
            tax_paid += div_tax
            value = value * (ONE + capital_rate) + dividends - div_tax
    return value, tax_paid


def _dividend_band(income: Decimal) -> str:
    if income > ADDITIONAL_RATE_THRESHOLD:
        return "additional"
    if income > NIC_UPPER_EARNINGS_LIMIT:
        return "higher"
    return "basic"


def compare_tax_wrappers(
    gross_amount: object,
    gross_income: object,
    years: object,
    annual_return: object,
    tax_year: object = "2026/27",
    region: object = "rUK",
    *,
    sipp_method: object = "salary_sacrifice",
    employer_nic_pass_through: object = 0,
    dividend_yield: object = 0,
    retirement_income: object = None,
    retirement_marginal_rate: object = None,
) -> WrapperComparisonResult:
    """Compare investing a gross pre-tax amount via SIPP, ISA or GIA.

    gross_income is current employment income including gross_amount. The ISA
    and GIA are funded from the net pay of gross_amount. The SIPP receives
    gross_amount (plus any employer NIC passed through under salary
    sacrifice). Growth compounds annually at annual_return. In the GIA the
    dividend_yield portion is taxed yearly above the 500 pound dividend
    allowance, and the gain above the 3,000 pound annual exempt amount is
    charged CGT on exit. The SIPP is drawn with a 25% tax-free lump sum capped
    at the 268,275 pound Lump Sum Allowance; the rest is taxed at the
    retirement marginal income tax rate.
    """
    year = _tax_year(tax_year)
    reg = _region(region)
    amount = _money(gross_amount, "gross_amount", allow_zero=False)
    income = _money(gross_income, "gross_income")
    if amount > income:
        raise PensionTaxInputError("gross_amount cannot exceed gross_income")
    horizon = _int(years, "years", minimum=0, maximum=100)
    growth = _fraction(annual_return, "annual_return", allow_negative=True)
    div_yield = _fraction(dividend_yield, "dividend_yield")
    if div_yield > max(growth, ZERO):
        raise PensionTaxInputError("dividend_yield cannot exceed annual_return")
    method = _method(sipp_method)
    passthrough = _fraction(employer_nic_pass_through, "employer_nic_pass_through")

    if retirement_marginal_rate is not None:
        retirement_rate = _fraction(
            retirement_marginal_rate, "retirement_marginal_rate"
        )
        retirement_source = "supplied"
    elif retirement_income is not None:
        ret_income = _money(retirement_income, "retirement_income")
        retirement_rate = calculate_uk_income_tax(
            ret_income, year, reg
        ).marginal_income_tax_rate
        retirement_source = "derived from retirement_income"
    else:
        retirement_rate = Decimal("0.20")
        retirement_source = "default basic rate"

    current = calculate_uk_income_tax(income, year, reg)
    reduced = calculate_uk_income_tax(income - amount, year, reg)
    net_pay = current.net_take_home_gbp - reduced.net_take_home_gbp

    sipp = _contribution_method(income, amount, method, passthrough, year, reg)
    with localcontext() as ctx:
        ctx.prec = 28
        factor = (ONE + growth) ** horizon

    sipp_gross = _penny(sipp.pension_pot_added_gbp * factor)
    tax_free = min(_penny(sipp_gross * TAX_FREE_LUMP_SUM_FRACTION), LUMP_SUM_ALLOWANCE)
    sipp_taxable = sipp_gross - tax_free
    sipp_exit_tax = _penny(sipp_taxable * retirement_rate)
    sipp_net = sipp_gross - sipp_exit_tax

    isa_initial = net_pay
    isa_net = _penny(isa_initial * factor)

    band = _dividend_band(income)
    div_rate = DIVIDEND_RATES[year][band]
    gia_grown, div_tax_paid = _grow_gia(net_pay, horizon, growth, div_yield, div_rate)
    gia_gross = _penny(gia_grown)
    gain = max(ZERO, gia_gross - net_pay)
    cgt_rate = CGT_RATES[band]
    cgt = _penny(max(ZERO, gain - CGT_ANNUAL_EXEMPT) * cgt_rate)
    gia_net = gia_gross - cgt

    rows: list[
        tuple[str, Decimal, Decimal, Decimal, Decimal, Decimal, dict[str, object]]
    ] = [
        (
            "SIPP",
            sipp.pension_pot_added_gbp,
            sipp.net_cost_gbp,
            sipp_gross,
            sipp_exit_tax,
            sipp_net,
            {
                "method": method,
                "tax_free_lump_sum_gbp": tax_free,
                "taxable_drawdown_gbp": sipp_taxable,
                "retirement_marginal_rate": retirement_rate,
                "retirement_rate_source": retirement_source,
                "employer_nic_passed_through_gbp": (
                    sipp.employer_nic_passed_through_gbp
                ),
            },
        ),
        (
            "ISA",
            isa_initial,
            isa_initial,
            isa_net,
            ZERO,
            isa_net,
            {"isa_allowance_gbp": ISA_ALLOWANCE},
        ),
        (
            "GIA",
            net_pay,
            net_pay,
            gia_gross,
            cgt,
            gia_net,
            {
                "tax_band": band,
                "dividend_tax_rate": div_rate,
                "dividend_tax_paid_gbp": div_tax_paid,
                "cgt_rate": cgt_rate,
                "cgt_annual_exempt_gbp": CGT_ANNUAL_EXEMPT,
            },
        ),
    ]
    order = sorted(range(len(rows)), key=lambda i: rows[i][5], reverse=True)
    ranks = {idx: pos + 1 for pos, idx in enumerate(order)}
    wrappers = tuple(
        WrapperResult(
            wrapper=row[0],
            initial_investment_gbp=row[1],
            net_out_of_pocket_gbp=row[2],
            gross_terminal_gbp=row[3],
            tax_on_exit_gbp=row[4],
            terminal_net_gbp=row[5],
            multiplier_on_net_cost=_ratio(row[5], row[2]),
            rank=ranks[i],
            details=row[6],
        )
        for i, row in enumerate(rows)
    )
    ranking = tuple(rows[i][0] for i in order)
    notes = [
        "SIPP money is locked until minimum pension age; ISA and GIA are accessible.",
        "ISA subscriptions are limited to 20,000 pounds per tax year.",
        (
            "The GIA model assumes one disposal at the end, using a single year's "
            "3,000 pound annual exempt amount, and taxes dividends above 500 pounds "
            "each year."
        ),
        "Ranking is by terminal net-after-tax wealth only.",
    ]
    if isa_initial > ISA_ALLOWANCE:
        notes.append(
            "The ISA amount exceeds the 20,000 pound annual ISA allowance; the "
            "excess would have to be spread across tax years or held elsewhere."
        )
    return WrapperComparisonResult(
        tax_year=year,
        region=reg,
        gross_amount_gbp=amount,
        gross_income_gbp=income,
        years=horizon,
        annual_return=growth,
        dividend_yield=div_yield,
        sipp_method=method,
        wrappers=wrappers,
        ranking=ranking,
        recommended=ranking[0],
        notes=tuple(notes),
    )
