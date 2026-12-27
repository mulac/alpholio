"""Standalone portfolio return attribution and FX decomposition engine.

Pure standard library, no I/O and no dependency on the rest of Alpholio.
Every numeric input is handled as decimal.Decimal; float inputs are rejected
with TypeError so binary rounding never enters a calculation. Result
dataclasses are frozen and expose to_dict(), which is JSON-serialisable with
every Decimal rendered as a string.

Conventions
-----------
* Returns and weights are fractions: Decimal("0.05") means 5%.
* start_fx_to_base / end_fx_to_base is the number of base-currency (GBP)
  units per one unit of the holding's local currency (GBP holdings use 1).
* Local total return includes income:
  local_return = (end_local_price + local_dividends) / start_local_price - 1.
* FX return: fx_return = end_fx_to_base / start_fx_to_base - 1.
* Base-return identity:
  base_return = (1 + local_return) * (1 + fx_return) - 1
              = local_return + fx_return + local_return * fx_return.
* Brinson-Hood-Beebower (1986) single-period effects for segment i:
  allocation (w_p - w_b) * r_b, selection w_b * (r_p - r_b),
  interaction (w_p - w_b) * (r_p - r_b).
* Multi-period linking uses Carino (1999) logarithmic smoothing factors.

All illustrations use synthetic inputs; nothing here is financial advice.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Literal, cast

__all__ = [
    "AttributionInputError",
    "BrinsonPeriod",
    "BrinsonResult",
    "CashFlow",
    "FxDecomposition",
    "FxHolding",
    "MultiPeriodBrinsonResult",
    "PortfolioFxDecomposition",
    "PortfolioFxHoldingResult",
    "SegmentAttribution",
    "SegmentInput",
    "TimingGapResult",
    "brinson_multi_period",
    "brinson_single_period",
    "carino_factor",
    "compute_timing_gap",
    "decompose_fx_return",
    "decompose_portfolio_fx",
    "xirr",
]

ZERO = Decimal(0)
ONE = Decimal(1)
_PRECISION = 50
DEFAULT_WEIGHT_TOLERANCE = Decimal("0.000000001")
_TIMING_EPSILON = Decimal("0.000000000001")

TimingLabel = Literal["positive_timing", "negative_timing", "neutral"]


class AttributionInputError(ValueError):
    """Raised when an attribution input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal, int or str")
    if isinstance(value, bool) or value is None:
        raise AttributionInputError(f"{name} must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise AttributionInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise TypeError(
            f"{name} must be Decimal, int or str, got {type(value).__name__}"
        )
    if not result.is_finite():
        raise AttributionInputError(f"{name} must be finite")
    return result


