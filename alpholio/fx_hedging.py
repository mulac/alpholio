"""Decimal-exact multi-currency FX risk, hedged vs unhedged and forward carry engine.

Pure standard library, no I/O and no dependency on the rest of Alpholio.
Every numeric input is handled as decimal.Decimal; float inputs are rejected
with TypeError so binary rounding never enters a calculation. Invalid values
raise FxHedgingInputError (a ValueError). Result dataclasses are frozen and
expose to_dict(), which is JSON-serialisable with every Decimal rendered as a
string.

Conventions
-----------
* Every *_pct value is a percentage: Decimal("5") means 5%.
* fx_return_pct is the percentage change in the GBP value of one unit of the
  foreign currency. A negative FX return means sterling strengthened.
* Returns must be at least -100% (a total loss); lower values are rejected.
* Local and FX returns combine multiplicatively:
  1 + r_gbp = (1 + r_local) * (1 + r_fx), so
  r_gbp = r_local + r_fx + r_local * r_fx.
* Forward cost of carry uses covered-interest parity. Over one period the
  forward premium earned by a GBP investor hedging a foreign currency is
  ((1 + r_dom) / (1 + r_for)) ** (1 / periods_per_year) - 1. The hedge fee
  hedge_fee_annual_pct / periods_per_year is subtracted from it.
* Sell h times the opening foreign notional forward, resetting each period.
  The forward earns h * (carry_net - r_fx) on top of the asset return.
  Intra-period local gains remain exposed to FX until the next reset.
  With h = 0 this is exactly the unhedged GBP return.
* Volatility is the sample standard deviation (divisor n - 1) of period
  returns, annualised by sqrt(periods_per_year).
* Maximum drawdown is reported as a non-positive percentage (-12.5 means a
  12.5% peak-to-trough fall), measured from a starting wealth index of 1.

All illustrations use synthetic inputs; nothing here is financial advice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import cast

__all__ = [
    "CurrencyHolding",
    "FxHedgingInputError",
    "FxShockReport",
    "FxShockScenario",
    "GbpReturnDecomposition",
    "HedgedPeriod",
    "HedgedSeriesComparison",
    "OptimalHedgeEstimate",
    "compute_hedged_return_series",
    "decompose_gbp_return",
    "estimate_optimal_hedge_ratio",
    "evaluate_fx_shock_on_target_gbp",
]

ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
_PRECISION = 50

DEFAULT_SHOCKS: tuple[Decimal, ...] = (
    Decimal("-20"),
    Decimal("-10"),
    Decimal("0"),
    Decimal("10"),
    Decimal("20"),
)


class FxHedgingInputError(ValueError):
    """Raised when an FX hedging input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal, int or str")
    if isinstance(value, bool) or value is None:
        raise FxHedgingInputError(f"{name} must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise FxHedgingInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise TypeError(
            f"{name} must be Decimal, int or str, got {type(value).__name__}"
        )
    if not result.is_finite():
        raise FxHedgingInputError(f"{name} must be finite")
    return result


