"""HMRC Capital Gains Tax share identification and Section 104 pool engine.

Standalone, pure-Python and strictly typed. All arithmetic uses
:class:`decimal.Decimal`; floats are rejected at input.

Identification order for each security (TCGA 1992), applied to disposals in
date order (s.106A(4)):

1. Same-day rule, s.105(1): acquisitions on the same UK calendar day. All
   acquisitions and all disposals on one day are treated as single
   transactions, so same-day costs and proceeds are averaged.
2. 30-day "bed and breakfast" rule, s.106A(5): acquisitions in the 30 days
   after the disposal (``disposal < acquisition <= disposal + 30 days``),
   earliest acquisition first.
3. Section 104 holding, s.104: the pooled average cost of earlier
   acquisitions not matched under rules 1 or 2.
4. Later acquisitions, s.105(2): anything still unmatched (a short sale or
   missing acquisition history) is matched with acquisitions after the
   30-day window, earliest first. Anything left after that is reported as a
   warning; no cost basis is invented.

Shares matched under rules 1, 2 or 4 never enter the Section 104 holding
(s.105(3), s.106A(5ZA)).

Amounts are converted to GBP at each trade's own trade-date rate. Stock
splits change pooled quantities but not pooled cost. Holdings in tax-wrapped
accounts (ISA, SIPP, LISA, JISA) are outside CGT and are excluded.

This module computes illustrations from the rules above; it is not tax advice.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Literal, cast
from zoneinfo import ZoneInfo

LONDON = ZoneInfo("Europe/London")
BED_AND_BREAKFAST_DAYS = 30
RATE_CHANGE_2024 = date(2024, 10, 30)

Action = Literal["buy", "sell", "split"]
Rule = Literal["same_day", "bed_and_breakfast", "section_104", "later_acquisition"]
TaxBand = Literal["basic", "higher", "additional"]

RULE_SAME_DAY: Rule = "same_day"
RULE_BED_AND_BREAKFAST: Rule = "bed_and_breakfast"
RULE_SECTION_104: Rule = "section_104"
RULE_LATER_ACQUISITION: Rule = "later_acquisition"

TAX_WRAPPED_ACCOUNTS = frozenset({
    "isa", "stocks_and_shares_isa", "stocks and shares isa", "cash_isa",
    "sipp", "lisa", "lifetime_isa", "jisa", "junior_isa",
})

# Annual exempt amount for individuals, by tax year start (6 April).
ANNUAL_EXEMPT_AMOUNTS: dict[int, Decimal] = {
    2022: Decimal(12300),
    2023: Decimal(6000),
}
ANNUAL_EXEMPT_FROM_2024 = Decimal(3000)

_ZERO: Decimal = Decimal(0)


class CgtInputError(ValueError):
    """Raised when trades cannot be interpreted safely."""


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise CgtInputError(f"{name} must be a decimal number")
    if isinstance(value, float):
        raise CgtInputError(f"{name} must not be a float; pass Decimal or str")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise CgtInputError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise CgtInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise CgtInputError(f"{name} must be finite")
    return result


def uk_date(value: date | datetime | str) -> date:
    """UK calendar date of a trade. Aware datetimes are converted to London time."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(LONDON).date()
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 10:
            return date.fromisoformat(text)
        parsed = datetime.fromisoformat(text)
        return uk_date(parsed)
    raise CgtInputError(f"Unsupported trade date: {value!r}")


def normalise_wrapper(wrapper: str | None) -> str:
    return (wrapper or "gia").strip().lower().replace("-", "_")


def is_tax_wrapped(wrapper: str | None) -> bool:
    """True for accounts outside CGT (ISA, SIPP, LISA, JISA and variants)."""
    key = normalise_wrapper(wrapper)
    if key in TAX_WRAPPED_ACCOUNTS:
        return True
    compact = key.replace(" ", "_")
    return compact.endswith(("_isa", "_sipp"))


