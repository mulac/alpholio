"""Standalone portfolio stress-testing, concentration and FX sensitivity engine.

Pure standard library. The module has no dependency on the rest of Alpholio and
performs no I/O: callers build typed holdings and pass them in.

Conventions
-----------
* ``fx_rate_to_gbp`` is the number of GBP received for one unit of the holding's
  native currency (GBP holdings use ``1.0``).
* An FX shock for a currency is the relative change in that currency's value
  against GBP. ``+0.20`` for USD means one USD buys 20% more GBP.
* A "GBP move vs USD" of ``g`` (as in the sensitivity grid) means GBP buys
  ``1 + g`` times as many USD, so the USD->GBP rate is divided by ``1 + g``.
* Rate shifts are in basis points; a gilt/bond price change is approximated by
  ``-modified_duration * dy`` (first-order duration, no convexity).
* Volatility shifts are absolute implied-volatility points (``0.25`` = +25 pts).
* Options are European and priced with Black-Scholes (no dividends), using
  ``math.erf`` for the normal CDF.

The built-in scenarios are *stylized factor shocks* loosely inspired by named
episodes. They are round, illustrative numbers chosen for stress testing, not
measured historical returns or live market data.

Example (synthetic portfolio)::

    holdings = [
        EquityHolding("AAA", 100, 10.0, "GBP", 1.0, sector="Industrials"),
        EquityHolding("BBB", 50, 20.0, "USD", 0.80, beta=1.5),
        CashHolding("GBP", 500.0, 1.0, modified_duration=7.0, symbol="GILT"),
    ]
    report = analyze_concentration(holdings)
    results = run_standard_scenarios(holdings)
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

__all__ = [
    "FX_GRID_GBP_MOVES",
    "STANDARD_SCENARIOS",
    "CashHolding",
    "ConcentrationReport",
    "CurrencyExposure",
    "EquityHolding",
    "FxSensitivityPoint",
    "Holding",
    "HoldingImpact",
    "OptionHolding",
    "ScenarioResult",
    "StressScenario",
    "analyze_concentration",
    "black_scholes_price",
    "holding_value_native",
    "normal_cdf",
    "run_scenario",
    "run_standard_scenarios",
]

BASE_CURRENCY = "GBP"
USD = "USD"
FX_GRID_GBP_MOVES: tuple[float, ...] = (-0.20, -0.10, -0.05, 0.05, 0.10, 0.20)


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #


def _finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number, got {type(value).__name__}")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return value


def _positive(name: str, value: float) -> float:
    value = _finite(name, value)
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {value!r}")
    return value


def _non_negative(name: str, value: float) -> float:
    value = _finite(name, value)
    if value < 0:
        raise ValueError(f"{name} must not be negative, got {value!r}")
    return value


def _currency(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"currency must be a non-empty string, got {value!r}")
    return value.strip().upper()


def _symbol(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip().upper()


def _check_fx(currency: str, fx: float) -> float:
    fx = _positive("fx_rate_to_gbp", fx)
    if currency == BASE_CURRENCY and fx != 1.0:
        raise ValueError(f"fx_rate_to_gbp for GBP holdings must be 1.0, got {fx!r}")
    return fx


# --------------------------------------------------------------------------- #
# Holdings
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EquityHolding:
    """An equity or ETF position priced in its native currency."""

    symbol: str
    quantity: float
    price: float
    currency: str
    fx_rate_to_gbp: float
    beta: float = 1.0
    sector: str = ""
    asset_class: str = "equity"

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", _symbol("symbol", self.symbol))
        object.__setattr__(self, "quantity", _finite("quantity", self.quantity))
        object.__setattr__(self, "price", _non_negative("price", self.price))
        currency = _currency(self.currency)
        object.__setattr__(self, "currency", currency)
        object.__setattr__(
            self, "fx_rate_to_gbp", _check_fx(currency, self.fx_rate_to_gbp)
        )
        object.__setattr__(self, "beta", _finite("beta", self.beta))


@dataclass(frozen=True)
class CashHolding:
    """Cash, or a bond/gilt when ``modified_duration`` is given.

    ``value`` is the current market value in the native currency and may be
    negative (an overdraft or margin debit).
    """

    currency: str
    value: float
    fx_rate_to_gbp: float
    modified_duration: float | None = None
    symbol: str = ""

    def __post_init__(self) -> None:
        currency = _currency(self.currency)
        object.__setattr__(self, "currency", currency)
        object.__setattr__(self, "value", _finite("value", self.value))
        object.__setattr__(
            self, "fx_rate_to_gbp", _check_fx(currency, self.fx_rate_to_gbp)
        )
        if self.modified_duration is not None:
            object.__setattr__(
                self,
                "modified_duration",
                _finite("modified_duration", self.modified_duration),
            )
        symbol = self.symbol.strip().upper() if self.symbol else ""
        if not symbol:
            symbol = (
                f"{currency} {'BOND' if self.modified_duration is not None else 'CASH'}"
            )
        object.__setattr__(self, "symbol", symbol)

    @property
    def is_bond(self) -> bool:
        return self.modified_duration is not None


@dataclass(frozen=True)
class OptionHolding:
    """A European option position priced with Black-Scholes.

    ``contracts`` may be negative for short positions. ``underlying_price`` is
    the current spot of the underlying in the option's native currency.
    """

    underlying_symbol: str
    option_type: Literal["call", "put"]
    strike: float
    time_to_expiry: float
    implied_volatility: float
    risk_free_rate: float
    contracts: float
    underlying_price: float
    currency: str
    fx_rate_to_gbp: float
    multiplier: float = 100.0
    beta: float = 1.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "underlying_symbol",
            _symbol("underlying_symbol", self.underlying_symbol),
        )
        kind = str(self.option_type).strip().lower()
        if kind == "c":
            kind = "call"
        elif kind == "p":
            kind = "put"
        if kind not in ("call", "put"):
            raise ValueError(
                f"option_type must be 'call' or 'put', got {self.option_type!r}"
            )
        object.__setattr__(self, "option_type", kind)
        object.__setattr__(self, "strike", _positive("strike", self.strike))
        object.__setattr__(
            self, "time_to_expiry", _non_negative("time_to_expiry", self.time_to_expiry)
        )
        object.__setattr__(
            self,
            "implied_volatility",
            _non_negative("implied_volatility", self.implied_volatility),
        )
        object.__setattr__(
            self, "risk_free_rate", _finite("risk_free_rate", self.risk_free_rate)
        )
        object.__setattr__(self, "contracts", _finite("contracts", self.contracts))
        object.__setattr__(
            self,
            "underlying_price",
            _non_negative("underlying_price", self.underlying_price),
        )
        currency = _currency(self.currency)
        object.__setattr__(self, "currency", currency)
        object.__setattr__(
            self, "fx_rate_to_gbp", _check_fx(currency, self.fx_rate_to_gbp)
        )
        object.__setattr__(self, "multiplier", _positive("multiplier", self.multiplier))
        object.__setattr__(self, "beta", _finite("beta", self.beta))

    @property
    def symbol(self) -> str:
        kind = "C" if self.option_type == "call" else "P"
        return (
            f"{self.underlying_symbol} {kind}{self.strike:g} {self.time_to_expiry:g}y"
        )


Holding = EquityHolding | CashHolding | OptionHolding


# --------------------------------------------------------------------------- #
# Black-Scholes
# --------------------------------------------------------------------------- #


def normal_cdf(x: float) -> float:
    """Standard normal CDF, computed from ``math.erf``."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes_price(
    spot: float,
    strike: float,
    time_to_expiry: float,
    volatility: float,
    risk_free_rate: float,
    option_type: str = "call",
) -> float:
    """Black-Scholes price of a European call or put (no dividends).

    Handles the boundary cases exactly: at expiry (or zero spot / zero vol) the
    price is the discounted intrinsic value on the forward,
    ``max(S - K e^{-rT}, 0)`` for calls and ``max(K e^{-rT} - S, 0)`` for puts.
    """
    spot = _non_negative("spot", spot)
    strike = _positive("strike", strike)
    t = _non_negative("time_to_expiry", time_to_expiry)
    vol = _non_negative("volatility", volatility)
    r = _finite("risk_free_rate", risk_free_rate)
    kind = str(option_type).strip().lower()
    if kind == "c":
        kind = "call"
    elif kind == "p":
        kind = "put"
    if kind not in ("call", "put"):
        raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")

    discounted_strike = strike * math.exp(-r * t)
    if t == 0.0 or vol == 0.0 or spot == 0.0:
        if kind == "call":
            return max(spot - discounted_strike, 0.0)
        return max(discounted_strike - spot, 0.0)

    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (r + 0.5 * vol * vol) * t) / (vol * sqrt_t)
    d2 = d1 - vol * sqrt_t
    if kind == "call":
        return spot * normal_cdf(d1) - discounted_strike * normal_cdf(d2)
    return discounted_strike * normal_cdf(-d2) - spot * normal_cdf(-d1)


