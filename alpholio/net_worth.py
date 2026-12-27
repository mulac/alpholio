"""Decimal-exact UK net-worth and holistic balance sheet engine.

Standalone and pure standard library. Monetary inputs must be
:class:`decimal.Decimal` (``int`` is accepted and converted); ``float`` inputs
raise ``TypeError`` so binary rounding never enters a calculation, and other
invalid values raise :class:`NetWorthInputError`. Results are frozen
dataclasses exposing ``to_dict()``, which serialises ``Decimal`` values as
strings and ``date`` values as ISO strings.

Definitions
-----------
* GBP value of an item is ``native amount * fx_to_gbp``.
* An asset is *unvested* when ``vested`` is ``False`` (typically unvested
  equity compensation). Unvested assets are always reported as
  ``unvested_equity_gbp`` but are excluded from every total and breakdown
  unless the snapshot sets ``include_unvested=True``.
* Liquid assets: included assets whose liquidity is ``instant`` or
  ``t_plus_2``.
* Short-term non-mortgage liabilities: ``credit_card``, ``tax_payable``,
  ``personal_loan`` and ``other``. Student loans and mortgages are treated as
  long-term debt.
* Liquid net worth = liquid assets - short-term non-mortgage liabilities.
* Primary residence = assets with wrapper ``primary_residence``.
* Investable net worth = vested assets excluding the primary residence, minus
  all liabilities except ``mortgage_primary``. Unvested equity is always
  excluded here, even when ``include_unvested`` is ``True``.
* Property = assets with asset class ``property`` or wrapper
  ``primary_residence`` / ``btl_property``; property debt = ``mortgage_primary``
  and ``mortgage_btl`` liabilities.
* Tax buckets: ``tax_free`` (ISA, LISA, JISA, primary residence),
  ``tax_deferred`` (SIPP, workplace pension) and ``taxable`` (everything else).
* Emergency runway = instant-liquidity cash / monthly core expenses.

Illustrations only; not financial advice.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal, localcontext
from types import MappingProxyType
from typing import cast

ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
DAYS_PER_YEAR = Decimal("365.25")

ASSET_CLASSES = frozenset(
    {
        "cash",
        "equities",
        "bonds",
        "property",
        "equity_comp",
        "pension",
        "alternatives",
        "other",
    }
)
WRAPPERS = frozenset(
    {
        "isa",
        "lisa",
        "jisa",
        "sipp",
        "workplace_pension",
        "gia",
        "bank",
        "primary_residence",
        "btl_property",
        "unwrapped",
        "other",
    }
)
LIQUIDITY_LEVELS = frozenset(
    {"instant", "t_plus_2", "notice", "locked_pension", "illiquid"}
)
LIQUID_LEVELS = frozenset({"instant", "t_plus_2"})
LIABILITY_CLASSES = frozenset(
    {
        "mortgage_primary",
        "mortgage_btl",
        "student_loan",
        "personal_loan",
        "credit_card",
        "tax_payable",
        "other",
    }
)
MORTGAGE_CLASSES = frozenset({"mortgage_primary", "mortgage_btl"})
SHORT_TERM_LIABILITY_CLASSES = frozenset(
    {"credit_card", "tax_payable", "personal_loan", "other"}
)
TAX_FREE_WRAPPERS = frozenset({"isa", "lisa", "jisa", "primary_residence"})
TAX_DEFERRED_WRAPPERS = frozenset({"sipp", "workplace_pension"})

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class NetWorthInputError(ValueError):
    """Raised when a balance sheet input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal or int")
    if isinstance(value, bool):
        raise NetWorthInputError(f"{name} must be a Decimal")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    else:
        raise NetWorthInputError(f"{name} must be a Decimal")
    if not result.is_finite():
        raise NetWorthInputError(f"{name} must be finite")
    return result


