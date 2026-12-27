"""Tax-aware rebalancing, UK Bed-and-ISA and concentration trim planner.

Standalone, pure and deterministic. Standard library only. Every amount and
weight is handled as :class:`decimal.Decimal`; floats are rejected at input so
binary rounding can never leak into a plan. Inputs are already-normalised
holdings (dataclasses or mappings); nothing here reads a database or broker.

1. :func:`plan_rebalance` deploys new cash into the most underweight sleeves
   first, then, if sells are allowed, trims overweight sleeves, preferring
   tax-sheltered wrappers (ISA, SIPP, LISA) before taxable GIA lots and, among
   GIA lots, the lowest embedded gain ratio first (losses before gains).
2. :func:`plan_bed_and_isa` picks GIA lots (partial sales allowed) to sell and
   rebuy inside an ISA within the remaining ISA allowance, optionally capped so
   net realised gains stay within the remaining CGT annual exempt amount.
3. :func:`plan_concentration_trim` builds a staged glidepath that reduces one
   overweight holding to a maximum weight over several tranches.

UK tax notes used here (illustrations, not tax advice):

* Disposals inside an ISA, SIPP or LISA are outside Capital Gains Tax.
* The ISA subscription limit is GBP 20,000 per tax year; the CGT annual exempt
  amount is GBP 3,000; CGT rates on shares are 18% (basic rate) and 24%
  (higher/additional rate) for disposals from 30 October 2024.
* Bed and breakfast (TCGA 1992 s.106A(5)): shares sold are matched with shares
  of the same class acquired in the 30 days after the disposal. Acquisitions
  inside an ISA are not acquisitions in the taxable pool, so selling in a GIA
  and rebuying in an ISA is not caught. Rebuying in a GIA within 30 days is.

Money outputs are quantised to pennies (ROUND_HALF_EVEN); weights and ratios
are quantised to 8 decimal places.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import cast

ZERO = Decimal(0)
PENNY = Decimal("0.01")
RATIO = Decimal("0.00000001")
ONE = Decimal(1)

DEFAULT_MIN_TRADE_GBP = Decimal("50")
DEFAULT_DRIFT_BAND = Decimal("0.01")
DEFAULT_ISA_ALLOWANCE_GBP = Decimal("20000")
DEFAULT_CGT_AEA_GBP = Decimal("3000")
DEFAULT_CGT_RATE = Decimal("0.24")
BASIC_CGT_RATE = Decimal("0.18")
BED_AND_BREAKFAST_DAYS = 30

WRAPPERS = frozenset({"isa", "gia", "sipp", "lisa", "cash"})
SHELTERED_WRAPPERS = frozenset({"isa", "sipp", "lisa"})
TAXABLE_WRAPPERS = frozenset({"gia"})
NEW_CASH_KEY = "(new cash)"

BED_AND_ISA_EXEMPTION_NOTE = (
    "Selling in a GIA and rebuying the same holding inside an ISA is not caught by "
    "HMRC's 30-day bed-and-breakfast rule: TCGA 1992 s.106A(5) only matches "
    "acquisitions that enter the same taxable capital gains pool, and ISA "
    "acquisitions are outside that pool."
)
GIA_REBUY_WARNING = (
    "Do not rebuy any of these holdings in a GIA (or other taxable account) within "
    f"{BED_AND_BREAKFAST_DAYS} days of the sale: the 30-day bed-and-breakfast rule "
    "would match the disposal with that purchase, replacing the sale proceeds with "
    "the repurchase cost and deferring or cancelling the realised gain or loss."
)


class RebalanceInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Coercion helpers
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise RebalanceInputError(f"{name} must be a decimal number")
    if isinstance(value, float):
        raise RebalanceInputError(f"{name} must not be a float; pass Decimal or str")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise RebalanceInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise RebalanceInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise RebalanceInputError(f"{name} must be finite")
    return result


def _non_negative(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO:
        raise RebalanceInputError(f"{name} must not be negative")
    return result


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RebalanceInputError(f"{name} must be a non-empty string")
    return value.strip()


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise RebalanceInputError(f"{name} must be a bool")
    return value


def _wrapper(value: object, name: str) -> str:
    text = _text(value, name).lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "stocks_and_shares_isa": "isa",
        "cash_isa": "isa",
        "lifetime_isa": "lisa",
        "general": "gia",
        "general_investment_account": "gia",
        "taxable": "gia",
    }
    text = aliases.get(text, text)
    if text not in WRAPPERS:
        raise RebalanceInputError(f"{name} must be one of isa, gia, sipp, lisa, cash")
    return text


def _get(record: object, key: str, default: object = None) -> object:
    if isinstance(record, Mapping):
        return cast(Mapping[str, object], record).get(key, default)
    return getattr(record, key, default)


def _money(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_HALF_EVEN)


def _ratio(value: Decimal) -> Decimal:
    return value.quantize(RATIO, rounding=ROUND_HALF_EVEN)


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        items = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in items.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in cast(Sequence[object], value)]
    return value


def _weights_of(values: Mapping[str, Decimal]) -> dict[str, Decimal]:
    total = sum(values.values(), ZERO)
    if total <= ZERO:
        return {k: ZERO for k in sorted(values)}
    return {k: _ratio(values[k] / total) for k in sorted(values)}


def hhi(values: Mapping[str, Decimal]) -> Decimal:
    """Herfindahl-Hirschman index of values aggregated by key (0..1)."""
    total = sum(values.values(), ZERO)
    if total <= ZERO:
        return ZERO
    return _ratio(sum(((v / total) ** 2 for v in values.values() if v > ZERO), ZERO))


def effective_n(index: Decimal) -> Decimal:
    """Effective number of holdings, 1 / HHI."""
    if index <= ZERO:
        return ZERO
    return _ratio(ONE / index)


def _normalise_weights(weights: object, name: str) -> dict[str, Decimal]:
    if not isinstance(weights, Mapping) or not weights:
        raise RebalanceInputError(
            f"{name} must be a non-empty mapping of symbol to weight"
        )
    result: dict[str, Decimal] = {}
    for key, value in cast(Mapping[object, object], weights).items():
        symbol = _text(key, f"{name} key")
        result[symbol] = _non_negative(value, f"{name}[{symbol}]")
    total = sum(result.values(), ZERO)
    if abs(total - ONE) > Decimal("0.000000001"):
        raise RebalanceInputError(f"{name} must sum to 1.0, got {total}")
    return result


# ---------------------------------------------------------------------------
# Holdings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Holding:
    """A normalised holding in one account."""

    symbol: str
    account_id: str
    wrapper: str
    market_value_gbp: Decimal
    cost_basis_gbp: Decimal | None = None

    @property
    def gain_ratio(self) -> Decimal:
        """Embedded gain as a fraction of market value (negative for losses).

        A missing cost basis is treated as zero embedded gain.
        """
        if self.cost_basis_gbp is None or self.market_value_gbp <= ZERO:
            return ZERO
        return (self.market_value_gbp - self.cost_basis_gbp) / self.market_value_gbp

    @property
    def sheltered(self) -> bool:
        return self.wrapper in SHELTERED_WRAPPERS


def _holdings(records: Iterable[object], name: str = "holdings") -> list[Holding]:
    if isinstance(records, (str, bytes)) or isinstance(records, Mapping):
        raise RebalanceInputError(f"{name} must be an iterable of holdings")
    result: list[Holding] = []
    for index, record in enumerate(records):
        prefix = f"{name}[{index}]"
        symbol = _text(_get(record, "symbol"), f"{prefix}.symbol")
        account_id = _text(_get(record, "account_id"), f"{prefix}.account_id")
        wrapper = _wrapper(_get(record, "wrapper", "gia"), f"{prefix}.wrapper")
        value = _non_negative(
            _get(record, "market_value_gbp"), f"{prefix}.market_value_gbp"
        )
        raw_cost = _get(record, "cost_basis_gbp")
        cost = (
            None
            if raw_cost is None
            else _non_negative(raw_cost, f"{prefix}.cost_basis_gbp")
        )
        result.append(Holding(symbol, account_id, wrapper, value, cost))
    return result


def _by_symbol(holdings: Iterable[Holding]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    for h in holdings:
        totals[h.symbol] = totals.get(h.symbol, ZERO) + h.market_value_gbp
    return totals


@dataclass
class _Lot:
    holding: Holding
    remaining: Decimal


def _sell_priority(lot: _Lot) -> tuple[int, Decimal, str, str]:
    wrapper = lot.holding.wrapper
    if wrapper == "cash":
        tier = 0
    elif wrapper in SHELTERED_WRAPPERS:
        tier = 1
    else:
        tier = 2
    ratio = lot.holding.gain_ratio if tier == 2 else ZERO
    return (tier, ratio, lot.holding.symbol, lot.holding.account_id)


# ---------------------------------------------------------------------------
# 1. Cash-flow-first target-weight rebalancer
# ---------------------------------------------------------------------------


@dataclass
class TradeOrder:
    action: str
    symbol: str
    account_id: str
    wrapper: str
    amount_gbp: Decimal
    estimated_gain_gbp: Decimal
    reason: str

    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], _jsonable(self))


@dataclass
class RebalancePlan:
    orders: list[TradeOrder]
    pre_trade_weights: dict[str, Decimal]
    post_trade_weights: dict[str, Decimal]
    target_weights: dict[str, Decimal]
    total_value_gbp: Decimal
    new_cash_gbp: Decimal
    cash_deployed_gbp: Decimal
    undeployed_cash_gbp: Decimal
    total_turnover_gbp: Decimal
    estimated_realized_taxable_gain_gbp: Decimal
    pre_hhi: Decimal
    post_hhi: Decimal
    pre_effective_n: Decimal
    post_effective_n: Decimal
    notes: list[str] = field(default_factory=list[str])

    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], _jsonable(self))


def _destination(
    symbol: str, wrapper: str, holdings: Sequence[Holding]
) -> tuple[str, str]:
    """Pick the account that receives a buy funded by new cash."""
    if wrapper == "cash":
        order = ("isa", "sipp", "lisa", "gia")
        for preferred in order:
            for h in holdings:
                if h.wrapper == preferred and h.symbol == symbol:
                    return h.account_id, preferred
        for preferred in order:
            for h in holdings:
                if h.wrapper == preferred:
                    return h.account_id, preferred
        return "cash", "gia"
    for h in holdings:
        if h.wrapper == wrapper and h.symbol == symbol:
            return h.account_id, wrapper
    for h in holdings:
        if h.wrapper == wrapper:
            return h.account_id, wrapper
    return wrapper, wrapper


def plan_rebalance(
    holdings: Iterable[object],
    target_weights: Mapping[str, object],
    new_cash_gbp: object = ZERO,
    new_cash_wrapper: str = "isa",
    min_trade_gbp: object = DEFAULT_MIN_TRADE_GBP,
    drift_band: object = DEFAULT_DRIFT_BAND,
    allow_sells: bool = True,
) -> RebalancePlan:
    """Plan cash-flow-first, tax-aware trades towards ``target_weights``.

    New cash is deployed first, in proportion to each underweight sleeve's gap.
    Sleeves whose drift is within ``drift_band`` (a fraction of the portfolio)
    are left alone, as are trades below ``min_trade_gbp``. When sells are
    allowed and drift remains, overweight sleeves are trimmed: idle cash
    first, then ISA/SIPP/LISA lots, then GIA lots with the lowest embedded
    gain ratio first. Sale proceeds are reinvested in the account sold from,
    so money never crosses wrappers.
    """
    lots_in = _holdings(holdings)
    targets = _normalise_weights(target_weights, "target_weights")
    cash_in = _non_negative(new_cash_gbp, "new_cash_gbp")
    cash_wrapper = _wrapper(new_cash_wrapper, "new_cash_wrapper")
    min_trade = _non_negative(min_trade_gbp, "min_trade_gbp")
    band = _non_negative(drift_band, "drift_band")
    sells_allowed = _bool(allow_sells, "allow_sells")

    held_total = sum((h.market_value_gbp for h in lots_in), ZERO)
    total = held_total + cash_in
    notes: list[str] = []
    symbols = sorted(set(targets) | {h.symbol for h in lots_in})
    current: dict[str, Decimal] = {s: ZERO for s in symbols}
    for h in lots_in:
        current[h.symbol] += h.market_value_gbp

    pre_values = dict(current)
    if cash_in > ZERO:
        pre_values[NEW_CASH_KEY] = cash_in
    pre_weights = _weights_of(pre_values)
    pre_hhi = hhi(_by_symbol(lots_in))
    target_out = {k: _ratio(v) for k, v in sorted(targets.items())}

    if total <= ZERO:
        notes.append("Portfolio and new cash are zero; nothing to rebalance.")
        return RebalancePlan(
            [],
            pre_weights,
            pre_weights,
            target_out,
            ZERO,
            cash_in,
            ZERO,
            cash_in,
            ZERO,
            ZERO,
            ZERO,
            ZERO,
            ZERO,
            ZERO,
            notes,
        )

    target_value = {s: targets.get(s, ZERO) * total for s in symbols}
    band_gbp = band * total
    orders: list[TradeOrder] = []

    def underweight(s: str) -> bool:
        return target_value[s] - current[s] > band_gbp

    def overweight(s: str) -> bool:
        return current[s] - target_value[s] > band_gbp

    # --- Step 1: deploy new cash into underweight sleeves -------------------
    cash_left = cash_in
    deployed = ZERO

    def buy_with_cash(s: str, amount: Decimal, reason: str) -> None:
        nonlocal cash_left, deployed
        account_id, wrapper = _destination(s, cash_wrapper, lots_in)
        orders.append(TradeOrder("buy", s, account_id, wrapper, amount, ZERO, reason))
        current[s] += amount
        cash_left -= amount
        deployed += amount

    gaps = {s: target_value[s] - current[s] for s in symbols if underweight(s)}
    if cash_left > ZERO and gaps:
        gap_total = sum(gaps.values(), ZERO)
        budget = min(cash_left, gap_total)
        for s in sorted(gaps, key=lambda k: (-gaps[k], k)):
            gap = target_value[s] - current[s]
            amount = min(_money(budget * gaps[s] / gap_total), gap, cash_left)
            if amount <= ZERO or amount < min_trade:
                continue
            buy_with_cash(s, amount, "Deploy new cash into underweight sleeve")

    # Leftover cash once no sleeve is underweight beyond the band: invest pro rata.
    if (
        cash_left > ZERO
        and cash_left >= min_trade
        and not any(underweight(s) for s in symbols)
    ):
        positive = [s for s in symbols if targets.get(s, ZERO) > ZERO]
        weight_total = sum((targets[s] for s in positive), ZERO)
        budget = cash_left
        for i, s in enumerate(positive):
            if i == len(positive) - 1:
                amount = cash_left
            else:
                amount = min(_money(budget * targets[s] / weight_total), cash_left)
            if amount <= ZERO or amount < min_trade:
                continue
            buy_with_cash(
                s, amount, "Invest surplus new cash pro rata to target weights"
            )

    # --- Step 2: sells, sheltered first, lowest GIA gain ratio first --------
    taxable_gain = ZERO
    uninvested = ZERO
    if sells_allowed:
        lots = [
            _Lot(h, h.market_value_gbp) for h in lots_in if h.market_value_gbp > ZERO
        ]
        excess = {s: current[s] - target_value[s] for s in symbols if overweight(s)}
        deficits = {s: target_value[s] - current[s] for s in symbols if underweight(s)}
        sell_budget = min(sum(excess.values(), ZERO), sum(deficits.values(), ZERO))
        sells: list[TradeOrder] = []
        sources: list[tuple[Decimal, str, str]] = []
        for lot in sorted(lots, key=_sell_priority):
            if sell_budget <= ZERO or sell_budget < min_trade:
                break
            s = lot.holding.symbol
            room = excess.get(s, ZERO)
            if room <= ZERO:
                continue
            amount = _money(min(lot.remaining, room, sell_budget))
            if amount <= ZERO or amount < min_trade:
                continue
            gain = ZERO
            wrapper = lot.holding.wrapper
            if wrapper in TAXABLE_WRAPPERS:
                gain = _money(amount * lot.holding.gain_ratio)
                taxable_gain += gain
            if wrapper == "cash":
                reason = "Deploy idle cash from overweight cash sleeve"
            elif lot.holding.sheltered:
                reason = "Trim overweight sleeve inside tax-sheltered wrapper (no CGT)"
            elif lot.holding.gain_ratio < ZERO:
                reason = "Trim overweight sleeve in GIA, harvesting a loss first"
            else:
                reason = "Trim overweight sleeve in GIA, lowest embedded gain first"
            sells.append(
                TradeOrder(
                    "sell", s, lot.holding.account_id, wrapper, amount, gain, reason
                )
            )
            sources.append((amount, lot.holding.account_id, wrapper))
            lot.remaining -= amount
            excess[s] = room - amount
            current[s] -= amount
            sell_budget -= amount

        # Buys funded by sale proceeds stay in the account that was sold.
        merged: dict[tuple[str, str, str], TradeOrder] = {}

        def add_buy(s: str, account_id: str, wrapper: str, amount: Decimal) -> None:
            key = (s, account_id, wrapper)
            if key in merged:
                merged[key].amount_gbp += amount
            else:
                merged[key] = TradeOrder(
                    "buy",
                    s,
                    account_id,
                    wrapper,
                    amount,
                    ZERO,
                    "Reinvest sale proceeds into underweight sleeve",
                )
            deficits[s] -= amount
            current[s] += amount

        for proceeds, account_id, wrapper in sources:
            pool = proceeds
            open_defs = {s: d for s, d in deficits.items() if d > ZERO}
            def_total = sum(open_defs.values(), ZERO)
            if def_total <= ZERO:
                break
            for s in sorted(open_defs, key=lambda k: (-open_defs[k], k)):
                if pool <= ZERO:
                    break
                amount = min(
                    _money(proceeds * open_defs[s] / def_total), deficits[s], pool
                )
                if amount <= ZERO:
                    continue
                add_buy(s, account_id, wrapper, amount)
                pool -= amount
            for s in sorted(deficits, key=lambda k: (-deficits[k], k)):
                if pool <= ZERO:
                    break
                if deficits[s] <= ZERO:
                    continue
                amount = min(pool, deficits[s])
                add_buy(s, account_id, wrapper, amount)
                pool -= amount

        orders.extend(sells)
        kept = [
            o
            for o in merged.values()
            if o.amount_gbp >= min_trade and o.amount_gbp > ZERO
        ]
        kept_ids = {id(o) for o in kept}
        dropped = ZERO
        for o in merged.values():
            if id(o) not in kept_ids:
                dropped += o.amount_gbp
                current[o.symbol] -= o.amount_gbp
        orders.extend(kept)
        if dropped > ZERO:
            uninvested += dropped
            notes.append(
                f"Skipped reinvestment buys below min_trade_gbp totalling {_money(dropped)}."
            )
    elif any(overweight(s) for s in symbols) and any(underweight(s) for s in symbols):
        notes.append("Sells disabled: residual drift remains after deploying new cash.")

    if cash_left > ZERO:
        notes.append(f"Undeployed new cash: {_money(cash_left)} GBP.")

    post_values = dict(current)
    leftover = cash_left + uninvested
    if leftover > ZERO:
        post_values[NEW_CASH_KEY] = post_values.get(NEW_CASH_KEY, ZERO) + leftover
    post_weights = _weights_of(post_values)
    post_hhi = hhi({s: v for s, v in current.items() if v > ZERO})
    turnover = sum((o.amount_gbp for o in orders), ZERO)

    return RebalancePlan(
        orders=orders,
        pre_trade_weights=pre_weights,
        post_trade_weights=post_weights,
        target_weights=target_out,
        total_value_gbp=_money(total),
        new_cash_gbp=_money(cash_in),
        cash_deployed_gbp=_money(deployed),
        undeployed_cash_gbp=_money(cash_left),
        total_turnover_gbp=_money(turnover),
        estimated_realized_taxable_gain_gbp=_money(taxable_gain),
        pre_hhi=pre_hhi,
        post_hhi=post_hhi,
        pre_effective_n=effective_n(pre_hhi),
        post_effective_n=effective_n(post_hhi),
        notes=notes,
    )


# ---------------------------------------------------------------------------
# 2. Bed-and-ISA planner
# ---------------------------------------------------------------------------


@dataclass
class BedAndIsaSale:
    symbol: str
    account_id: str
    sell_gbp: Decimal
    lot_market_value_gbp: Decimal
    realized_gain_gbp: Decimal
    partial: bool
    priority: bool

    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], _jsonable(self))


@dataclass
class BedAndIsaPlan:
    sales: list[BedAndIsaSale]
    total_sheltered_gbp: Decimal
    realized_gains_gbp: Decimal
    realized_losses_gbp: Decimal
    net_realized_gain_gbp: Decimal
    aea_used_gbp: Decimal
    estimated_cgt_gbp: Decimal
    remaining_isa_allowance_gbp: Decimal
    remaining_aea_gbp: Decimal
    zero_cgt_only: bool
    notes: list[str] = field(default_factory=list[str])
    warnings: list[str] = field(default_factory=list[str])

    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], _jsonable(self))


def _cgt(net_gain: Decimal, aea: Decimal, rate: Decimal) -> tuple[Decimal, Decimal]:
    """Return (AEA used, CGT) for a net realised gain."""
    positive = max(net_gain, ZERO)
    used = min(aea, positive)
    return used, _money((positive - used) * rate)


def plan_bed_and_isa(
    gia_lots: Iterable[object],
    remaining_isa_allowance_gbp: object = DEFAULT_ISA_ALLOWANCE_GBP,
    remaining_cgt_aea_gbp: object = DEFAULT_CGT_AEA_GBP,
    cgt_rate: object = DEFAULT_CGT_RATE,
    zero_cgt_only: bool = False,
    priority_symbols: Sequence[str] | None = None,
) -> BedAndIsaPlan:
    """Choose GIA lots to sell and rebuy inside an ISA.

    Lots are taken in preference order: ``priority_symbols`` first (in the
    order given), then by embedded gain ratio ascending, so losses and
    low-gain lots shelter the most GBP per pound of CGT. Partial lot sales
    are used when the ISA allowance or the gain cap binds. In
    ``zero_cgt_only`` mode, loss lots are realised first and net realised
    gains are capped at ``remaining_cgt_aea_gbp``, so estimated CGT is zero.
    """
    lots = _holdings(gia_lots, "gia_lots")
    for lot in lots:
        if lot.wrapper != "gia":
            raise RebalanceInputError(
                f"gia_lots must only contain gia holdings; got wrapper {lot.wrapper!r}"
            )
        if lot.cost_basis_gbp is None:
            raise RebalanceInputError(
                f"cost_basis_gbp is required for Bed-and-ISA lot {lot.symbol}"
            )
    allowance = _non_negative(
        remaining_isa_allowance_gbp, "remaining_isa_allowance_gbp"
    )
    aea = _non_negative(remaining_cgt_aea_gbp, "remaining_cgt_aea_gbp")
    rate = _non_negative(cgt_rate, "cgt_rate")
    if rate > ONE:
        raise RebalanceInputError("cgt_rate must be a fraction such as Decimal('0.24')")
    zero_only = _bool(zero_cgt_only, "zero_cgt_only")
    priority: list[str] = []
    if priority_symbols is not None:
        if isinstance(priority_symbols, str):
            raise RebalanceInputError("priority_symbols must be a sequence of symbols")
        priority = [_text(s, "priority_symbols item") for s in priority_symbols]

    def order(lot: Holding) -> tuple[int, int, Decimal, str, str]:
        is_priority = lot.symbol in priority
        rank = priority.index(lot.symbol) if is_priority else len(priority)
        return (
            0 if is_priority else 1,
            rank,
            lot.gain_ratio,
            lot.symbol,
            lot.account_id,
        )

    candidates = sorted((lot for lot in lots if lot.market_value_gbp > ZERO), key=order)
    notes: list[str] = [BED_AND_ISA_EXEMPTION_NOTE]
    warnings: list[str] = []

    chosen: dict[int, Decimal] = {}
    isa_left = allowance
    net_gain = ZERO

    def take(index: int, lot: Holding) -> None:
        nonlocal isa_left, net_gain
        ratio = lot.gain_ratio
        amount = min(lot.market_value_gbp, isa_left)
        if zero_only and ratio > ZERO:
            amount = min(amount, max(aea - net_gain, ZERO) / ratio)
        amount = _money(amount)
        if amount <= ZERO:
            return
        chosen[index] = amount
        isa_left -= amount
        net_gain += amount * ratio

    if zero_only:
        for i, lot in enumerate(candidates):
            if lot.gain_ratio < ZERO and isa_left > ZERO:
                take(i, lot)
    for i, lot in enumerate(candidates):
        if isa_left <= ZERO:
            break
        if zero_only and lot.gain_ratio < ZERO:
            continue
        take(i, lot)

    sales: list[BedAndIsaSale] = []
    gains = ZERO
    losses = ZERO
    for i, lot in enumerate(candidates):
        amount = chosen.get(i, ZERO)
        if amount <= ZERO:
            continue
        gain = _money(amount * lot.gain_ratio)
        if gain >= ZERO:
            gains += gain
        else:
            losses += -gain
        sales.append(
            BedAndIsaSale(
                symbol=lot.symbol,
                account_id=lot.account_id,
                sell_gbp=amount,
                lot_market_value_gbp=_money(lot.market_value_gbp),
                realized_gain_gbp=gain,
                partial=amount < lot.market_value_gbp,
                priority=lot.symbol in priority,
            )
        )
    sheltered = sum((s.sell_gbp for s in sales), ZERO)
    net = gains - losses
    used, cgt = _cgt(net, aea, rate)
    if allowance <= ZERO:
        notes.append(
            "No ISA allowance remaining; nothing can be sheltered this tax year."
        )
    if zero_only:
        notes.append(
            "zero_cgt_only: net realised gains are capped at the remaining annual exempt "
            "amount after offsetting realised losses, so estimated CGT is zero."
        )
    if sales:
        warnings.append(GIA_REBUY_WARNING)
    return BedAndIsaPlan(
        sales=sales,
        total_sheltered_gbp=_money(sheltered),
        realized_gains_gbp=_money(gains),
        realized_losses_gbp=_money(losses),
        net_realized_gain_gbp=_money(net),
        aea_used_gbp=_money(used),
        estimated_cgt_gbp=_money(cgt),
        remaining_isa_allowance_gbp=_money(allowance - sheltered),
        remaining_aea_gbp=_money(aea - used),
        zero_cgt_only=zero_only,
        notes=notes,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# 3. Concentration trim glidepath
# ---------------------------------------------------------------------------


@dataclass
class TrimTranche:
    tranche: int
    sell_gbp: Decimal
    sold_by_wrapper: dict[str, Decimal]
    reinvest: dict[str, Decimal]
    realized_taxable_gain_gbp: Decimal
    aea_used_gbp: Decimal
    estimated_cgt_gbp: Decimal
    target_weight: Decimal
    hhi: Decimal
    effective_n: Decimal

    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], _jsonable(self))


@dataclass
class ConcentrationTrimPlan:
    target_symbol: str
    tranches: list[TrimTranche]
    start_weight: Decimal
    end_weight: Decimal
    max_weight: Decimal
    total_sold_gbp: Decimal
    total_estimated_cgt_gbp: Decimal
    start_hhi: Decimal
    end_hhi: Decimal
    notes: list[str] = field(default_factory=list[str])

    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], _jsonable(self))


def plan_concentration_trim(
    holdings: Iterable[object],
    target_symbol: str,
    max_weight: object,
    tranches: int,
    reinvest_targets: Mapping[str, object],
    cgt_rate: object = DEFAULT_CGT_RATE,
    remaining_cgt_aea_gbp: object = DEFAULT_CGT_AEA_GBP,
) -> ConcentrationTrimPlan:
    """Stage a trim of ``target_symbol`` down to ``max_weight`` over tranches.

    The target weight falls in equal steps from its current weight to
    ``max_weight``. Each tranche sells the target (sheltered lots first, then
    GIA lots with the lowest embedded gain ratio) and reinvests the proceeds
    by ``reinvest_targets``, so the portfolio total is unchanged. The annual
    exempt amount is applied across tranches in order; sales inside ISA, SIPP
    or LISA wrappers realise no taxable gain.
    """
    lots_in = _holdings(holdings)
    symbol = _text(target_symbol, "target_symbol")
    cap = _non_negative(max_weight, "max_weight")
    if cap > ONE:
        raise RebalanceInputError("max_weight must be a fraction between 0 and 1")
    if isinstance(tranches, bool) or not isinstance(tranches, int) or tranches < 1:
        raise RebalanceInputError("tranches must be a positive integer")
    reinvest = _normalise_weights(reinvest_targets, "reinvest_targets")
    rate = _non_negative(cgt_rate, "cgt_rate")
    if rate > ONE:
        raise RebalanceInputError("cgt_rate must be a fraction such as Decimal('0.24')")
    aea_left = _non_negative(remaining_cgt_aea_gbp, "remaining_cgt_aea_gbp")

    values = _by_symbol(lots_in)
    total = sum(values.values(), ZERO)
    notes: list[str] = []
    if total <= ZERO:
        raise RebalanceInputError("portfolio market value must be positive")
    start_weight = values.get(symbol, ZERO) / total
    start_hhi = hhi(values)
    reinvest_share = reinvest.get(symbol, ZERO)
    if reinvest_share >= ONE and start_weight > cap:
        raise RebalanceInputError(
            "reinvest_targets cannot reinvest entirely into target_symbol"
        )

    if start_weight <= cap:
        notes.append(f"{symbol} is already at or below max_weight; no trim needed.")
        return ConcentrationTrimPlan(
            symbol,
            [],
            _ratio(start_weight),
            _ratio(start_weight),
            _ratio(cap),
            ZERO,
            ZERO,
            start_hhi,
            start_hhi,
            notes,
        )

    target_lots = [
        _Lot(h, h.market_value_gbp)
        for h in lots_in
        if h.symbol == symbol and h.market_value_gbp > ZERO
    ]
    target_lots.sort(key=_sell_priority)
    book = dict(values)

    steps: list[TrimTranche] = []
    total_sold = ZERO
    total_cgt = ZERO
    weight_now = start_weight
    count = Decimal(tranches)
    for k in range(1, tranches + 1):
        goal = start_weight - (start_weight - cap) * Decimal(k) / count
        reduction = (weight_now - goal) * total
        sell = _money(reduction / (ONE - reinvest_share))
        available = sum((lot.remaining for lot in target_lots), ZERO)
        sell = min(sell, available)
        sold_by_wrapper: dict[str, Decimal] = {}
        taxable_gain = ZERO
        left = sell
        for lot in target_lots:
            if left <= ZERO:
                break
            amount = min(lot.remaining, left)
            if amount <= ZERO:
                continue
            lot.remaining -= amount
            left -= amount
            w = lot.holding.wrapper
            sold_by_wrapper[w] = sold_by_wrapper.get(w, ZERO) + amount
            if w in TAXABLE_WRAPPERS:
                taxable_gain += amount * lot.holding.gain_ratio
        sell -= left
        book[symbol] = book.get(symbol, ZERO) - sell

        allocation: dict[str, Decimal] = {}
        allocated = ZERO
        items = sorted(reinvest)
        for i, s in enumerate(items):
            part = (
                sell - allocated if i == len(items) - 1 else _money(sell * reinvest[s])
            )
            allocation[s] = part
            allocated += part
            book[s] = book.get(s, ZERO) + part

        taxable_gain = _money(taxable_gain)
        used, cgt = _cgt(taxable_gain, aea_left, rate)
        aea_left -= used
        weight_now = book.get(symbol, ZERO) / total
        index = hhi({s: v for s, v in book.items() if v > ZERO})
        steps.append(
            TrimTranche(
                tranche=k,
                sell_gbp=_money(sell),
                sold_by_wrapper={
                    w: _money(v) for w, v in sorted(sold_by_wrapper.items())
                },
                reinvest=allocation,
                realized_taxable_gain_gbp=taxable_gain,
                aea_used_gbp=_money(used),
                estimated_cgt_gbp=cgt,
                target_weight=_ratio(weight_now),
                hhi=index,
                effective_n=effective_n(index),
            )
        )
        total_sold += sell
        total_cgt += cgt

    if any("gia" in t.sold_by_wrapper for t in steps):
        notes.append(GIA_REBUY_WARNING)
    return ConcentrationTrimPlan(
        target_symbol=symbol,
        tranches=steps,
        start_weight=_ratio(start_weight),
        end_weight=_ratio(weight_now),
        max_weight=_ratio(cap),
        total_sold_gbp=_money(total_sold),
        total_estimated_cgt_gbp=_money(total_cgt),
        start_hhi=start_hhi,
        end_hhi=steps[-1].hhi if steps else start_hhi,
        notes=notes,
    )
