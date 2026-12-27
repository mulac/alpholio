"""Verified UK HMRC tax-year schedules for ISA, CGT and dividend illustrations.

Sources: Autumn Budget 30 October 2024 CGT rate change, and the April 2026
dividend tax rise announced for 2026/27. Figures are for Self Assessment
illustrations, not personal tax advice.
"""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

ISA_ALLOWANCE = Decimal("20000")
CGT_ANNUAL_EXEMPT = Decimal("3000")
DIVIDEND_ALLOWANCE = Decimal("500")
DEFAULT_TAX_BAND = "higher"
DEFAULT_TAX_YEAR = "2026/27"
TAX_BANDS = ("basic", "higher", "additional")
CGT_CHANGE_2024 = date(2024, 10, 30)

# Rates are stored as decimals so 18% is Decimal("0.18").
SCHEDULES = {
    "2024/25": dict(
        tax_year="2024/25",
        start="2024-04-06",
        end="2025-04-05",
        isa_allowance=ISA_ALLOWANCE,
        cgt_annual_exempt=CGT_ANNUAL_EXEMPT,
        dividend_allowance=DIVIDEND_ALLOWANCE,
        cgt_rates=dict(
            basic=Decimal("0.18"),
            higher=Decimal("0.24"),
            additional=Decimal("0.24"),
        ),
        cgt_rate_periods=(
            dict(
                start="2024-04-06",
                end="2024-10-29",
                basic=Decimal("0.10"),
                higher=Decimal("0.20"),
                additional=Decimal("0.20"),
                note="Rates in force until 29 October 2024.",
            ),
            dict(
                start="2024-10-30",
                end="2025-04-05",
                basic=Decimal("0.18"),
                higher=Decimal("0.24"),
                additional=Decimal("0.24"),
                note="Autumn Budget rates from 30 October 2024.",
            ),
        ),
        dividend_rates=dict(
            basic=Decimal("0.0875"),
            higher=Decimal("0.3375"),
            additional=Decimal("0.3935"),
        ),
        notes=(
            "CGT annual exempt amount £3,000. Dividend allowance £500. "
            "CGT rates rose on 30 October 2024 from 10%/20% to 18%/24%."
        ),
    ),
    "2025/26": dict(
        tax_year="2025/26",
        start="2025-04-06",
        end="2026-04-05",
        isa_allowance=ISA_ALLOWANCE,
        cgt_annual_exempt=CGT_ANNUAL_EXEMPT,
        dividend_allowance=DIVIDEND_ALLOWANCE,
        cgt_rates=dict(
            basic=Decimal("0.18"),
            higher=Decimal("0.24"),
            additional=Decimal("0.24"),
        ),
        dividend_rates=dict(
            basic=Decimal("0.0875"),
            higher=Decimal("0.3375"),
            additional=Decimal("0.3935"),
        ),
        notes="CGT 18%/24%. Dividend tax 8.75%/33.75%/39.35%.",
    ),
    "2026/27": dict(
        tax_year="2026/27",
        start="2026-04-06",
        end="2027-04-05",
        isa_allowance=ISA_ALLOWANCE,
        cgt_annual_exempt=CGT_ANNUAL_EXEMPT,
        dividend_allowance=DIVIDEND_ALLOWANCE,
        cgt_rates=dict(
            basic=Decimal("0.18"),
            higher=Decimal("0.24"),
            additional=Decimal("0.24"),
        ),
        dividend_rates=dict(
            basic=Decimal("0.1075"),
            higher=Decimal("0.3575"),
            additional=Decimal("0.3935"),
        ),
        notes=(
            "ISA allowance £20,000. CGT annual exempt amount £3,000. "
            "CGT 18% basic / 24% higher and additional. Dividend allowance £500. "
            "Dividend tax from April 2026: 10.75% / 35.75% / 39.35%."
        ),
    ),
}


# Annual exempt amount for individuals, keyed by the calendar year in which
# the tax year starts (6 April).
ANNUAL_EXEMPT_AMOUNTS: dict[int, Decimal] = {
    2020: Decimal("12300"),
    2021: Decimal("12300"),
    2022: Decimal("12300"),
    2023: Decimal("6000"),
}


# Dividend allowance, keyed by tax-year start.
DIVIDEND_ALLOWANCES: dict[int, Decimal] = {
    2016: Decimal("5000"),
    2017: Decimal("5000"),
    2018: Decimal("2000"),
    2019: Decimal("2000"),
    2020: Decimal("2000"),
    2021: Decimal("2000"),
    2022: Decimal("2000"),
    2023: Decimal("1000"),
}


PERSONAL_SAVINGS_ALLOWANCE: dict[str, Decimal] = {
    "basic": Decimal("1000"),
    "higher": Decimal("500"),
    "additional": Decimal("0"),
}


