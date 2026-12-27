"""UK dividend income, foreign withholding tax and HMRC SA100/SA106 engine.

Standalone, pure standard library and strictly typed. All arithmetic uses
:class:decimal.Decimal; float inputs are rejected.

Scope
-----
1. DividendEvent normalises one dividend payment: GBP conversion at the
   payment's own rate, net income after foreign withholding tax (WHT), the
   effective WHT rate, and treaty-rate anomaly flags (for example 30% US WHT
   in a GIA or ISA, which usually means no W-8BEN is on file, or any US WHT
   inside a SIPP, which the US-UK treaty exempts).
2. summarize_tax_year groups payments by UK tax year (6 April to 5 April).
   Dividends in ISAs, SIPPs, LISAs and JISAs are outside UK dividend tax but
   their gross income, foreign WHT drag and net income are reported
   separately. Taxable (GIA) dividends are stacked on top of other taxable
   income: unused personal allowance, then the dividend allowance (a
   nil-rate band that still uses up rate bands), then the basic, higher and
   additional dividend rates. Foreign Tax Credit Relief (FTCR, claimed on
   SA106) is computed per foreign dividend as the lower of the foreign tax
   suffered (capped at the treaty rate where one is configured) and the UK
   dividend tax attributable to that dividend.
3. summarize_income reports trailing-twelve-month income, monthly, quarterly
   and per-symbol breakdowns, and yield on cost / current yield.

Simplifications (documented so results can be checked):

* other_taxable_income_gbp is taxable income other than dividends after the
  personal allowance has been deducted, i.e. the amount of the basic and
  higher rate bands already used. Any personal allowance still unused is
  passed separately as unused_personal_allowance_gbp.
* Rate bands are the England, Wales and Northern Ireland bands. Dividends
  are taxed at UK-wide dividend rates, but Scottish taxpayers have different
  band widths; pass explicit band widths through DividendTaxSchedule.
* The personal allowance taper above 100,000 pounds of adjusted net income
  is not modelled; reduce unused_personal_allowance_gbp yourself.
* Dividends are stacked in pay-date order (then event_id).

This module produces illustrations from the rules above; it is not tax
advice.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal, cast

Wrapper = Literal["gia", "isa", "sipp", "lisa", "jisa"]
TaxBand = Literal["basic", "higher", "additional"]
WarningCode = Literal[
    "us_wht_above_treaty_rate",
    "sipp_us_wht_above_treaty_rate",
    "wht_above_treaty_rate",
]

WRAPPERS: tuple[Wrapper, ...] = ("gia", "isa", "sipp", "lisa", "jisa")
TAX_BANDS: tuple[TaxBand, ...] = ("basic", "higher", "additional")
SHELTERED_WRAPPERS: frozenset[str] = frozenset({"isa", "sipp", "lisa", "jisa"})

_ZERO = Decimal(0)
_ONE = Decimal(1)

# England/Wales/NI band widths on taxable income (after personal allowance).
DEFAULT_BASIC_RATE_BAND = Decimal(37700)
# Higher-rate limit 125,140 less the 12,570 personal allowance.
DEFAULT_HIGHER_RATE_LIMIT = Decimal(112570)

# Treaty withholding limits on portfolio dividends paid to UK residents,
# used to cap creditable foreign tax and to flag anomalies. Only treaties
# whose rate is unambiguous for ordinary portfolio holdings are listed;
# other countries default to no cap (all WHT treated as creditable).
DEFAULT_TREATY_RATES: dict[str, Decimal] = {
    "US": Decimal("0.15"),
    "CA": Decimal("0.15"),
    "JP": Decimal("0.10"),
    "CH": Decimal("0.15"),
    "AU": Decimal("0.15"),
    "ZA": Decimal("0.15"),
}


class DividendInputError(ValueError):
    """Raised when dividend inputs cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise DividendInputError(f"{name} must be a decimal number")
    if isinstance(value, float):
        raise DividendInputError(f"{name} must not be a float; pass Decimal or str")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value.strip() if isinstance(value, str) else value)
        except InvalidOperation as exc:
            raise DividendInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise DividendInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise DividendInputError(f"{name} must be finite")
    return result


