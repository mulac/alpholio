"""Real-terms Monte Carlo and block-bootstrap wealth projection engine.

Standalone, strictly typed and dependency-free (standard library only). All
balances, contributions and targets are in **real (today's) GBP**; an optional
constant annual inflation rate is used only to report nominal equivalents.

Simulation modes
----------------
* ``gbm`` - parametric log-normal (geometric Brownian motion) real returns,
  stepped monthly. The annual real mean is the *arithmetic* expected simple
  return, so each monthly log-return is drawn from
  ``N(ln(1 + mean) / 12 - sigma**2 / 24, sigma / sqrt(12))``.
* ``moving_block`` - circular moving block bootstrap with fixed-length blocks.
* ``stationary_block`` - stationary bootstrap (Politis & Romano) with
  geometrically distributed block lengths (mean ``block_length``).

Bootstrap modes resample an input sequence of historical monthly or annual
real returns, so volatility clustering and fat tails are preserved and no
normality is assumed. Every sampled value is a member of the input series.

Timing conventions
------------------
* Growth is applied over each step; recurring contributions are added at the
  end of each step (monthly steps) or at each year end (annual steps).
* Lump sums are added at the end of their year (year 1 = first year).
* Annual rebalancing, if enabled, happens at each year end after cash flows.

Tax wrappers
------------
* ISA: tax-free. New subscriptions are capped per year (default GBP 20,000 in
  real terms). Amounts above the cap overflow into the GIA when
  ``overflow_to_gia`` is true; otherwise they stay uninvested and are reported
  as ``uninvested_contributions``.
* GIA: taxable. Cost basis rises with each contribution. Terminal after-tax
  spendable wealth deducts liquidation CGT:
  ``rate * max(0, gia_value - cost_basis - remaining_annual_exempt_amount)``.
* Cash/gilts: separate real return and volatility; no CGT is applied (UK
  gilts are CGT-exempt). Optional annual rebalancing restores
  ``cash_target_weight``. Equity sold for rebalancing comes from the ISA first
  (tax-free); GIA sales realise proportional gains and pay CGT above the
  annual exempt amount. Cash moved into equity subscribes to the ISA up to the
  remaining allowance, with the rest going to the GIA.

Target milestones use post-liquidation (after-tax spendable) real wealth,
checked at each simulation step. "Reaching by horizon" means the target was
touched at any step up to the horizon; the terminal probability is reported
separately. Drawdowns are time-weighted (cash-flow neutral). A real loss means
terminal pre-tax real wealth below total real capital paid in and invested.

This module produces illustrations from the assumptions supplied; it is not
financial or tax advice.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Literal

Mode = Literal["gbm", "moving_block", "stationary_block"]
Frequency = Literal["monthly", "annual"]
Destination = Literal["auto", "isa", "gia", "cash"]

DEFAULT_ISA_CAP = 20_000.0
DEFAULT_CGT_RATE = 0.24
DEFAULT_CGT_EXEMPT = 3_000.0
DEFAULT_PERCENTILES: tuple[float, ...] = (10.0, 25.0, 50.0, 75.0, 90.0)
_MODES = ("gbm", "moving_block", "stationary_block")
_FREQUENCIES = ("monthly", "annual")
_DESTINATIONS = ("auto", "isa", "gia", "cash")


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _non_negative(value: object, name: str) -> float:
    result = _number(value, name)
    if result < 0:
        raise ValueError(f"{name} must not be negative")
    return result


def _integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def _rate_above_minus_one(value: object, name: str) -> float:
    result = _number(value, name)
    if result <= -1.0:
        raise ValueError(f"{name} must be greater than -100%")
    return result


def _returns(values: Sequence[float] | None, name: str) -> tuple[float, ...] | None:
    if values is None:
        return None
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{name} must be a sequence of returns")
    out = tuple(_rate_above_minus_one(v, f"{name}[{i}]") for i, v in enumerate(values))
    if not out:
        raise ValueError(f"{name} must contain at least one return")
    return out


@dataclass(frozen=True)
class LumpSum:
    """One-off real-GBP amount added at the end of ``year`` (1-based)."""

    year: int
    amount: float
    destination: Destination = "auto"


@dataclass(frozen=True)
class CashFlowSchedule:
    """Recurring real-terms contributions and optional lump sums.

    ``monthly_contribution`` is added every month (or as 12x at year end when
    the simulation steps annually); ``annual_contribution`` is added at each
    year end. ``cash_share`` is the fraction of contributions sent to the
    cash/gilts bucket before ISA/GIA routing.
    """

    monthly_contribution: float = 0.0
    annual_contribution: float = 0.0
    lump_sums: tuple[LumpSum, ...] = ()
    cash_share: float = 0.0


@dataclass(frozen=True)
class IsaBucket:
    balance: float = 0.0
    annual_cap: float = DEFAULT_ISA_CAP
    overflow_to_gia: bool = True


@dataclass(frozen=True)
class GiaBucket:
    balance: float = 0.0
    cost_basis: float | None = None
    cgt_rate: float = DEFAULT_CGT_RATE
    annual_exempt: float = DEFAULT_CGT_EXEMPT


@dataclass(frozen=True)
class CashBucket:
    """Cash/gilts bucket with its own real return assumptions.

    In bootstrap mode, supply ``historical_returns`` (same length and
    frequency as the equity series) to resample cash and equity jointly,
    preserving their historical co-movement.
    """

    balance: float = 0.0
    annual_real_mean: float = 0.0
    annual_volatility: float = 0.0
    historical_returns: Sequence[float] | None = None


@dataclass(frozen=True)
class ReturnModel:
    """Equity return model. See the module docstring for mode definitions."""

    mode: Mode = "gbm"
    annual_real_mean: float = 0.04
    annual_volatility: float = 0.15
    historical_returns: Sequence[float] | None = None
    frequency: Frequency = "monthly"
    block_length: float = 12.0
    annual_inflation: float = 0.0
    equity_cash_correlation: float = 0.0


@dataclass(frozen=True)
class ProjectionConfig:
    """Full projection specification.

    Example (synthetic)::

        config = ProjectionConfig(
            horizon_years=20,
            paths=2000,
            seed=7,
            returns=ReturnModel(annual_real_mean=0.04, annual_volatility=0.15),
            isa=IsaBucket(balance=10_000),
            cash_flows=CashFlowSchedule(monthly_contribution=500),
            targets=(250_000,),
        )
    """

    horizon_years: int
    paths: int = 2000
    seed: int = 0
    returns: ReturnModel = field(default_factory=ReturnModel)
    isa: IsaBucket = field(default_factory=IsaBucket)
    gia: GiaBucket = field(default_factory=GiaBucket)
    cash: CashBucket = field(default_factory=CashBucket)
    cash_flows: CashFlowSchedule = field(default_factory=CashFlowSchedule)
    rebalance_annually: bool = False
    cash_target_weight: float | None = None
    targets: tuple[float, ...] = ()
    percentiles: tuple[float, ...] = DEFAULT_PERCENTILES


@dataclass(frozen=True)
class FanPoint:
    year: int
    percentiles: dict[str, float]


@dataclass(frozen=True)
class Fan:
    """Percentile fan in real and nominal GBP, pre-tax and post-liquidation."""

    real_pre_tax: list[FanPoint]
    real_post_tax: list[FanPoint]
    nominal_pre_tax: list[FanPoint]
    nominal_post_tax: list[FanPoint]


@dataclass(frozen=True)
class TargetResult:
    target: float
    probability_by_horizon: float
    probability_terminal_at_or_above: float
    probability_ever_touched: float
    median_year_to_reach: float | None


@dataclass(frozen=True)
class RiskMetrics:
    median_max_drawdown: float
    p90_max_drawdown: float
    probability_real_loss: float


@dataclass(frozen=True)
class ProjectionResult:
    mode: str
    seed: int
    paths: int
    horizon_years: int
    steps_per_year: int
    fan: Fan
    targets: list[TargetResult]
    risk: RiskMetrics
    terminal_buckets_real_p50: dict[str, float]
    uninvested_contributions: float
    total_real_invested: float

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serialisable dictionary."""
        return asdict(self)