def holding_value_native(holding: Holding) -> float:
    """Current market value of a holding in its native currency."""
    if isinstance(holding, EquityHolding):
        return holding.quantity * holding.price
    if isinstance(holding, CashHolding):
        return holding.value
    if isinstance(holding, OptionHolding):
        unit = black_scholes_price(
            holding.underlying_price,
            holding.strike,
            holding.time_to_expiry,
            holding.implied_volatility,
            holding.risk_free_rate,
            holding.option_type,
        )
        return unit * holding.contracts * holding.multiplier
    raise TypeError(f"unsupported holding type: {type(holding).__name__}")


def _holding_value_gbp(holding: Holding) -> float:
    return holding_value_native(holding) * holding.fx_rate_to_gbp


def _validate_portfolio(holdings: Iterable[Holding]) -> list[Holding]:
    items = list(holdings)
    if not items:
        raise ValueError("portfolio is empty")
    for h in items:
        if not isinstance(h, (EquityHolding, CashHolding, OptionHolding)):
            raise TypeError(f"unsupported holding type: {type(h).__name__}")
    return items


# --------------------------------------------------------------------------- #
# Concentration & currency audit
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CurrencyExposure:
    currency: str
    value_gbp: float
    weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "value_gbp": self.value_gbp,
            "weight": self.weight,
        }


