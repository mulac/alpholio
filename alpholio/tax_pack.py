"""UK tax-year summary pack and accountant export generator.

Standalone, pure standard library and strictly typed. Every monetary input is
a :class:`decimal.Decimal` (or an exact `int`/`str`); `float` inputs are
rejected with :class:`TypeError`.

Scope
-----
1. :func:`uk_tax_year_for_date` and :func:`uk_tax_year_bounds` implement the
   HMRC tax year, which runs from 6 April YYYY to 5 April YYYY+1 and is
   labelled `YYYY/YY` (for example 5 April 2026 is in `2025/26` and
   6 April 2026 is in `2026/27`).
2. :func:`build_uk_tax_year_pack` filters disposals, dividends, savings
   interest and ISA subscriptions to one tax year and summarises:

   * Capital gains (SA108): disposal count, proceeds, allowable costs, gross
     gains and losses, net gain or loss, the annual exempt amount, the
     taxable gain above it, and whether SA108 reporting is indicated. ISA
     disposals are tax-exempt and are listed separately.
   * Dividends (SA100/SA106): UK and foreign dividends (gross, foreign
     withholding tax, net, by source country), ISA dividends separately, and
     the dividend allowance.
   * Savings interest: taxable interest outside ISAs, the Personal Savings
     Allowance for the tax band, and the taxable excess.
   * ISA subscriptions: total across providers against the annual cap.

   A SHA-256 `reconciliation_digest` is computed over the canonical summary.
3. :func:`render_tax_pack_markdown`, :func:`render_disposals_csv` and
   :func:`render_dividends_csv` produce accountant-ready output. CSV output
   is RFC 4180 and neutralises spreadsheet formula injection in text fields.

Simplifications (documented so results can be checked):

* Disposals are taken as given: proceeds and allowable costs in GBP, with the
  gain or loss derived as proceeds minus allowable costs. Share matching
  (same-day, 30-day and Section 104 pooling) is assumed to have been done
  upstream. Brought-forward losses are not applied.
* SA108 is indicated when the net gain exceeds the annual exempt amount, or
  when total disposal proceeds exceed GBP 50,000. The proceeds test applies
  to people who already file Self Assessment. A net loss that could be
  claimed is noted but does not by itself set the flag.
* The dividend allowance is applied to gross dividends received outside
  tax-sheltered wrappers. Foreign Tax Credit Relief is not computed; foreign
  withholding tax is reported so it can be claimed on SA106.
* The Personal Savings Allowance is GBP 1,000 (basic), GBP 500 (higher) or
  GBP 0 (additional). The starting rate for savings is not modelled.
* ISA subscriptions are summed across providers; flexible ISA withdrawals
  and replacements are not modelled.

This module produces summaries for Self Assessment preparation; it is not
tax advice.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal, cast

TaxBand = Literal["basic", "higher", "additional"]
Wrapper = Literal["gia", "isa", "sipp", "lisa", "jisa"]

TAX_BANDS: tuple[TaxBand, ...] = ("basic", "higher", "additional")
WRAPPERS: tuple[Wrapper, ...] = ("gia", "isa", "sipp", "lisa", "jisa")
# Wrappers whose disposals, dividends and interest are outside UK income tax
# and CGT for an individual.
SHELTERED_WRAPPERS: frozenset[str] = frozenset({"isa", "sipp", "lisa", "jisa"})

ISA_SUBSCRIPTION_LIMIT = Decimal("20000")
SA108_PROCEEDS_THRESHOLD = Decimal("50000")

_ZERO = Decimal(0)
_TAX_YEAR_RE = re.compile(r"^(\d{4})/(\d{2}|\d{4})$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# Annual exempt amount for individuals, keyed by the calendar year in which
# the tax year starts (6 April).
_AEA_BY_START: dict[int, Decimal] = {
    2020: Decimal("12300"),
    2021: Decimal("12300"),
    2022: Decimal("12300"),
    2023: Decimal("6000"),
}
_AEA_FROM_2024 = Decimal("3000")

# Dividend allowance, keyed by tax-year start.
_DIVIDEND_ALLOWANCE_BY_START: dict[int, Decimal] = {
    2016: Decimal("5000"),
    2017: Decimal("5000"),
    2018: Decimal("2000"),
    2019: Decimal("2000"),
    2020: Decimal("2000"),
    2021: Decimal("2000"),
    2022: Decimal("2000"),
    2023: Decimal("1000"),
}
_DIVIDEND_ALLOWANCE_FROM_2024 = Decimal("500")

PERSONAL_SAVINGS_ALLOWANCE: dict[str, Decimal] = {
    "basic": Decimal("1000"),
    "higher": Decimal("500"),
    "additional": Decimal("0"),
}


class TaxPackInputError(ValueError):
    """Raised when tax pack inputs cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal or str")
    if isinstance(value, bool) or value is None:
        raise TaxPackInputError(f"{name} must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value.strip() if isinstance(value, str) else value)
        except InvalidOperation as exc:
            raise TaxPackInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise TaxPackInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise TaxPackInputError(f"{name} must be finite")
    if result < 0:
        raise TaxPackInputError(f"{name} must not be negative")
    return result


def _date(value: object, name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError as exc:
            raise TaxPackInputError(f"{name} is not an ISO date: {value!r}") from exc
    raise TaxPackInputError(f"{name} must be a date or ISO date string")


def _text(value: object, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise TaxPackInputError(f"{name} must be a string")
    text = value.strip()
    if not text and not allow_empty:
        raise TaxPackInputError(f"{name} must be a non-empty string")
    return text


def _wrapper(value: object, name: str) -> str:
    text = _text(value, name).lower()
    if text not in WRAPPERS:
        raise TaxPackInputError(f"{name} must be one of {', '.join(WRAPPERS)}")
    return text


def _country(value: object, name: str) -> str:
    text = _text(value, name).upper()
    if len(text) != 2 or not text.isascii() or not text.isalpha():
        raise TaxPackInputError(f"{name} must be an ISO 3166-1 alpha-2 code")
    return "GB" if text == "UK" else text


def _band(value: object) -> TaxBand:
    if not isinstance(value, str):
        raise TaxPackInputError("tax_band must be basic, higher or additional")
    text = value.strip().lower()
    if text not in TAX_BANDS:
        raise TaxPackInputError("tax_band must be basic, higher or additional")
    return cast(TaxBand, text)


def _json(value: object) -> object:
    """Convert Decimals to strings and dates to ISO strings, recursively."""
    if is_dataclass(value) and not isinstance(value, type):
        to_dict = getattr(value, "to_dict", None)
        if callable(to_dict):
            return cast("dict[str, object]", to_dict())
        return _fields_dict(value)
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


def _fields_dict(obj: object) -> dict[str, object]:
    return {f.name: _json(getattr(obj, f.name)) for f in fields(obj)}  # type: ignore[arg-type]


class _Serializable:
    """Mixin giving dataclasses a JSON-serialisable `to_dict`."""

    def to_dict(self) -> dict[str, object]:
        return _fields_dict(self)


# ---------------------------------------------------------------------------
# Tax years
# ---------------------------------------------------------------------------


def _tax_year_start(day: date) -> int:
    return day.year if (day.month, day.day) >= (4, 6) else day.year - 1


def _label(start: int) -> str:
    return f"{start}/{(start + 1) % 100:02d}"


def uk_tax_year_for_date(day: date | datetime | str) -> str:
    """UK tax-year label (`YYYY/YY`) for a date.

    >>> uk_tax_year_for_date(date(2026, 4, 5))
    '2025/26'
    >>> uk_tax_year_for_date("2026-04-06")
    '2026/27'
    """
    return _label(_tax_year_start(_date(day, "day")))


def parse_uk_tax_year(tax_year: str) -> int:
    """Return the starting calendar year of a label such as `2025/26`."""
    if not isinstance(tax_year, str):
        raise TaxPackInputError("tax_year must be a string like '2025/26'")
    match = _TAX_YEAR_RE.match(tax_year.strip())
    if match is None:
        raise TaxPackInputError(f"tax_year must look like '2025/26', got {tax_year!r}")
    start = int(match.group(1))
    end = match.group(2)
    expected = (start + 1) % (100 if len(end) == 2 else 10000)
    if int(end) != expected:
        raise TaxPackInputError(f"tax_year end does not follow its start: {tax_year!r}")
    return start


def uk_tax_year_bounds(tax_year: str) -> tuple[date, date]:
    """Inclusive (6 April YYYY, 5 April YYYY+1) bounds of a UK tax year."""
    start = parse_uk_tax_year(tax_year)
    return date(start, 4, 6), date(start + 1, 4, 5)


def annual_exempt_amount(tax_year: str) -> Decimal:
    """CGT annual exempt amount for individuals in a tax year (2020/21 on)."""
    start = parse_uk_tax_year(tax_year)
    if start >= 2024:
        return _AEA_FROM_2024
    if start in _AEA_BY_START:
        return _AEA_BY_START[start]
    raise TaxPackInputError(f"No annual exempt amount recorded for tax year {tax_year}")


def dividend_allowance(tax_year: str) -> Decimal:
    """Dividend allowance for a tax year (2016/17 onwards)."""
    start = parse_uk_tax_year(tax_year)
    if start >= 2024:
        return _DIVIDEND_ALLOWANCE_FROM_2024
    if start in _DIVIDEND_ALLOWANCE_BY_START:
        return _DIVIDEND_ALLOWANCE_BY_START[start]
    raise TaxPackInputError(f"No dividend allowance recorded for tax year {tax_year}")


# ---------------------------------------------------------------------------
# Input records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DisposalRecord(_Serializable):
    """One disposal. The gain or loss is proceeds minus allowable costs."""

    disposal_date: date
    asset: str
    proceeds_gbp: Decimal
    allowable_costs_gbp: Decimal
    wrapper: str = "gia"
    account: str = ""

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        set_(self, "disposal_date", _date(self.disposal_date, "disposal_date"))
        set_(self, "asset", _text(self.asset, "asset"))
        set_(self, "proceeds_gbp", _decimal(self.proceeds_gbp, "proceeds_gbp"))
        set_(
            self,
            "allowable_costs_gbp",
            _decimal(self.allowable_costs_gbp, "allowable_costs_gbp"),
        )
        set_(self, "wrapper", _wrapper(self.wrapper, "wrapper"))
        set_(self, "account", _text(self.account, "account", allow_empty=True))

    @property
    def gain_gbp(self) -> Decimal:
        return self.proceeds_gbp - self.allowable_costs_gbp

    @property
    def is_sheltered(self) -> bool:
        return self.wrapper in SHELTERED_WRAPPERS

    def to_dict(self) -> dict[str, object]:
        payload = _fields_dict(self)
        payload["gain_gbp"] = format(self.gain_gbp, "f")
        return payload


@dataclass(frozen=True)
class DividendRecord(_Serializable):
    """One dividend payment, with amounts already converted to GBP."""

    pay_date: date
    asset: str
    gross_gbp: Decimal
    foreign_withholding_tax_gbp: Decimal = _ZERO
    country: str = "GB"
    wrapper: str = "gia"
    account: str = ""

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        set_(self, "pay_date", _date(self.pay_date, "pay_date"))
        set_(self, "asset", _text(self.asset, "asset"))
        set_(self, "gross_gbp", _decimal(self.gross_gbp, "gross_gbp"))
        wht = _decimal(self.foreign_withholding_tax_gbp, "foreign_withholding_tax_gbp")
        if wht > self.gross_gbp:
            raise TaxPackInputError(
                "foreign_withholding_tax_gbp must not exceed gross_gbp"
            )
        set_(self, "foreign_withholding_tax_gbp", wht)
        set_(self, "country", _country(self.country, "country"))
        set_(self, "wrapper", _wrapper(self.wrapper, "wrapper"))
        set_(self, "account", _text(self.account, "account", allow_empty=True))

    @property
    def net_gbp(self) -> Decimal:
        return self.gross_gbp - self.foreign_withholding_tax_gbp

    @property
    def is_sheltered(self) -> bool:
        return self.wrapper in SHELTERED_WRAPPERS

    @property
    def is_foreign(self) -> bool:
        return self.country != "GB"

    def to_dict(self) -> dict[str, object]:
        payload = _fields_dict(self)
        payload["net_gbp"] = format(self.net_gbp, "f")
        return payload


@dataclass(frozen=True)
class InterestRecord(_Serializable):
    """One savings interest credit in GBP."""

    interest_date: date
    amount_gbp: Decimal
    source: str = ""
    wrapper: str = "gia"
    account: str = ""

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        set_(self, "interest_date", _date(self.interest_date, "interest_date"))
        set_(self, "amount_gbp", _decimal(self.amount_gbp, "amount_gbp"))
        set_(self, "source", _text(self.source, "source", allow_empty=True))
        set_(self, "wrapper", _wrapper(self.wrapper, "wrapper"))
        set_(self, "account", _text(self.account, "account", allow_empty=True))

    @property
    def is_sheltered(self) -> bool:
        return self.wrapper in SHELTERED_WRAPPERS


@dataclass(frozen=True)
class IsaSubscriptionRecord(_Serializable):
    """One ISA subscription (money paid in) in GBP."""

    subscription_date: date
    provider: str
    amount_gbp: Decimal
    account: str = ""

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        set_(
            self,
            "subscription_date",
            _date(self.subscription_date, "subscription_date"),
        )
        set_(self, "provider", _text(self.provider, "provider"))
        set_(self, "amount_gbp", _decimal(self.amount_gbp, "amount_gbp"))
        set_(self, "account", _text(self.account, "account", allow_empty=True))


# ---------------------------------------------------------------------------
# Summary dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CapitalGainsSummary(_Serializable):
    disposal_count: int
    total_proceeds_gbp: Decimal
    total_allowable_costs_gbp: Decimal
    gross_gains_gbp: Decimal
    gross_losses_gbp: Decimal
    net_gain_gbp: Decimal
    annual_exempt_amount_gbp: Decimal
    taxable_gain_gbp: Decimal
    proceeds_threshold_gbp: Decimal
    sa108_reporting_required: bool
    sa108_reasons: tuple[str, ...]
    isa_disposal_count: int
    isa_total_proceeds_gbp: Decimal
    isa_net_gain_gbp: Decimal
    disposals: tuple[DisposalRecord, ...]
    isa_disposals: tuple[DisposalRecord, ...]


@dataclass(frozen=True)
class CountryDividends(_Serializable):
    country: str
    count: int
    gross_gbp: Decimal
    foreign_withholding_tax_gbp: Decimal
    net_gbp: Decimal


@dataclass(frozen=True)
class DividendSummary(_Serializable):
    uk_count: int
    uk_gross_gbp: Decimal
    uk_withholding_tax_gbp: Decimal
    uk_net_gbp: Decimal
    foreign_count: int
    foreign_gross_gbp: Decimal
    foreign_withholding_tax_gbp: Decimal
    foreign_net_gbp: Decimal
    taxable_gross_gbp: Decimal
    taxable_net_gbp: Decimal
    dividend_allowance_gbp: Decimal
    allowance_used_gbp: Decimal
    dividends_above_allowance_gbp: Decimal
    foreign_by_country: tuple[CountryDividends, ...]
    isa_count: int
    isa_gross_gbp: Decimal
    isa_foreign_withholding_tax_gbp: Decimal
    isa_net_gbp: Decimal
    dividends: tuple[DividendRecord, ...]
    isa_dividends: tuple[DividendRecord, ...]


@dataclass(frozen=True)
class InterestSummary(_Serializable):
    taxable_interest_gbp: Decimal
    taxable_count: int
    personal_savings_allowance_gbp: Decimal
    allowance_used_gbp: Decimal
    taxable_excess_gbp: Decimal
    isa_interest_gbp: Decimal
    isa_count: int


@dataclass(frozen=True)
class IsaProviderSubscriptions(_Serializable):
    provider: str
    count: int
    amount_gbp: Decimal


@dataclass(frozen=True)
class IsaSubscriptionSummary(_Serializable):
    total_subscriptions_gbp: Decimal
    annual_limit_gbp: Decimal
    remaining_allowance_gbp: Decimal
    over_subscribed: bool
    excess_gbp: Decimal
    by_provider: tuple[IsaProviderSubscriptions, ...]


@dataclass(frozen=True)
class ExcludedRecords(_Serializable):
    disposals: int
    dividends: int
    interest: int
    isa_subscriptions: int
    total: int


@dataclass(frozen=True)
class UkTaxYearPack(_Serializable):
    tax_year: str
    tax_year_start: date
    tax_year_end: date
    tax_band: str
    capital_gains: CapitalGainsSummary
    dividends: DividendSummary
    interest: InterestSummary
    isa_subscriptions: IsaSubscriptionSummary
    excluded_out_of_year: ExcludedRecords
    reconciliation_digest: str


# ---------------------------------------------------------------------------
# Pack builder
# ---------------------------------------------------------------------------


def _typed(items: Iterable[object] | None, kind: type, name: str) -> list[object]:
    if items is None:
        return []
    if isinstance(items, (str, bytes)) or not isinstance(items, Iterable):
        raise TaxPackInputError(f"{name} must be an iterable of {kind.__name__}")
    result = list(items)
    for index, item in enumerate(result):
        if not isinstance(item, kind):
            raise TaxPackInputError(
                f"{name}[{index}] must be a {kind.__name__}, got {type(item).__name__}"
            )
    return result


def _sum(values: Iterable[Decimal]) -> Decimal:
    return sum(values, _ZERO)


def _capital_gains(records: list[DisposalRecord], label: str) -> CapitalGainsSummary:
    ordered = sorted(
        records,
        key=lambda r: (
            r.disposal_date,
            r.asset,
            r.account,
            r.wrapper,
            r.proceeds_gbp,
            r.allowable_costs_gbp,
        ),
    )
    taxable = tuple(r for r in ordered if not r.is_sheltered)
    sheltered = tuple(r for r in ordered if r.is_sheltered)
    gains = _sum(r.gain_gbp for r in taxable if r.gain_gbp > 0)
    losses = _sum(-r.gain_gbp for r in taxable if r.gain_gbp < 0)
    net = gains - losses
    proceeds = _sum(r.proceeds_gbp for r in taxable)
    aea = annual_exempt_amount(label)
    threshold = SA108_PROCEEDS_THRESHOLD
    taxable_gain = max(_ZERO, net - aea)

    reasons: list[str] = []
    if net > aea:
        reasons.append(
            f"Net gain {_gbp(net)} exceeds the annual exempt amount {_gbp(aea)}."
        )
    if proceeds > threshold:
        reasons.append(
            f"Total disposal proceeds {_gbp(proceeds)} exceed the "
            f"{_gbp(threshold)} proceeds threshold for Self Assessment filers."
        )
    if not reasons:
        reasons.append(
            f"Net gain {_gbp(net)} is within the annual exempt amount "
            f"{_gbp(aea)} and total disposal proceeds {_gbp(proceeds)} do not "
            f"exceed {_gbp(threshold)}."
        )
        if net < 0:
            reasons.append(
                "A net capital loss is not taxable; reporting it on SA108 lets "
                "the loss be carried forward."
            )
    return CapitalGainsSummary(
        disposal_count=len(taxable),
        total_proceeds_gbp=proceeds,
        total_allowable_costs_gbp=_sum(r.allowable_costs_gbp for r in taxable),
        gross_gains_gbp=gains,
        gross_losses_gbp=losses,
        net_gain_gbp=net,
        annual_exempt_amount_gbp=aea,
        taxable_gain_gbp=taxable_gain,
        proceeds_threshold_gbp=threshold,
        sa108_reporting_required=net > aea or proceeds > threshold,
        sa108_reasons=tuple(reasons),
        isa_disposal_count=len(sheltered),
        isa_total_proceeds_gbp=_sum(r.proceeds_gbp for r in sheltered),
        isa_net_gain_gbp=_sum(r.gain_gbp for r in sheltered),
        disposals=taxable,
        isa_disposals=sheltered,
    )


def _dividends(records: list[DividendRecord], label: str) -> DividendSummary:
    ordered = sorted(
        records,
        key=lambda r: (
            r.pay_date,
            r.asset,
            r.account,
            r.country,
            r.wrapper,
            r.gross_gbp,
        ),
    )
    taxable = tuple(r for r in ordered if not r.is_sheltered)
    sheltered = tuple(r for r in ordered if r.is_sheltered)
    uk = [r for r in taxable if not r.is_foreign]
    foreign = [r for r in taxable if r.is_foreign]

    by_country: dict[str, list[DividendRecord]] = {}
    for record in foreign:
        by_country.setdefault(record.country, []).append(record)
    countries = tuple(
        CountryDividends(
            country=country,
            count=len(items),
            gross_gbp=_sum(r.gross_gbp for r in items),
            foreign_withholding_tax_gbp=_sum(
                r.foreign_withholding_tax_gbp for r in items
            ),
            net_gbp=_sum(r.net_gbp for r in items),
        )
        for country, items in sorted(by_country.items())
    )

    taxable_gross = _sum(r.gross_gbp for r in taxable)
    allowance = dividend_allowance(label)
    uk_gross = _sum(r.gross_gbp for r in uk)
    uk_wht = _sum(r.foreign_withholding_tax_gbp for r in uk)
    return DividendSummary(
        uk_count=len(uk),
        uk_gross_gbp=uk_gross,
        uk_withholding_tax_gbp=uk_wht,
        uk_net_gbp=uk_gross - uk_wht,
        foreign_count=len(foreign),
        foreign_gross_gbp=_sum(r.gross_gbp for r in foreign),
        foreign_withholding_tax_gbp=_sum(
            r.foreign_withholding_tax_gbp for r in foreign
        ),
        foreign_net_gbp=_sum(r.net_gbp for r in foreign),
        taxable_gross_gbp=taxable_gross,
        taxable_net_gbp=_sum(r.net_gbp for r in taxable),
        dividend_allowance_gbp=allowance,
        allowance_used_gbp=min(allowance, taxable_gross),
        dividends_above_allowance_gbp=max(_ZERO, taxable_gross - allowance),
        foreign_by_country=countries,
        isa_count=len(sheltered),
        isa_gross_gbp=_sum(r.gross_gbp for r in sheltered),
        isa_foreign_withholding_tax_gbp=_sum(
            r.foreign_withholding_tax_gbp for r in sheltered
        ),
        isa_net_gbp=_sum(r.net_gbp for r in sheltered),
        dividends=taxable,
        isa_dividends=sheltered,
    )


def _interest(records: list[InterestRecord], band: TaxBand) -> InterestSummary:
    taxable = [r for r in records if not r.is_sheltered]
    sheltered = [r for r in records if r.is_sheltered]
    total = _sum(r.amount_gbp for r in taxable)
    psa = PERSONAL_SAVINGS_ALLOWANCE[band]
    return InterestSummary(
        taxable_interest_gbp=total,
        taxable_count=len(taxable),
        personal_savings_allowance_gbp=psa,
        allowance_used_gbp=min(psa, total),
        taxable_excess_gbp=max(_ZERO, total - psa),
        isa_interest_gbp=_sum(r.amount_gbp for r in sheltered),
        isa_count=len(sheltered),
    )


def _isa_subscriptions(
    records: list[IsaSubscriptionRecord],
) -> IsaSubscriptionSummary:
    groups: dict[str, list[IsaSubscriptionRecord]] = {}
    for record in records:
        groups.setdefault(record.provider, []).append(record)
    by_provider = tuple(
        IsaProviderSubscriptions(
            provider=provider,
            count=len(items),
            amount_gbp=_sum(r.amount_gbp for r in items),
        )
        for provider, items in sorted(groups.items())
    )
    total = _sum(r.amount_gbp for r in records)
    return IsaSubscriptionSummary(
        total_subscriptions_gbp=total,
        annual_limit_gbp=ISA_SUBSCRIPTION_LIMIT,
        remaining_allowance_gbp=max(_ZERO, ISA_SUBSCRIPTION_LIMIT - total),
        over_subscribed=total > ISA_SUBSCRIPTION_LIMIT,
        excess_gbp=max(_ZERO, total - ISA_SUBSCRIPTION_LIMIT),
        by_provider=by_provider,
    )


def canonical_summary_json(pack: UkTaxYearPack) -> str:
    """Canonical JSON of the pack summary, excluding the digest itself."""
    payload = pack.to_dict()
    payload.pop("reconciliation_digest", None)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_reconciliation_digest(pack: UkTaxYearPack) -> str:
    """SHA-256 hex digest of :func:`canonical_summary_json`."""
    return hashlib.sha256(canonical_summary_json(pack).encode("utf-8")).hexdigest()


def disposals_from_cgt(result) -> tuple[DisposalRecord, ...]:
    """Represent each matched taxable disposal once, including disposal fees."""
    records = []
    for sale in result.disposals:
        if sale.unmatched_quantity:
            raise TaxPackInputError(f"Incomplete cost basis for {sale.disposal_id}")
        costs = sum((match.allowable_costs_gbp for match in sale.matches), _ZERO)
        records.append(DisposalRecord(sale.disposal_date, sale.security,
                                      sale.proceeds_gbp, costs))
    return tuple(records)


def build_uk_tax_year_pack(
    tax_year: str,
    tax_band: TaxBand | str = "higher",
    *,
    disposals: Iterable[DisposalRecord] | None = None,
    dividends: Iterable[DividendRecord] | None = None,
    interest: Iterable[InterestRecord] | None = None,
    isa_subscriptions: Iterable[IsaSubscriptionRecord] | None = None,
) -> UkTaxYearPack:
    """Build the Self Assessment summary pack for one UK tax year."""
    start_year = parse_uk_tax_year(tax_year)
    label = _label(start_year)
    band = _band(tax_band)
    start, end = uk_tax_year_bounds(label)
    # Validate allowances exist for this year before doing any work.
    annual_exempt_amount(label)
    dividend_allowance(label)

    disposal_items = cast(
        "list[DisposalRecord]", _typed(disposals, DisposalRecord, "disposals")
    )
    dividend_items = cast(
        "list[DividendRecord]", _typed(dividends, DividendRecord, "dividends")
    )
    interest_items = cast(
        "list[InterestRecord]", _typed(interest, InterestRecord, "interest")
    )
    subscription_items = cast(
        "list[IsaSubscriptionRecord]",
        _typed(isa_subscriptions, IsaSubscriptionRecord, "isa_subscriptions"),
    )

    in_disposals = [r for r in disposal_items if start <= r.disposal_date <= end]
    in_dividends = [r for r in dividend_items if start <= r.pay_date <= end]
    in_interest = [r for r in interest_items if start <= r.interest_date <= end]
    in_subscriptions = [
        r for r in subscription_items if start <= r.subscription_date <= end
    ]
    excluded_counts = (
        len(disposal_items) - len(in_disposals),
        len(dividend_items) - len(in_dividends),
        len(interest_items) - len(in_interest),
        len(subscription_items) - len(in_subscriptions),
    )
    excluded = ExcludedRecords(
        disposals=excluded_counts[0],
        dividends=excluded_counts[1],
        interest=excluded_counts[2],
        isa_subscriptions=excluded_counts[3],
        total=sum(excluded_counts),
    )

    pack = UkTaxYearPack(
        tax_year=label,
        tax_year_start=start,
        tax_year_end=end,
        tax_band=band,
        capital_gains=_capital_gains(in_disposals, label),
        dividends=_dividends(in_dividends, label),
        interest=_interest(in_interest, band),
        isa_subscriptions=_isa_subscriptions(in_subscriptions),
        excluded_out_of_year=excluded,
        reconciliation_digest="",
    )
    digest = compute_reconciliation_digest(pack)
    return UkTaxYearPack(
        tax_year=pack.tax_year,
        tax_year_start=pack.tax_year_start,
        tax_year_end=pack.tax_year_end,
        tax_band=pack.tax_band,
        capital_gains=pack.capital_gains,
        dividends=pack.dividends,
        interest=pack.interest,
        isa_subscriptions=pack.isa_subscriptions,
        excluded_out_of_year=pack.excluded_out_of_year,
        reconciliation_digest=digest,
    )


# ---------------------------------------------------------------------------
# Exporters
# ---------------------------------------------------------------------------


def _gbp(value: Decimal) -> str:
    """GBP amount with exactly two decimal places (extra precision kept)."""
    text = format(value, "f")
    sign = ""
    if text.startswith("-"):
        sign, text = "-", text[1:]
    whole, _, frac = text.partition(".")
    if len(frac) < 2:
        frac = frac.ljust(2, "0")
    if sign and Decimal(text) == 0:
        sign = ""
    return f"{sign}{whole}.{frac}"


def _md(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _yes_no(value: bool) -> str:
    return "Yes" if value else "No"


def render_tax_pack_markdown(pack: UkTaxYearPack) -> str:
    """Render the pack as Markdown tables for an accountant or Self Assessment."""
    cg = pack.capital_gains
    dv = pack.dividends
    it = pack.interest
    isa = pack.isa_subscriptions
    ex = pack.excluded_out_of_year
    lines: list[str] = [
        f"# UK Tax-Year Summary Pack {pack.tax_year}",
        "",
        f"- Tax year: {pack.tax_year_start.isoformat()} to "
        f"{pack.tax_year_end.isoformat()}",
        f"- Tax band: {pack.tax_band}",
        f"- Records outside the tax year excluded: {ex.total} "
        f"(disposals {ex.disposals}, dividends {ex.dividends}, "
        f"interest {ex.interest}, ISA subscriptions {ex.isa_subscriptions})",
        "",
        "## Capital gains (SA108)",
        "",
        "| Item | GBP |",
        "| --- | ---: |",
        f"| Disposals (outside ISA) | {cg.disposal_count} |",
        f"| Total disposal proceeds | {_gbp(cg.total_proceeds_gbp)} |",
        f"| Total allowable costs | {_gbp(cg.total_allowable_costs_gbp)} |",
        f"| Gross gains | {_gbp(cg.gross_gains_gbp)} |",
        f"| Gross losses | {_gbp(cg.gross_losses_gbp)} |",
        f"| Net gain/(loss) | {_gbp(cg.net_gain_gbp)} |",
        f"| Annual exempt amount | {_gbp(cg.annual_exempt_amount_gbp)} |",
        f"| Taxable gain above annual exempt amount | {_gbp(cg.taxable_gain_gbp)} |",
        f"| SA108 reporting indicated | {_yes_no(cg.sa108_reporting_required)} |",
        "",
    ]
    lines.extend(f"- {reason}" for reason in cg.sa108_reasons)
    lines.extend(
        [
            "",
            "### ISA disposals (tax-exempt, excluded from CGT totals)",
            "",
            "| Item | GBP |",
            "| --- | ---: |",
            f"| ISA disposals | {cg.isa_disposal_count} |",
            f"| ISA disposal proceeds | {_gbp(cg.isa_total_proceeds_gbp)} |",
            f"| ISA net gain/(loss) | {_gbp(cg.isa_net_gain_gbp)} |",
            "",
            "## Dividends (SA100 / SA106)",
            "",
            "| Item | Count | Gross | Foreign tax withheld | Net |",
            "| --- | ---: | ---: | ---: | ---: |",
            f"| UK dividends | {dv.uk_count} | {_gbp(dv.uk_gross_gbp)} | "
            f"{_gbp(dv.uk_withholding_tax_gbp)} | {_gbp(dv.uk_net_gbp)} |",
            f"| Foreign dividends | {dv.foreign_count} | {_gbp(dv.foreign_gross_gbp)} | "
            f"{_gbp(dv.foreign_withholding_tax_gbp)} | {_gbp(dv.foreign_net_gbp)} |",
            f"| Taxable dividends total | {dv.uk_count + dv.foreign_count} | "
            f"{_gbp(dv.taxable_gross_gbp)} | "
            f"{_gbp(dv.uk_withholding_tax_gbp + dv.foreign_withholding_tax_gbp)} | "
            f"{_gbp(dv.taxable_net_gbp)} |",
            f"| ISA dividends (tax-exempt) | {dv.isa_count} | {_gbp(dv.isa_gross_gbp)} | "
            f"{_gbp(dv.isa_foreign_withholding_tax_gbp)} | {_gbp(dv.isa_net_gbp)} |",
            "",
            f"- Dividend allowance: {_gbp(dv.dividend_allowance_gbp)} "
            f"(used {_gbp(dv.allowance_used_gbp)})",
            f"- Dividends above the dividend allowance: "
            f"{_gbp(dv.dividends_above_allowance_gbp)}",
            "",
        ]
    )
    if dv.foreign_by_country:
        lines.extend(
            [
                "### Foreign dividends by country (SA106)",
                "",
                "| Country | Count | Gross | Foreign tax withheld | Net |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        lines.extend(
            f"| {c.country} | {c.count} | {_gbp(c.gross_gbp)} | "
            f"{_gbp(c.foreign_withholding_tax_gbp)} | {_gbp(c.net_gbp)} |"
            for c in dv.foreign_by_country
        )
        lines.append("")
    lines.extend(
        [
            "## Savings interest",
            "",
            "| Item | GBP |",
            "| --- | ---: |",
            f"| Taxable interest (outside ISA) | {_gbp(it.taxable_interest_gbp)} |",
            f"| Personal Savings Allowance ({pack.tax_band} rate) | "
            f"{_gbp(it.personal_savings_allowance_gbp)} |",
            f"| Allowance used | {_gbp(it.allowance_used_gbp)} |",
            f"| Taxable excess over allowance | {_gbp(it.taxable_excess_gbp)} |",
            f"| ISA interest (tax-exempt) | {_gbp(it.isa_interest_gbp)} |",
            "",
            "## ISA subscriptions",
            "",
            "| Provider | Subscriptions | Amount (GBP) |",
            "| --- | ---: | ---: |",
        ]
    )
    lines.extend(
        f"| {_md(p.provider)} | {p.count} | {_gbp(p.amount_gbp)} |"
        for p in isa.by_provider
    )
    lines.extend(
        [
            f"| **Total** | {sum(p.count for p in isa.by_provider)} | "
            f"**{_gbp(isa.total_subscriptions_gbp)}** |",
            "",
            f"- Annual ISA allowance: {_gbp(isa.annual_limit_gbp)}",
            f"- Remaining allowance: {_gbp(isa.remaining_allowance_gbp)}",
            f"- Over-subscribed: {_yes_no(isa.over_subscribed)}"
            + (f" (excess {_gbp(isa.excess_gbp)})" if isa.over_subscribed else ""),
            "",
            "## Reconciliation",
            "",
            f"- SHA-256 digest: `{pack.reconciliation_digest}`",
            "",
            "_Summary for Self Assessment preparation; not tax advice._",
            "",
        ]
    )
    return "\n".join(lines)


def _csv_text(value: str) -> str:
    """Neutralise spreadsheet formula injection in a text field."""
    if value.startswith(("\t", "\r")) or value.lstrip(" ").startswith(
        _FORMULA_PREFIXES
    ):
        return "'" + value
    return value


def _csv(header: list[str], rows: Iterable[list[str]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue()


def render_disposals_csv(pack: UkTaxYearPack) -> str:
    """RFC 4180 CSV of in-year disposals, taxable first, then ISA (tax-exempt)."""
    cg = pack.capital_gains
    rows: list[list[str]] = []
    tagged = [(r, "taxable") for r in cg.disposals]
    tagged += [(r, "tax_exempt") for r in cg.isa_disposals]
    for record, status in tagged:
        rows.append(
            [
                record.disposal_date.isoformat(),
                pack.tax_year,
                _csv_text(record.asset),
                _csv_text(record.account),
                record.wrapper,
                status,
                _gbp(record.proceeds_gbp),
                _gbp(record.allowable_costs_gbp),
                _gbp(record.gain_gbp),
            ]
        )
    return _csv(
        [
            "disposal_date",
            "tax_year",
            "asset",
            "account",
            "wrapper",
            "tax_status",
            "proceeds_gbp",
            "allowable_costs_gbp",
            "gain_gbp",
        ],
        rows,
    )


def render_dividends_csv(pack: UkTaxYearPack) -> str:
    """RFC 4180 CSV of in-year dividends, taxable first, then ISA (tax-exempt)."""
    dv = pack.dividends
    rows: list[list[str]] = []
    tagged = [(r, "taxable") for r in dv.dividends]
    tagged += [(r, "tax_exempt") for r in dv.isa_dividends]
    for record, status in tagged:
        rows.append(
            [
                record.pay_date.isoformat(),
                pack.tax_year,
                _csv_text(record.asset),
                _csv_text(record.account),
                record.country,
                record.wrapper,
                status,
                _gbp(record.gross_gbp),
                _gbp(record.foreign_withholding_tax_gbp),
                _gbp(record.net_gbp),
            ]
        )
    return _csv(
        [
            "pay_date",
            "tax_year",
            "asset",
            "account",
            "country",
            "wrapper",
            "tax_status",
            "gross_gbp",
            "foreign_withholding_tax_gbp",
            "net_gbp",
        ],
        rows,
    )


__all__ = [
    "ISA_SUBSCRIPTION_LIMIT",
    "PERSONAL_SAVINGS_ALLOWANCE",
    "SA108_PROCEEDS_THRESHOLD",
    "SHELTERED_WRAPPERS",
    "TAX_BANDS",
    "WRAPPERS",
    "CapitalGainsSummary",
    "CountryDividends",
    "DisposalRecord",
    "DividendRecord",
    "DividendSummary",
    "ExcludedRecords",
    "InterestRecord",
    "InterestSummary",
    "IsaProviderSubscriptions",
    "IsaSubscriptionRecord",
    "IsaSubscriptionSummary",
    "TaxBand",
    "TaxPackInputError",
    "UkTaxYearPack",
    "Wrapper",
    "annual_exempt_amount",
    "build_uk_tax_year_pack",
    "disposals_from_cgt",
    "canonical_summary_json",
    "compute_reconciliation_digest",
    "dividend_allowance",
    "parse_uk_tax_year",
    "render_disposals_csv",
    "render_dividends_csv",
    "render_tax_pack_markdown",
    "uk_tax_year_bounds",
    "uk_tax_year_for_date",
]