def percentile(sorted_values: Sequence[float], p: float) -> float:
    """Linear-interpolated percentile (``p`` in 0..100) of an ascending sequence."""
    n = len(sorted_values)
    if n == 0:
        raise ValueError("cannot take a percentile of an empty sequence")
    if not 0.0 <= p <= 100.0:
        raise ValueError("percentile must be between 0 and 100")
    if n == 1:
        return float(sorted_values[0])
    rank = (p / 100.0) * (n - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return float(sorted_values[lo])
    weight = rank - lo
    return float(sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight)


def _label(p: float) -> str:
    return f"p{p:g}"


def bootstrap_indices(
    n: int,
    steps: int,
    block_length: float,
    rng: random.Random,
    mode: Mode = "moving_block",
) -> list[int]:
    """Circular block-bootstrap indices into a series of length ``n``."""
    if n <= 0:
        raise ValueError("series length must be positive")
    if steps < 0:
        raise ValueError("steps must not be negative")
    if mode not in ("moving_block", "stationary_block"):
        raise ValueError("mode must be 'moving_block' or 'stationary_block'")
    if not block_length >= 1:
        raise ValueError("block_length must be at least 1")
    out: list[int] = []
    if mode == "stationary_block":
        p_new = 1.0 / block_length
        idx = rng.randrange(n)
        for _ in range(steps):
            out.append(idx)
            if rng.random() < p_new:
                idx = rng.randrange(n)
            else:
                idx = (idx + 1) % n
        return out
    block = max(1, int(round(block_length)))
    while len(out) < steps:
        start = rng.randrange(n)
        for k in range(block):
            out.append((start + k) % n)
    return out[:steps]


@dataclass(frozen=True)
class _Validated:
    horizon: int
    paths: int
    seed: int
    mode: Mode
    steps_per_year: int
    inflation: float
    equity_hist: tuple[float, ...] | None
    cash_hist: tuple[float, ...] | None
    block_length: float
    percentiles: tuple[float, ...]
    targets: tuple[float, ...]
    gia_basis: float
    cash_weight: float


def _validate(config: ProjectionConfig) -> _Validated:
    if not isinstance(config, ProjectionConfig):
        raise ValueError("config must be a ProjectionConfig")
    horizon = _integer(config.horizon_years, "horizon_years")
    if horizon < 0:
        raise ValueError("horizon_years must not be negative")
    if horizon > 150:
        raise ValueError("horizon_years must not exceed 150")
    paths = _integer(config.paths, "paths")
    if paths <= 0:
        raise ValueError("paths must be positive")
    seed = _integer(config.seed, "seed")

    model = config.returns
    if model.mode not in _MODES:
        raise ValueError(f"returns.mode must be one of {_MODES}")
    if model.frequency not in _FREQUENCIES:
        raise ValueError(f"returns.frequency must be one of {_FREQUENCIES}")
    inflation = _rate_above_minus_one(
        model.annual_inflation, "returns.annual_inflation"
    )
    rho = _number(model.equity_cash_correlation, "returns.equity_cash_correlation")
    if not -1.0 <= rho <= 1.0:
        raise ValueError("returns.equity_cash_correlation must be between -1 and 1")
    block_length = _number(model.block_length, "returns.block_length")
    if block_length < 1:
        raise ValueError("returns.block_length must be at least 1")

    equity_hist = _returns(model.historical_returns, "returns.historical_returns")
    cash_hist = _returns(config.cash.historical_returns, "cash.historical_returns")
    if model.mode == "gbm":
        _rate_above_minus_one(model.annual_real_mean, "returns.annual_real_mean")
        if _non_negative(model.annual_volatility, "returns.annual_volatility") > 5:
            raise ValueError("returns.annual_volatility is unreasonably high")
        steps_per_year = 12
    else:
        if equity_hist is None:
            raise ValueError("bootstrap modes require returns.historical_returns")
        steps_per_year = 12 if model.frequency == "monthly" else 1
        if cash_hist is not None and len(cash_hist) != len(equity_hist):
            raise ValueError(
                "cash.historical_returns must match returns.historical_returns in length"
            )
    _rate_above_minus_one(config.cash.annual_real_mean, "cash.annual_real_mean")
    _non_negative(config.cash.annual_volatility, "cash.annual_volatility")

    _non_negative(config.isa.balance, "isa.balance")
    _non_negative(config.isa.annual_cap, "isa.annual_cap")
    _non_negative(config.gia.balance, "gia.balance")
    basis = (
        config.gia.balance if config.gia.cost_basis is None else config.gia.cost_basis
    )
    _non_negative(basis, "gia.cost_basis")
    rate = _number(config.gia.cgt_rate, "gia.cgt_rate")
    if not 0.0 <= rate <= 1.0:
        raise ValueError("gia.cgt_rate must be between 0 and 1")
    _non_negative(config.gia.annual_exempt, "gia.annual_exempt")
    _non_negative(config.cash.balance, "cash.balance")

    flows = config.cash_flows
    _non_negative(flows.monthly_contribution, "cash_flows.monthly_contribution")
    _non_negative(flows.annual_contribution, "cash_flows.annual_contribution")
    share = _number(flows.cash_share, "cash_flows.cash_share")
    if not 0.0 <= share <= 1.0:
        raise ValueError("cash_flows.cash_share must be between 0 and 1")
    for i, lump in enumerate(flows.lump_sums):
        if not isinstance(lump, LumpSum):
            raise ValueError(f"cash_flows.lump_sums[{i}] must be a LumpSum")
        year = _integer(lump.year, f"cash_flows.lump_sums[{i}].year")
        if year < 1 or year > horizon:
            raise ValueError(
                f"cash_flows.lump_sums[{i}].year must be between 1 and horizon_years"
            )
        _non_negative(lump.amount, f"cash_flows.lump_sums[{i}].amount")
        if lump.destination not in _DESTINATIONS:
            raise ValueError(
                f"cash_flows.lump_sums[{i}].destination must be one of {_DESTINATIONS}"
            )

    pcts = tuple(_number(p, "percentiles") for p in config.percentiles)
    if not pcts:
        raise ValueError("percentiles must not be empty")
    for p in pcts:
        if not 0.0 <= p <= 100.0:
            raise ValueError("percentiles must be between 0 and 100")
    targets = tuple(_non_negative(t, "targets") for t in config.targets)

    weight = 0.0
    if config.cash_target_weight is not None:
        weight = _number(config.cash_target_weight, "cash_target_weight")
        if not 0.0 <= weight <= 1.0:
            raise ValueError("cash_target_weight must be between 0 and 1")
    elif config.rebalance_annually:
        raise ValueError("rebalance_annually requires cash_target_weight")

    return _Validated(
        horizon=horizon,
        paths=paths,
        seed=seed,
        mode=model.mode,
        steps_per_year=steps_per_year,
        inflation=inflation,
        equity_hist=equity_hist,
        cash_hist=cash_hist,
        block_length=block_length,
        percentiles=pcts,
        targets=targets,
        gia_basis=float(basis),
        cash_weight=weight,
    )


class _Path:
    __slots__ = ("basis", "cash", "exempt_left", "gia", "isa", "isa_used", "uninvested")

    def __init__(
        self, isa: float, gia: float, basis: float, cash: float, exempt: float
    ) -> None:
        self.isa = isa
        self.gia = gia
        self.basis = basis
        self.cash = cash
        self.isa_used = 0.0
        self.exempt_left = exempt
        self.uninvested = 0.0

    def total(self) -> float:
        return self.isa + self.gia + self.cash

    def subscribe(self, amount: float, cap: float, overflow: bool) -> float:
        """Route new money to the ISA up to the cap, then GIA or uninvested.

        Returns the amount left uninvested.
        """
        if amount <= 0.0:
            return 0.0
        room = cap - self.isa_used
        to_isa = amount if amount < room else room
        if to_isa < 0.0:
            to_isa = 0.0
        self.isa += to_isa
        self.isa_used += to_isa
        rest = amount - to_isa
        if rest <= 0.0:
            return 0.0
        if overflow:
            self.gia += rest
            self.basis += rest
            return 0.0
        self.uninvested += rest
        return rest

    def post_tax(self, rate: float) -> float:
        gain = self.gia - self.basis - self.exempt_left
        tax = rate * gain if gain > 0.0 else 0.0
        return self.isa + self.cash + self.gia - tax


def _rebalance(p: _Path, weight: float, cap: float, rate: float) -> None:
    total = p.total()
    if total <= 0.0:
        return
    target_cash = weight * total
    if p.cash < target_cash:
        need = target_cash - p.cash
        sell_isa = need if need < p.isa else p.isa
        p.isa -= sell_isa
        p.cash += sell_isa
        need -= sell_isa
        if need > 0.0 and p.gia > 0.0:
            sell = need if need < p.gia else p.gia
            frac = sell / p.gia
            basis_sold = p.basis * frac
            gain = sell - basis_sold
            p.basis -= basis_sold
            p.gia -= sell
            tax = 0.0
            if gain > 0.0:
                taxable = gain - p.exempt_left
                p.exempt_left = p.exempt_left - gain if p.exempt_left > gain else 0.0
                if taxable > 0.0:
                    tax = rate * taxable
            p.cash += sell - tax
    elif p.cash > target_cash:
        move = p.cash - target_cash
        p.cash -= move
        # Moving into an ISA uses the allowance; anything above it is held in
        # the GIA (already-invested money is never left uninvested).
        p.subscribe(move, cap, True)


def project(config: ProjectionConfig) -> ProjectionResult:
    """Run the projection and return a structured :class:`ProjectionResult`."""
    v = _validate(config)
    model = config.returns
    rng = random.Random(v.seed)
    spy = v.steps_per_year
    years = v.horizon
    steps = years * spy

    isa0 = float(config.isa.balance)
    gia0 = float(config.gia.balance)
    cash0 = float(config.cash.balance)
    cap = float(config.isa.annual_cap)
    overflow = bool(config.isa.overflow_to_gia)
    cgt_rate = float(config.gia.cgt_rate)
    exempt = float(config.gia.annual_exempt)
    flows = config.cash_flows
    monthly = float(flows.monthly_contribution)
    annual = float(flows.annual_contribution)
    cash_share = float(flows.cash_share)
    rebalance = bool(config.rebalance_annually)
    weight = v.cash_weight
    lumps: dict[int, list[LumpSum]] = {}
    for lump in flows.lump_sums:
        lumps.setdefault(lump.year, []).append(lump)

    eq_factors: list[list[float]] = []
    cash_factors: list[list[float]] = []
    cash_hist = v.cash_hist
    cmean = float(config.cash.annual_real_mean)
    csigma = float(config.cash.annual_volatility)
    gauss = rng.gauss
    if v.mode == "gbm":
        mean = float(model.annual_real_mean)
        sigma = float(model.annual_volatility)
        mu_m = math.log1p(mean) / 12.0 - sigma * sigma / 24.0
        sd_m = sigma / math.sqrt(12.0)
        cmu_m = math.log1p(cmean) / 12.0 - csigma * csigma / 24.0
        csd_m = csigma / math.sqrt(12.0)
        rho = float(model.equity_cash_correlation)
        rho_c = math.sqrt(max(0.0, 1.0 - rho * rho))
        eq_const = math.exp(mu_m)
        cash_const = math.exp(cmu_m)
        for _ in range(v.paths):
            ef: list[float] = []
            cf: list[float] = []
            for _s in range(steps):
                z = gauss(0.0, 1.0) if (sd_m > 0.0 or csd_m > 0.0) else 0.0
                ef.append(math.exp(mu_m + sd_m * z) if sd_m > 0.0 else eq_const)
                if csd_m > 0.0:
                    z2 = rho * z + rho_c * gauss(0.0, 1.0)
                    cf.append(math.exp(cmu_m + csd_m * z2))
                else:
                    cf.append(cash_const)
            eq_factors.append(ef)
            cash_factors.append(cf)
    else:
        hist = v.equity_hist
        if hist is None:  # pragma: no cover - guarded by validation
            raise ValueError("bootstrap modes require returns.historical_returns")
        cmu = math.log1p(cmean) / spy - csigma * csigma / (2.0 * spy)
        csd = csigma / math.sqrt(spy)
        cash_const = (1.0 + cmean) ** (1.0 / spy)
        for _ in range(v.paths):
            idx = bootstrap_indices(len(hist), steps, v.block_length, rng, v.mode)
            eq_factors.append([1.0 + hist[i] for i in idx])
            if cash_hist is not None:
                cash_factors.append([1.0 + cash_hist[i] for i in idx])
            elif csigma > 0.0:
                cash_factors.append(
                    [math.exp(cmu + csd * gauss(0.0, 1.0)) for _s in range(steps)]
                )
            else:
                cash_factors.append([cash_const] * steps)

    n_points = years + 1
    pre_by_year: list[list[float]] = [[] for _ in range(n_points)]
    post_by_year: list[list[float]] = [[] for _ in range(n_points)]
    max_dds: list[float] = []
    bucket_isa: list[float] = []
    bucket_gia: list[float] = []
    bucket_cash: list[float] = []
    targets = v.targets
    n_targets = len(targets)
    touch_steps: list[list[int]] = [[] for _ in targets]
    touched = [0] * n_targets
    terminal_hits = [0] * n_targets
    losses = 0
    uninvested_total = 0.0
    invested_total = 0.0
    step_contrib = monthly if spy == 12 else monthly * 12.0

    for path_i in range(v.paths):
        p = _Path(isa0, gia0, v.gia_basis, cash0, exempt)
        ef = eq_factors[path_i]
        cf = cash_factors[path_i]
        invested = isa0 + gia0 + cash0
        index = 1.0
        peak = 1.0
        max_dd = 0.0
        pre_by_year[0].append(p.total())
        post0 = p.post_tax(cgt_rate)
        post_by_year[0].append(post0)
        touch = [-1] * n_targets
        for t_i in range(n_targets):
            if post0 >= targets[t_i]:
                touch[t_i] = 0

        s = 0
        for year in range(1, years + 1):
            p.isa_used = 0.0
            p.exempt_left = exempt
            year_lumps = lumps.get(year)
            for _k in range(spy):
                before = p.total()
                p.isa *= ef[s]
                p.gia *= ef[s]
                p.cash *= cf[s]
                after = p.total()
                if before > 0.0:
                    index *= after / before
                    if index > peak:
                        peak = index
                    else:
                        dd = 1.0 - index / peak
                        if dd > max_dd:
                            max_dd = dd
                if step_contrib > 0.0:
                    to_cash = step_contrib * cash_share
                    p.cash += to_cash
                    left = p.subscribe(step_contrib - to_cash, cap, overflow)
                    invested += step_contrib - left
                s += 1
                if n_targets:
                    post_step = p.post_tax(cgt_rate)
                    for t_i in range(n_targets):
                        if touch[t_i] < 0 and post_step >= targets[t_i]:
                            touch[t_i] = s
            if annual > 0.0:
                to_cash = annual * cash_share
                p.cash += to_cash
                invested += annual - p.subscribe(annual - to_cash, cap, overflow)
            if year_lumps:
                for lump in year_lumps:
                    amt = float(lump.amount)
                    if lump.destination == "cash":
                        p.cash += amt
                        invested += amt
                    elif lump.destination == "gia":
                        p.gia += amt
                        p.basis += amt
                        invested += amt
                    elif lump.destination == "isa":
                        invested += amt - p.subscribe(amt, cap, overflow)
                    else:
                        to_cash = amt * cash_share
                        p.cash += to_cash
                        invested += amt - p.subscribe(amt - to_cash, cap, overflow)
            if rebalance:
                _rebalance(p, weight, cap, cgt_rate)
            if n_targets and (annual > 0.0 or year_lumps or rebalance):
                post_step = p.post_tax(cgt_rate)
                for t_i in range(n_targets):
                    if touch[t_i] < 0 and post_step >= targets[t_i]:
                        touch[t_i] = s
            pre_by_year[year].append(p.total())
            post_by_year[year].append(p.post_tax(cgt_rate))
        final_post = post_by_year[years][-1]
        for t_i in range(n_targets):
            if touch[t_i] >= 0:
                touched[t_i] += 1
                touch_steps[t_i].append(touch[t_i])
            if final_post >= targets[t_i]:
                terminal_hits[t_i] += 1
        if pre_by_year[years][-1] < invested - 1e-9:
            losses += 1
        max_dds.append(max_dd)
        bucket_isa.append(p.isa)
        bucket_gia.append(p.gia)
        bucket_cash.append(p.cash)
        uninvested_total += p.uninvested
        invested_total += invested

    def fan_points(series: list[list[float]], nominal: bool) -> list[FanPoint]:
        points: list[FanPoint] = []
        for year, values in enumerate(series):
            ordered = sorted(values)
            scale = (1.0 + v.inflation) ** year if nominal else 1.0
            points.append(
                FanPoint(
                    year=year,
                    percentiles={
                        _label(q): percentile(ordered, q) * scale for q in v.percentiles
                    },
                )
            )
        return points

    fan = Fan(
        real_pre_tax=fan_points(pre_by_year, False),
        real_post_tax=fan_points(post_by_year, False),
        nominal_pre_tax=fan_points(pre_by_year, True),
        nominal_post_tax=fan_points(post_by_year, True),
    )

    target_results: list[TargetResult] = []
    for t_i, target in enumerate(targets):
        hit_years = sorted(step / spy for step in touch_steps[t_i])
        prob = touched[t_i] / v.paths
        target_results.append(
            TargetResult(
                target=target,
                probability_by_horizon=prob,
                probability_terminal_at_or_above=terminal_hits[t_i] / v.paths,
                probability_ever_touched=prob,
                median_year_to_reach=percentile(hit_years, 50.0) if hit_years else None,
            )
        )

    dd_sorted = sorted(max_dds)
    risk = RiskMetrics(
        median_max_drawdown=percentile(dd_sorted, 50.0),
        p90_max_drawdown=percentile(dd_sorted, 90.0),
        probability_real_loss=losses / v.paths,
    )
    return ProjectionResult(
        mode=v.mode,
        seed=v.seed,
        paths=v.paths,
        horizon_years=years,
        steps_per_year=spy,
        fan=fan,
        targets=target_results,
        risk=risk,
        terminal_buckets_real_p50={
            "isa": percentile(sorted(bucket_isa), 50.0),
            "gia": percentile(sorted(bucket_gia), 50.0),
            "cash": percentile(sorted(bucket_cash), 50.0),
        },
        uninvested_contributions=uninvested_total / v.paths,
        total_real_invested=invested_total / v.paths,
    )