@dataclass(frozen=True)
class FxSensitivityPoint:
    """GBP/USD grid point. ``gbp_move_vs_usd`` > 0 means GBP strengthens."""

    gbp_move_vs_usd: float
    usd_rate_change: float
    pnl_gbp: float
    post_value_gbp: float
    return_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "gbp_move_vs_usd": self.gbp_move_vs_usd,
            "usd_rate_change": self.usd_rate_change,
            "pnl_gbp": self.pnl_gbp,
            "post_value_gbp": self.post_value_gbp,
            "return_pct": self.return_pct,
        }


@dataclass(frozen=True)
class ConcentrationReport:
    total_value_gbp: float
    gross_exposure_gbp: float
    hhi: float
    effective_n: float
    top1_weight: float
    top3_weight: float
    top5_weight: float
    weights: Mapping[str, float]
    currency_exposure: tuple[CurrencyExposure, ...]
    fx_sensitivity_gbp_usd: tuple[FxSensitivityPoint, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_value_gbp": self.total_value_gbp,
            "gross_exposure_gbp": self.gross_exposure_gbp,
            "hhi": self.hhi,
            "effective_n": self.effective_n,
            "top1_weight": self.top1_weight,
            "top3_weight": self.top3_weight,
            "top5_weight": self.top5_weight,
            "weights": dict(self.weights),
            "currency_exposure": [c.to_dict() for c in self.currency_exposure],
            "fx_sensitivity_gbp_usd": [
                p.to_dict() for p in self.fx_sensitivity_gbp_usd
            ],
        }