@dataclass(frozen=True)
class TradeLot:
    """One acquisition, disposal or stock split of a security.

    ``quantity`` is a positive number of shares (ignored for splits).
    ``amount`` is the positive gross consideration in ``currency`` (cost for a
    buy, proceeds for a sell), excluding ``fees``. ``fees`` are allowable
    incidental costs (commission, stamp duty) in the same currency.
    ``fx_to_gbp`` is GBP per unit of ``currency`` on the trade date; it may be
    omitted only for GBP trades. For a split, ``split_ratio`` is new shares
    per old share (2 for a 2-for-1 split, Decimal("0.1") for a 1-for-10
    reverse split).
    """

    security: str
    trade_date: date
    action: Action
    quantity: Decimal = _ZERO
    amount: Decimal = _ZERO
    fees: Decimal = _ZERO
    currency: str = "GBP"
    fx_to_gbp: Decimal | None = None
    account_wrapper: str = "gia"
    trade_id: str = ""
    split_ratio: Decimal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.security, str) or not self.security.strip():
            raise CgtInputError("security must be a non-empty string")
        if self.action not in ("buy", "sell", "split"):
            raise CgtInputError(f"Unknown action {self.action!r}")
        object.__setattr__(self, "trade_date", uk_date(self.trade_date))
        object.__setattr__(self, "security", self.security.strip())
        object.__setattr__(self, "currency", str(self.currency).upper())
        for name in ("quantity", "amount", "fees"):
            object.__setattr__(self, name, _decimal(getattr(self, name), name))
        if self.fx_to_gbp is not None:
            object.__setattr__(self, "fx_to_gbp", _decimal(self.fx_to_gbp, "fx_to_gbp"))
        if self.split_ratio is not None:
            object.__setattr__(self, "split_ratio", _decimal(self.split_ratio, "split_ratio"))
        if self.fees < 0:
            raise CgtInputError("fees must not be negative")
        if self.amount < 0:
            raise CgtInputError("amount must be a positive consideration")
        if self.action == "split":
            if self.split_ratio is None or self.split_ratio <= 0:
                raise CgtInputError("split requires a positive split_ratio")
        elif self.quantity <= 0:
            raise CgtInputError("quantity must be positive")
        if self.currency != "GBP":
            if self.fx_to_gbp is None or self.fx_to_gbp <= 0:
                raise CgtInputError(
                    f"{self.currency} trade on {self.trade_date} needs a positive fx_to_gbp"
                )
        elif self.fx_to_gbp is not None and self.fx_to_gbp != 1:
            raise CgtInputError("GBP trades must have fx_to_gbp of 1")

    @property
    def rate(self) -> Decimal:
        if self.currency == "GBP":
            return Decimal(1)
        assert self.fx_to_gbp is not None
        return self.fx_to_gbp

    @property
    def amount_gbp(self) -> Decimal:
        return self.amount * self.rate

    @property
    def fees_gbp(self) -> Decimal:
        return self.fees * self.rate

    @property
    def taxable(self) -> bool:
        return not is_tax_wrapped(self.account_wrapper)


_BUY_KINDS = frozenset({"buy", "purchase", "market buy", "limit buy"})
_SELL_KINDS = frozenset({"sell", "sale", "market sell", "limit sell"})


