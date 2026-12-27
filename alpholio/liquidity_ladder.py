"""Decimal-exact UK cash, gilt and money-market liquidity ladder engine.

Standalone module: it imports nothing from the rest of Alpholio and performs
no I/O. All money, rate and percentage inputs must be Decimal (int is widened
to Decimal; float and bool raise TypeError). Invalid values raise
LiquidityLadderInputError. Illustration only, not tax or investment advice.

Conventions
-----------
* Percentage fields (*_pct) are in percent units: Decimal("4.50") is 4.50%.
* Annual income = balance x yield / 100 (simple annual rate, no compounding).
* settlement_days is the number of calendar days from as_of_date until the
  cash is available. Availability date = as_of_date + settlement_days.
* Ladder tiers by settlement_days: T+0 instant (0), 1-7 days, 8-31 days,
  32-95 days, and 96+ days. Every tier is reported, including empty ones.

UK tax treatment of yield (compute_net_yield_pct)
------------------------------------------------
* ISA and SIPP wrappers: tax-free, net yield = gross yield.
* GIA instant_cash, notice_cash and money_market: interest taxed at
  income_tax_rate_pct. The personal savings allowance (PSA) shelters that
  much interest per instrument call.
* GIA short_gilt: coupons are savings income (PSA applies). The capital
  pull-to-par within the yield is exempt from CGT for UK gilts. If
  coupon_pct is given, the taxable part of the yield is
  min(coupon_pct, gross_yield_pct) when the gross yield is positive (a gilt
  priced above par has coupon_pct > YTM, and only the YTM is income in the
  yield sense). If coupon_pct is omitted, the whole gross yield is treated
  as taxable coupon (conservative).
* GIA t_bill: no coupon; the discount return is a CGT-exempt capital gain,
  so net yield = gross yield.
* GIA liquid_equity: taxed at income_tax_rate_pct with no PSA (the PSA
  covers savings interest, not dividends or gains).
* Negative gross yields are never taxed and pass through unchanged.

FSCS
----
* Deposit types are instant_cash and notice_cash. Only those, and only when
  fscs_protected is True, count as protected deposits. money_market,
  short_gilt, t_bill and liquid_equity are investments, not deposits, and
  are excluded from the FSCS audit entirely.
* Balances are grouped by institution, which the caller must supply as the
  banking licence holder (brands sharing a licence share one limit).
* protected = min(protected deposits, limit); unprotected = total deposits
  at the institution - protected. Unprotected deposit balances
  (fscs_protected False) therefore always count as unprotected.

Obligation matching
-------------------
* Obligations are processed by due_date, then priority (essential, planned,
  discretionary), then input order.
* An instrument can fund an obligation when its availability date is on or
  before the due date and, if it has a maturity_date, that maturity is on or
  before the due date.
* Eligible instruments are consumed in order of longest settlement first,
  then earliest maturity (undated last), then input order, so instant cash
  is preserved for obligations that nothing else can fund. Balances are
  consumed partially and never counted twice.

Report
------
* cash_drag_vs_benchmark_gbp = sum over instruments of
  balance x (benchmark_rate_pct - gross_yield_pct) / 100. Positive means the
  ladder earns less than the benchmark; negative means it earns more.
* Emergency runway considers monthly bills in arrears, starting one calendar
  month after the valuation date, independently of the listed obligations.
  It ends at the first shortfall. balance_months is the unconstrained ratio.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Literal, get_args

ZERO = Decimal(0)
HUNDRED = Decimal(100)
PRECISION = 50

InstrumentType = Literal[
    "instant_cash",
    "notice_cash",
    "money_market",
    "short_gilt",
    "t_bill",
    "liquid_equity",
]
TaxWrapper = Literal["gia", "isa", "sipp"]
Priority = Literal["essential", "planned", "discretionary"]

INSTRUMENT_TYPES: tuple[str, ...] = get_args(InstrumentType)
TAX_WRAPPERS: tuple[str, ...] = get_args(TaxWrapper)
PRIORITIES: tuple[str, ...] = get_args(Priority)
DEPOSIT_TYPES: frozenset[str] = frozenset({"instant_cash", "notice_cash"})
SAVINGS_INCOME_TYPES: frozenset[str] = frozenset(
    {"instant_cash", "notice_cash", "money_market", "short_gilt"}
)
PRIORITY_RANK: dict[str, int] = {name: rank for rank, name in enumerate(PRIORITIES)}

# https://www.fscs.org.uk/what-we-cover/banks-building-societies/
DEFAULT_FSCS_LIMIT_GBP = Decimal("120000")
JOINT_FSCS_LIMIT_GBP = 2 * DEFAULT_FSCS_LIMIT_GBP
TEMPORARY_HIGH_BALANCE_LIMIT_GBP = Decimal("1400000")


def deposit_limit(day: date) -> Decimal:
    if day >= date(2025, 12, 1):
        return DEFAULT_FSCS_LIMIT_GBP
    if day >= date(2017, 1, 30):
        return Decimal("85000")
    raise LiquidityLadderInputError("Specify a protection limit before 30 January 2017")


# (tier label, lower bound inclusive, upper bound inclusive or None)
LADDER_TIERS: tuple[tuple[str, int, int | None], ...] = (
    ("T+0 instant", 0, 0),
    ("1-7 days", 1, 7),
    ("8-31 days", 8, 31),
    ("32-95 days", 32, 95),
    ("96+ days", 96, None),
)


class LiquidityLadderInputError(ValueError):
    """Raised when a liquidity ladder input is the right type but invalid."""


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(f"{name} must be a Decimal, not {type(value).__name__}")
    if isinstance(value, int):
        return Decimal(value)
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal, not {type(value).__name__}")
    if not value.is_finite():
        raise LiquidityLadderInputError(f"{name} must be finite")
    return value


def _money(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO:
        raise LiquidityLadderInputError(f"{name} must not be negative")
    return result


def _text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, not {type(value).__name__}")
    if not value.strip():
        raise LiquidityLadderInputError(f"{name} must not be empty")
    return value


def _choice(value: object, name: str, choices: tuple[str, ...]) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, not {type(value).__name__}")
    if value not in choices:
        raise LiquidityLadderInputError(
            f"{name} must be one of {', '.join(choices)}, got {value!r}"
        )
    return value


def _int(value: object, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if value < minimum:
        raise LiquidityLadderInputError(f"{name} must be at least {minimum}")
    return value


def _date(value: object, name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise TypeError(f"{name} must be a datetime.date, not {type(value).__name__}")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, not {type(value).__name__}")
    return value


def _tax_rate(value: object, name: str = "income_tax_rate_pct") -> Decimal:
    result = _decimal(value, name)
    if result < ZERO or result > HUNDRED:
        raise LiquidityLadderInputError(f"{name} must be between 0 and 100")
    return result


def _add_days(start: date, days: int, name: str) -> date:
    try:
        return start + timedelta(days=days)
    except OverflowError as exc:
        raise LiquidityLadderInputError(f"{name} is too far in the future") from exc


@dataclass(frozen=True)
class LiquidityInstrument:
    """One liquid holding. coupon_pct is the annual coupon rate of a gilt."""

    name: str
    institution: str
    instrument_type: InstrumentType
    balance_gbp: Decimal
    gross_yield_pct: Decimal
    settlement_days: int
    maturity_date: date | None
    tax_wrapper: TaxWrapper
    fscs_protected: bool = True
    coupon_pct: Decimal | None = None

    def __post_init__(self) -> None:
        _text(self.name, "name")
        _text(self.institution, "institution")
        _choice(self.instrument_type, "instrument_type", INSTRUMENT_TYPES)
        object.__setattr__(self, "balance_gbp", _money(self.balance_gbp, "balance_gbp"))
        object.__setattr__(
            self, "gross_yield_pct", _decimal(self.gross_yield_pct, "gross_yield_pct")
        )
        _int(self.settlement_days, "settlement_days")
        if self.maturity_date is not None:
            _date(self.maturity_date, "maturity_date")
        _choice(self.tax_wrapper, "tax_wrapper", TAX_WRAPPERS)
        _bool(self.fscs_protected, "fscs_protected")
        if self.coupon_pct is not None:
            object.__setattr__(
                self, "coupon_pct", _money(self.coupon_pct, "coupon_pct")
            )


@dataclass(frozen=True)
class CashObligation:
    """A future cash need."""

    label: str
    due_date: date
    amount_gbp: Decimal
    priority: Priority

    def __post_init__(self) -> None:
        _text(self.label, "label")
        _date(self.due_date, "due_date")
        object.__setattr__(self, "amount_gbp", _money(self.amount_gbp, "amount_gbp"))
        _choice(self.priority, "priority", PRIORITIES)


@dataclass(frozen=True)
class FscsExposure:
    """Deposit exposure at one banking licence."""

    institution: str
    total_cash_gbp: Decimal
    protected_gbp: Decimal
    unprotected_gbp: Decimal
    limit_gbp: Decimal = DEFAULT_FSCS_LIMIT_GBP


@dataclass(frozen=True)
class LadderBucket:
    """Holdings grouped by settlement tier."""

    tier_label: str
    max_settlement_days: int
    balance_gbp: Decimal
    share_pct: Decimal
    weighted_gross_yield_pct: Decimal
    weighted_net_yield_pct: Decimal
    instruments: tuple[str, ...]


@dataclass(frozen=True)
class ObligationCoverage:
    """How much of one obligation the ladder can fund by its due date."""

    label: str
    due_date: date
    amount_gbp: Decimal
    covered_gbp: Decimal
    shortfall_gbp: Decimal
    is_fully_covered: bool
    funding_sources: tuple[str, ...]


@dataclass(frozen=True)
class LiquidityLadderReport:
    """Full liquidity ladder result."""

    as_of_date: date
    total_liquid_gbp: Decimal
    weighted_gross_yield_pct: Decimal
    weighted_net_yield_pct: Decimal
    annual_gross_income_gbp: Decimal
    annual_net_income_gbp: Decimal
    cash_drag_vs_benchmark_gbp: Decimal
    emergency_months_covered: Decimal | None
    balance_months: Decimal | None
    buckets: tuple[LadderBucket, ...]
    fscs_exposures: tuple[FscsExposure, ...]
    total_unprotected_cash_gbp: Decimal
    obligation_coverages: tuple[ObligationCoverage, ...]
    unfunded_obligations_gbp: Decimal


def _require_instruments(
    instruments: Sequence[LiquidityInstrument],
) -> tuple[LiquidityInstrument, ...]:
    if isinstance(instruments, (str, bytes)) or not isinstance(instruments, Sequence):
        raise TypeError("instruments must be a sequence of LiquidityInstrument")
    for item in instruments:
        if not isinstance(item, LiquidityInstrument):
            raise TypeError("instruments must contain LiquidityInstrument values")
    return tuple(instruments)


def _require_obligations(
    obligations: Sequence[CashObligation],
) -> tuple[CashObligation, ...]:
    if isinstance(obligations, (str, bytes)) or not isinstance(obligations, Sequence):
        raise TypeError("obligations must be a sequence of CashObligation")
    for item in obligations:
        if not isinstance(item, CashObligation):
            raise TypeError("obligations must contain CashObligation values")
    return tuple(obligations)


def _taxable_yield_pct(instrument: LiquidityInstrument) -> Decimal | None:
    """Taxable part of the gross yield, or None when the yield is tax-free.

    Returns a non-negative percentage of the balance.
    """
    if instrument.tax_wrapper in ("isa", "sipp"):
        return None
    gross = instrument.gross_yield_pct
    if gross <= ZERO:
        return None
    kind = instrument.instrument_type
    if kind == "t_bill":
        return None
    if kind == "short_gilt" and instrument.coupon_pct is not None:
        return min(instrument.coupon_pct, gross)
    return gross


def _psa_eligible(instrument: LiquidityInstrument) -> bool:
    return instrument.instrument_type in SAVINGS_INCOME_TYPES


def _net_yield(
    instrument: LiquidityInstrument,
    tax_rate_pct: Decimal,
    psa_gbp: Decimal,
) -> tuple[Decimal, Decimal]:
    """Return (net yield pct, PSA consumed) for one instrument."""
    balance = instrument.balance_gbp
    gross = instrument.gross_yield_pct
    taxable_pct = _taxable_yield_pct(instrument)
    if taxable_pct is None or taxable_pct == ZERO or balance == ZERO:
        return gross, ZERO
    with localcontext() as ctx:
        ctx.prec = PRECISION
        taxable_income = balance * taxable_pct / HUNDRED
        sheltered = ZERO
        if _psa_eligible(instrument):
            sheltered = min(taxable_income, psa_gbp)
        tax = (taxable_income - sheltered) * tax_rate_pct / HUNDRED
        net_income = balance * gross / HUNDRED - tax
        return net_income / balance * HUNDRED, sheltered


def compute_net_yield_pct(
    instrument: LiquidityInstrument,
    *,
    income_tax_rate_pct: Decimal = Decimal("45"),
    personal_savings_allowance_gbp: Decimal = Decimal("0"),
) -> Decimal:
    """After-tax annual yield of one instrument, in percent.

    See the module docstring for the tax rules. The PSA is applied to this
    instrument alone.
    """
    if not isinstance(instrument, LiquidityInstrument):
        raise TypeError("instrument must be a LiquidityInstrument")
    tax_rate = _tax_rate(income_tax_rate_pct)
    psa = _money(personal_savings_allowance_gbp, "personal_savings_allowance_gbp")
    net, _ = _net_yield(instrument, tax_rate, psa)
    return net


def _portfolio_net_yields(
    instruments: Sequence[LiquidityInstrument],
    tax_rate_pct: Decimal,
    psa_gbp: Decimal,
) -> list[Decimal]:
    """Net yields with one shared PSA, allocated to the highest taxed yields first."""
    order = sorted(
        range(len(instruments)),
        key=lambda i: (
            -(_taxable_yield_pct(instruments[i]) or ZERO),
            i,
        ),
    )
    result = [ZERO] * len(instruments)
    remaining = psa_gbp
    for i in order:
        net, used = _net_yield(instruments[i], tax_rate_pct, remaining)
        result[i] = net
        remaining -= used
    return result


def audit_fscs_protection(
    instruments: Sequence[LiquidityInstrument],
    *,
    fscs_limit_gbp: Decimal = DEFAULT_FSCS_LIMIT_GBP,
    temporary_high_balance_limit_gbp: Decimal | None = None,
) -> tuple[FscsExposure, ...]:
    """Group bank deposits by institution and flag amounts above the FSCS limit.

    The standalone default is the current individual limit. When a verified
    temporary_high_balance_limit_gbp is given for eligible deposits, it
    replaces the limit, covering temporary high balances. Results are sorted
    by institution.
    """
    items = _require_instruments(instruments)
    limit = _money(fscs_limit_gbp, "fscs_limit_gbp")
    if temporary_high_balance_limit_gbp is not None:
        limit = _money(
            temporary_high_balance_limit_gbp, "temporary_high_balance_limit_gbp"
        )
    totals: dict[str, list[Decimal]] = {}
    for item in items:
        if item.instrument_type not in DEPOSIT_TYPES:
            continue
        row = totals.setdefault(item.institution, [ZERO, ZERO])
        row[0] += item.balance_gbp
        if item.fscs_protected:
            row[1] += item.balance_gbp
    exposures = []
    for institution in sorted(totals):
        total, eligible = totals[institution]
        protected = min(eligible, limit)
        exposures.append(
            FscsExposure(
                institution=institution,
                total_cash_gbp=total,
                protected_gbp=protected,
                unprotected_gbp=total - protected,
                limit_gbp=limit,
            )
        )
    return tuple(exposures)


def _available_on(item: LiquidityInstrument, as_of: date) -> date:
    settled = _add_days(as_of, item.settlement_days, "settlement_days")
    return max(settled, item.maturity_date or as_of)


def _runway(items, as_of, spend):
    """A balance arriving after the first missed bill cannot fund that bill."""
    available = ZERO
    for item in sorted(items, key=lambda i: _available_on(i, as_of)):
        arrival = _available_on(item, as_of)
        months = (arrival.year - as_of.year) * 12 + arrival.month - as_of.month
        due_day = min(as_of.day, monthrange(arrival.year, arrival.month)[1])
        bills_before = max(0, months - int(arrival.day <= due_day))
        if available < spend * bills_before:
            break
        available += item.balance_gbp
    return available / spend


def match_obligations(
    instruments: Sequence[LiquidityInstrument],
    obligations: Sequence[CashObligation],
    *,
    as_of_date: date,
) -> tuple[ObligationCoverage, ...]:
    """Greedily fund obligations in due-date order without double-counting.

    Results are returned in processing order (due date, priority, input order).
    """
    items = _require_instruments(instruments)
    needs = _require_obligations(obligations)
    as_of = _date(as_of_date, "as_of_date")
    available = [_available_on(item, as_of) for item in items]
    remaining = [item.balance_gbp for item in items]

    order = sorted(
        range(len(needs)),
        key=lambda j: (needs[j].due_date, PRIORITY_RANK[needs[j].priority], j),
    )
    results: list[ObligationCoverage] = []
    with localcontext() as ctx:
        ctx.prec = PRECISION
        for j in order:
            need = needs[j]
            eligible = [
                i
                for i, item in enumerate(items)
                if remaining[i] > ZERO and available[i] <= need.due_date
            ]
            eligible.sort(
                key=lambda i: (
                    -items[i].settlement_days,
                    items[i].maturity_date is None,
                    items[i].maturity_date or date.max,
                    i,
                )
            )
            left = need.amount_gbp
            covered = ZERO
            sources: list[str] = []
            for i in eligible:
                if left <= ZERO:
                    break
                take = min(remaining[i], left)
                if take <= ZERO:
                    continue
                remaining[i] -= take
                left -= take
                covered += take
                if items[i].name not in sources:
                    sources.append(items[i].name)
            shortfall = need.amount_gbp - covered
            results.append(
                ObligationCoverage(
                    label=need.label,
                    due_date=need.due_date,
                    amount_gbp=need.amount_gbp,
                    covered_gbp=covered,
                    shortfall_gbp=shortfall,
                    is_fully_covered=shortfall == ZERO,
                    funding_sources=tuple(sources),
                )
            )
    return tuple(results)


def _tier_index(settlement_days: int) -> int:
    for index, (_, lower, upper) in enumerate(LADDER_TIERS):
        if settlement_days >= lower and (upper is None or settlement_days <= upper):
            return index
    raise LiquidityLadderInputError("settlement_days does not fit any tier")


def build_liquidity_ladder(
    instruments: Sequence[LiquidityInstrument],
    *,
    as_of_date: date,
    obligations: Sequence[CashObligation] = (),
    monthly_essential_spend_gbp: Decimal | None = None,
    benchmark_rate_pct: Decimal = Decimal("4.50"),
    income_tax_rate_pct: Decimal = Decimal("45"),
    fscs_limit_gbp: Decimal | None = None,
    personal_savings_allowance_gbp: Decimal = Decimal("0"),
) -> LiquidityLadderReport:
    """Build the liquidity ladder, FSCS audit and obligation coverage report.

    One personal savings allowance is shared across all taxable savings
    income in the ladder.
    """
    items = _require_instruments(instruments)
    needs = _require_obligations(obligations)
    as_of = _date(as_of_date, "as_of_date")
    benchmark = _decimal(benchmark_rate_pct, "benchmark_rate_pct")
    tax_rate = _tax_rate(income_tax_rate_pct)
    limit = (
        deposit_limit(as_of)
        if fscs_limit_gbp is None
        else _money(fscs_limit_gbp, "fscs_limit_gbp")
    )
    psa = _money(personal_savings_allowance_gbp, "personal_savings_allowance_gbp")
    spend: Decimal | None = None
    if monthly_essential_spend_gbp is not None:
        spend = _money(monthly_essential_spend_gbp, "monthly_essential_spend_gbp")
        if spend == ZERO:
            raise LiquidityLadderInputError(
                "monthly_essential_spend_gbp must be positive"
            )

    net_yields = _portfolio_net_yields(items, tax_rate, psa)

    with localcontext() as ctx:
        ctx.prec = PRECISION
        total = sum((item.balance_gbp for item in items), ZERO)
        gross_income = sum(
            (item.balance_gbp * item.gross_yield_pct / HUNDRED for item in items),
            ZERO,
        )
        net_income = sum(
            (
                item.balance_gbp * net / HUNDRED
                for item, net in zip(items, net_yields, strict=True)
            ),
            ZERO,
        )
        drag = sum(
            (
                item.balance_gbp * (benchmark - item.gross_yield_pct) / HUNDRED
                for item in items
            ),
            ZERO,
        )
        if total > ZERO:
            weighted_gross = gross_income / total * HUNDRED
            weighted_net = net_income / total * HUNDRED
        else:
            weighted_gross = ZERO
            weighted_net = ZERO
        months = total / spend if spend is not None else None

        buckets: list[LadderBucket] = []
        for index, (label, _, upper) in enumerate(LADDER_TIERS):
            members = [
                i
                for i, item in enumerate(items)
                if _tier_index(item.settlement_days) == index
            ]
            balance = sum((items[i].balance_gbp for i in members), ZERO)
            bucket_gross = sum(
                (
                    items[i].balance_gbp * items[i].gross_yield_pct / HUNDRED
                    for i in members
                ),
                ZERO,
            )
            bucket_net = sum(
                (items[i].balance_gbp * net_yields[i] / HUNDRED for i in members), ZERO
            )
            if balance > ZERO:
                gross_yield = bucket_gross / balance * HUNDRED
                net_yield = bucket_net / balance * HUNDRED
            else:
                gross_yield = ZERO
                net_yield = ZERO
            if upper is None:
                tier_max = max(
                    [items[i].settlement_days for i in members] + [LADDER_TIERS[-1][1]]
                )
            else:
                tier_max = upper
            buckets.append(
                LadderBucket(
                    tier_label=label,
                    max_settlement_days=tier_max,
                    balance_gbp=balance,
                    share_pct=balance / total * HUNDRED if total > ZERO else ZERO,
                    weighted_gross_yield_pct=gross_yield,
                    weighted_net_yield_pct=net_yield,
                    instruments=tuple(items[i].name for i in members),
                )
            )

    exposures = audit_fscs_protection(items, fscs_limit_gbp=limit)
    unprotected = sum((e.unprotected_gbp for e in exposures), ZERO)
    coverages = match_obligations(items, needs, as_of_date=as_of)
    unfunded = sum((c.shortfall_gbp for c in coverages), ZERO)

    return LiquidityLadderReport(
        as_of_date=as_of,
        total_liquid_gbp=total,
        weighted_gross_yield_pct=weighted_gross,
        weighted_net_yield_pct=weighted_net,
        annual_gross_income_gbp=gross_income,
        annual_net_income_gbp=net_income,
        cash_drag_vs_benchmark_gbp=drag,
        emergency_months_covered=None
        if spend is None
        else _runway(items, as_of, spend),
        balance_months=months,
        buckets=tuple(buckets),
        fscs_exposures=exposures,
        total_unprotected_cash_gbp=unprotected,
        obligation_coverages=coverages,
        unfunded_obligations_gbp=unfunded,
    )