LONDON = ZoneInfo("Europe/London")


def uk_date(value: date | datetime | str) -> date:
    """Preserve civil dates. Interpret naive clock times as UK local time."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value.strip())
    if isinstance(value, datetime):
        return value.astimezone(LONDON).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    raise ValueError(f"Expected a date or an ISO timestamp, got {value!r}")


def tax_year_start(value: date | datetime | str) -> int:
    day = uk_date(value)
    return day.year if (day.month, day.day) >= (4, 6) else day.year - 1


def year_label(start: int) -> str:
    return f"{start}/{(start + 1) % 100:02d}"


def tax_year_label(value: date | datetime | str) -> str:
    return year_label(tax_year_start(value))


def annual_exempt_amount(start: int) -> Decimal:
    if start < 2024:
        return ANNUAL_EXEMPT_AMOUNTS[start]
    return schedule_for(year_label(start))["cgt_annual_exempt"]


def dividend_allowance(start: int) -> Decimal:
    if start < 2024:
        return DIVIDEND_ALLOWANCES[start]
    return schedule_for(year_label(start))["dividend_allowance"]


def parse_tax_band(value, default=DEFAULT_TAX_BAND):
    if value in (None, ""):
        band = default
    else:
        band = str(value).strip().lower()
    if band not in TAX_BANDS:
        raise ValueError("UK tax band must be basic, higher or additional")
    return band


def schedule_for(tax_year=DEFAULT_TAX_YEAR):
    key = str(tax_year or DEFAULT_TAX_YEAR)
    if key not in SCHEDULES:
        raise ValueError(f"No verified HMRC schedule for tax year {key}")
    return SCHEDULES[key]


def cgt_rate(tax_band=DEFAULT_TAX_BAND, *, tax_year=DEFAULT_TAX_YEAR, on=None):
    """CGT rate for a band. 2024/25 uses the post-30 October 2024 rates unless
    ``on`` is a date before the Autumn Budget change."""
    band = parse_tax_band(tax_band)
    schedule = schedule_for(tax_year)
    if tax_year == "2024/25" and on is not None:
        day = uk_date(on)
        period = schedule["cgt_rate_periods"][0 if day < CGT_CHANGE_2024 else 1]
        return period[band]
    return schedule["cgt_rates"][band]


def dividend_rate(tax_band=DEFAULT_TAX_BAND, *, tax_year=DEFAULT_TAX_YEAR):
    band = parse_tax_band(tax_band)
    return schedule_for(tax_year)["dividend_rates"][band]


def _rate_text(value):
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def serialise_schedule(tax_year=DEFAULT_TAX_YEAR):
    """JSON-safe schedule for API metadata."""
    schedule = schedule_for(tax_year)
    payload = dict(
        tax_year=schedule["tax_year"],
        start=schedule["start"],
        end=schedule["end"],
        isa_allowance=_rate_text(schedule["isa_allowance"]),
        cgt_annual_exempt=_rate_text(schedule["cgt_annual_exempt"]),
        dividend_allowance=_rate_text(schedule["dividend_allowance"]),
        cgt_rates={band: _rate_text(rate) for band, rate in schedule["cgt_rates"].items()},
        dividend_rates={band: _rate_text(rate) for band, rate in schedule["dividend_rates"].items()},
        notes=schedule["notes"],
        source="HMRC",
        verified=True,
    )
    periods = schedule.get("cgt_rate_periods")
    if periods:
        payload["cgt_rate_periods"] = [
            dict(
                start=period["start"],
                end=period["end"],
                basic=_rate_text(period["basic"]),
                higher=_rate_text(period["higher"]),
                additional=_rate_text(period["additional"]),
                note=period["note"],
            )
            for period in periods
        ]
    return payload


def serialise_schedules(years=None):
    wanted = tuple(years) if years else tuple(SCHEDULES)
    return {year: serialise_schedule(year) for year in wanted if year in SCHEDULES}


def tax_drag_assumption(tax_band=DEFAULT_TAX_BAND, *, tax_year=DEFAULT_TAX_YEAR):
    band = parse_tax_band(tax_band)
    rate = cgt_rate(band, tax_year=tax_year)
    pct = (rate * Decimal(100)).quantize(Decimal("0.01"))
    pct_text = format(pct, "f").rstrip("0").rstrip(".")
    band_label = band.capitalize()
    return (
        f"ISA gains are tax-free. GIA gains are treated as realised each year and "
        f"taxed at {pct_text}% ({band_label} rate, {tax_year}) above the £3,000 "
        f"allowance. Starting value compounds with no extra CGT so the illustration "
        f"isolates filling the £20,000 ISA allowance."
    )