def _get(record: object, name: str, default: object = None) -> object:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def trade_lots_from_records(
    records: Iterable[object],
    *,
    account_wrapper: str | None = None,
    wrappers: Mapping[tuple[str, str], str] | None = None,
    amounts_are_net: bool = True,
    security_field: str = "instrument",
) -> tuple[TradeLot, ...]:
    """Adapt Alpholio ``Event`` objects or ledger flow dicts into trade lots.

    Supply account_wrapper for bare events. Ledger rows carry the wrapper
    from account classification. Use wrappers[(provider, label)] to supply
    explicit overrides. Unknown or unmapped accounts are rejected.

    Buys and sells are recognised from ``kind`` (``buy``/``sell``) or, for
    other kinds, from the sign of ``quantity``. Records that are not posted,
    or that carry no instrument or quantity, are skipped. Alpholio stores the
    cash ``amount`` of a trade as the signed wallet movement, which is net of
    dealing costs, so by default it is taken as the net consideration and no
    separate fee is added. Pass ``amounts_are_net=False`` when ``amount`` is
    gross and ``fees`` holds the incidental costs. ``fx_to_base`` with an explicit GBP target is treated
    as GBP per unit of the record currency. Split records need an explicit
    ratio and should be supplied as ``TradeLot`` objects.
    """
    lots: list[TradeLot] = []
    for index, record in enumerate(records):
        if isinstance(record, TradeLot):
            lots.append(record)
            continue
        status = _get(record, "status", "posted") or "posted"
        if str(status) != "posted":
            continue
        kind = str(_get(record, "kind", "") or "").strip().lower()
        instrument = _get(record, security_field) or _get(record, "security")
        quantity_raw = _get(record, "quantity")
        if kind in _BUY_KINDS:
            action: Action = "buy"
        elif kind in _SELL_KINDS:
            action = "sell"
        elif quantity_raw not in (None, "") and instrument and kind in {"", "trade", "order"}:
            action = "buy" if _decimal(quantity_raw, "quantity") > 0 else "sell"
        else:
            continue
        if not instrument or quantity_raw in (None, ""):
            continue
        quantity = abs(_decimal(quantity_raw, "quantity"))
        if quantity == 0:
            continue
        amount = abs(_decimal(_get(record, "amount", 0) or 0, "amount"))
        fees_raw = _get(record, "fees")
        fees = _ZERO if amounts_are_net or fees_raw in (None, "") else abs(_decimal(fees_raw, "fees"))
        currency = str(_get(record, "currency", "GBP") or "GBP").upper()
        fx_raw = _get(record, "fx_to_gbp")
        if fx_raw is None and _get(record, "fx_target") == "GBP":
            fx_raw = _get(record, "fx_to_base")
        fx = None if fx_raw in (None, "") else _decimal(fx_raw, "fx_to_gbp")
        if currency == "GBP":
            fx = None
        occurred = _get(record, "trade_date", _get(record, "occurred_at"))
        if occurred is None:
            raise CgtInputError("record has no trade date")
        key = (str(_get(record, "provider", "")), str(_get(record, "label", "")))
        wrapper = _get(record, "account_wrapper") or _get(record, "wrapper")
        if wrappers is not None:
            wrapper = wrappers.get(key)
        elif not wrapper and key == ("", ""):
            wrapper = account_wrapper
        if not wrapper or (not is_tax_wrapped(str(wrapper))
                           and normalise_wrapper(str(wrapper)) not in {"gia", "invest", "taxable"}):
            raise CgtInputError(f"Supply an explicit account wrapper for {key}")
        trade_id = _get(record, "external_id") or _get(record, "trade_id") or f"record:{index}"
        if key != ("", ""):
            trade_id = f"{key[0]}:{key[1]}:{trade_id}"
        lots.append(TradeLot(
            security=str(instrument),
            trade_date=uk_date(cast("date | datetime | str", occurred)),
            action=action,
            quantity=quantity,
            amount=amount,
            fees=fees,
            currency=currency,
            fx_to_gbp=fx,
            account_wrapper=str(wrapper),
            trade_id=str(trade_id),
        ))
    return tuple(lots)


@dataclass(frozen=True)
class DisposalMatch:
    """Audit record for part (or all) of one disposal matched under one rule."""

    security: str
    disposal_id: str
    disposal_date: date
    rule: Rule
    quantity: Decimal
    acquisition_ids: tuple[str, ...]
    acquisition_dates: tuple[date, ...]
    proceeds_gbp: Decimal
    disposal_fees_gbp: Decimal
    cost_gbp: Decimal
    gain_gbp: Decimal
    pool_quantity_before: Decimal | None = None
    pool_cost_before: Decimal | None = None

    @property
    def allowable_costs_gbp(self) -> Decimal:
        return self.cost_gbp + self.disposal_fees_gbp