def analyze_concentration(holdings: Iterable[Holding]) -> ConcentrationReport:
    """Concentration, currency exposure and GBP/USD FX sensitivity.

    Positions sharing a symbol (e.g. several lots of one equity, or cash lines
    in one currency) are aggregated. Weights use absolute GBP exposure so short
    positions count towards concentration; ``weight_i = |v_i| / sum_j |v_j|``.
    ``hhi = sum(weight_i^2)`` lies in ``(0, 1]`` and ``effective_n = 1 / hhi``.
    Top-k weights are shares of gross exposure.
    """
    items = _validate_portfolio(holdings)

    by_key: dict[str, float] = {}
    by_ccy: dict[str, float] = {}
    total = 0.0
    usd_value = 0.0
    for h in items:
        v = _holding_value_gbp(h)
        total += v
        by_key[h.symbol] = by_key.get(h.symbol, 0.0) + v
        by_ccy[h.currency] = by_ccy.get(h.currency, 0.0) + v
        if h.currency == USD:
            usd_value += v

    gross = math.fsum(abs(v) for v in by_key.values())
    if gross == 0.0:
        raise ValueError("portfolio has zero gross exposure")

    weights = {k: abs(v) / gross for k, v in by_key.items()}
    ordered = sorted(weights.items(), key=lambda kv: (-kv[1], kv[0]))
    hhi = math.fsum(w * w for w in weights.values())
    sorted_w = [w for _, w in ordered]

    exposure_gross = math.fsum(abs(v) for v in by_ccy.values())
    exposures = tuple(
        CurrencyExposure(ccy, value, abs(value) / exposure_gross)
        for ccy, value in sorted(by_ccy.items(), key=lambda kv: (-abs(kv[1]), kv[0]))
    )

    grid = []
    for g in FX_GRID_GBP_MOVES:
        change = 1.0 / (1.0 + g) - 1.0
        pnl = usd_value * change
        grid.append(
            FxSensitivityPoint(
                gbp_move_vs_usd=g,
                usd_rate_change=change,
                pnl_gbp=pnl,
                post_value_gbp=total + pnl,
                return_pct=(pnl / total * 100.0) if total != 0.0 else math.nan,
            )
        )

    return ConcentrationReport(
        total_value_gbp=total,
        gross_exposure_gbp=gross,
        hhi=hhi,
        effective_n=1.0 / hhi,
        top1_weight=math.fsum(sorted_w[:1]),
        top3_weight=math.fsum(sorted_w[:3]),
        top5_weight=math.fsum(sorted_w[:5]),
        weights=MappingProxyType(dict(ordered)),
        currency_exposure=exposures,
        fx_sensitivity_gbp_usd=tuple(grid),
    )


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


def _freeze_shocks(
    name: str, shocks: Mapping[str, float] | None, *, floor: float | None
) -> Mapping[str, float]:
    out: dict[str, float] = {}
    for key, value in (shocks or {}).items():
        k = _currency(key) if name == "fx_shocks" else _symbol(name, key)
        v = _finite(f"{name}[{key}]", value)
        if floor is not None and v < floor:
            raise ValueError(f"{name}[{key}] must be >= {floor}, got {v!r}")
        out[k] = v
    return MappingProxyType(out)