def _date(value: object, name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError as exc:
            raise DividendInputError(f"{name} is not an ISO date: {value!r}") from exc
    raise DividendInputError(f"{name} must be a date")


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DividendInputError(f"{name} must be a non-empty string")
    return value.strip()


def _iso2(value: object, name: str) -> str:
    text = _text(value, name).upper()
    if len(text) != 2 or not text.isascii() or not text.isalpha():
        raise DividendInputError(f"{name} must be an ISO 3166-1 alpha-2 code")
    return text


def _currency(value: object, name: str) -> str:
    text = _text(value, name).upper()
    if len(text) != 3 or not text.isascii() or not text.isalpha():
        raise DividendInputError(f"{name} must be a 3-letter currency code")
    return text


def _json(value: object) -> object:
    """Convert Decimals to strings, dates to ISO strings, recursively."""
    if is_dataclass(value) and not isinstance(value, type):
        return _to_dict(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        items = cast(Mapping[object, object], value)
        return {str(k): _json(v) for k, v in items.items()}
    if isinstance(value, (list, tuple)):
        return [_json(v) for v in cast(Iterable[object], value)]
    return value


def _to_dict(obj: object) -> dict[str, object]:
    if not is_dataclass(obj) or isinstance(obj, type):
        raise TypeError("expected a dataclass instance")
    return {f.name: _json(getattr(obj, f.name)) for f in fields(obj)}


def _pct(rate: Decimal) -> str:
    text = format((rate * 100).quantize(Decimal("0.01")).normalize(), "f")
    return f"{text}%"


# ---------------------------------------------------------------------------
# Tax years
# ---------------------------------------------------------------------------


def tax_year_start(day: date) -> int:
    """Calendar year in which the UK tax year containing day starts."""
    if (day.month, day.day) >= (4, 6):
        return day.year
    return day.year - 1


def tax_year_label(day: date) -> str:
    """UK tax-year label for day, e.g. '2025/26'."""
    start = tax_year_start(day)
    return f"{start}/{(start + 1) % 100:02d}"


def parse_tax_year(label: str) -> int:
    """Return the starting calendar year of a label such as '2025/26'."""
    text = _text(label, "tax_year")
    parts = text.split("/")
    if len(parts) != 2 or len(parts[0]) != 4 or not parts[0].isdigit():
        raise DividendInputError(f"tax_year must look like '2025/26', got {label!r}")
    start = int(parts[0])
    end = parts[1]
    if not end.isdigit():
        raise DividendInputError(f"tax_year must look like '2025/26', got {label!r}")
    modulus = 100 if len(end) == 2 else 10000
    if len(end) not in (2, 4) or int(end) != (start + 1) % modulus:
        raise DividendInputError(f"tax_year end does not follow its start: {label!r}")
    return start


def tax_year_bounds(label: str) -> tuple[date, date]:
    """Inclusive (6 April, 5 April) bounds of a UK tax year."""
    start = parse_tax_year(label)
    return date(start, 4, 6), date(start + 1, 4, 5)


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------


def default_dividend_allowance(start_year: int) -> Decimal:
    """Dividend allowance: 5,000 (2016/17-2017/18), 2,000 (to 2022/23),
    1,000 (2023/24), 500 (2024/25 onwards), in pounds."""
    if start_year >= 2024:
        return Decimal(500)
    if start_year == 2023:
        return Decimal(1000)
    if start_year >= 2018:
        return Decimal(2000)
    return Decimal(5000)


def default_dividend_rates(start_year: int) -> dict[TaxBand, Decimal]:
    """Dividend tax rates by band for the tax year starting start_year."""
    if start_year >= 2026:
        return {
            "basic": Decimal("0.1075"),
            "higher": Decimal("0.3575"),
            "additional": Decimal("0.3935"),
        }
    if start_year >= 2022:
        return {
            "basic": Decimal("0.0875"),
            "higher": Decimal("0.3375"),
            "additional": Decimal("0.3935"),
        }
    return {
        "basic": Decimal("0.075"),
        "higher": Decimal("0.325"),
        "additional": Decimal("0.381"),
    }


@dataclass(frozen=True)
class DividendTaxSchedule:
    """Optional overrides for one tax year's dividend tax calculation.

    Any field left None uses the HMRC default for the tax year.
    treaty_rates maps ISO-2 source country to the maximum withholding rate
    creditable as FTCR; countries absent from the mapping keep their default
    (or no cap if none is configured).
    """

    dividend_allowance: Decimal | None = None
    basic_rate: Decimal | None = None
    higher_rate: Decimal | None = None
    additional_rate: Decimal | None = None
    basic_rate_band: Decimal | None = None
    higher_rate_limit: Decimal | None = None
    treaty_rates: Mapping[str, Decimal] | None = None

    def __post_init__(self) -> None:
        names = (
            "dividend_allowance",
            "basic_rate",
            "higher_rate",
            "additional_rate",
            "basic_rate_band",
            "higher_rate_limit",
        )
        for name in names:
            value: object = getattr(self, name)
            if value is not None:
                number = _decimal(value, name)
                if number < 0:
                    raise DividendInputError(f"{name} must not be negative")
                if name.endswith("_rate") and number > 1:
                    raise DividendInputError(f"{name} must be a fraction, e.g. 0.0875")
                object.__setattr__(self, name, number)
        if self.treaty_rates is not None:
            cleaned: dict[str, Decimal] = {}
            for country, rate in self.treaty_rates.items():
                number = _decimal(rate, f"treaty_rates[{country}]")
                if not 0 <= number <= 1:
                    raise DividendInputError(
                        "treaty rates must be fractions between 0 and 1"
                    )
                cleaned[_iso2(country, "treaty country")] = number
            object.__setattr__(self, "treaty_rates", cleaned)


@dataclass(frozen=True)
class ResolvedSchedule:
    tax_year: str
    dividend_allowance: Decimal
    rates: dict[TaxBand, Decimal]
    basic_rate_band: Decimal
    higher_rate_limit: Decimal
    treaty_rates: dict[str, Decimal]

    def to_dict(self) -> dict[str, object]:
        return _to_dict(self)


def resolve_schedule(
    tax_year: str, schedule: DividendTaxSchedule | None = None
) -> ResolvedSchedule:
    start = parse_tax_year(tax_year)
    override = schedule or DividendTaxSchedule()
    rates = default_dividend_rates(start)
    for band in TAX_BANDS:
        value = cast("Decimal | None", getattr(override, f"{band}_rate"))
        if value is not None:
            rates[band] = value
    treaty = dict(DEFAULT_TREATY_RATES)
    if override.treaty_rates is not None:
        treaty.update(override.treaty_rates)
    basic_band = (
        override.basic_rate_band
        if override.basic_rate_band is not None
        else DEFAULT_BASIC_RATE_BAND
    )
    higher_limit = (
        override.higher_rate_limit
        if override.higher_rate_limit is not None
        else DEFAULT_HIGHER_RATE_LIMIT
    )
    if higher_limit < basic_band:
        raise DividendInputError("higher_rate_limit must not be below basic_rate_band")
    allowance = (
        override.dividend_allowance
        if override.dividend_allowance is not None
        else default_dividend_allowance(start)
    )
    return ResolvedSchedule(
        tax_year=f"{start}/{(start + 1) % 100:02d}",
        dividend_allowance=allowance,
        rates=rates,
        basic_rate_band=basic_band,
        higher_rate_limit=higher_limit,
        treaty_rates=treaty,
    )


# ---------------------------------------------------------------------------
# Dividend events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TreatyWarning:
    code: WarningCode
    event_id: str
    message: str

    def to_dict(self) -> dict[str, object]:
        return _to_dict(self)


@dataclass(frozen=True)
class DividendEvent:
    """One dividend payment, normalised to GBP.

    gross_amount and withholding_tax are in currency. fx_to_gbp is GBP per
    unit of currency; it is required for non-GBP payments and defaults to 1
    for GBP.
    """

    event_id: str
    pay_date: date
    account_id: str
    wrapper: Wrapper
    symbol: str
    source_country: str
    currency: str
    gross_amount: Decimal
    withholding_tax: Decimal = _ZERO
    fx_to_gbp: Decimal | None = None
    is_reinvested: bool = False
    ex_date: date | None = None

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        set_(self, "event_id", _text(self.event_id, "event_id"))
        set_(self, "account_id", _text(self.account_id, "account_id"))
        set_(self, "symbol", _text(self.symbol, "symbol").upper())
        set_(self, "pay_date", _date(self.pay_date, "pay_date"))
        if self.ex_date is not None:
            set_(self, "ex_date", _date(self.ex_date, "ex_date"))
        wrapper = _text(self.wrapper, "wrapper").lower()
        if wrapper not in WRAPPERS:
            raise DividendInputError(f"wrapper must be one of {', '.join(WRAPPERS)}")
        set_(self, "wrapper", wrapper)
        set_(self, "source_country", _iso2(self.source_country, "source_country"))
        set_(self, "currency", _currency(self.currency, "currency"))
        gross = _decimal(self.gross_amount, "gross_amount")
        wht = _decimal(self.withholding_tax, "withholding_tax")
        if gross < 0:
            raise DividendInputError("gross_amount must not be negative")
        if wht < 0:
            raise DividendInputError("withholding_tax must not be negative")
        if wht > gross:
            raise DividendInputError("withholding_tax must not exceed gross_amount")
        set_(self, "gross_amount", gross)
        set_(self, "withholding_tax", wht)
        if self.currency == "GBP":
            if self.fx_to_gbp is None:
                set_(self, "fx_to_gbp", _ONE)
            else:
                fx = _decimal(self.fx_to_gbp, "fx_to_gbp")
                if fx != 1:
                    raise DividendInputError("GBP dividends must have fx_to_gbp of 1")
                set_(self, "fx_to_gbp", fx)
        else:
            if self.fx_to_gbp is None:
                raise DividendInputError(
                    f"{self.currency} dividend {self.event_id} needs fx_to_gbp"
                )
            fx = _decimal(self.fx_to_gbp, "fx_to_gbp")
            if fx <= 0:
                raise DividendInputError("fx_to_gbp must be positive")
            set_(self, "fx_to_gbp", fx)
        if not isinstance(cast(object, self.is_reinvested), bool):
            raise DividendInputError("is_reinvested must be a bool")

    @property
    def rate(self) -> Decimal:
        assert self.fx_to_gbp is not None
        return self.fx_to_gbp

    @property
    def gross_gbp(self) -> Decimal:
        return self.gross_amount * self.rate

    @property
    def withholding_gbp(self) -> Decimal:
        return self.withholding_tax * self.rate

    @property
    def net_gbp(self) -> Decimal:
        return self.gross_gbp - self.withholding_gbp

    @property
    def effective_withholding_rate(self) -> Decimal:
        if self.gross_amount == 0:
            return _ZERO
        return self.withholding_tax / self.gross_amount

    @property
    def tax_year(self) -> str:
        return tax_year_label(self.pay_date)

    @property
    def is_sheltered(self) -> bool:
        return self.wrapper in SHELTERED_WRAPPERS

    @property
    def is_foreign(self) -> bool:
        return self.source_country != "GB"

    def treaty_warnings(
        self, treaty_rates: Mapping[str, Decimal] | None = None
    ) -> tuple[TreatyWarning, ...]:
        """Treaty-rate anomalies for this payment."""
        rates = DEFAULT_TREATY_RATES if treaty_rates is None else treaty_rates
        effective = self.effective_withholding_rate
        if self.source_country == "US" and self.wrapper == "sipp":
            if self.withholding_tax > 0:
                return (
                    TreatyWarning(
                        "sipp_us_wht_above_treaty_rate",
                        self.event_id,
                        f"US dividend {self.event_id} in a SIPP had {_pct(effective)} "
                        "withheld; the US-UK treaty exempts pension schemes (0%).",
                    ),
                )
            return ()
        cap = rates.get(self.source_country)
        if cap is None or effective <= cap:
            return ()
        if self.source_country == "US":
            return (
                TreatyWarning(
                    "us_wht_above_treaty_rate",
                    self.event_id,
                    f"US dividend {self.event_id} in {self.wrapper.upper()} had "
                    f"{_pct(effective)} withheld, above the {_pct(cap)} treaty rate; "
                    "check that a W-8BEN is on file.",
                ),
            )
        return (
            TreatyWarning(
                "wht_above_treaty_rate",
                self.event_id,
                f"{self.source_country} dividend {self.event_id} had {_pct(effective)} "
                f"withheld, above the {_pct(cap)} treaty rate.",
            ),
        )

    def to_dict(self) -> dict[str, object]:
        payload = _to_dict(self)
        payload.update(
            gross_gbp=format(self.gross_gbp, "f"),
            withholding_gbp=format(self.withholding_gbp, "f"),
            net_gbp=format(self.net_gbp, "f"),
            effective_withholding_rate=format(self.effective_withholding_rate, "f"),
            tax_year=self.tax_year,
            is_sheltered=self.is_sheltered,
            warnings=[w.to_dict() for w in self.treaty_warnings()],
        )
        return payload


_REQUIRED_FIELDS = frozenset(
    {
        "event_id",
        "pay_date",
        "account_id",
        "wrapper",
        "symbol",
        "source_country",
        "currency",
        "gross_amount",
    }
)
_OPTIONAL_FIELDS = frozenset(
    {"withholding_tax", "fx_to_gbp", "is_reinvested", "ex_date"}
)


def dividend_event_from_record(record: Mapping[str, object]) -> DividendEvent:
    """Build a DividendEvent from a mapping of field values."""
    unknown = set(record) - _REQUIRED_FIELDS - _OPTIONAL_FIELDS
    if unknown:
        raise DividendInputError(
            f"unknown dividend fields: {', '.join(sorted(unknown))}"
        )
    missing = _REQUIRED_FIELDS - set(record)
    if missing:
        raise DividendInputError(
            f"missing dividend fields: {', '.join(sorted(missing))}"
        )
    return DividendEvent(**record)  # type: ignore[arg-type]


def _events(
    events: Iterable[DividendEvent | Mapping[str, object]],
) -> list[DividendEvent]:
    result: list[DividendEvent] = []
    seen: set[str] = set()
    for item in events:
        event = (
            item
            if isinstance(item, DividendEvent)
            else dividend_event_from_record(item)
        )
        if event.event_id in seen:
            raise DividendInputError(f"duplicate event_id {event.event_id!r}")
        seen.add(event.event_id)
        result.append(event)
    return result


# ---------------------------------------------------------------------------
# Tax-year summary
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BandSlice:
    """Part of one dividend taxed in one band.

    band is 'personal_allowance', 'dividend_allowance', 'basic', 'higher'
    or 'additional'.
    """

    band: str
    amount_gbp: Decimal
    rate: Decimal
    tax_gbp: Decimal

    def to_dict(self) -> dict[str, object]:
        return _to_dict(self)


@dataclass(frozen=True)
class DividendTaxLine:
    """Tax treatment of one taxable (GIA) dividend."""

    event_id: str
    pay_date: date
    symbol: str
    source_country: str
    form: str  # "SA100" (UK source) or "SA106" (foreign source)
    gross_gbp: Decimal
    withholding_gbp: Decimal
    slices: tuple[BandSlice, ...]
    uk_tax_gbp: Decimal
    creditable_foreign_tax_gbp: Decimal
    foreign_tax_credit_gbp: Decimal
    uk_tax_after_credit_gbp: Decimal

    def to_dict(self) -> dict[str, object]:
        return _to_dict(self)


@dataclass(frozen=True)
class WrapperIncome:
    wrapper: str
    gross_gbp: Decimal
    withholding_gbp: Decimal
    net_gbp: Decimal
    event_count: int

    def to_dict(self) -> dict[str, object]:
        return _to_dict(self)


@dataclass(frozen=True)
class TaxYearDividendSummary:
    tax_year: str
    start: date
    end: date
    schedule: ResolvedSchedule
    band_basis: str
    taxable_gross_gbp: Decimal
    taxable_withholding_gbp: Decimal
    uk_source_gross_gbp: Decimal
    foreign_source_gross_gbp: Decimal
    foreign_source_withholding_gbp: Decimal
    personal_allowance_used_gbp: Decimal
    dividend_allowance_used_gbp: Decimal
    band_totals_gbp: dict[str, Decimal]
    uk_tax_before_credit_gbp: Decimal
    foreign_tax_credit_gbp: Decimal
    uk_tax_due_gbp: Decimal
    sheltered: dict[str, WrapperIncome]
    sheltered_gross_gbp: Decimal
    sheltered_withholding_gbp: Decimal
    sheltered_net_gbp: Decimal
    lines: tuple[DividendTaxLine, ...]
    warnings: tuple[TreatyWarning, ...]

    def to_dict(self) -> dict[str, object]:
        return _to_dict(self)


def _slice_dividend(
    amount: Decimal,
    position: Decimal,
    pa_left: Decimal,
    allowance_left: Decimal,
    schedule: ResolvedSchedule,
) -> tuple[list[BandSlice], Decimal, Decimal, Decimal]:
    """Stack amount of dividends on the income bands.

    Returns the slices, the new band position, personal allowance left and
    dividend allowance left. The dividend allowance is a nil-rate band, so it
    advances the band position; the personal allowance does not.
    """
    slices: list[BandSlice] = []
    remaining = amount

    if remaining > 0 and pa_left > 0:
        part = min(remaining, pa_left)
        remaining -= part
        pa_left -= part
        slices.append(BandSlice("personal_allowance", part, _ZERO, _ZERO))
    if remaining > 0 and allowance_left > 0:
        part = min(remaining, allowance_left)
        remaining -= part
        allowance_left -= part
        position += part
        slices.append(BandSlice("dividend_allowance", part, _ZERO, _ZERO))
    while remaining > 0:
        band: TaxBand
        if position < schedule.basic_rate_band:
            band = "basic"
            room = schedule.basic_rate_band - position
        elif position < schedule.higher_rate_limit:
            band = "higher"
            room = schedule.higher_rate_limit - position
        else:
            band = "additional"
            room = remaining
        part = min(remaining, room)
        remaining -= part
        position += part
        rate = schedule.rates[band]
        slices.append(BandSlice(band, part, rate, part * rate))
    return slices, position, pa_left, allowance_left


def summarize_tax_year(
    events: Iterable[DividendEvent | Mapping[str, object]],
    tax_year: str,
    *,
    other_taxable_income_gbp: Decimal | int | str = 0,
    band: TaxBand | None = None,
    unused_personal_allowance_gbp: Decimal | int | str = 0,
    schedule: DividendTaxSchedule | None = None,
) -> TaxYearDividendSummary:
    """Summarise dividends paid in one UK tax year and compute UK dividend tax.

    Band placement: if band is given, all taxable dividends above the
    allowances are taxed at that band's rate. Otherwise they are stacked on
    top of other_taxable_income_gbp (taxable non-dividend income after
    personal allowance) across the basic, higher and additional bands.
    """
    resolved = resolve_schedule(tax_year, schedule)
    start, end = tax_year_bounds(tax_year)
    other = _decimal(other_taxable_income_gbp, "other_taxable_income_gbp")
    pa_left = _decimal(unused_personal_allowance_gbp, "unused_personal_allowance_gbp")
    if other < 0 or pa_left < 0:
        raise DividendInputError("income and personal allowance must not be negative")
    if band is not None and band not in TAX_BANDS:
        raise DividendInputError("band must be basic, higher or additional")
    if band is not None and other != 0:
        raise DividendInputError(
            "pass either band or other_taxable_income_gbp, not both"
        )

    in_year = [e for e in _events(events) if start <= e.pay_date <= end]
    in_year.sort(key=lambda e: (e.pay_date, e.event_id))
    warnings = tuple(
        w for e in in_year for w in e.treaty_warnings(resolved.treaty_rates)
    )

    sheltered_acc: dict[str, list[Decimal]] = {}
    for e in in_year:
        if e.is_sheltered:
            acc = sheltered_acc.setdefault(e.wrapper, [_ZERO, _ZERO, _ZERO, _ZERO])
            acc[0] += e.gross_gbp
            acc[1] += e.withholding_gbp
            acc[2] += e.net_gbp
            acc[3] += 1
    sheltered = {
        w: WrapperIncome(w, acc[0], acc[1], acc[2], int(acc[3]))
        for w, acc in sorted(sheltered_acc.items())
    }

    position = other
    if band is not None:
        # An explicit band taxes every dividend above the allowances at that
        # band's rate, so widen the chosen band to cover all of them.
        unlimited = Decimal("1e30")
        if band == "basic":
            position = _ZERO
            resolved = replace(
                resolved, basic_rate_band=unlimited, higher_rate_limit=unlimited
            )
        elif band == "higher":
            position = resolved.basic_rate_band
            resolved = replace(resolved, higher_rate_limit=unlimited)
        else:
            position = resolved.higher_rate_limit
    basis = f"band:{band}" if band is not None else "other_taxable_income"

    allowance_left = resolved.dividend_allowance
    lines: list[DividendTaxLine] = []
    band_totals: dict[str, Decimal] = {}
    taxable_gross = taxable_wht = uk_gross = foreign_gross = foreign_wht = _ZERO
    pa_used = _ZERO
    for e in in_year:
        if e.is_sheltered:
            continue
        gross = e.gross_gbp
        taxable_gross += gross
        taxable_wht += e.withholding_gbp
        if e.is_foreign:
            foreign_gross += gross
            foreign_wht += e.withholding_gbp
        else:
            uk_gross += gross
        pa_before = pa_left
        slices, position, pa_left, allowance_left = _slice_dividend(
            gross, position, pa_left, allowance_left, resolved
        )
        pa_used += pa_before - pa_left
        uk_tax = sum((s.tax_gbp for s in slices), _ZERO)
        for s in slices:
            band_totals[s.band] = band_totals.get(s.band, _ZERO) + s.amount_gbp
        creditable = _ZERO
        credit = _ZERO
        if e.is_foreign:
            creditable = e.withholding_gbp
            cap = resolved.treaty_rates.get(e.source_country)
            if cap is not None:
                creditable = min(creditable, gross * cap)
            credit = min(creditable, uk_tax)
        lines.append(
            DividendTaxLine(
                event_id=e.event_id,
                pay_date=e.pay_date,
                symbol=e.symbol,
                source_country=e.source_country,
                form="SA106" if e.is_foreign else "SA100",
                gross_gbp=gross,
                withholding_gbp=e.withholding_gbp,
                slices=tuple(slices),
                uk_tax_gbp=uk_tax,
                creditable_foreign_tax_gbp=creditable,
                foreign_tax_credit_gbp=credit,
                uk_tax_after_credit_gbp=uk_tax - credit,
            )
        )

    uk_tax_total = sum((line.uk_tax_gbp for line in lines), _ZERO)
    credit_total = sum((line.foreign_tax_credit_gbp for line in lines), _ZERO)
    sheltered_gross = sum((w.gross_gbp for w in sheltered.values()), _ZERO)
    sheltered_wht = sum((w.withholding_gbp for w in sheltered.values()), _ZERO)
    return TaxYearDividendSummary(
        tax_year=resolved.tax_year,
        start=start,
        end=end,
        schedule=resolved,
        band_basis=basis,
        taxable_gross_gbp=taxable_gross,
        taxable_withholding_gbp=taxable_wht,
        uk_source_gross_gbp=uk_gross,
        foreign_source_gross_gbp=foreign_gross,
        foreign_source_withholding_gbp=foreign_wht,
        personal_allowance_used_gbp=pa_used,
        dividend_allowance_used_gbp=resolved.dividend_allowance - allowance_left,
        band_totals_gbp=band_totals,
        uk_tax_before_credit_gbp=uk_tax_total,
        foreign_tax_credit_gbp=credit_total,
        uk_tax_due_gbp=uk_tax_total - credit_total,
        sheltered=sheltered,
        sheltered_gross_gbp=sheltered_gross,
        sheltered_withholding_gbp=sheltered_wht,
        sheltered_net_gbp=sheltered_gross - sheltered_wht,
        lines=tuple(lines),
        warnings=warnings,
    )


def summarize_tax_years(
    events: Iterable[DividendEvent | Mapping[str, object]],
    *,
    other_taxable_income_gbp: Decimal | int | str = 0,
    band: TaxBand | None = None,
    unused_personal_allowance_gbp: Decimal | int | str = 0,
    schedule: DividendTaxSchedule | None = None,
) -> dict[str, TaxYearDividendSummary]:
    """Run summarize_tax_year for every tax year present in events."""
    items = _events(events)
    years = sorted({e.tax_year for e in items})
    return {
        year: summarize_tax_year(
            items,
            year,
            other_taxable_income_gbp=other_taxable_income_gbp,
            band=band,
            unused_personal_allowance_gbp=unused_personal_allowance_gbp,
            schedule=schedule,
        )
        for year in years
    }


# ---------------------------------------------------------------------------
# Income calendar and yields
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IncomeBucket:
    key: str
    gross_gbp: Decimal
    withholding_gbp: Decimal
    net_gbp: Decimal
    event_count: int

    def to_dict(self) -> dict[str, object]:
        return _to_dict(self)


@dataclass(frozen=True)
class SymbolYield:
    symbol: str
    ttm_gross_gbp: Decimal
    ttm_net_gbp: Decimal
    market_value_gbp: Decimal | None
    cost_basis_gbp: Decimal | None
    yield_on_cost: Decimal | None
    current_yield: Decimal | None
    net_yield_on_cost: Decimal | None
    net_current_yield: Decimal | None

    def to_dict(self) -> dict[str, object]:
        return _to_dict(self)


@dataclass(frozen=True)
class IncomeSummary:
    as_of: date
    ttm_start: date
    ttm_gross_gbp: Decimal
    ttm_withholding_gbp: Decimal
    ttm_net_gbp: Decimal
    total_gross_gbp: Decimal
    total_withholding_gbp: Decimal
    total_net_gbp: Decimal
    monthly: tuple[IncomeBucket, ...]
    quarterly: tuple[IncomeBucket, ...]
    by_symbol: tuple[IncomeBucket, ...]
    by_wrapper: tuple[IncomeBucket, ...]
    yields: tuple[SymbolYield, ...]
    portfolio_yield_on_cost: Decimal | None
    portfolio_current_yield: Decimal | None
    warnings: tuple[TreatyWarning, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return _to_dict(self)


def _year_before(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 29 February
        return day.replace(year=day.year - 1, day=28)


def _buckets(groups: Mapping[str, list[DividendEvent]]) -> tuple[IncomeBucket, ...]:
    return tuple(
        IncomeBucket(
            key,
            sum((e.gross_gbp for e in items), _ZERO),
            sum((e.withholding_gbp for e in items), _ZERO),
            sum((e.net_gbp for e in items), _ZERO),
            len(items),
        )
        for key, items in sorted(groups.items())
    )


def _ratio(numerator: Decimal, denominator: Decimal | None) -> Decimal | None:
    if denominator is None or denominator <= 0:
        return None
    return numerator / denominator


def summarize_income(
    events: Iterable[DividendEvent | Mapping[str, object]],
    as_of: date | str,
    *,
    positions: Mapping[str, tuple[object, object]] | None = None,
) -> IncomeSummary:
    """Income calendar and yield analytics.

    Only payments on or before as_of are counted. The trailing twelve months
    run from the day after the same date one year earlier through as_of
    inclusive. positions maps symbol to (market_value_gbp, cost_basis_gbp).
    Yields use trailing-twelve-month income; gross yields use gross income
    and net yields use income after foreign withholding.
    """
    day = _date(as_of, "as_of")
    items = [e for e in _events(events) if e.pay_date <= day]
    ttm_start_exclusive = _year_before(day)
    ttm = [e for e in items if e.pay_date > ttm_start_exclusive]

    monthly: dict[str, list[DividendEvent]] = {}
    quarterly: dict[str, list[DividendEvent]] = {}
    by_symbol: dict[str, list[DividendEvent]] = {}
    by_wrapper: dict[str, list[DividendEvent]] = {}
    for e in items:
        monthly.setdefault(f"{e.pay_date.year}-{e.pay_date.month:02d}", []).append(e)
        quarter = (e.pay_date.month - 1) // 3 + 1
        quarterly.setdefault(f"{e.pay_date.year}-Q{quarter}", []).append(e)
        by_symbol.setdefault(e.symbol, []).append(e)
        by_wrapper.setdefault(e.wrapper, []).append(e)

    ttm_by_symbol: dict[str, list[DividendEvent]] = {}
    for e in ttm:
        ttm_by_symbol.setdefault(e.symbol, []).append(e)

    yields: list[SymbolYield] = []
    port_gross = port_cost = port_value = _ZERO
    have_cost = have_value = False
    if positions is not None:
        normalised: dict[str, tuple[object, object]] = {}
        for raw_symbol, pair in positions.items():
            symbol = _text(raw_symbol, "position symbol").upper()
            if symbol in normalised:
                raise DividendInputError(f"duplicate position symbol {symbol!r}")
            normalised[symbol] = pair
        for symbol in sorted(set(normalised) | set(ttm_by_symbol)):
            paid = ttm_by_symbol.get(symbol, [])
            gross = sum((e.gross_gbp for e in paid), _ZERO)
            net = sum((e.net_gbp for e in paid), _ZERO)
            value: Decimal | None = None
            cost: Decimal | None = None
            if symbol in normalised:
                pair = normalised[symbol]
                if len(pair) != 2:
                    raise DividendInputError(
                        "positions values must be (market_value_gbp, cost_basis_gbp)"
                    )
                value = _decimal(pair[0], f"{symbol} market_value_gbp")
                cost = _decimal(pair[1], f"{symbol} cost_basis_gbp")
                if value < 0 or cost < 0:
                    raise DividendInputError("position values must not be negative")
                port_gross += gross
                port_cost += cost
                port_value += value
                have_cost = have_cost or cost > 0
                have_value = have_value or value > 0
            yields.append(
                SymbolYield(
                    symbol=symbol,
                    ttm_gross_gbp=gross,
                    ttm_net_gbp=net,
                    market_value_gbp=value,
                    cost_basis_gbp=cost,
                    yield_on_cost=_ratio(gross, cost),
                    current_yield=_ratio(gross, value),
                    net_yield_on_cost=_ratio(net, cost),
                    net_current_yield=_ratio(net, value),
                )
            )

    return IncomeSummary(
        as_of=day,
        ttm_start=date.fromordinal(ttm_start_exclusive.toordinal() + 1),
        ttm_gross_gbp=sum((e.gross_gbp for e in ttm), _ZERO),
        ttm_withholding_gbp=sum((e.withholding_gbp for e in ttm), _ZERO),
        ttm_net_gbp=sum((e.net_gbp for e in ttm), _ZERO),
        total_gross_gbp=sum((e.gross_gbp for e in items), _ZERO),
        total_withholding_gbp=sum((e.withholding_gbp for e in items), _ZERO),
        total_net_gbp=sum((e.net_gbp for e in items), _ZERO),
        monthly=_buckets(monthly),
        quarterly=_buckets(quarterly),
        by_symbol=_buckets(by_symbol),
        by_wrapper=_buckets(by_wrapper),
        yields=tuple(yields),
        portfolio_yield_on_cost=_ratio(port_gross, port_cost) if have_cost else None,
        portfolio_current_yield=_ratio(port_gross, port_value) if have_value else None,
        warnings=tuple(w for e in items for w in e.treaty_warnings()),
    )