@dataclass(frozen=True)
class CgtWarning:
    code: str
    security: str
    trade_id: str
    trade_date: date
    quantity: Decimal
    proceeds_gbp: Decimal
    message: str


@dataclass(frozen=True)
class PoolState:
    security: str
    quantity: Decimal
    cost_gbp: Decimal


@dataclass(frozen=True)
class DisposalResult:
    security: str
    disposal_id: str
    disposal_date: date
    quantity: Decimal
    proceeds_gbp: Decimal
    fees_gbp: Decimal
    matches: tuple[DisposalMatch, ...]
    unmatched_quantity: Decimal

    @property
    def gain_gbp(self) -> Decimal:
        return sum((m.gain_gbp for m in self.matches), _ZERO)


@dataclass(frozen=True)
class CgtResult:
    disposals: tuple[DisposalResult, ...]
    matches: tuple[DisposalMatch, ...]
    warnings: tuple[CgtWarning, ...]
    pools: tuple[PoolState, ...]
    excluded_wrapped: int

    def tax_year_summary(
        self,
        tax_year: str,
        *,
        tax_band: str = "higher",
        brought_forward_losses: Decimal | int | str = _ZERO,
    ) -> TaxYearSummary:
        return summarise_tax_year(
            self, tax_year, tax_band=tax_band, brought_forward_losses=brought_forward_losses,
        )


# ---------------------------------------------------------------- matching


@dataclass
class _Acq:
    lot: TradeLot
    order: int
    quantity: Decimal  # split-adjusted to current units
    cost: Decimal  # GBP, including acquisition fees
    remaining: Decimal = _ZERO
    same_day_capacity: Decimal = _ZERO

    def cost_for(self, qty: Decimal) -> Decimal:
        return self.cost * qty / self.quantity


@dataclass
class _Disp:
    lot: TradeLot
    order: int
    quantity: Decimal
    proceeds: Decimal
    fees: Decimal
    remaining: Decimal = _ZERO
    parts: list[tuple[Rule, Decimal, tuple[_Acq, ...], Decimal, Decimal | None, Decimal | None]] = field(
        default_factory=list
    )