def _positive(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result <= ZERO:
        raise AttributionInputError(f"{name} must be positive")
    return result


def _return(value: object, name: str, *, above_minus_one: bool = False) -> Decimal:
    result = _decimal(value, name)
    if above_minus_one:
        if result <= -ONE:
            raise AttributionInputError(f"{name} must be greater than -1")
    elif result < -ONE:
        raise AttributionInputError(f"{name} must not be below -1")
    return result


def _name(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AttributionInputError(f"{name} must be a non-empty string")
    return value.strip()


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in cast("Sequence[object]", value)]
    return value


class _Serialisable:
    def to_dict(self) -> dict[str, object]:
        return cast("dict[str, object]", _jsonable(self))


# ---------------------------------------------------------------------------
# 1. Local-asset vs FX return decomposition
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FxDecomposition(_Serialisable):
    """Local, FX and interaction components of a base-currency return.

    Geometric view: local_return + fx_return + interaction_return equals
    base_return.

    Logarithmic (Karnosky-Singer style) additive view: each log component is
    rescaled by base_return / ln(1 + base_return) (limit 1 when the base
    return is zero), so log_local_return + log_fx_return == base_return.
    The interaction term is thereby spread across the local and FX legs in
    proportion to their continuously compounded returns.
    """

    name: str
    local_return: Decimal
    fx_return: Decimal
    interaction_return: Decimal
    base_return: Decimal
    log_local_return: Decimal
    log_fx_return: Decimal
    log_scaling_factor: Decimal
    start_value_base: Decimal | None = None
    end_value_base: Decimal | None = None


def decompose_fx_return(
    start_local_price: object,
    end_local_price: object,
    start_fx_to_base: object,
    end_fx_to_base: object,
    local_dividends: object = 0,
    *,
    name: str = "",
) -> FxDecomposition:
    """Decompose one holding's base-currency (GBP) return into local and FX."""
    p0 = _positive(start_local_price, "start_local_price")
    p1 = _decimal(end_local_price, "end_local_price")
    if p1 < ZERO:
        raise AttributionInputError("end_local_price must be non-negative")
    div = _decimal(local_dividends, "local_dividends")
    if div < ZERO:
        raise AttributionInputError("local_dividends must be non-negative")
    if p1 + div <= ZERO:
        raise AttributionInputError("end value plus dividends must be positive")
    s0 = _positive(start_fx_to_base, "start_fx_to_base")
    s1 = _positive(end_fx_to_base, "end_fx_to_base")
    if not isinstance(name, str):
        raise AttributionInputError("name must be a string")

    with localcontext() as ctx:
        ctx.prec = _PRECISION
        local_growth = (p1 + div) / p0
        fx_growth = s1 / s0
        local_return = local_growth - ONE
        fx_return = fx_growth - ONE
        interaction = local_return * fx_return
        base_return = local_growth * fx_growth - ONE

        base_growth = local_growth * fx_growth
        ln_base = base_growth.ln()
        if base_return == ZERO or ln_base == ZERO:
            scale = ONE
        else:
            scale = base_return / ln_base
        log_local = local_growth.ln() * scale
        # Pin the sum exactly to base_return against last-digit rounding.
        log_fx = base_return - log_local

    return FxDecomposition(
        name=name.strip(),
        local_return=local_return,
        fx_return=fx_return,
        interaction_return=interaction,
        base_return=base_return,
        log_local_return=log_local,
        log_fx_return=log_fx,
        log_scaling_factor=scale,
        start_value_base=p0 * s0,
        end_value_base=(p1 + div) * s1,
    )


@dataclass(frozen=True)
class FxHolding:
    """A holding for portfolio FX decomposition.

    start_weight is the optional start-of-period base-currency weight. When
    no holding supplies a weight, weights are derived from start base values
    quantity * start_local_price * start_fx_to_base.
    """

    name: str
    start_local_price: Decimal
    end_local_price: Decimal
    start_fx_to_base: Decimal
    end_fx_to_base: Decimal
    local_dividends: Decimal = ZERO
    quantity: Decimal = ONE
    start_weight: Decimal | None = None


@dataclass(frozen=True)
class PortfolioFxHoldingResult(_Serialisable):
    name: str
    weight: Decimal
    decomposition: FxDecomposition
    base_contribution: Decimal
    local_contribution: Decimal
    fx_contribution: Decimal
    interaction_contribution: Decimal


@dataclass(frozen=True)
class PortfolioFxDecomposition(_Serialisable):
    """Portfolio GBP return split into local-market, FX and interaction parts.

    Contributions are the start weight times the holding component, so
    local_market_return + fx_impact + interaction_return == base_return.
    """

    holdings: tuple[PortfolioFxHoldingResult, ...]
    base_return: Decimal
    local_market_return: Decimal
    fx_impact: Decimal
    interaction_return: Decimal
    weight_basis: str


def _holding_from(item: object, index: int) -> FxHolding:
    if isinstance(item, FxHolding):
        return item
    if isinstance(item, Mapping):
        data = dict(cast(Mapping[str, Any], item))
        try:
            return FxHolding(**data)
        except TypeError as exc:
            raise AttributionInputError(
                f"holdings[{index}] has invalid fields: {exc}"
            ) from exc
    raise AttributionInputError(f"holdings[{index}] must be an FxHolding or a mapping")


def decompose_portfolio_fx(
    holdings: Iterable[FxHolding | Mapping[str, object]],
    *,
    weight_tolerance: object = DEFAULT_WEIGHT_TOLERANCE,
) -> PortfolioFxDecomposition:
    """Split a portfolio's GBP return into local, FX and interaction parts."""
    tol = _decimal(weight_tolerance, "weight_tolerance")
    if tol < ZERO:
        raise AttributionInputError("weight_tolerance must be non-negative")
    items = [_holding_from(h, i) for i, h in enumerate(holdings)]
    if not items:
        raise AttributionInputError("holdings must not be empty")

    decomps: list[FxDecomposition] = []
    start_values: list[Decimal] = []
    names: list[str] = []
    for i, h in enumerate(items):
        label = _name(h.name, f"holdings[{i}].name")
        names.append(label)
        d = decompose_fx_return(
            h.start_local_price,
            h.end_local_price,
            h.start_fx_to_base,
            h.end_fx_to_base,
            h.local_dividends,
            name=label,
        )
        qty = _decimal(h.quantity, f"holdings[{i}].quantity")
        if qty < ZERO:
            raise AttributionInputError(f"holdings[{i}].quantity must be non-negative")
        decomps.append(d)
        assert d.start_value_base is not None
        start_values.append(qty * d.start_value_base)
    if len(set(names)) != len(names):
        raise AttributionInputError("holding names must be unique")

    supplied = [h.start_weight is not None for h in items]
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        if any(supplied):
            if not all(supplied):
                raise AttributionInputError(
                    "start_weight must be supplied for every holding or none"
                )
            weights = [
                _decimal(h.start_weight, f"holdings[{i}].start_weight")
                for i, h in enumerate(items)
            ]
            if any(w < ZERO for w in weights):
                raise AttributionInputError("start_weight must be non-negative")
            total = sum(weights, ZERO)
            if abs(total - ONE) > tol:
                raise AttributionInputError(f"start weights must sum to 1, got {total}")
            basis = "start_weight"
        else:
            total_value = sum(start_values, ZERO)
            if total_value <= ZERO:
                raise AttributionInputError("total start base value must be positive")
            weights = [v / total_value for v in start_values]
            basis = "start_value"

        rows: list[PortfolioFxHoldingResult] = []
        for label, w, d in zip(names, weights, decomps, strict=True):
            rows.append(
                PortfolioFxHoldingResult(
                    name=label,
                    weight=w,
                    decomposition=d,
                    base_contribution=w * d.base_return,
                    local_contribution=w * d.local_return,
                    fx_contribution=w * d.fx_return,
                    interaction_contribution=w * d.interaction_return,
                )
            )
        local = sum((r.local_contribution for r in rows), ZERO)
        fx = sum((r.fx_contribution for r in rows), ZERO)
        inter = sum((r.interaction_contribution for r in rows), ZERO)
        base = local + fx + inter

    return PortfolioFxDecomposition(
        holdings=tuple(rows),
        base_return=base,
        local_market_return=local,
        fx_impact=fx,
        interaction_return=inter,
        weight_basis=basis,
    )


# ---------------------------------------------------------------------------
# 2. Brinson-Hood-Beebower and Carino linking
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SegmentInput:
    """One sector, asset class or region for a single period."""

    name: str
    portfolio_weight: Decimal
    benchmark_weight: Decimal
    portfolio_return: Decimal
    benchmark_return: Decimal


@dataclass(frozen=True)
class SegmentAttribution(_Serialisable):
    name: str
    portfolio_weight: Decimal
    benchmark_weight: Decimal
    portfolio_return: Decimal
    benchmark_return: Decimal
    allocation_effect: Decimal
    selection_effect: Decimal
    interaction_effect: Decimal
    total_effect: Decimal


@dataclass(frozen=True)
class BrinsonResult(_Serialisable):
    segments: tuple[SegmentAttribution, ...]
    portfolio_return: Decimal
    benchmark_return: Decimal
    active_return: Decimal
    allocation_effect: Decimal
    selection_effect: Decimal
    interaction_effect: Decimal
    total_effect: Decimal


@dataclass(frozen=True)
class BrinsonPeriod(_Serialisable):
    """A linked period: its single-period result and Carino factors."""

    index: int
    result: BrinsonResult
    carino_factor: Decimal
    linking_coefficient: Decimal


@dataclass(frozen=True)
class MultiPeriodBrinsonResult(_Serialisable):
    """Carino-linked attribution.

    Segment portfolio_weight and benchmark_weight are the arithmetic averages
    of the segment weights across the periods in which the segment appears;
    segment portfolio_return and benchmark_return are not defined for linked
    results and are reported as zero. Linked effects are the meaningful
    outputs.
    """

    periods: tuple[BrinsonPeriod, ...]
    segments: tuple[SegmentAttribution, ...]
    portfolio_return: Decimal
    benchmark_return: Decimal
    active_return: Decimal
    cumulative_active_return: Decimal
    allocation_effect: Decimal
    selection_effect: Decimal
    interaction_effect: Decimal
    total_effect: Decimal
    carino_factor: Decimal


def _segment_from(item: object, index: int) -> SegmentInput:
    if isinstance(item, SegmentInput):
        return item
    if isinstance(item, Mapping):
        try:
            return SegmentInput(**dict(cast(Mapping[str, Any], item)))
        except TypeError as exc:
            raise AttributionInputError(
                f"segments[{index}] has invalid fields: {exc}"
            ) from exc
    raise AttributionInputError(f"segments[{index}] must be a SegmentInput or mapping")


def brinson_single_period(
    segments: Iterable[SegmentInput | Mapping[str, object]],
    *,
    weight_tolerance: object = DEFAULT_WEIGHT_TOLERANCE,
) -> BrinsonResult:
    """Single-period Brinson-Hood-Beebower attribution."""
    tol = _decimal(weight_tolerance, "weight_tolerance")
    if tol < ZERO:
        raise AttributionInputError("weight_tolerance must be non-negative")
    items = [_segment_from(s, i) for i, s in enumerate(segments)]
    if not items:
        raise AttributionInputError("segments must not be empty")

    names: list[str] = []
    parsed: list[tuple[str, Decimal, Decimal, Decimal, Decimal]] = []
    for i, s in enumerate(items):
        label = _name(s.name, f"segments[{i}].name")
        names.append(label)
        wp = _decimal(s.portfolio_weight, f"segments[{i}].portfolio_weight")
        wb = _decimal(s.benchmark_weight, f"segments[{i}].benchmark_weight")
        if wp < ZERO or wb < ZERO:
            raise AttributionInputError(f"segments[{i}] weights must be non-negative")
        rp = _return(s.portfolio_return, f"segments[{i}].portfolio_return")
        rb = _return(s.benchmark_return, f"segments[{i}].benchmark_return")
        parsed.append((label, wp, wb, rp, rb))
    if len(set(names)) != len(names):
        raise AttributionInputError("segment names must be unique")

    with localcontext() as ctx:
        ctx.prec = _PRECISION
        wp_sum = sum((p[1] for p in parsed), ZERO)
        wb_sum = sum((p[2] for p in parsed), ZERO)
        if abs(wp_sum - ONE) > tol:
            raise AttributionInputError(
                f"portfolio weights must sum to 1, got {wp_sum}"
            )
        if abs(wb_sum - ONE) > tol:
            raise AttributionInputError(
                f"benchmark weights must sum to 1, got {wb_sum}"
            )
        rp_total = sum((p[1] * p[3] for p in parsed), ZERO)
        rb_total = sum((p[2] * p[4] for p in parsed), ZERO)
        rows: list[SegmentAttribution] = []
        for label, wp, wb, rp, rb in parsed:
            alloc = (wp - wb) * rb
            sel = wb * (rp - rb)
            inter = (wp - wb) * (rp - rb)
            rows.append(
                SegmentAttribution(
                    name=label,
                    portfolio_weight=wp,
                    benchmark_weight=wb,
                    portfolio_return=rp,
                    benchmark_return=rb,
                    allocation_effect=alloc,
                    selection_effect=sel,
                    interaction_effect=inter,
                    total_effect=alloc + sel + inter,
                )
            )
        alloc_t = sum((r.allocation_effect for r in rows), ZERO)
        sel_t = sum((r.selection_effect for r in rows), ZERO)
        int_t = sum((r.interaction_effect for r in rows), ZERO)

    return BrinsonResult(
        segments=tuple(rows),
        portfolio_return=rp_total,
        benchmark_return=rb_total,
        active_return=rp_total - rb_total,
        allocation_effect=alloc_t,
        selection_effect=sel_t,
        interaction_effect=int_t,
        total_effect=alloc_t + sel_t + int_t,
    )


def carino_factor(portfolio_return: object, benchmark_return: object) -> Decimal:
    """Carino logarithmic smoothing factor.

    (ln(1 + Rp) - ln(1 + Rb)) / (Rp - Rb), with the limit 1 / (1 + R) when
    Rp == Rb == R.
    """
    rp = _return(portfolio_return, "portfolio_return", above_minus_one=True)
    rb = _return(benchmark_return, "benchmark_return", above_minus_one=True)
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        if rp == rb:
            return ONE / (ONE + rp)
        return ((ONE + rp).ln() - (ONE + rb).ln()) / (rp - rb)


def brinson_multi_period(
    periods: Sequence[BrinsonResult | Iterable[SegmentInput | Mapping[str, object]]],
    *,
    weight_tolerance: object = DEFAULT_WEIGHT_TOLERANCE,
) -> MultiPeriodBrinsonResult:
    """Link single-period BHB results with Carino log-smoothing factors.

    Linked allocation, selection and interaction sum exactly to the
    cumulative active return (1 + Rp) - (1 + Rb), where Rp and Rb are the
    compounded portfolio and benchmark returns.
    """
    results: list[BrinsonResult] = []
    for i, p in enumerate(periods):
        if isinstance(p, BrinsonResult):
            results.append(p)
        elif isinstance(p, Iterable) and not isinstance(p, (str, bytes, Mapping)):
            results.append(brinson_single_period(p, weight_tolerance=weight_tolerance))
        else:
            raise AttributionInputError(
                f"periods[{i}] must be a BrinsonResult or a sequence of segments"
            )
    if not results:
        raise AttributionInputError("periods must not be empty")

    with localcontext() as ctx:
        ctx.prec = _PRECISION
        growth_p = ONE
        growth_b = ONE
        for r in results:
            if r.portfolio_return <= -ONE or r.benchmark_return <= -ONE:
                raise AttributionInputError(
                    "Carino linking requires period returns greater than -1"
                )
            growth_p *= ONE + r.portfolio_return
            growth_b *= ONE + r.benchmark_return
        cum_p = growth_p - ONE
        cum_b = growth_b - ONE
        k = carino_factor(cum_p, cum_b)

        linked: dict[str, list[Decimal]] = {}
        counts: dict[str, int] = {}
        order: list[str] = []
        period_rows: list[BrinsonPeriod] = []
        for idx, r in enumerate(results):
            kt = carino_factor(r.portfolio_return, r.benchmark_return)
            coef = kt / k
            period_rows.append(
                BrinsonPeriod(
                    index=idx, result=r, carino_factor=kt, linking_coefficient=coef
                )
            )
            for seg in r.segments:
                if seg.name not in linked:
                    linked[seg.name] = [ZERO, ZERO, ZERO, ZERO, ZERO]
                    counts[seg.name] = 0
                    order.append(seg.name)
                acc = linked[seg.name]
                acc[0] += seg.allocation_effect * coef
                acc[1] += seg.selection_effect * coef
                acc[2] += seg.interaction_effect * coef
                acc[3] += seg.portfolio_weight
                acc[4] += seg.benchmark_weight
                counts[seg.name] += 1

        seg_rows: list[SegmentAttribution] = []
        for label in order:
            acc = linked[label]
            n = Decimal(counts[label])
            a, s_, it = acc[0], acc[1], acc[2]
            seg_rows.append(
                SegmentAttribution(
                    name=label,
                    portfolio_weight=acc[3] / n,
                    benchmark_weight=acc[4] / n,
                    portfolio_return=ZERO,
                    benchmark_return=ZERO,
                    allocation_effect=a,
                    selection_effect=s_,
                    interaction_effect=it,
                    total_effect=a + s_ + it,
                )
            )
        alloc_t = sum((s.allocation_effect for s in seg_rows), ZERO)
        sel_t = sum((s.selection_effect for s in seg_rows), ZERO)
        int_t = sum((s.interaction_effect for s in seg_rows), ZERO)

    return MultiPeriodBrinsonResult(
        periods=tuple(period_rows),
        segments=tuple(seg_rows),
        portfolio_return=cum_p,
        benchmark_return=cum_b,
        active_return=cum_p - cum_b,
        cumulative_active_return=growth_p - growth_b,
        allocation_effect=alloc_t,
        selection_effect=sel_t,
        interaction_effect=int_t,
        total_effect=alloc_t + sel_t + int_t,
        carino_factor=k,
    )


# ---------------------------------------------------------------------------
# 3. Investor timing gap: TWR vs MWR/XIRR
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CashFlow:
    """A dated cash flow.

    Investor sign convention: contributions are negative; withdrawals and the
    terminal value are positive.
    """

    date: date
    amount: Decimal


CashFlowLike = CashFlow | Mapping[str, object] | Sequence[object]


@dataclass(frozen=True)
class TimingGapResult(_Serialisable):
    twr: Decimal
    mwr: Decimal
    geometric_timing_gap: Decimal
    arithmetic_timing_gap: Decimal
    label: TimingLabel
    interpretation: str
    mwr_source: str
    return_basis: str


def _as_date(value: object, name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise AttributionInputError(f"{name} must be an ISO date") from exc
    raise AttributionInputError(f"{name} must be a date")


def _cashflows(cashflows: Iterable[CashFlowLike]) -> list[tuple[date, Decimal]]:
    out: list[tuple[date, Decimal]] = []
    for i, cf in enumerate(cashflows):
        d: object
        amt: object
        if isinstance(cf, CashFlow):
            d, amt = cf.date, cf.amount
        elif isinstance(cf, Mapping):
            m = cast(Mapping[str, object], cf)
            if "date" not in m or "amount" not in m:
                raise AttributionInputError(f"cashflows[{i}] needs date and amount")
            d, amt = m["date"], m["amount"]
        elif isinstance(cf, Sequence) and not isinstance(cf, (str, bytes)):
            seq = cast("Sequence[object]", cf)
            if len(seq) != 2:
                raise AttributionInputError(f"cashflows[{i}] must be (date, amount)")
            d, amt = seq[0], seq[1]
        else:
            raise AttributionInputError(f"cashflows[{i}] is not a cash flow")
        out.append(
            (
                _as_date(d, f"cashflows[{i}].date"),
                _decimal(amt, f"cashflows[{i}].amount"),
            )
        )
    if len(out) < 2:
        raise AttributionInputError("cashflows must contain at least two flows")
    if not any(a < ZERO for _, a in out) or not any(a > ZERO for _, a in out):
        raise AttributionInputError(
            "cashflows must contain both positive and negative amounts"
        )
    if len({d for d, _ in out}) < 2:
        raise AttributionInputError("cashflows must span at least two dates")
    return out


def _xnpv(rate: Decimal, flows: list[tuple[date, Decimal]], t0: date) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        total = ZERO
        base = ONE + rate
        for d, amt in flows:
            years = Decimal((d - t0).days) / Decimal(365)
            total += amt / (base**years)
        return total


def xirr(cashflows: Iterable[CashFlowLike]) -> Decimal:
    """Annualised money-weighted return (ACT/365 XIRR) by bisection."""
    flows = _cashflows(cashflows)
    t0 = min(d for d, _ in flows)
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        lo = Decimal("-0.999999999")
        hi = Decimal(10)
        f_lo = _xnpv(lo, flows, t0)
        f_hi = _xnpv(hi, flows, t0)
        while f_lo * f_hi > ZERO and hi < Decimal(1000000):
            hi *= 10
            f_hi = _xnpv(hi, flows, t0)
        if f_lo == ZERO:
            return lo
        if f_hi == ZERO:
            return hi
        if f_lo * f_hi > ZERO:
            raise AttributionInputError(
                "XIRR could not be bracketed for these cashflows"
            )
        for _ in range(400):
            mid = (lo + hi) / 2
            f_mid = _xnpv(mid, flows, t0)
            if f_mid == ZERO or (hi - lo) < Decimal("1e-40"):
                return mid
            if (f_lo < ZERO) != (f_mid < ZERO):
                hi = mid
            else:
                lo = mid
                f_lo = f_mid
        return (lo + hi) / 2


def compute_timing_gap(
    twr: object = None,
    mwr: object = None,
    *,
    twr_annualized: object = None,
    mwr_annualized: object = None,
    cashflows: Iterable[CashFlowLike] | None = None,
) -> TimingGapResult:
    """Compare money-weighted and time-weighted returns.

    geometric_timing_gap = (1 + mwr) / (1 + twr) - 1 and
    arithmetic_timing_gap = mwr - twr. Both returns must be on the same basis
    (both annualised, or both for the same period). If the money-weighted
    return is omitted and cashflows are supplied, the MWR is their XIRR and
    the TWR is treated as annualised.
    """
    if twr is not None and twr_annualized is not None:
        raise AttributionInputError("pass twr or twr_annualized, not both")
    if mwr is not None and mwr_annualized is not None:
        raise AttributionInputError("pass mwr or mwr_annualized, not both")
    twr_value = twr if twr is not None else twr_annualized
    if twr_value is None:
        raise AttributionInputError("twr is required")
    twr_d = _return(twr_value, "twr", above_minus_one=True)

    mwr_value = mwr if mwr is not None else mwr_annualized
    source = "provided"
    if mwr_value is None:
        if cashflows is None:
            raise AttributionInputError("mwr is required unless cashflows are supplied")
        mwr_d = xirr(cashflows)
        source = "xirr"
    else:
        mwr_d = _return(mwr_value, "mwr", above_minus_one=True)
        if cashflows is not None:
            # Validate the schedule even when the MWR is supplied directly.
            _cashflows(cashflows)

    annualized = (
        twr_annualized is not None or mwr_annualized is not None or source == "xirr"
    )
    basis = "annualized" if annualized else "period"

    with localcontext() as ctx:
        ctx.prec = _PRECISION
        geometric = (ONE + mwr_d) / (ONE + twr_d) - ONE
        arithmetic = mwr_d - twr_d

    label: TimingLabel
    if geometric > _TIMING_EPSILON:
        label = "positive_timing"
        text = (
            "Positive timing alpha: the money-weighted return exceeds the "
            "time-weighted return, consistent with adding capital before gains, "
            "for example buying dips."
        )
    elif geometric < -_TIMING_EPSILON:
        label = "negative_timing"
        text = (
            "Negative timing gap: the money-weighted return trails the "
            "time-weighted return, consistent with cash drag or buying near peaks."
        )
    else:
        label = "neutral"
        text = (
            "Neutral timing: the money-weighted and time-weighted returns are "
            "effectively equal, so the timing and size of cash flows neither "
            "helped nor hurt the investor."
        )

    return TimingGapResult(
        twr=twr_d,
        mwr=mwr_d,
        geometric_timing_gap=geometric,
        arithmetic_timing_gap=arithmetic,
        label=label,
        interpretation=text,
        mwr_source=source,
        return_basis=basis,
    )
