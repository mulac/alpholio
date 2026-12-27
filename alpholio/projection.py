"""Deterministic real-GBP wealth projection and ISA versus GIA tax-drag illustration."""

from decimal import Decimal, localcontext

from alpholio.database import number
from alpholio.inputs import parse_finite_decimal
from alpholio.uk_tax import (
    CGT_ANNUAL_EXEMPT,
    DEFAULT_TAX_BAND,
    DEFAULT_TAX_YEAR,
    DIVIDEND_ALLOWANCE,
    ISA_ALLOWANCE,
    cgt_rate as hmrc_cgt_rate,
    dividend_rate as hmrc_dividend_rate,
    parse_tax_band,
    serialise_schedule,
    tax_drag_assumption,
)

ZERO = Decimal(0)
ONE = Decimal(1)
TWELVE = Decimal(12)
DEFAULT_HORIZON = 20
MIN_HORIZON = 5
MAX_HORIZON = 30
MAX_TARGET_YEARS = 80
CGT_RATE = Decimal("0.24")
CGT_ALLOWANCE = CGT_ANNUAL_EXEMPT
BANDS = (
    ("conservative", Decimal("0.03")),
    ("base", Decimal("0.05")),
    ("optimistic", Decimal("0.07")),
)
DEFAULT_TARGET = Decimal("1000000")


def _dec(value, default=ZERO, *, name="value"):
    if value in (None, ""):
        value = default if isinstance(default, Decimal) else Decimal(str(default))
    return parse_finite_decimal(value, name=name)


def parse_rate(value, default):
    """Accept 0.05 or 5 as a 5% annual real return."""
    if value in (None, ""):
        rate = _dec(default)
    else:
        rate = _dec(value, name="Expected real annual return")
        if rate > 1:
            rate = rate / Decimal(100)
    if rate <= Decimal("-0.999"):
        raise ValueError("Expected real annual return is too low")
    if rate > Decimal("0.25"):
        raise ValueError("Expected real annual return is too high")
    return rate


def parse_horizon(value, default=DEFAULT_HORIZON):
    if value in (None, ""):
        years = int(default)
    else:
        try:
            years = int(value)
        except (TypeError, ValueError):
            raise ValueError("Horizon must be a whole number of years") from None
    if years < MIN_HORIZON or years > MAX_HORIZON:
        raise ValueError("Horizon must be between 5 and 30 years")
    return years


def parse_money(value, *, name, allow_zero=True):
    amount = _dec(0 if value in (None, "") else value, name=name)
    if amount < 0 or (not allow_zero and amount <= 0):
        raise ValueError(f"{name} must be zero or more" if allow_zero else f"{name} must be positive")
    return amount


def monthly_rate(annual_rate):
    rate = _dec(annual_rate)
    with localcontext() as ctx:
        ctx.prec = 48
        return (ONE + rate) ** (ONE / TWELVE) - 1


def _compound_month(value, monthly, month_rate):
    return value * (ONE + month_rate) + monthly


def single_path(*, start=0, monthly=0, annual_rate=Decimal("0.06"), target=None,
                max_years=MAX_TARGET_YEARS):
    """Legacy single-rate path used by the original milestone planner."""
    start = parse_money(start, name="Starting portfolio")
    monthly = parse_money(monthly, name="Monthly contribution")
    rate = parse_rate(annual_rate, Decimal("0.06"))
    target_value = None if target in (None, "") else parse_money(target, name="Target milestone",
                                                                allow_zero=False)
    months_cap = int(max_years) * 12
    curve = [dict(month=0, year=0, value=number(start))]
    reached_month = 0 if target_value is not None and start >= target_value else None
    with localcontext() as ctx:
        ctx.prec = 48
        month_rate = monthly_rate(rate)
        value = start
        for month in range(1, months_cap + 1):
            value = _compound_month(value, monthly, month_rate)
            hit = target_value is not None and reached_month is None and value >= target_value
            if month % 12 == 0 or hit:
                curve.append(dict(month=month, year=number(Decimal(month) / TWELVE),
                                  value=number(value)))
            if hit:
                reached_month = month
                if month % 12 and curve[-1]["month"] != month:
                    curve.append(dict(month=month, year=number(Decimal(month) / TWELVE),
                                      value=number(value)))
                break
        if target_value is None or reached_month is None:
            years = None
            months = None
        else:
            months = reached_month
            years = number(Decimal(reached_month) / TWELVE)
    return dict(
        start=number(start),
        monthly=number(monthly),
        annual_rate=number(rate),
        target=None if target_value is None else number(target_value),
        months=months,
        years=years,
        terminal=curve[-1]["value"],
        curve=curve,
        real_terms=True,
        currency="GBP",
    )