def _identify_security(
    security: str, lots: Sequence[tuple[int, TradeLot]], warnings: list[CgtWarning],
) -> tuple[list[_Disp], PoolState, dict[date, Decimal]]:
    """Run the identification rules for one security."""
    # Work in units as adjusted by every split, so quantities are comparable
    # across split dates. Costs are unaffected by splits.
    events = sorted(lots, key=lambda item: (item[1].trade_date, item[0]))
    splits_by_day: dict[date, list[Decimal]] = defaultdict(list)
    for _, lot in events:
        if lot.action == "split":
            assert lot.split_ratio is not None
            splits_by_day[lot.trade_date].append(lot.split_ratio)
    # Cumulative split factor in force on each day. A split is applied before
    # any trades on its UK date. Base units are pre-split units.
    days = sorted({lot.trade_date for _, lot in events})
    factor_on_day: dict[date, Decimal] = {}
    running = Decimal(1)
    for day in days:
        for ratio in splits_by_day.get(day, ()):
            running *= ratio
        factor_on_day[day] = running
    final_factor = running

    acquisitions: list[_Acq] = []
    disposals: list[_Disp] = []
    for order, lot in events:
        factor = factor_on_day[lot.trade_date]
        if lot.action == "buy":
            acq = _Acq(lot, order, lot.quantity / factor, lot.amount_gbp + lot.fees_gbp)
            acq.remaining = acq.quantity
            acquisitions.append(acq)
        elif lot.action == "sell":
            disp = _Disp(lot, order, lot.quantity / factor, lot.amount_gbp, lot.fees_gbp)
            disp.remaining = disp.quantity
            disposals.append(disp)

    by_day_acq: dict[date, list[_Acq]] = defaultdict(list)
    by_day_disp: dict[date, list[_Disp]] = defaultdict(list)
    for acq in acquisitions:
        by_day_acq[acq.lot.trade_date].append(acq)
    for disp in disposals:
        by_day_disp[disp.lot.trade_date].append(disp)

    # Rule 1: same day. Same-day acquisitions form one transaction.
    for day, day_disposals in by_day_disp.items():
        day_acqs = by_day_acq.get(day, [])
        available = sum((a.remaining for a in day_acqs), _ZERO)
        wanted = sum((d.remaining for d in day_disposals), _ZERO)
        matched = min(wanted, available)
        if matched <= 0:
            continue
        total_cost = sum((a.cost_for(a.remaining) for a in day_acqs), _ZERO)
        unit_cost = total_cost / available
        _consume(day_acqs, matched)
        for disp in day_disposals:
            share = matched * disp.remaining / wanted
            if share > 0:
                disp.parts.append((RULE_SAME_DAY, share, tuple(day_acqs), unit_cost * share, None, None))
                disp.remaining -= share

    # Rule 2: acquisitions in the following 30 days, earliest first. Same-day
    # matching above has already reserved each day's own disposals.
    for disp in sorted(disposals, key=lambda d: (d.lot.trade_date, d.order)):
        if disp.remaining <= 0:
            continue
        start = disp.lot.trade_date
        end = start + timedelta(days=BED_AND_BREAKFAST_DAYS)
        for day in days:
            if disp.remaining <= 0:
                break
            if not start < day <= end:
                continue
            day_acqs = by_day_acq.get(day, [])
            available = sum((a.remaining for a in day_acqs), _ZERO)
            if available <= 0:
                continue
            take = min(available, disp.remaining)
            unit_cost = sum((a.cost_for(a.remaining) for a in day_acqs), _ZERO) / available
            contributors = tuple(a for a in day_acqs if a.remaining > 0)
            disp.parts.append((
                RULE_BED_AND_BREAKFAST, take, contributors, unit_cost * take, None, None,
            ))
            _consume(day_acqs, take)
            disp.remaining -= take

    # Rules 3 and 4: walk forward through time with the Section 104 pool.
    pool_qty: Decimal = _ZERO
    pool_cost: Decimal = _ZERO
    open_shorts: list[_Disp] = []
    for day in days:
        # Splits change share counts but not cost. In base units the pool
        # quantity is unchanged by a split.
        todays_acqs = by_day_acq.get(day, [])
        # Rule 4: earlier disposals still unmatched take later acquisitions
        # (beyond their 30-day window), earliest disposal first.
        for short in open_shorts:
            if day <= short.lot.trade_date + timedelta(days=BED_AND_BREAKFAST_DAYS):
                continue
            available = sum((a.remaining for a in todays_acqs), _ZERO)
            if short.remaining <= 0 or available <= 0:
                continue
            take = min(available, short.remaining)
            unit_cost = sum((a.cost_for(a.remaining) for a in todays_acqs), _ZERO) / available
            contributors = tuple(a for a in todays_acqs if a.remaining > 0)
            short.parts.append((
                RULE_LATER_ACQUISITION, take, contributors, unit_cost * take, None, None,
            ))
            _consume(todays_acqs, take)
            short.remaining -= take
        for acq in todays_acqs:
            if acq.remaining > 0:
                pool_qty += acq.remaining
                pool_cost += acq.cost_for(acq.remaining)
                acq.remaining = _ZERO
        day_disposals = sorted(by_day_disp.get(day, []), key=lambda d: d.order)
        wanted = sum((d.remaining for d in day_disposals), _ZERO)
        if wanted > 0 and pool_qty > 0:
            before_qty = Decimal(pool_qty)
            before_cost = pool_cost
            take_total = min(pool_qty, wanted)
            if take_total == pool_qty:
                cost_total = pool_cost
            else:
                cost_total = pool_cost * take_total / pool_qty
            unit_cost = cost_total / take_total
            for disp in day_disposals:
                if disp.remaining <= 0:
                    continue
                share = take_total * disp.remaining / wanted
                if share > 0:
                    disp.parts.append((
                        RULE_SECTION_104, share, (), unit_cost * share, before_qty, before_cost,
                    ))
                    disp.remaining -= share
            pool_qty = Decimal(pool_qty - take_total)
            pool_cost -= cost_total
            if pool_qty == 0:
                pool_cost = Decimal(0)
        for disp in day_disposals:
            if disp.remaining > 0:
                open_shorts.append(disp)

    for disp in disposals:
        if disp.remaining > 0:
            factor = factor_on_day[disp.lot.trade_date]
            share = disp.remaining / disp.quantity
            warnings.append(CgtWarning(
                code="unmatched_disposal",
                security=security,
                trade_id=disp.lot.trade_id or f"{security}:{disp.order}",
                trade_date=disp.lot.trade_date,
                quantity=disp.remaining * factor,
                proceeds_gbp=disp.proceeds * share,
                message=(
                    "Disposal exceeds acquisitions identified under the same-day, 30-day, "
                    "Section 104 and later-acquisition rules (short sale or missing "
                    "acquisition history). No cost basis has been assumed."
                ),
            ))
    # Report the pool in units as at the last event.
    return disposals, PoolState(security, pool_qty * final_factor, pool_cost), factor_on_day