@dataclass(frozen=True)
class StressScenario:
    """A stylized factor shock.

    * ``market_shock``: relative equity move for a beta-1 holding (``-0.3`` = -30%).
    * ``beta_scaling``: if true, each equity/underlying moves ``market_shock * beta``.
    * ``symbol_shocks``: per-symbol relative price overrides (replace the market move).
    * ``fx_shocks``: per-currency relative change of that currency against GBP.
    * ``rate_shift_bps``: parallel yield shift applied to bond durations and to
      the option risk-free rate.
    * ``vol_shift``: absolute implied-volatility shift for options.
    * ``largest_equity_shock``: if set, only the single largest equity position
      (by absolute GBP value) moves, by this relative amount; every other
      holding is unchanged. Used by ``single_name_halving``.
    """

    name: str
    market_shock: float = 0.0
    beta_scaling: bool = False
    symbol_shocks: Mapping[str, float] = field(default_factory=dict)
    fx_shocks: Mapping[str, float] = field(default_factory=dict)
    rate_shift_bps: float = 0.0
    vol_shift: float = 0.0
    largest_equity_shock: float | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("scenario name must be a non-empty string")
        object.__setattr__(
            self, "market_shock", _finite("market_shock", self.market_shock)
        )
        if self.market_shock < -1.0:
            raise ValueError("market_shock cannot be below -1.0 (price below zero)")
        object.__setattr__(
            self,
            "symbol_shocks",
            _freeze_shocks("symbol_shocks", self.symbol_shocks, floor=-1.0),
        )
        object.__setattr__(
            self, "fx_shocks", _freeze_shocks("fx_shocks", self.fx_shocks, floor=None)
        )
        for ccy, v in self.fx_shocks.items():
            if v <= -1.0:
                raise ValueError(
                    f"fx_shocks[{ccy}] must be greater than -1.0, got {v!r}"
                )
        object.__setattr__(
            self, "rate_shift_bps", _finite("rate_shift_bps", self.rate_shift_bps)
        )
        object.__setattr__(self, "vol_shift", _finite("vol_shift", self.vol_shift))
        if self.largest_equity_shock is not None:
            les = _finite("largest_equity_shock", self.largest_equity_shock)
            if les < -1.0:
                raise ValueError("largest_equity_shock cannot be below -1.0")
            object.__setattr__(self, "largest_equity_shock", les)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "market_shock": self.market_shock,
            "beta_scaling": self.beta_scaling,
            "symbol_shocks": dict(self.symbol_shocks),
            "fx_shocks": dict(self.fx_shocks),
            "rate_shift_bps": self.rate_shift_bps,
            "vol_shift": self.vol_shift,
            "largest_equity_shock": self.largest_equity_shock,
        }


def _gbp_weakens_vs_usd(drop: float) -> float:
    """USD->GBP rate change when GBP loses ``drop`` of its USD value."""
    return 1.0 / (1.0 - drop) - 1.0


STANDARD_SCENARIOS: Mapping[str, StressScenario] = MappingProxyType(
    {
        "gfc_2008": StressScenario(
            name="gfc_2008",
            market_shock=-0.45,
            fx_shocks={USD: 0.20},
            rate_shift_bps=-200.0,
            vol_shift=0.25,
            description=(
                "Stylized 2008-style shock: equities -45%, USD +20% vs GBP, "
                "rates -200 bps, implied vol +25 pts."
            ),
        ),
        "covid_2020": StressScenario(
            name="covid_2020",
            market_shock=-0.30,
            fx_shocks={USD: 0.10},
            rate_shift_bps=-100.0,
            vol_shift=0.30,
            description=(
                "Stylized March 2020-style shock: equities -30%, USD +10% vs GBP, "
                "rates -100 bps, implied vol +30 pts."
            ),
        ),
        "rate_shock_2022": StressScenario(
            name="rate_shock_2022",
            market_shock=-0.20,
            beta_scaling=True,
            fx_shocks={USD: 0.15},
            rate_shift_bps=300.0,
            vol_shift=0.10,
            description=(
                "Stylized 2022 rate shock: equities -20% scaled by beta (beta 2 -> -40%), "
                "USD +15% vs GBP, rates +300 bps, implied vol +10 pts."
            ),
        ),
        "uk_mini_budget_2022": StressScenario(
            name="uk_mini_budget_2022",
            market_shock=-0.10,
            fx_shocks={USD: _gbp_weakens_vs_usd(0.12)},
            rate_shift_bps=150.0,
            vol_shift=0.10,
            description=(
                "Stylized September 2022 UK mini-budget shock: equities -10%, GBP -12% "
                "vs USD (USD worth 1/0.88 - 1 more in GBP), UK gilt yields +150 bps, "
                "implied vol +10 pts."
            ),
        ),
        "single_name_halving": StressScenario(
            name="single_name_halving",
            largest_equity_shock=-0.50,
            description=(
                "Idiosyncratic shock: the largest single equity position falls 50%; "
                "everything else is unchanged."
            ),
        ),
    }
)


