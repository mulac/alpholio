"""UK Bed & ISA / GIA-to-ISA transfer and CGT-allowance optimiser.

Plans which General Investment Account (GIA) holdings to sell and repurchase
inside a Stocks & Shares ISA, using the ISA subscription allowance and the
Capital Gains Tax (CGT) annual exempt amount. All money, share, rate and
percentage values are Decimal instances; percentages are in percent units
(DEFAULT_CGT_RATE_PCT means 24%).

Modelling assumptions (illustrations, not personal tax advice):

* section_104_cost_gbp is the pooled Section 104 cost of the whole holding.
  A partial disposal takes a proportional share of that pool.
* Disposal proceeds for CGT are gross (shares_to_sell * price_gbp).
* Transaction friction (stamp duty on the ISA repurchase plus FX/spread costs)
  is (stamp_duty_pct + fx_and_spread_cost_pct)% of gross proceeds and is
  deducted before the cash is invested in the ISA, so net_isa_contribution_gbp
  is gross proceeds minus friction. CGT is assumed to be paid from cash
  outside the ISA, so it does not reduce the ISA contribution.
* The ISA allowance is consumed by the gross proceeds paid into the ISA.
* Annual GIA tax drag avoided per GBP 1 moved is the dividend tax on the
  expected yield plus the CGT that would eventually fall on expected growth.
* Bed & ISA repurchases happen inside an ISA, not in a taxable account of the
  same person, so the HMRC 30-day "bed and breakfast" rule does not stop the
  loss or gain on the GIA disposal from being realised.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, localcontext

from alpholio.uk_tax import ISA_ALLOWANCE, CGT_ANNUAL_EXEMPT, cgt_rate, dividend_rate

__all__ = [
    "BedAndIsaConfig",
    "BedAndIsaPlan",
    "BedAndIsaTransfer",
    "GiaHolding",
    "MultiYearShelterSchedule",
    "MultiYearShelterYear",
    "calculate_holding_gain_profile",
    "compare_bed_and_isa_vs_hold",
    "plan_bed_and_isa",
    "project_multi_year_sheltering",
]

PENNY = Decimal("0.01")
SHARE_QUANTUM = Decimal("0.00000001")
RATIO_QUANTUM = Decimal("0.000001")
ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")

DEFAULT_CGT_RATE_PCT = cgt_rate() * HUNDRED
DEFAULT_DIVIDEND_TAX_RATE_PCT = dividend_rate() * HUNDRED


def _dec(value: object, name: str) -> Decimal:
    """Coerce ints and numeric strings to Decimal; reject floats."""
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(f"{name} must be a Decimal, int or numeric string, not float")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int | str):
        try:
            result = Decimal(value)
        except ArithmeticError as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise TypeError(f"{name} must be a Decimal, got {type(value).__name__}")
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


def _money(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_HALF_UP)


def _money_down(value: Decimal) -> Decimal:
    return value.quantize(PENNY, rounding=ROUND_DOWN)


def _ratio(value: Decimal) -> Decimal:
    return value.quantize(RATIO_QUANTUM, rounding=ROUND_HALF_UP)


def _pct(value: Decimal) -> Decimal:
    return value / HUNDRED


def _check_rate(value: Decimal, name: str) -> None:
    if value < ZERO or value > HUNDRED:
        raise ValueError(f"{name} must be between 0 and 100, got {value}")


def _check_non_negative(value: Decimal, name: str) -> None:
    if value < ZERO:
        raise ValueError(f"{name} must not be negative, got {value}")


@dataclass(frozen=True)
class GiaHolding:
    """A holding in a taxable General Investment Account."""

    symbol: str
    shares: Decimal
    price_gbp: Decimal
    section_104_cost_gbp: Decimal
    expected_dividend_yield_pct: Decimal
    expected_annual_growth_pct: Decimal
    stamp_duty_pct: Decimal = Decimal("0")
    fx_and_spread_cost_pct: Decimal = Decimal("0.15")
    is_isa_eligible: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        for name in (
            "shares",
            "price_gbp",
            "section_104_cost_gbp",
            "expected_dividend_yield_pct",
            "expected_annual_growth_pct",
            "stamp_duty_pct",
            "fx_and_spread_cost_pct",
        ):
            object.__setattr__(self, name, _dec(getattr(self, name), name))
        _check_non_negative(self.shares, "shares")
        _check_non_negative(self.price_gbp, "price_gbp")
        _check_non_negative(self.section_104_cost_gbp, "section_104_cost_gbp")
        _check_non_negative(self.stamp_duty_pct, "stamp_duty_pct")
        _check_non_negative(self.fx_and_spread_cost_pct, "fx_and_spread_cost_pct")
        if self.friction_rate >= ONE:
            raise ValueError("stamp duty plus FX/spread costs must be below 100%")
        if not isinstance(self.is_isa_eligible, bool):
            raise TypeError("is_isa_eligible must be a bool")

    @property
    def market_value_gbp(self) -> Decimal:
        return self.shares * self.price_gbp

    @property
    def friction_rate(self) -> Decimal:
        return _pct(self.stamp_duty_pct + self.fx_and_spread_cost_pct)


@dataclass(frozen=True)
class BedAndIsaConfig:
    """Allowances, rates and constraints for one tax year of Bed & ISA."""

    isa_allowance_remaining_gbp: Decimal = ISA_ALLOWANCE
    cgt_annual_exempt_remaining_gbp: Decimal = CGT_ANNUAL_EXEMPT
    cgt_rate_pct: Decimal = DEFAULT_CGT_RATE_PCT
    dividend_tax_rate_pct: Decimal = DEFAULT_DIVIDEND_TAX_RATE_PCT
    allow_taxable_gain: bool = False
    min_trade_gbp: Decimal = Decimal("100")

    def __post_init__(self) -> None:
        for name in (
            "isa_allowance_remaining_gbp",
            "cgt_annual_exempt_remaining_gbp",
            "cgt_rate_pct",
            "dividend_tax_rate_pct",
            "min_trade_gbp",
        ):
            object.__setattr__(self, name, _dec(getattr(self, name), name))
        _check_non_negative(
            self.isa_allowance_remaining_gbp, "isa_allowance_remaining_gbp"
        )
        _check_non_negative(
            self.cgt_annual_exempt_remaining_gbp, "cgt_annual_exempt_remaining_gbp"
        )
        _check_rate(self.cgt_rate_pct, "cgt_rate_pct")
        _check_rate(self.dividend_tax_rate_pct, "dividend_tax_rate_pct")
        _check_non_negative(self.min_trade_gbp, "min_trade_gbp")
        if not isinstance(self.allow_taxable_gain, bool):
            raise TypeError("allow_taxable_gain must be a bool")


@dataclass(frozen=True)
class BedAndIsaTransfer:
    """One proposed GIA disposal and ISA repurchase."""

    symbol: str
    shares_to_sell: Decimal
    gross_proceeds_gbp: Decimal
    cost_basis_disposed_gbp: Decimal
    realised_gain_gbp: Decimal
    transaction_friction_gbp: Decimal
    net_isa_contribution_gbp: Decimal
    cgt_exempt_used_gbp: Decimal
    taxable_gain_gbp: Decimal
    estimated_cgt_gbp: Decimal
    annual_tax_saved_gbp: Decimal
    payback_years: Decimal | None


@dataclass(frozen=True)
class BedAndIsaPlan:
    """Result of planning one tax year of Bed & ISA transfers."""

    transfers: tuple[BedAndIsaTransfer, ...]
    total_gross_sold_gbp: Decimal
    total_friction_gbp: Decimal
    total_net_isa_funded_gbp: Decimal
    isa_allowance_unused_gbp: Decimal
    total_realised_gain_gbp: Decimal
    total_realised_loss_gbp: Decimal
    net_realised_gain_gbp: Decimal
    cgt_exempt_used_gbp: Decimal
    taxable_gain_gbp: Decimal
    estimated_cgt_gbp: Decimal
    estimated_annual_tax_saved_gbp: Decimal
    skipped_reasons: tuple[str, ...]


@dataclass(frozen=True)
class MultiYearShelterYear:
    """One tax year of a multi-year GIA-to-ISA sheltering projection."""

    year: int
    plan: BedAndIsaPlan
    gia_value_start_gbp: Decimal
    gia_value_end_gbp: Decimal
    cumulative_net_isa_funded_gbp: Decimal
    cumulative_friction_gbp: Decimal
    cumulative_estimated_cgt_gbp: Decimal
    tax_saved_this_year_gbp: Decimal
    cumulative_tax_saved_gbp: Decimal


@dataclass(frozen=True)
class MultiYearShelterSchedule:
    """Year-by-year projection of sheltering a GIA portfolio into an ISA."""

    years: tuple[MultiYearShelterYear, ...]
    total_net_isa_funded_gbp: Decimal
    total_friction_gbp: Decimal
    total_estimated_cgt_gbp: Decimal
    cumulative_tax_saved_gbp: Decimal
    gia_remaining_gbp: Decimal
    fully_sheltered: bool


def _drag_per_pound(
    holding: GiaHolding, cgt_rate_pct: Decimal, div_rate_pct: Decimal
) -> Decimal:
    dividend = _pct(holding.expected_dividend_yield_pct) * _pct(div_rate_pct)
    growth = _pct(max(holding.expected_annual_growth_pct, ZERO)) * _pct(cgt_rate_pct)
    return dividend + growth


def calculate_holding_gain_profile(holding: GiaHolding) -> dict[str, Decimal]:
    """Return market value, unrealised gain, gain ratio, friction and tax drag.

    annual_tax_drag_per_pound uses the default higher-rate assumptions (24%
    CGT, 35.75% dividend tax). gain_ratio is the unrealised gain divided by
    market value (negative for a loss), or zero if the holding is worthless.
    """
    with localcontext() as ctx:
        ctx.prec = 34
        value = holding.market_value_gbp
        gain = value - holding.section_104_cost_gbp
        gain_ratio = gain / value if value > ZERO else ZERO
        drag = _drag_per_pound(
            holding, DEFAULT_CGT_RATE_PCT, DEFAULT_DIVIDEND_TAX_RATE_PCT
        )
        return {
            "market_value_gbp": _money(value),
            "unrealised_gain_gbp": _money(gain),
            "gain_ratio": _ratio(gain_ratio),
            "friction_per_pound": _ratio(holding.friction_rate),
            "annual_tax_drag_per_pound": _ratio(drag),
        }


@dataclass
class _Candidate:
    index: int
    holding: GiaHolding
    value: Decimal
    gain: Decimal
    gain_ratio: Decimal
    drag: Decimal
    score: Decimal


@dataclass
class _Lot:
    candidate: _Candidate
    shares: Decimal
    gross: Decimal
    cost: Decimal
    realised: Decimal
    friction: Decimal
    net: Decimal


def _candidate(index: int, holding: GiaHolding, config: BedAndIsaConfig) -> _Candidate:
    value = holding.market_value_gbp
    gain = value - holding.section_104_cost_gbp
    ratio = gain / value
    drag = _drag_per_pound(holding, config.cgt_rate_pct, config.dividend_tax_rate_pct)
    cost = holding.friction_rate + max(ratio, ZERO) * _pct(config.cgt_rate_pct)
    score = drag / cost if cost > ZERO else Decimal("Infinity")
    return _Candidate(index, holding, value, gain, ratio, drag, score)


def _build_lot(cand: _Candidate, gross_cap: Decimal) -> _Lot | None:
    """Sell as much as possible with gross proceeds not exceeding gross_cap."""
    h = cand.holding
    if gross_cap <= ZERO:
        return None
    if cand.value <= gross_cap and _money(cand.value) <= gross_cap:
        shares = h.shares
        gross = _money(cand.value)
        cost = _money(h.section_104_cost_gbp)
    else:
        shares = (gross_cap / h.price_gbp).quantize(SHARE_QUANTUM, rounding=ROUND_DOWN)
        shares = min(shares, h.shares)
        gross = _money_down(shares * h.price_gbp)
        if shares == h.shares:
            cost = _money(h.section_104_cost_gbp)
        else:
            cost = _money(h.section_104_cost_gbp * shares / h.shares)
    if shares <= ZERO or gross <= ZERO:
        return None
    friction = _money(gross * h.friction_rate)
    return _Lot(
        candidate=cand,
        shares=shares,
        gross=gross,
        cost=cost,
        realised=gross - cost,
        friction=friction,
        net=gross - friction,
    )


def _allocate_cgt(
    lots: list[_Lot], exempt: Decimal, cgt_rate_pct: Decimal
) -> list[tuple[Decimal, Decimal, Decimal]]:
    """Apply realised losses, then the exempt amount, then taxable gain."""
    loss_pool = sum((-lot.realised for lot in lots if lot.realised < ZERO), ZERO)
    exempt_left = exempt
    rate = _pct(cgt_rate_pct)
    out: list[tuple[Decimal, Decimal, Decimal]] = []
    for lot in lots:
        if lot.realised <= ZERO:
            out.append((ZERO, ZERO, ZERO))
            continue
        remaining = lot.realised
        offset = min(loss_pool, remaining)
        loss_pool -= offset
        remaining -= offset
        used = min(exempt_left, remaining)
        exempt_left -= used
        taxable = remaining - used
        out.append((used, taxable, _money(taxable * rate)))
    return out


def plan_bed_and_isa(
    holdings: Sequence[GiaHolding], config: BedAndIsaConfig | None = None
) -> BedAndIsaPlan:
    """Plan Bed & ISA transfers for one tax year.

    Supply one pooled holding per security for one owner. Pay CGT externally.
    Loss-making holdings are realised first (they offset gains and free CGT
    headroom), then the rest are taken in descending order of annual GIA tax
    drag avoided per GBP 1 of friction and CGT cost. Sales are sized
    proportionally under Section 104 pooling so gross proceeds stay within the
    ISA allowance and, unless allow_taxable_gain is set, net realised gains
    stay within the remaining CGT annual exempt amount.
    """
    plan, _ = _plan_bed_and_isa(holdings, config)
    return plan


def _plan_bed_and_isa(
    holdings: Sequence[GiaHolding], config: BedAndIsaConfig | None = None
) -> tuple[BedAndIsaPlan, list[tuple[int, Decimal]]]:
    """Plan and also return (holding index, shares sold) for each transfer."""
    if config is None:
        config = BedAndIsaConfig()
    with localcontext() as ctx:
        ctx.prec = 34
        return _plan(holdings, config)


def _plan(
    holdings: Sequence[GiaHolding], config: BedAndIsaConfig
) -> tuple[BedAndIsaPlan, list[tuple[int, Decimal]]]:
    skipped: list[str] = []
    eligible: list[_Candidate] = []
    # A plan represents one taxpayer. Brokerage lots cannot be selected
    # independently from the same Section 104 pool.
    pools: set[str] = set()
    for index, holding in enumerate(holdings):
        key = holding.symbol.strip().upper()
        if key in pools:
            raise ValueError(f"{key} requires one pooled Section 104 holding")
        pools.add(key)
        if not holding.is_isa_eligible:
            skipped.append(f"{holding.symbol}: not ISA eligible")
            continue
        if holding.shares == ZERO or holding.price_gbp == ZERO:
            skipped.append(f"{holding.symbol}: zero market value")
            continue
        eligible.append(_candidate(index, holding, config))

    losses = sorted(
        (c for c in eligible if c.gain < ZERO),
        key=lambda c: (-c.score, c.gain_ratio, c.holding.symbol),
    )
    others = sorted(
        (c for c in eligible if c.gain >= ZERO),
        key=lambda c: (-c.score, -c.drag, c.holding.symbol),
    )

    isa_left = config.isa_allowance_remaining_gbp
    exempt = config.cgt_annual_exempt_remaining_gbp
    lots: list[_Lot] = []
    losses_realised = ZERO
    gains_realised = ZERO
    min_trade = config.min_trade_gbp

    def headroom() -> Decimal:
        return exempt + losses_realised - gains_realised

    for cand in losses + others:
        symbol = cand.holding.symbol
        if isa_left < max(min_trade, PENNY):
            skipped.append(f"{symbol}: ISA allowance exhausted or below minimum trade")
            continue
        cap = isa_left
        capped_by_cgt = False
        if cand.gain > ZERO and not config.allow_taxable_gain:
            room = headroom()
            if room <= ZERO:
                skipped.append(
                    f"{symbol}: no CGT headroom left and taxable gains are not allowed"
                )
                continue
            cgt_cap = room / cand.gain_ratio
            if cgt_cap < cap:
                capped_by_cgt = True
            cap = min(cap, cgt_cap)
        lot = _build_lot(cand, cap)
        if lot is None:
            skipped.append(f"{symbol}: trade too small to size")
            continue
        if cand.gain > ZERO and not config.allow_taxable_gain:
            guard = 0
            while lot is not None and lot.realised > headroom() and guard < 1000:
                guard += 1
                lot = _build_lot(cand, lot.gross - PENNY)
            if lot is None:
                skipped.append(f"{symbol}: CGT headroom too small for a trade")
                continue
        partial = lot.shares < cand.holding.shares
        if lot.gross < min_trade:
            if partial and capped_by_cgt:
                skipped.append(
                    f"{symbol}: trade limited by CGT headroom is below minimum trade"
                )
            elif partial:
                skipped.append(
                    f"{symbol}: trade limited by ISA allowance is below minimum trade"
                )
            else:
                skipped.append(f"{symbol}: holding value below minimum trade")
            continue
        lots.append(lot)
        isa_left -= lot.gross
        if lot.realised < ZERO:
            losses_realised -= lot.realised
        else:
            gains_realised += lot.realised

    allocations = _allocate_cgt(lots, exempt, config.cgt_rate_pct)
    transfers: list[BedAndIsaTransfer] = []
    for lot, (used, taxable, cgt) in zip(lots, allocations, strict=True):
        cand = lot.candidate
        annual_saved = _money(lot.net * cand.drag)
        cost_now = lot.friction + cgt
        payback: Decimal | None
        if annual_saved > ZERO:
            payback = (cost_now / annual_saved).quantize(PENNY, rounding=ROUND_HALF_UP)
        elif cost_now == ZERO:
            payback = ZERO.quantize(PENNY)
        else:
            payback = None
        transfers.append(
            BedAndIsaTransfer(
                symbol=cand.holding.symbol,
                shares_to_sell=lot.shares,
                gross_proceeds_gbp=lot.gross,
                cost_basis_disposed_gbp=lot.cost,
                realised_gain_gbp=lot.realised,
                transaction_friction_gbp=lot.friction,
                net_isa_contribution_gbp=lot.net,
                cgt_exempt_used_gbp=used,
                taxable_gain_gbp=taxable,
                estimated_cgt_gbp=cgt,
                annual_tax_saved_gbp=annual_saved,
                payback_years=payback,
            )
        )

    total_gross = sum((t.gross_proceeds_gbp for t in transfers), ZERO)
    total_gain = sum(
        (t.realised_gain_gbp for t in transfers if t.realised_gain_gbp > ZERO), ZERO
    )
    total_loss = sum(
        (-t.realised_gain_gbp for t in transfers if t.realised_gain_gbp < ZERO), ZERO
    )
    net_gain = total_gain - total_loss
    exempt_used = min(exempt, max(net_gain, ZERO))
    taxable_total = max(net_gain - exempt, ZERO)
    sold = [(lot.candidate.index, lot.shares) for lot in lots]
    plan = BedAndIsaPlan(
        transfers=tuple(transfers),
        total_gross_sold_gbp=total_gross,
        total_friction_gbp=sum((t.transaction_friction_gbp for t in transfers), ZERO),
        total_net_isa_funded_gbp=sum(
            (t.net_isa_contribution_gbp for t in transfers), ZERO
        ),
        isa_allowance_unused_gbp=config.isa_allowance_remaining_gbp - total_gross,
        total_realised_gain_gbp=total_gain,
        total_realised_loss_gbp=total_loss,
        net_realised_gain_gbp=net_gain,
        cgt_exempt_used_gbp=exempt_used,
        taxable_gain_gbp=taxable_total,
        estimated_cgt_gbp=_money(taxable_total * _pct(config.cgt_rate_pct)),
        estimated_annual_tax_saved_gbp=sum(
            (t.annual_tax_saved_gbp for t in transfers), ZERO
        ),
        skipped_reasons=tuple(skipped),
    )
    return plan, sold


def _check_years(years: int, allow_zero: bool) -> None:
    if isinstance(years, bool) or not isinstance(years, int):
        raise TypeError("years must be an int")
    if years < (0 if allow_zero else 1):
        raise ValueError("years out of range")


def project_multi_year_sheltering(
    holdings: Sequence[GiaHolding],
    years: int,
    *,
    annual_isa_allowance_gbp: Decimal = ISA_ALLOWANCE,
    annual_cgt_exempt_gbp: Decimal = CGT_ANNUAL_EXEMPT,
    cgt_rate_pct: Decimal = DEFAULT_CGT_RATE_PCT,
    dividend_tax_rate_pct: Decimal = DEFAULT_DIVIDEND_TAX_RATE_PCT,
    allow_taxable_gain: bool = False,
) -> MultiYearShelterSchedule:
    """Project sheltering a GIA portfolio into an ISA over several tax years.

    Each year a fresh ISA allowance and CGT exempt amount are applied to the
    holdings still in the GIA. Unsold shares then change price by their
    expected annual growth rate, with their Section 104 cost unchanged.

    tax_saved_this_year_gbp is the sum of annual_tax_saved_gbp for every
    transfer made in that year or earlier, and cumulative_tax_saved_gbp adds
    those yearly amounts, so each transfer contributes its annual saving once
    per projected year held inside the ISA, including the year of transfer.
    """
    _check_years(years, allow_zero=False)
    isa = _dec(annual_isa_allowance_gbp, "annual_isa_allowance_gbp")
    exempt = _dec(annual_cgt_exempt_gbp, "annual_cgt_exempt_gbp")
    cgt_rate = _dec(cgt_rate_pct, "cgt_rate_pct")
    div_rate = _dec(dividend_tax_rate_pct, "dividend_tax_rate_pct")
    _check_non_negative(isa, "annual_isa_allowance_gbp")
    _check_non_negative(exempt, "annual_cgt_exempt_gbp")
    with localcontext() as ctx:
        ctx.prec = 34
        current: list[GiaHolding] = list(holdings)
        rows: list[MultiYearShelterYear] = []
        cum_funded = ZERO
        cum_friction = ZERO
        cum_cgt = ZERO
        cum_saved = ZERO
        run_rate = ZERO
        for year in range(1, years + 1):
            start_value = _money(sum((h.market_value_gbp for h in current), ZERO))
            config = BedAndIsaConfig(
                isa_allowance_remaining_gbp=isa,
                cgt_annual_exempt_remaining_gbp=exempt,
                cgt_rate_pct=cgt_rate,
                dividend_tax_rate_pct=div_rate,
                allow_taxable_gain=allow_taxable_gain,
            )
            plan, sold = _plan_bed_and_isa(list(current), config)
            sold_by_pos = dict(sold)
            remaining: list[GiaHolding] = []
            for pos, h in enumerate(current):
                left = h.shares - sold_by_pos.get(pos, ZERO)
                if left <= ZERO:
                    continue
                grown = replace(
                    h,
                    shares=left,
                    section_104_cost_gbp=h.section_104_cost_gbp * left / h.shares,
                    price_gbp=h.price_gbp * (ONE + _pct(h.expected_annual_growth_pct)),
                )
                remaining.append(grown)
            current = remaining
            run_rate += plan.estimated_annual_tax_saved_gbp
            cum_funded += plan.total_net_isa_funded_gbp
            cum_friction += plan.total_friction_gbp
            cum_cgt += plan.estimated_cgt_gbp
            cum_saved += run_rate
            rows.append(
                MultiYearShelterYear(
                    year=year,
                    plan=plan,
                    gia_value_start_gbp=start_value,
                    gia_value_end_gbp=_money(
                        sum((h.market_value_gbp for h in current), ZERO)
                    ),
                    cumulative_net_isa_funded_gbp=cum_funded,
                    cumulative_friction_gbp=cum_friction,
                    cumulative_estimated_cgt_gbp=cum_cgt,
                    tax_saved_this_year_gbp=run_rate,
                    cumulative_tax_saved_gbp=cum_saved,
                )
            )
        return MultiYearShelterSchedule(
            years=tuple(rows),
            total_net_isa_funded_gbp=cum_funded,
            total_friction_gbp=cum_friction,
            total_estimated_cgt_gbp=cum_cgt,
            cumulative_tax_saved_gbp=cum_saved,
            gia_remaining_gbp=rows[-1].gia_value_end_gbp,
            fully_sheltered=all(h.market_value_gbp < PENNY for h in current),
        )


def compare_bed_and_isa_vs_hold(
    holding: GiaHolding,
    transfer_gbp: Decimal,
    years: int,
    *,
    cgt_rate_pct: Decimal = DEFAULT_CGT_RATE_PCT,
    dividend_tax_rate_pct: Decimal = DEFAULT_DIVIDEND_TAX_RATE_PCT,
    pay_cgt_from_proceeds: bool = False,
) -> dict[str, Decimal]:
    """Compare Bed & ISA now against holding in the GIA for years years.

    Both paths reinvest dividends. In the GIA, dividends are taxed yearly and
    the net dividend is reinvested and added to the Section 104 cost; at the
    horizon the GIA pays exit CGT on its gain. The default funds CGT externally
    as in the planner, charging that outlay against terminal wealth at zero
    cash yield. Set pay_cgt_from_proceeds to reduce the investment instead.
    No annual exempt amount is assumed.
    """
    _check_years(years, allow_zero=True)
    amount = _dec(transfer_gbp, "transfer_gbp")
    cgt_rate_pct = _dec(cgt_rate_pct, "cgt_rate_pct")
    dividend_tax_rate_pct = _dec(dividend_tax_rate_pct, "dividend_tax_rate_pct")
    _check_rate(cgt_rate_pct, "cgt_rate_pct")
    _check_rate(dividend_tax_rate_pct, "dividend_tax_rate_pct")
    cgt_rate = _pct(cgt_rate_pct)
    div_rate = _pct(dividend_tax_rate_pct)
    with localcontext() as ctx:
        ctx.prec = 34
        value = holding.market_value_gbp
        if amount <= ZERO:
            raise ValueError("transfer_gbp must be positive")
        if value <= ZERO or amount > value:
            raise ValueError("transfer_gbp must not exceed the holding market value")
        basis = holding.section_104_cost_gbp * amount / value
        gain = amount - basis
        friction = amount * holding.friction_rate
        cgt_now = max(gain, ZERO) * cgt_rate
        growth = _pct(holding.expected_annual_growth_pct)
        yield_rate = _pct(max(holding.expected_dividend_yield_pct, ZERO))

        if not isinstance(pay_cgt_from_proceeds, bool):
            raise TypeError("pay_cgt_from_proceeds must be a bool")
        external = ZERO if pay_cgt_from_proceeds else cgt_now
        isa_value = amount - friction - (cgt_now - external)
        if isa_value < ZERO:
            raise ValueError("sale cannot cover friction and CGT")
        for _ in range(years):
            isa_value = isa_value * (ONE + growth) + isa_value * yield_rate

        isa_value -= external
        gia_value = amount
        gia_basis = basis
        dividends_tax = ZERO
        for _ in range(years):
            dividend = gia_value * yield_rate
            tax = dividend * div_rate
            dividends_tax += tax
            net_div = dividend - tax
            gia_value = gia_value * (ONE + growth) + net_div
            gia_basis += net_div
        exit_cgt = max(gia_value - gia_basis, ZERO) * cgt_rate
        hold_terminal = gia_value - exit_cgt
        return {
            "transfer_gbp": _money(amount),
            "cost_basis_gbp": _money(basis),
            "realised_gain_gbp": _money(gain),
            "friction_gbp": _money(friction),
            "cgt_paid_now_gbp": _money(cgt_now),
            "external_cash_gbp": _money(external),
            "bed_and_isa_terminal_gbp": _money(isa_value),
            "hold_dividend_tax_gbp": _money(dividends_tax),
            "hold_exit_cgt_gbp": _money(exit_cgt),
            "hold_terminal_gbp": _money(hold_terminal),
            "advantage_gbp": _money(isa_value) - _money(hold_terminal),
        }