def _consume(acqs: Sequence[_Acq], quantity: Decimal) -> None:
    """Remove ``quantity`` from same-day acquisitions pro rata.

    Same-day acquisitions are a single transaction (s.105(1)(a)), so the
    surplus keeps the day's average cost rather than any one trade's cost.
    """
    available = sum((acq.remaining for acq in acqs), _ZERO)
    if quantity >= available:
        for acq in acqs:
            acq.remaining = _ZERO
        return
    fraction = quantity / available
    for acq in acqs:
        acq.remaining -= acq.remaining * fraction


def _trade_id(lot: TradeLot, security: str, order: int) -> str:
    return lot.trade_id or f"{security}:{order}"


def compute_cgt(trades: Iterable[TradeLot]) -> CgtResult:
    """Identify disposals under the HMRC rules and return the audit trail."""
    grouped: dict[str, list[tuple[int, TradeLot]]] = defaultdict(list)
    excluded = 0
    for order, lot in enumerate(trades):
        if not isinstance(lot, TradeLot):
            raise CgtInputError("compute_cgt expects TradeLot objects; adapt records first")
        if not lot.taxable:
            excluded += 1
            continue
        grouped[lot.security].append((order, lot))

    warnings: list[CgtWarning] = []
    results: list[DisposalResult] = []
    pools: list[PoolState] = []
    for security in sorted(grouped):
        disposals, pool, factor_on_day = _identify_security(security, grouped[security], warnings)
        pools.append(pool)
        # Factor to express normalised quantities back in disposal-date units.
        for disp in disposals:
            parts = disp.parts
            matched_norm = sum((p[1] for p in parts), _ZERO)
            scale = factor_on_day[disp.lot.trade_date]  # disposal-date units per base unit
            matches: list[DisposalMatch] = []
            for rule, qty, acqs, cost, pool_q, pool_c in parts:
                fraction = qty / disp.quantity
                proceeds = disp.proceeds * fraction
                fees = disp.fees * fraction
                matches.append(DisposalMatch(
                    security=security,
                    disposal_id=_trade_id(disp.lot, security, disp.order),
                    disposal_date=disp.lot.trade_date,
                    rule=rule,
                    quantity=qty * scale,
                    acquisition_ids=tuple(
                        _trade_id(a.lot, security, a.order) for a in acqs
                    ),
                    acquisition_dates=tuple(a.lot.trade_date for a in acqs),
                    proceeds_gbp=proceeds,
                    disposal_fees_gbp=fees,
                    cost_gbp=cost,
                    gain_gbp=proceeds - fees - cost,
                    pool_quantity_before=None if pool_q is None else pool_q * scale,
                    pool_cost_before=pool_c,
                ))
            results.append(DisposalResult(
                security=security,
                disposal_id=_trade_id(disp.lot, security, disp.order),
                disposal_date=disp.lot.trade_date,
                quantity=disp.lot.quantity,
                proceeds_gbp=disp.proceeds,
                fees_gbp=disp.fees,
                matches=tuple(matches),
                unmatched_quantity=(disp.quantity - matched_norm) * scale,
            ))
    results.sort(key=lambda r: (r.disposal_date, r.security, r.disposal_id))
    all_matches = tuple(m for r in results for m in r.matches)
    return CgtResult(
        disposals=tuple(results),
        matches=all_matches,
        warnings=tuple(warnings),
        pools=tuple(pools),
        excluded_wrapped=excluded,
    )