def time_to_target(*, start, monthly, annual_rate, target, max_years=MAX_TARGET_YEARS):
    path = single_path(start=start, monthly=monthly, annual_rate=annual_rate,
                       target=target, max_years=max_years)
    return dict(months=path["months"], years=path["years"], reached=path["years"] is not None)


def horizon_path(*, start, monthly, annual_rate, years):
    """Year-by-year real GBP path for a fixed horizon. Does not stop at a target."""
    start = parse_money(start, name="Starting portfolio")
    monthly = parse_money(monthly, name="Monthly contribution")
    rate = parse_rate(annual_rate, Decimal("0.05"))
    years = int(years)
    yearly = [dict(year=0, value=number(start), contributions=number(start),
                   growth=number(ZERO))]
    with localcontext() as ctx:
        ctx.prec = 48
        month_rate = monthly_rate(rate)
        value = start
        contributed = start
        for month in range(1, years * 12 + 1):
            value = _compound_month(value, monthly, month_rate)
            contributed += monthly
            if month % 12 == 0:
                year = month // 12
                yearly.append(dict(
                    year=year,
                    value=number(value),
                    contributions=number(contributed),
                    growth=number(value - contributed),
                ))
    terminal = Decimal(yearly[-1]["value"])
    total_contributions = start + monthly * TWELVE * Decimal(years)
    return dict(
        annual_rate=number(rate),
        years=years,
        terminal=number(terminal),
        starting_value=number(start),
        contributions_added=number(monthly * TWELVE * Decimal(years)),
        total_contributions=number(total_contributions),
        compounding_growth=number(terminal - total_contributions),
        yearly=yearly,
    )


def _tax_gia(start_value, grown, contribution, *, cgt_rate=CGT_RATE):
    """Apply the selected CGT rate on realised gains above the £3,000 annual allowance."""
    gain = grown - start_value - contribution
    taxable = gain - CGT_ALLOWANCE
    tax = taxable * cgt_rate if taxable > 0 else ZERO
    return grown - tax, tax, gain


def isa_vs_gia(*, start=0, monthly=0, annual_rate=Decimal("0.05"), years=DEFAULT_HORIZON,
               tax_band=DEFAULT_TAX_BAND, tax_year=DEFAULT_TAX_YEAR):
    """Illustrate filling the £20,000 ISA allowance versus holding new money in a GIA.

    Starting value compounds with no extra CGT in both paths so the comparison
    isolates future contributions. Each year the first £20,000 of new money can
    enter the ISA. GIA gains are treated as realised annually and taxed at the
    selected UK tax-band CGT rate above the £3,000 capital-gains allowance.
    """
    start = parse_money(start, name="Starting portfolio")
    monthly = parse_money(monthly, name="Monthly contribution")
    rate = parse_rate(annual_rate, Decimal("0.05"))
    years = int(years)
    band = parse_tax_band(tax_band)
    applied_cgt = hmrc_cgt_rate(band, tax_year=tax_year)
    applied_dividend = hmrc_dividend_rate(band, tax_year=tax_year)
    annual_contribution = monthly * TWELVE
    isa_slice = annual_contribution if annual_contribution < ISA_ALLOWANCE else ISA_ALLOWANCE
    gia_slice = annual_contribution - isa_slice
    monthly_isa = isa_slice / TWELVE
    monthly_gia = gia_slice / TWELVE
    with localcontext() as ctx:
        ctx.prec = 48
        month_rate = monthly_rate(rate)
        held_isa = start
        isa = ZERO
        gia = ZERO
        held_gia = start
        gia_only = ZERO
        isa_tax = ZERO
        gia_tax = ZERO
        yearly = []
        for year in range(1, years + 1):
            gia_open = gia
            gia_only_open = gia_only
            for _ in range(12):
                held_isa = _compound_month(held_isa, ZERO, month_rate)
                isa = _compound_month(isa, monthly_isa, month_rate)
                gia = _compound_month(gia, monthly_gia, month_rate)
                held_gia = _compound_month(held_gia, ZERO, month_rate)
                gia_only = _compound_month(gia_only, monthly, month_rate)
            gia, tax, _gain = _tax_gia(gia_open, gia, gia_slice, cgt_rate=applied_cgt)
            isa_tax += tax
            gia_only, tax_only, _gain_only = _tax_gia(
                gia_only_open, gia_only, annual_contribution, cgt_rate=applied_cgt)
            gia_tax += tax_only
            fill_total = held_isa + isa + gia
            gia_total = held_gia + gia_only
            yearly.append(dict(
                year=year,
                isa_fill=number(fill_total),
                all_gia=number(gia_total),
                advantage=number(fill_total - gia_total),
                isa_path_tax=number(isa_tax),
                gia_path_tax=number(gia_tax),
            ))
        fill_terminal = held_isa + isa + gia
        gia_terminal = held_gia + gia_only
    return dict(
        annual_rate=number(rate),
        years=years,
        isa_allowance=number(ISA_ALLOWANCE),
        cgt_rate=number(applied_cgt),
        cgt_allowance=number(CGT_ALLOWANCE),
        dividend_allowance=number(DIVIDEND_ALLOWANCE),
        dividend_rate=number(applied_dividend),
        tax_band=band,
        tax_year=tax_year,
        tax_schedule=serialise_schedule(tax_year),
        annual_contribution=number(annual_contribution),
        isa_contribution=number(isa_slice),
        gia_overflow=number(gia_slice),
        isa_fill_terminal=number(fill_terminal),
        all_gia_terminal=number(gia_terminal),
        isa_advantage=number(fill_terminal - gia_terminal),
        isa_path_tax=number(isa_tax),
        gia_path_tax=number(gia_tax),
        tax_saved=number(gia_tax - isa_tax),
        yearly=yearly,
        assumption=tax_drag_assumption(band, tax_year=tax_year),
        currency="GBP",
        real_terms=True,
    )