def _non_negative(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO:
        raise NetWorthInputError(f"{name} must be non-negative")
    return result


def _optional_non_negative(value: object, name: str) -> Decimal | None:
    if value is None:
        return None
    return _non_negative(value, name)


def _positive(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result <= ZERO:
        raise NetWorthInputError(f"{name} must be positive")
    return result


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise NetWorthInputError(f"{name} must be a non-empty string")
    return value


def _choice(value: object, name: str, allowed: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise NetWorthInputError(f"{name} must be one of {', '.join(sorted(allowed))}")
    return value


def _currency(value: object, name: str) -> str:
    if not isinstance(value, str) or not _CURRENCY_RE.match(value):
        raise NetWorthInputError(f"{name} must be a 3-letter uppercase ISO code")
    return value


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise NetWorthInputError(f"{name} must be a bool")
    return value


def _fx(value: object, currency: str, name: str) -> Decimal:
    rate = _positive(value, name)
    if currency == "GBP" and rate != ONE:
        raise NetWorthInputError(f"{name} must be 1 for GBP amounts")
    return rate


def _date(value: object, name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise NetWorthInputError(f"{name} must be a datetime.date")
    return value


def _divide(numerator: Decimal, denominator: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 34
        return numerator / denominator


def _pct(part: Decimal, whole: Decimal) -> Decimal | None:
    if whole == ZERO:
        return None
    return _divide(part * HUNDRED, whole)


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        items = cast(Sequence[object], value)
        return [_jsonable(v) for v in items]
    return value


class _Serializable:
    def to_dict(self) -> dict[str, object]:
        """Return a JSON-ready dict (Decimal as str, date as ISO str)."""
        return cast(dict[str, object], _jsonable(self))


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AssetItem(_Serializable):
    id: str
    name: str
    asset_class: str
    wrapper: str
    liquidity: str
    currency: str
    value_native: Decimal
    fx_to_gbp: Decimal = ONE
    cost_basis_gbp: Decimal | None = None
    vested: bool = True

    def __post_init__(self) -> None:
        _text(self.id, "asset id")
        _text(self.name, f"asset {self.id} name")
        _choice(self.asset_class, f"asset {self.id} asset_class", ASSET_CLASSES)
        _choice(self.wrapper, f"asset {self.id} wrapper", WRAPPERS)
        _choice(self.liquidity, f"asset {self.id} liquidity", LIQUIDITY_LEVELS)
        currency = _currency(self.currency, f"asset {self.id} currency")
        object.__setattr__(
            self,
            "value_native",
            _non_negative(self.value_native, f"asset {self.id} value_native"),
        )
        object.__setattr__(
            self,
            "fx_to_gbp",
            _fx(self.fx_to_gbp, currency, f"asset {self.id} fx_to_gbp"),
        )
        object.__setattr__(
            self,
            "cost_basis_gbp",
            _optional_non_negative(
                self.cost_basis_gbp, f"asset {self.id} cost_basis_gbp"
            ),
        )
        _bool(self.vested, f"asset {self.id} vested")

    @property
    def value_gbp(self) -> Decimal:
        return self.value_native * self.fx_to_gbp

    @property
    def is_primary_residence(self) -> bool:
        return self.wrapper == "primary_residence"

    @property
    def is_property(self) -> bool:
        return self.asset_class == "property" or self.wrapper in (
            "primary_residence",
            "btl_property",
        )

    @property
    def tax_bucket(self) -> str:
        if self.wrapper in TAX_FREE_WRAPPERS:
            return "tax_free"
        if self.wrapper in TAX_DEFERRED_WRAPPERS:
            return "tax_deferred"
        return "taxable"


@dataclass(frozen=True)
class LiabilityItem(_Serializable):
    id: str
    name: str
    liability_class: str
    currency: str
    balance_native: Decimal
    fx_to_gbp: Decimal = ONE
    apr_pct: Decimal | None = None
    monthly_payment_gbp: Decimal | None = None
    linked_asset_id: str | None = None

    def __post_init__(self) -> None:
        _text(self.id, "liability id")
        _text(self.name, f"liability {self.id} name")
        _choice(
            self.liability_class,
            f"liability {self.id} liability_class",
            LIABILITY_CLASSES,
        )
        currency = _currency(self.currency, f"liability {self.id} currency")
        object.__setattr__(
            self,
            "balance_native",
            _non_negative(self.balance_native, f"liability {self.id} balance_native"),
        )
        object.__setattr__(
            self,
            "fx_to_gbp",
            _fx(self.fx_to_gbp, currency, f"liability {self.id} fx_to_gbp"),
        )
        object.__setattr__(
            self,
            "apr_pct",
            _optional_non_negative(self.apr_pct, f"liability {self.id} apr_pct"),
        )
        object.__setattr__(
            self,
            "monthly_payment_gbp",
            _optional_non_negative(
                self.monthly_payment_gbp, f"liability {self.id} monthly_payment_gbp"
            ),
        )
        if self.linked_asset_id is not None:
            _text(self.linked_asset_id, f"liability {self.id} linked_asset_id")

    @property
    def balance_gbp(self) -> Decimal:
        return self.balance_native * self.fx_to_gbp

    @property
    def is_mortgage(self) -> bool:
        return self.liability_class in MORTGAGE_CLASSES


def _typed_tuple[T](value: object, kind: type[T], name: str) -> tuple[T, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise NetWorthInputError(f"{name} must be a sequence of {kind.__name__}")
    items = tuple(cast(Iterable[object], value))
    for item in items:
        if not isinstance(item, kind):
            raise NetWorthInputError(f"{name} must contain only {kind.__name__}")
    return cast(tuple[T, ...], items)


def _unique_ids(ids: Iterable[str], kind: str) -> None:
    seen: set[str] = set()
    for item_id in ids:
        if item_id in seen:
            raise NetWorthInputError(f"duplicate {kind} id {item_id!r}")
        seen.add(item_id)


@dataclass(frozen=True)
class NetWorthSnapshot(_Serializable):
    as_of: date
    assets: tuple[AssetItem, ...]
    liabilities: tuple[LiabilityItem, ...] = ()
    monthly_core_expenses_gbp: Decimal | None = None
    include_unvested: bool = False

    def __post_init__(self) -> None:
        _date(self.as_of, "as_of")
        assets = _typed_tuple(self.assets, AssetItem, "assets")
        liabilities = _typed_tuple(self.liabilities, LiabilityItem, "liabilities")
        object.__setattr__(self, "assets", assets)
        object.__setattr__(self, "liabilities", liabilities)
        _unique_ids((a.id for a in assets), "asset")
        _unique_ids((item.id for item in liabilities), "liability")
        asset_ids = {a.id for a in assets}
        for liability in liabilities:
            linked = liability.linked_asset_id
            if linked is not None and linked not in asset_ids:
                raise NetWorthInputError(
                    f"liability {liability.id} linked_asset_id {linked!r} "
                    "does not match any asset"
                )
        if self.monthly_core_expenses_gbp is not None:
            object.__setattr__(
                self,
                "monthly_core_expenses_gbp",
                _positive(self.monthly_core_expenses_gbp, "monthly_core_expenses_gbp"),
            )
        _bool(self.include_unvested, "include_unvested")


# ---------------------------------------------------------------------------
# Result models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BreakdownEntry(_Serializable):
    amount_gbp: Decimal
    share_pct: Decimal


@dataclass(frozen=True)
class NetWorthStatement(_Serializable):
    as_of: date
    include_unvested: bool
    total_assets_gbp: Decimal
    total_liabilities_gbp: Decimal
    net_worth_gbp: Decimal
    liquid_assets_gbp: Decimal
    liquid_net_worth_gbp: Decimal
    investable_net_worth_gbp: Decimal
    property_gross_gbp: Decimal
    property_debt_gbp: Decimal
    property_equity_gbp: Decimal
    property_ltv_pct: Decimal | None
    unvested_equity_gbp: Decimal
    by_asset_class: Mapping[str, BreakdownEntry]
    by_wrapper: Mapping[str, BreakdownEntry]
    by_tax_bucket: Mapping[str, BreakdownEntry]
    by_liquidity: Mapping[str, BreakdownEntry]
    by_currency: Mapping[str, BreakdownEntry]
    debt_to_asset_pct: Decimal | None
    emergency_runway_months: Decimal | None
    monthly_debt_service_gbp: Decimal
    weighted_avg_debt_apr_pct: Decimal | None


@dataclass(frozen=True)
class NetWorthDelta(_Serializable):
    earlier_as_of: date
    later_as_of: date
    elapsed_days: int
    total_assets_delta_gbp: Decimal
    total_assets_delta_pct: Decimal | None
    total_liabilities_delta_gbp: Decimal
    total_liabilities_delta_pct: Decimal | None
    net_worth_delta_gbp: Decimal
    net_worth_delta_pct: Decimal | None
    liquid_net_worth_delta_gbp: Decimal
    liquid_net_worth_delta_pct: Decimal | None
    property_equity_delta_gbp: Decimal
    property_equity_delta_pct: Decimal | None
    annualised_growth_pct: Decimal | None
    savings_contribution_gbp: Decimal | None
    market_and_revaluation_gbp: Decimal | None
    savings_share_pct: Decimal | None


@dataclass(frozen=True)
class MilestoneProgress(_Serializable):
    net_worth_gbp: Decimal
    target_net_worth_gbp: Decimal
    net_worth_gap_gbp: Decimal
    net_worth_progress_pct: Decimal
    net_worth_reached: bool
    liquid_net_worth_gbp: Decimal
    target_liquid_gbp: Decimal | None
    liquid_gap_gbp: Decimal | None
    liquid_progress_pct: Decimal | None
    liquid_reached: bool | None


# ---------------------------------------------------------------------------
# Core computation
# ---------------------------------------------------------------------------


def _breakdown(
    groups: Mapping[str, Decimal], total: Decimal
) -> Mapping[str, BreakdownEntry]:
    ordered = sorted(groups.items())
    shares = {key: _pct(amount, total) or ZERO for key, amount in ordered}
    if total > ZERO and ordered:
        # Push the rounding residue onto the largest bucket so shares sum to 100.
        residue = HUNDRED - sum(shares.values(), ZERO)
        if residue != ZERO:
            largest = max(ordered, key=lambda kv: (kv[1], kv[0]))[0]
            shares[largest] += residue
    entries = {key: BreakdownEntry(amount, shares[key]) for key, amount in ordered}
    return MappingProxyType(entries)


def compute_net_worth(snapshot: NetWorthSnapshot) -> NetWorthStatement:
    """Compute the full balance sheet statement for one snapshot."""
    if not isinstance(snapshot, NetWorthSnapshot):
        raise NetWorthInputError("snapshot must be a NetWorthSnapshot")

    included = [a for a in snapshot.assets if a.vested or snapshot.include_unvested]
    unvested = sum((a.value_gbp for a in snapshot.assets if not a.vested), ZERO)

    total_assets = sum((a.value_gbp for a in included), ZERO)
    total_liabilities = sum((i.balance_gbp for i in snapshot.liabilities), ZERO)

    liquid_assets = sum(
        (a.value_gbp for a in included if a.liquidity in LIQUID_LEVELS), ZERO
    )
    short_term = sum(
        (
            i.balance_gbp
            for i in snapshot.liabilities
            if i.liability_class in SHORT_TERM_LIABILITY_CLASSES
        ),
        ZERO,
    )

    investable_assets = sum(
        (
            a.value_gbp
            for a in snapshot.assets
            if a.vested and not a.is_primary_residence
        ),
        ZERO,
    )
    non_primary_debt = sum(
        (
            i.balance_gbp
            for i in snapshot.liabilities
            if i.liability_class != "mortgage_primary"
        ),
        ZERO,
    )

    property_gross = sum((a.value_gbp for a in included if a.is_property), ZERO)
    property_debt = sum(
        (i.balance_gbp for i in snapshot.liabilities if i.is_mortgage), ZERO
    )

    by_class: dict[str, Decimal] = {}
    by_wrapper: dict[str, Decimal] = {}
    by_tax: dict[str, Decimal] = {}
    by_liquidity: dict[str, Decimal] = {}
    by_currency: dict[str, Decimal] = {}
    for asset in included:
        value = asset.value_gbp
        by_class[asset.asset_class] = by_class.get(asset.asset_class, ZERO) + value
        by_wrapper[asset.wrapper] = by_wrapper.get(asset.wrapper, ZERO) + value
        by_tax[asset.tax_bucket] = by_tax.get(asset.tax_bucket, ZERO) + value
        by_liquidity[asset.liquidity] = by_liquidity.get(asset.liquidity, ZERO) + value
        by_currency[asset.currency] = by_currency.get(asset.currency, ZERO) + value

    runway: Decimal | None = None
    if snapshot.monthly_core_expenses_gbp is not None:
        instant_cash = sum(
            (
                a.value_gbp
                for a in included
                if a.asset_class == "cash" and a.liquidity == "instant"
            ),
            ZERO,
        )
        runway = _divide(instant_cash, snapshot.monthly_core_expenses_gbp)

    debt_service = sum(
        (
            i.monthly_payment_gbp
            for i in snapshot.liabilities
            if i.monthly_payment_gbp is not None
        ),
        ZERO,
    )
    rated = [i for i in snapshot.liabilities if i.apr_pct is not None]
    rated_balance = sum((i.balance_gbp for i in rated), ZERO)
    weighted_apr: Decimal | None = None
    if rated_balance > ZERO:
        weighted_sum = sum(
            (i.balance_gbp * cast(Decimal, i.apr_pct) for i in rated), ZERO
        )
        weighted_apr = _divide(weighted_sum, rated_balance)

    return NetWorthStatement(
        as_of=snapshot.as_of,
        include_unvested=snapshot.include_unvested,
        total_assets_gbp=total_assets,
        total_liabilities_gbp=total_liabilities,
        net_worth_gbp=total_assets - total_liabilities,
        liquid_assets_gbp=liquid_assets,
        liquid_net_worth_gbp=liquid_assets - short_term,
        investable_net_worth_gbp=investable_assets - non_primary_debt,
        property_gross_gbp=property_gross,
        property_debt_gbp=property_debt,
        property_equity_gbp=property_gross - property_debt,
        property_ltv_pct=_pct(property_debt, property_gross),
        unvested_equity_gbp=unvested,
        by_asset_class=_breakdown(by_class, total_assets),
        by_wrapper=_breakdown(by_wrapper, total_assets),
        by_tax_bucket=_breakdown(by_tax, total_assets),
        by_liquidity=_breakdown(by_liquidity, total_assets),
        by_currency=_breakdown(by_currency, total_assets),
        debt_to_asset_pct=_pct(total_liabilities, total_assets),
        emergency_runway_months=runway,
        monthly_debt_service_gbp=debt_service,
        weighted_avg_debt_apr_pct=weighted_apr,
    )


def _annualised_growth_pct(
    earlier: Decimal, later: Decimal, days: int
) -> Decimal | None:
    if earlier <= ZERO or later <= ZERO:
        return None
    with localcontext() as ctx:
        ctx.prec = 34
        exponent = DAYS_PER_YEAR / Decimal(days)
        growth = (later / earlier) ** exponent - ONE
        return growth * HUNDRED


def compare_net_worth_snapshots(
    earlier: NetWorthSnapshot,
    later: NetWorthSnapshot,
    net_new_savings_gbp: Decimal | None = None,
) -> NetWorthDelta:
    """Compare two snapshots; ``later`` must be dated after ``earlier``."""
    if not isinstance(earlier, NetWorthSnapshot) or not isinstance(
        later, NetWorthSnapshot
    ):
        raise NetWorthInputError("both snapshots must be NetWorthSnapshot instances")
    days = (later.as_of - earlier.as_of).days
    if days <= 0:
        raise NetWorthInputError("later snapshot must be dated after earlier snapshot")
    savings = (
        None
        if net_new_savings_gbp is None
        else _decimal(net_new_savings_gbp, "net_new_savings_gbp")
    )

    a = compute_net_worth(earlier)
    b = compute_net_worth(later)

    def delta(x: Decimal, y: Decimal) -> tuple[Decimal, Decimal | None]:
        change = y - x
        return change, _pct(change, x)

    assets_d, assets_p = delta(a.total_assets_gbp, b.total_assets_gbp)
    liab_d, liab_p = delta(a.total_liabilities_gbp, b.total_liabilities_gbp)
    nw_d, nw_p = delta(a.net_worth_gbp, b.net_worth_gbp)
    liq_d, liq_p = delta(a.liquid_net_worth_gbp, b.liquid_net_worth_gbp)
    prop_d, prop_p = delta(a.property_equity_gbp, b.property_equity_gbp)

    market: Decimal | None = None
    savings_share: Decimal | None = None
    if savings is not None:
        market = nw_d - savings
        savings_share = _pct(savings, nw_d)

    return NetWorthDelta(
        earlier_as_of=earlier.as_of,
        later_as_of=later.as_of,
        elapsed_days=days,
        total_assets_delta_gbp=assets_d,
        total_assets_delta_pct=assets_p,
        total_liabilities_delta_gbp=liab_d,
        total_liabilities_delta_pct=liab_p,
        net_worth_delta_gbp=nw_d,
        net_worth_delta_pct=nw_p,
        liquid_net_worth_delta_gbp=liq_d,
        liquid_net_worth_delta_pct=liq_p,
        property_equity_delta_gbp=prop_d,
        property_equity_delta_pct=prop_p,
        annualised_growth_pct=_annualised_growth_pct(
            a.net_worth_gbp, b.net_worth_gbp, days
        ),
        savings_contribution_gbp=savings,
        market_and_revaluation_gbp=market,
        savings_share_pct=savings_share,
    )


def evaluate_milestones(
    statement: NetWorthStatement,
    target_net_worth_gbp: Decimal,
    target_liquid_gbp: Decimal | None = None,
) -> MilestoneProgress:
    """Measure progress toward a net-worth target and optional liquid target.

    The liquid target is compared with ``liquid_net_worth_gbp``. A gap is
    ``target - current`` and is negative once the target is exceeded.
    """
    if not isinstance(statement, NetWorthStatement):
        raise NetWorthInputError("statement must be a NetWorthStatement")
    target = _positive(target_net_worth_gbp, "target_net_worth_gbp")
    liquid_target = (
        None
        if target_liquid_gbp is None
        else _positive(target_liquid_gbp, "target_liquid_gbp")
    )
    nw = statement.net_worth_gbp
    liquid = statement.liquid_net_worth_gbp
    liquid_gap: Decimal | None = None
    liquid_progress: Decimal | None = None
    liquid_reached: bool | None = None
    if liquid_target is not None:
        liquid_gap = liquid_target - liquid
        liquid_progress = _divide(liquid * HUNDRED, liquid_target)
        liquid_reached = liquid >= liquid_target
    return MilestoneProgress(
        net_worth_gbp=nw,
        target_net_worth_gbp=target,
        net_worth_gap_gbp=target - nw,
        net_worth_progress_pct=_divide(nw * HUNDRED, target),
        net_worth_reached=nw >= target,
        liquid_net_worth_gbp=liquid,
        target_liquid_gbp=liquid_target,
        liquid_gap_gbp=liquid_gap,
        liquid_progress_pct=liquid_progress,
        liquid_reached=liquid_reached,
    )