# ---------------------------------------------------------------- tax years


def tax_year_start(day: date) -> int:
    """Calendar year in which the UK tax year containing ``day`` starts."""
    return day.year if (day.month, day.day) >= (4, 6) else day.year - 1


def tax_year_label(day: date) -> str:
    start = tax_year_start(day)
    return f"{start}/{(start + 1) % 100:02d}"


def parse_tax_year(tax_year: str) -> int:
    text = str(tax_year).strip().replace("-", "/")
    head = text.split("/", 1)[0]
    if not head.isdigit() or len(head) != 4:
        raise CgtInputError(f"Invalid tax year {tax_year!r}; use e.g. '2025/26'")
    return int(head)


def annual_exempt_amount(tax_year: str) -> Decimal:
    start = parse_tax_year(tax_year)
    if start >= 2024:
        return ANNUAL_EXEMPT_FROM_2024
    if start in ANNUAL_EXEMPT_AMOUNTS:
        return ANNUAL_EXEMPT_AMOUNTS[start]
    raise CgtInputError(f"No annual exempt amount recorded for tax year {tax_year}")


def cgt_rates(tax_year: str, on: date | None = None) -> dict[str, Decimal]:
    """Main CGT rates for shares. 2024/25 depends on the disposal date."""
    start = parse_tax_year(tax_year)
    pre = {"basic": Decimal("0.10"), "higher": Decimal("0.20"), "additional": Decimal("0.20")}
    post = {"basic": Decimal("0.18"), "higher": Decimal("0.24"), "additional": Decimal("0.24")}
    if start < 2024:
        return pre
    if start == 2024 and on is not None and on < RATE_CHANGE_2024:
        return pre
    return post


@dataclass(frozen=True)
class RateSlice:
    period: str
    rate: Decimal
    taxable_gain: Decimal
    tax: Decimal


@dataclass(frozen=True)
class TaxYearSummary:
    tax_year: str
    tax_band: str
    disposals_count: int
    total_proceeds: Decimal
    total_allowable_costs: Decimal
    gross_gains: Decimal
    gross_losses: Decimal
    net_gain: Decimal
    brought_forward_losses: Decimal
    brought_forward_losses_used: Decimal
    annual_exempt_amount: Decimal
    taxable_gain: Decimal
    estimated_cgt: Decimal
    losses_carried_forward: Decimal
    rate_slices: tuple[RateSlice, ...]
    unmatched_disposals: int
    matches: tuple[DisposalMatch, ...]