@dataclass(frozen=True)
class HoldingImpact:
    symbol: str
    kind: str
    currency: str
    pre_value_gbp: float
    post_value_gbp: float
    pnl_gbp: float
    price_effect_gbp: float
    fx_effect_gbp: float
    price_shock: float
    fx_shock: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "kind": self.kind,
            "currency": self.currency,
            "pre_value_gbp": self.pre_value_gbp,
            "post_value_gbp": self.post_value_gbp,
            "pnl_gbp": self.pnl_gbp,
            "price_effect_gbp": self.price_effect_gbp,
            "fx_effect_gbp": self.fx_effect_gbp,
            "price_shock": self.price_shock,
            "fx_shock": self.fx_shock,
        }


@dataclass(frozen=True)
class ScenarioResult:
    scenario: str
    pre_shock_value_gbp: float
    post_shock_value_gbp: float
    pnl_gbp: float
    return_pct: float
    price_effect_gbp: float
    fx_effect_gbp: float
    holdings: tuple[HoldingImpact, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "pre_shock_value_gbp": self.pre_shock_value_gbp,
            "post_shock_value_gbp": self.post_shock_value_gbp,
            "pnl_gbp": self.pnl_gbp,
            "return_pct": self.return_pct,
            "price_effect_gbp": self.price_effect_gbp,
            "fx_effect_gbp": self.fx_effect_gbp,
            "holdings": [h.to_dict() for h in self.holdings],
        }


def _kind(h: Holding) -> str:
    if isinstance(h, EquityHolding):
        return "equity"
    if isinstance(h, CashHolding):
        return "bond" if h.is_bond else "cash"
    return "option"


def _largest_equity_index(items: Sequence[Holding]) -> int | None:
    """Index of the largest equity position by absolute GBP value.

    Lots of the same symbol are summed first, so a position split across lots
    is still recognised as the largest. The first lot of that symbol is returned.
    """
    totals: dict[str, float] = {}
    for h in items:
        if isinstance(h, EquityHolding):
            totals[h.symbol] = totals.get(h.symbol, 0.0) + abs(_holding_value_gbp(h))
    if not totals:
        return None
    symbol = max(sorted(totals), key=lambda s: totals[s])
    for i, h in enumerate(items):
        if isinstance(h, EquityHolding) and h.symbol == symbol:
            return i
    return None


def _equity_move(scenario: StressScenario, symbol: str, beta: float) -> float:
    if symbol in scenario.symbol_shocks:
        return scenario.symbol_shocks[symbol]
    if scenario.beta_scaling:
        return max(scenario.market_shock * beta, -1.0)
    return scenario.market_shock


def _shocked_native_value(
    h: Holding, scenario: StressScenario, target_symbol: str | None
) -> tuple[float, float]:
    """Return (post-shock native value, relative native value change)."""
    pre = holding_value_native(h)
    if scenario.largest_equity_shock is not None:
        if (
            target_symbol is not None
            and isinstance(h, EquityHolding)
            and h.symbol == target_symbol
        ):
            move = scenario.largest_equity_shock
            return pre * (1.0 + move), move
        return pre, 0.0

    if isinstance(h, EquityHolding):
        move = _equity_move(scenario, h.symbol, h.beta)
        return pre * (1.0 + move), move

    if isinstance(h, CashHolding):
        if h.modified_duration is None:
            return pre, 0.0
        dy = scenario.rate_shift_bps / 10_000.0
        move = max(-h.modified_duration * dy, -1.0)
        return pre * (1.0 + move), move

    move = _equity_move(scenario, h.underlying_symbol, h.beta)
    spot = h.underlying_price * (1.0 + move)
    vol = max(h.implied_volatility + scenario.vol_shift, 0.0)
    rate = h.risk_free_rate + scenario.rate_shift_bps / 10_000.0
    unit = black_scholes_price(
        spot, h.strike, h.time_to_expiry, vol, rate, h.option_type
    )
    post = unit * h.contracts * h.multiplier
    rel = (post / pre - 1.0) if pre != 0.0 else math.nan
    return post, rel