def project_bands(*, start=0, monthly=0, horizon=DEFAULT_HORIZON, target=DEFAULT_TARGET,
                  conservative=None, base=None, optimistic=None,
                  tax_band=DEFAULT_TAX_BAND, tax_year=DEFAULT_TAX_YEAR):
    """Project Conservative / Base / Optimistic real-GBP bands."""
    start = parse_money(start, name="Starting portfolio")
    monthly = parse_money(monthly, name="Monthly contribution")
    years = parse_horizon(horizon)
    target_value = None if target in (None, "") else parse_money(
        target, name="Target milestone", allow_zero=False)
    rates = dict(
        conservative=parse_rate(conservative, BANDS[0][1]),
        base=parse_rate(base, BANDS[1][1]),
        optimistic=parse_rate(optimistic, BANDS[2][1]),
    )
    bands = {}
    yearly = []
    for name, _default in BANDS:
        path = horizon_path(start=start, monthly=monthly, annual_rate=rates[name], years=years)
        reach = (time_to_target(start=start, monthly=monthly, annual_rate=rates[name],
                                target=target_value)
                 if target_value is not None else dict(months=None, years=None, reached=False))
        bands[name] = dict(
            name=name,
            annual_rate=path["annual_rate"],
            terminal=path["terminal"],
            total_contributions=path["total_contributions"],
            contributions_added=path["contributions_added"],
            compounding_growth=path["compounding_growth"],
            years_to_target=reach["years"],
            months_to_target=reach["months"],
            reached=reach["reached"],
            yearly=path["yearly"],
        )
    for index in range(years + 1):
        yearly.append(dict(
            year=index,
            conservative=bands["conservative"]["yearly"][index]["value"],
            base=bands["base"]["yearly"][index]["value"],
            optimistic=bands["optimistic"]["yearly"][index]["value"],
            contributions=bands["base"]["yearly"][index]["contributions"],
        ))
    tax = isa_vs_gia(start=start, monthly=monthly, annual_rate=rates["base"], years=years,
                     tax_band=tax_band, tax_year=tax_year)
    return dict(
        start=number(start),
        monthly=number(monthly),
        horizon=years,
        target=None if target_value is None else number(target_value),
        bands=bands,
        yearly=yearly,
        tax_drag=tax,
        tax_band=parse_tax_band(tax_band),
        tax_year=tax_year,
        real_terms=True,
        currency="GBP",
        unit="today's GBP",
    )


def projection_summary(*, start=0, monthly=0, horizon=DEFAULT_HORIZON, target=DEFAULT_TARGET,
                       conservative=None, base=None, optimistic=None, rate=None,
                       tax_band=DEFAULT_TAX_BAND, tax_year=DEFAULT_TAX_YEAR):
    """Full projection payload, with legacy single-path fields for older clients."""
    payload = project_bands(
        start=start, monthly=monthly, horizon=horizon, target=target,
        conservative=conservative, base=base, optimistic=optimistic,
        tax_band=tax_band, tax_year=tax_year,
    )
    selected_rate = parse_rate(rate, payload["bands"]["base"]["annual_rate"]) if rate not in (
        None, "") else Decimal(payload["bands"]["base"]["annual_rate"])
    legacy = single_path(start=start, monthly=monthly, annual_rate=selected_rate, target=target)
    payload.update(
        annual_rate=legacy["annual_rate"],
        months=legacy["months"],
        years=legacy["years"],
        terminal=legacy["terminal"],
        curve=legacy["curve"],
    )
    return payload