def summarise_tax_year(
    result: CgtResult,
    tax_year: str,
    *,
    tax_band: str = "higher",
    brought_forward_losses: Decimal | int | str = _ZERO,
) -> TaxYearSummary:
    """Summarise one UK tax year (6 April to 5 April).

    Order of deductions (TCGA 1992 s.1K, CG18000): current-year losses first,
    then the annual exempt amount, then brought-forward losses only so far as
    needed to reduce gains to the annual exempt amount. For 2024/25 the
    annual exempt amount and losses are set against gains on or after
    30 October 2024 first, the allocation HMRC describes as normally most
    beneficial.
    """
    band = str(tax_band).strip().lower()
    if band not in ("basic", "higher", "additional"):
        raise CgtInputError("tax_band must be basic, higher or additional")
    start = parse_tax_year(tax_year)
    label = f"{start}/{(start + 1) % 100:02d}"
    bf = _decimal(brought_forward_losses, "brought_forward_losses")
    if bf < 0:
        raise CgtInputError("brought_forward_losses must not be negative")

    disposals = [d for d in result.disposals if tax_year_start(d.disposal_date) == start]
    matches = tuple(m for d in disposals for m in d.matches)
    unmatched = sum(1 for d in disposals if d.unmatched_quantity > 0)

    proceeds = sum((m.proceeds_gbp for m in matches), _ZERO)
    allowable = sum((m.allowable_costs_gbp for m in matches), _ZERO)
    gains = sum((m.gain_gbp for m in matches if m.gain_gbp > 0), _ZERO)
    losses = sum((-m.gain_gbp for m in matches if m.gain_gbp < 0), _ZERO)
    net = gains - losses

    split_year = start == 2024
    if split_year:
        pre_net = sum((m.gain_gbp for m in matches if m.disposal_date < RATE_CHANGE_2024), _ZERO)
        post_net = net - pre_net
    else:
        pre_net, post_net = _ZERO, net

    aea = annual_exempt_amount(label)
    bf_used = _ZERO
    slices: list[RateSlice] = []
    if net <= 0:
        taxable = _ZERO
        carried = bf - net
    else:
        carried = bf
        # Net current-year losses of one period against the other.
        if split_year:
            if pre_net < 0:
                post_net, pre_net = post_net + pre_net, _ZERO
            elif post_net < 0:
                pre_net, post_net = pre_net + post_net, _ZERO
        # Annual exempt amount, then brought-forward losses: post-change first.
        allowance = min(aea, net)
        post_aea = min(allowance, post_net)
        post_net -= post_aea
        pre_net -= allowance - post_aea
        bf_capacity = max(_ZERO, net - aea)
        bf_used = min(bf, bf_capacity)
        post_bf = min(bf_used, post_net)
        post_net -= post_bf
        pre_net -= bf_used - post_bf
        carried = bf - bf_used
        taxable = pre_net + post_net
        if split_year:
            pre_rate = cgt_rates(label, date(start, 4, 6))[band]
            post_rate = cgt_rates(label, RATE_CHANGE_2024)[band]
            if pre_net > 0:
                slices.append(RateSlice("2024-04-06 to 2024-10-29", pre_rate, pre_net, pre_net * pre_rate))
            if post_net > 0:
                slices.append(RateSlice("2024-10-30 to 2025-04-05", post_rate, post_net, post_net * post_rate))
        else:
            rate = cgt_rates(label)[band]
            if taxable > 0:
                slices.append(RateSlice(label, rate, taxable, taxable * rate))
    tax = sum((s.tax for s in slices), _ZERO)
    return TaxYearSummary(
        tax_year=label,
        tax_band=band,
        disposals_count=len(disposals),
        total_proceeds=proceeds,
        total_allowable_costs=allowable,
        gross_gains=gains,
        gross_losses=losses,
        net_gain=net,
        brought_forward_losses=bf,
        brought_forward_losses_used=bf_used,
        annual_exempt_amount=aea,
        taxable_gain=taxable,
        estimated_cgt=tax,
        losses_carried_forward=carried,
        rate_slices=tuple(slices),
        unmatched_disposals=unmatched,
        matches=matches,
    )


__all__ = [
    "ANNUAL_EXEMPT_AMOUNTS",
    "BED_AND_BREAKFAST_DAYS",
    "CgtInputError",
    "CgtResult",
    "CgtWarning",
    "DisposalMatch",
    "DisposalResult",
    "PoolState",
    "RateSlice",
    "TaxYearSummary",
    "TradeLot",
    "annual_exempt_amount",
    "cgt_rates",
    "compute_cgt",
    "is_tax_wrapped",
    "summarise_tax_year",
    "tax_year_label",
    "trade_lots_from_records",
    "uk_date",
]