def run_scenario(
    holdings: Iterable[Holding], scenario: StressScenario | str
) -> ScenarioResult:
    """Apply a stress scenario and decompose each holding's GBP P&L.

    Decomposition (exact, sums to total P&L)::

        price_effect = (native_post - native_pre) * fx_pre
        fx_effect    = native_post * (fx_post - fx_pre)
    """
    items = _validate_portfolio(holdings)
    if isinstance(scenario, str):
        try:
            scenario = STANDARD_SCENARIOS[scenario]
        except KeyError:
            raise ValueError(f"unknown scenario {scenario!r}") from None
    if not isinstance(scenario, StressScenario):
        raise TypeError("scenario must be a StressScenario or a standard scenario name")

    target_symbol: str | None = None
    if scenario.largest_equity_shock is not None:
        idx = _largest_equity_index(items)
        if idx is not None:
            target_symbol = items[idx].symbol

    impacts: list[HoldingImpact] = []
    for h in items:
        native_pre = holding_value_native(h)
        fx_pre = h.fx_rate_to_gbp
        native_post, price_shock = _shocked_native_value(h, scenario, target_symbol)
        fx_shock = (
            0.0
            if h.currency == BASE_CURRENCY
            else scenario.fx_shocks.get(h.currency, 0.0)
        )
        if scenario.largest_equity_shock is not None:
            fx_shock = 0.0
        fx_post = fx_pre * (1.0 + fx_shock)

        pre_gbp = native_pre * fx_pre
        post_gbp = native_post * fx_post
        price_effect = (native_post - native_pre) * fx_pre
        fx_effect = native_post * (fx_post - fx_pre)
        impacts.append(
            HoldingImpact(
                symbol=h.symbol,
                kind=_kind(h),
                currency=h.currency,
                pre_value_gbp=pre_gbp,
                post_value_gbp=post_gbp,
                pnl_gbp=post_gbp - pre_gbp,
                price_effect_gbp=price_effect,
                fx_effect_gbp=fx_effect,
                price_shock=price_shock,
                fx_shock=fx_shock,
            )
        )

    pre_total = math.fsum(x.pre_value_gbp for x in impacts)
    post_total = math.fsum(x.post_value_gbp for x in impacts)
    pnl = post_total - pre_total
    return ScenarioResult(
        scenario=scenario.name,
        pre_shock_value_gbp=pre_total,
        post_shock_value_gbp=post_total,
        pnl_gbp=pnl,
        return_pct=(pnl / pre_total * 100.0) if pre_total != 0.0 else math.nan,
        price_effect_gbp=math.fsum(x.price_effect_gbp for x in impacts),
        fx_effect_gbp=math.fsum(x.fx_effect_gbp for x in impacts),
        holdings=tuple(impacts),
    )


def run_standard_scenarios(
    holdings: Iterable[Holding],
    scenarios: Iterable[StressScenario | str] | None = None,
) -> dict[str, ScenarioResult]:
    """Run every built-in scenario (or the given subset) against a portfolio."""
    items = _validate_portfolio(holdings)
    chosen: list[StressScenario | str] = (
        list(STANDARD_SCENARIOS) if scenarios is None else list(scenarios)
    )
    results: dict[str, ScenarioResult] = {}
    for s in chosen:
        result = run_scenario(items, s)
        results[result.scenario] = result
    return results