def _return_pct(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result < -HUNDRED:
        raise FxHedgingInputError(f"{name} must not be below -100")
    return result


def _fraction_in_unit_interval(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result < ZERO or result > ONE:
        raise FxHedgingInputError(f"{name} must be between 0 and 1 inclusive")
    return result


def _rate_pct(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result <= -HUNDRED:
        raise FxHedgingInputError(f"{name} must be greater than -100")
    return result


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise FxHedgingInputError(f"{name} must be a positive integer")
    if value < 1:
        raise FxHedgingInputError(f"{name} must be a positive integer")
    return value


def _sequence(value: object, name: str) -> Sequence[object]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise FxHedgingInputError(f"{name} must be a sequence")
    return cast("Sequence[object]", value)


def _return_series(value: object, name: str) -> list[Decimal]:
    items = _sequence(value, name)
    return [_return_pct(item, f"{name}[{i}]") for i, item in enumerate(items)]


def _pct_to_fraction(pct: Decimal) -> Decimal:
    return pct / HUNDRED


def _fraction_to_pct(fraction: Decimal) -> Decimal:
    return fraction * HUNDRED


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in cast("Sequence[object]", value)]
    return value


class _Serialisable:
    def to_dict(self) -> dict[str, object]:
        return cast("dict[str, object]", _jsonable(self))


def _mean(values: Sequence[Decimal]) -> Decimal:
    return sum(values, ZERO) / Decimal(len(values))


def _sample_covariance(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal:
    n = len(xs)
    mx = _mean(xs)
    my = _mean(ys)
    total = sum(((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)), ZERO)
    return total / Decimal(n - 1)


def _cumulative(returns: Sequence[Decimal]) -> Decimal:
    wealth = ONE
    for r in returns:
        wealth *= ONE + r
    return wealth - ONE


def _sample_stdev(returns: Sequence[Decimal]) -> Decimal:
    return _sample_covariance(returns, returns).sqrt()


def _max_drawdown(returns: Sequence[Decimal]) -> Decimal:
    wealth = ONE
    peak = ONE
    worst = ZERO
    for r in returns:
        wealth *= ONE + r
        if wealth > peak:
            peak = wealth
        if peak > ZERO:
            drawdown = wealth / peak - ONE
            if drawdown < worst:
                worst = drawdown
    return worst


# ---------------------------------------------------------------------------
# 1. GBP return decomposition
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GbpReturnDecomposition(_Serialisable):
    """Local, FX and interaction components of a GBP return, in percent.

    Invariant: local_component_pct + fx_component_pct +
    interaction_component_pct == gbp_total_return_pct.
    """

    local_return_pct: Decimal
    fx_return_pct: Decimal
    gbp_total_return_pct: Decimal
    local_component_pct: Decimal
    fx_component_pct: Decimal
    interaction_component_pct: Decimal


def decompose_gbp_return(
    local_return_pct: object, fx_return_pct: object
) -> GbpReturnDecomposition:
    """Split a GBP return into local, FX and interaction components.

    Uses the exact identity 1 + r_gbp = (1 + r_local) * (1 + r_fx).
    Inputs are percentages; the interaction component is
    local_return_pct * fx_return_pct / 100 so that the three components add
    up exactly to gbp_total_return_pct.
    """
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        local_pct = _return_pct(local_return_pct, "local_return_pct")
        fx_pct = _return_pct(fx_return_pct, "fx_return_pct")
        local = _pct_to_fraction(local_pct)
        fx = _pct_to_fraction(fx_pct)
        gbp = (ONE + local) * (ONE + fx) - ONE
        interaction = local * fx
        return GbpReturnDecomposition(
            local_return_pct=local_pct,
            fx_return_pct=fx_pct,
            gbp_total_return_pct=_fraction_to_pct(gbp),
            local_component_pct=local_pct,
            fx_component_pct=fx_pct,
            interaction_component_pct=_fraction_to_pct(interaction),
        )


# ---------------------------------------------------------------------------
# 2. Hedged vs unhedged return series
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HedgedPeriod(_Serialisable):
    """One period of the unhedged and hedged GBP return comparison."""

    index: int
    local_return_pct: Decimal
    fx_return_pct: Decimal
    unhedged_return_pct: Decimal
    hedged_return_pct: Decimal
    forward_pnl_pct: Decimal
    carry_and_fee_pct: Decimal
    unhedged_wealth_index: Decimal
    hedged_wealth_index: Decimal


@dataclass(frozen=True)
class HedgedSeriesComparison(_Serialisable):
    """Unhedged versus hedged GBP outcomes over a return series."""

    hedge_ratio: Decimal
    periods_per_year: int
    period_carry_pct: Decimal
    period_fee_pct: Decimal
    net_period_carry_pct: Decimal
    unhedged_cumulative_return_pct: Decimal
    hedged_cumulative_return_pct: Decimal
    unhedged_annualised_vol_pct: Decimal
    hedged_annualised_vol_pct: Decimal
    vol_reduction_pp: Decimal
    unhedged_max_drawdown_pct: Decimal
    hedged_max_drawdown_pct: Decimal
    total_carry_and_fee_drag_pct: Decimal
    periods: tuple[HedgedPeriod, ...]


def compute_hedged_return_series(
    local_period_returns_pct: Sequence[object],
    fx_period_returns_pct: Sequence[object],
    hedge_ratio: object = Decimal("1"),
    domestic_rate_annual_pct: object = Decimal("4.5"),
    foreign_rate_annual_pct: object = Decimal("4.5"),
    hedge_fee_annual_pct: object = Decimal("0.10"),
    periods_per_year: object = 12,
) -> HedgedSeriesComparison:
    """Compare unhedged and hedged GBP returns period by period.

    For each period the net forward carry adjustment is the covered-interest
    parity premium minus the pro-rated hedge fee::

        carry = ((1 + r_dom) / (1 + r_for)) ** (1 / periods_per_year) - 1
        fee   = hedge_fee_annual_pct / 100 / periods_per_year
        net   = carry - fee

    The unhedged and hedged GBP returns for the period are::

        unhedged = (1 + r_local) * (1 + r_fx) - 1
        hedged   = unhedged + h * (net - r_fx)

    total_carry_and_fee_drag_pct is the compounded contribution of the hedge
    leg, (prod(1 + h * net) - 1) * 100; it is negative when the hedge costs
    money overall. vol_reduction_pp is unhedged minus hedged annualised
    volatility, in percentage points. At least two periods are required so
    that sample volatility is defined.
    """
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        local_pcts = _return_series(
            local_period_returns_pct, "local_period_returns_pct"
        )
        fx_pcts = _return_series(fx_period_returns_pct, "fx_period_returns_pct")
        if len(local_pcts) != len(fx_pcts):
            raise FxHedgingInputError(
                "local_period_returns_pct and fx_period_returns_pct must have "
                "the same length"
            )
        if len(local_pcts) < 2:
            raise FxHedgingInputError("at least two periods are required")
        h = _fraction_in_unit_interval(hedge_ratio, "hedge_ratio")
        dom = _rate_pct(domestic_rate_annual_pct, "domestic_rate_annual_pct")
        foreign = _rate_pct(foreign_rate_annual_pct, "foreign_rate_annual_pct")
        fee_annual = _decimal(hedge_fee_annual_pct, "hedge_fee_annual_pct")
        n = _positive_int(periods_per_year, "periods_per_year")

        ratio = (ONE + _pct_to_fraction(dom)) / (ONE + _pct_to_fraction(foreign))
        carry = ratio ** (ONE / Decimal(n)) - ONE
        fee = _pct_to_fraction(fee_annual) / Decimal(n)
        net = carry - fee

        periods: list[HedgedPeriod] = []
        unhedged: list[Decimal] = []
        hedged: list[Decimal] = []
        unhedged_wealth = ONE
        hedged_wealth = ONE
        carry_wealth = ONE
        for i, (local_pct, fx_pct) in enumerate(zip(local_pcts, fx_pcts, strict=True)):
            local = _pct_to_fraction(local_pct)
            fx = _pct_to_fraction(fx_pct)
            r_unhedged = (ONE + local) * (ONE + fx) - ONE
            forward_pnl = h * (net - fx)
            r_hedged = r_unhedged + forward_pnl
            if r_hedged < -ONE:
                raise FxHedgingInputError(f"hedge exhausts capital in period {i}")
            unhedged.append(r_unhedged)
            hedged.append(r_hedged)
            unhedged_wealth *= ONE + r_unhedged
            hedged_wealth *= ONE + r_hedged
            carry_wealth *= ONE + h * net
            periods.append(
                HedgedPeriod(
                    index=i,
                    local_return_pct=local_pct,
                    fx_return_pct=fx_pct,
                    unhedged_return_pct=_fraction_to_pct(r_unhedged),
                    hedged_return_pct=_fraction_to_pct(r_hedged),
                    forward_pnl_pct=_fraction_to_pct(forward_pnl),
                    carry_and_fee_pct=_fraction_to_pct(h * net),
                    unhedged_wealth_index=unhedged_wealth,
                    hedged_wealth_index=hedged_wealth,
                )
            )

        scale = Decimal(n).sqrt()
        unhedged_vol = _sample_stdev(unhedged) * scale
        hedged_vol = _sample_stdev(hedged) * scale
        return HedgedSeriesComparison(
            hedge_ratio=h,
            periods_per_year=n,
            period_carry_pct=_fraction_to_pct(carry),
            period_fee_pct=_fraction_to_pct(fee),
            net_period_carry_pct=_fraction_to_pct(net),
            unhedged_cumulative_return_pct=_fraction_to_pct(_cumulative(unhedged)),
            hedged_cumulative_return_pct=_fraction_to_pct(_cumulative(hedged)),
            unhedged_annualised_vol_pct=_fraction_to_pct(unhedged_vol),
            hedged_annualised_vol_pct=_fraction_to_pct(hedged_vol),
            vol_reduction_pp=_fraction_to_pct(unhedged_vol - hedged_vol),
            unhedged_max_drawdown_pct=_fraction_to_pct(_max_drawdown(unhedged)),
            hedged_max_drawdown_pct=_fraction_to_pct(_max_drawdown(hedged)),
            total_carry_and_fee_drag_pct=_fraction_to_pct(carry_wealth - ONE),
            periods=tuple(periods),
        )


# ---------------------------------------------------------------------------
# 3. Minimum-variance hedge ratio
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OptimalHedgeEstimate(_Serialisable):
    """Minimum-variance hedge ratio estimated from historical period returns.

    Variances are sample variances of fractional returns. Volatilities are
    the square roots of those variances, expressed in percent.
    """

    observations: int
    fx_variance: Decimal
    local_fx_covariance: Decimal
    unconstrained_hedge_ratio: Decimal
    recommended_hedge_ratio: Decimal
    unhedged_variance: Decimal
    optimal_hedged_variance: Decimal
    unconstrained_hedged_variance: Decimal
    unhedged_volatility_pct: Decimal
    optimal_hedged_volatility_pct: Decimal


def _linear_gbp_variance(
    var_local: Decimal, var_fx: Decimal, cov: Decimal, h: Decimal
) -> Decimal:
    exposure = ONE - h
    variance = var_local + exposure * exposure * var_fx + 2 * exposure * cov
    return variance if variance > ZERO else ZERO


def estimate_optimal_hedge_ratio(
    local_period_returns_pct: Sequence[object],
    fx_period_returns_pct: Sequence[object],
) -> OptimalHedgeEstimate:
    """Estimate the GBP hedge ratio that minimises portfolio variance.

    Derivation: to first order the GBP return with hedge ratio h is
    r_gbp(h) = r_local + (1 - h) * r_fx. Its variance is
    var(r_local) + (1 - h)^2 * var(r_fx) + 2 * (1 - h) * cov(r_local, r_fx).
    Setting the derivative with respect to h to zero gives
    1 - h* = -cov(r_local, r_fx) / var(r_fx), hence
    h* = 1 + cov(r_local, r_fx) / var(r_fx).

    recommended_hedge_ratio clamps h* to [0, 1]. optimal_hedged_variance is
    evaluated at the recommended (clamped) ratio and
    unconstrained_hedged_variance at h*. Variances use the sample estimator
    (divisor n - 1) on fractional returns. At least two periods with
    non-zero FX variance are required.
    """
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        local_pcts = _return_series(
            local_period_returns_pct, "local_period_returns_pct"
        )
        fx_pcts = _return_series(fx_period_returns_pct, "fx_period_returns_pct")
        if len(local_pcts) != len(fx_pcts):
            raise FxHedgingInputError(
                "local_period_returns_pct and fx_period_returns_pct must have "
                "the same length"
            )
        if len(local_pcts) < 2:
            raise FxHedgingInputError("at least two periods are required")
        local = [_pct_to_fraction(v) for v in local_pcts]
        fx = [_pct_to_fraction(v) for v in fx_pcts]
        var_fx = _sample_covariance(fx, fx)
        if var_fx == ZERO:
            raise FxHedgingInputError(
                "fx_period_returns_pct has zero variance; hedge ratio undefined"
            )
        var_local = _sample_covariance(local, local)
        cov = _sample_covariance(local, fx)
        h_star = ONE + cov / var_fx
        recommended = min(ONE, max(ZERO, h_star))
        unhedged_var = _linear_gbp_variance(var_local, var_fx, cov, ZERO)
        optimal_var = _linear_gbp_variance(var_local, var_fx, cov, recommended)
        unconstrained_var = _linear_gbp_variance(var_local, var_fx, cov, h_star)
        return OptimalHedgeEstimate(
            observations=len(local),
            fx_variance=var_fx,
            local_fx_covariance=cov,
            unconstrained_hedge_ratio=h_star,
            recommended_hedge_ratio=recommended,
            unhedged_variance=unhedged_var,
            optimal_hedged_variance=optimal_var,
            unconstrained_hedged_variance=unconstrained_var,
            unhedged_volatility_pct=_fraction_to_pct(unhedged_var.sqrt()),
            optimal_hedged_volatility_pct=_fraction_to_pct(optimal_var.sqrt()),
        )


# ---------------------------------------------------------------------------
# 4. FX shock scenarios against a GBP target
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CurrencyHolding(_Serialisable):
    """A holding's GBP value and the fraction of it that is currency-hedged.

    hedged_fraction must lie in [0, 1]. Holdings denominated in GBP are
    unaffected by FX shocks.
    """

    currency: str
    value_gbp: Decimal
    hedged_fraction: Decimal = Decimal("0")


@dataclass(frozen=True)
class FxShockScenario(_Serialisable):
    """Portfolio outcome under one FX shock."""

    shock_pct: Decimal
    portfolio_gbp: Decimal
    gbp_delta: Decimal
    funding_ratio_pct: Decimal
    shortfall_gbp: Decimal


@dataclass(frozen=True)
class FxShockReport(_Serialisable):
    """FX shock scenarios for a multi-currency portfolio against a GBP target."""

    base_portfolio_gbp: Decimal
    target_gbp: Decimal
    base_funding_ratio_pct: Decimal
    holdings: tuple[CurrencyHolding, ...]
    scenarios: tuple[FxShockScenario, ...]


def _holding(value: object, index: int) -> CurrencyHolding:
    if not isinstance(value, CurrencyHolding):
        raise FxHedgingInputError(f"holdings[{index}] must be a CurrencyHolding")
    currency = value.currency
    if not isinstance(currency, str) or not currency.strip():
        raise FxHedgingInputError(
            f"holdings[{index}].currency must be a non-empty string"
        )
    amount = _decimal(value.value_gbp, f"holdings[{index}].value_gbp")
    if amount < ZERO:
        raise FxHedgingInputError(f"holdings[{index}].value_gbp must not be negative")
    hedged = _fraction_in_unit_interval(
        value.hedged_fraction, f"holdings[{index}].hedged_fraction"
    )
    return CurrencyHolding(currency.strip().upper(), amount, hedged)


def evaluate_fx_shock_on_target_gbp(
    holdings: Sequence[object],
    target_gbp: object,
    shock_pcts: Sequence[object] = DEFAULT_SHOCKS,
) -> FxShockReport:
    """Revalue a multi-currency portfolio under parallel FX shocks.

    shock_pct is the percentage change in the GBP value of foreign currency.
    -10 means sterling strengthens by 10% and an unhedged foreign holding
    loses 10% in GBP terms. A holding's shocked value is
    value_gbp * (1 + (1 - hedged_fraction) * shock_pct / 100); GBP holdings
    are unchanged. For each scenario the report gives the shocked
    portfolio_gbp, gbp_delta versus the unshocked portfolio,
    funding_ratio_pct = portfolio_gbp / target_gbp * 100 and
    shortfall_gbp = max(target_gbp - portfolio_gbp, 0).
    """
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        items = _sequence(holdings, "holdings")
        parsed = tuple(_holding(item, i) for i, item in enumerate(items))
        target = _decimal(target_gbp, "target_gbp")
        if target <= ZERO:
            raise FxHedgingInputError("target_gbp must be positive")
        shocks = [
            _return_pct(s, f"shock_pcts[{i}]")
            for i, s in enumerate(_sequence(shock_pcts, "shock_pcts"))
        ]
        if not shocks:
            raise FxHedgingInputError("shock_pcts must not be empty")

        base = sum((h.value_gbp for h in parsed), ZERO)
        scenarios: list[FxShockScenario] = []
        for shock_pct in shocks:
            shock = _pct_to_fraction(shock_pct)
            total = ZERO
            for holding in parsed:
                if holding.currency == "GBP":
                    total += holding.value_gbp
                    continue
                exposure = ONE - holding.hedged_fraction
                total += holding.value_gbp * (ONE + exposure * shock)
            scenarios.append(
                FxShockScenario(
                    shock_pct=shock_pct,
                    portfolio_gbp=total,
                    gbp_delta=total - base,
                    funding_ratio_pct=total / target * HUNDRED,
                    shortfall_gbp=max(target - total, ZERO),
                )
            )
        return FxShockReport(
            base_portfolio_gbp=base,
            target_gbp=target,
            base_funding_ratio_pct=base / target * HUNDRED,
            holdings=parsed,
            scenarios=tuple(scenarios),
        )
