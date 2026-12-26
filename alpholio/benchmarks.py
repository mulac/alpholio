"""Portfolio benchmark comparison and factor exposure analytics.

Standalone, pure standard library and strictly typed. Every return, weight
and rate input is handled as decimal.Decimal; float inputs are rejected with
TypeError so binary rounding never enters a calculation. Result dataclasses
expose to_dict() and serialise Decimal values as strings and dates as ISO
strings.

Conventions
-----------
* Return series are sequences of (date, period_return) pairs. Dates may be
  datetime.date, datetime.datetime or ISO YYYY-MM-DD strings. Series are
  aligned on the dates common to every input series.
* Returns are simple period returns (0.01 means +1%) and must be greater
  than or equal to -1.
* Cumulative return compounds the aligned periods: prod(1 + r_t) - 1.
  Annualised return is (1 + cumulative) ** (periods_per_year / n) - 1.
* Excess return is the arithmetic difference, portfolio minus benchmark,
  reported both cumulatively and annualised.
* Dispersion statistics (covariance, variance, standard deviation) use the
  sample definition with n - 1 degrees of freedom. The choice cancels in
  beta and correlation.
* CAPM beta uses excess returns over the risk-free rate:
  Cov(R_p - R_f, R_b - R_f) / Var(R_b - R_f).
* Jensen's alpha is annualised:
  (R_p_ann - R_f_ann) - beta * (R_b_ann - R_f_ann).
* A constant annual risk-free rate is converted to a per-period rate
  geometrically, (1 + rf_annual) ** (1 / periods_per_year) - 1, and the
  annual rate itself is used as R_f_ann. A risk-free series is annualised
  by compounding, like the other series.
* Correlation is the Pearson correlation of the raw portfolio and benchmark
  returns; R-squared is its square.
* Tracking error is std(R_p - R_b) * sqrt(periods_per_year).
* Information ratio is (R_p_ann - R_b_ann) / tracking_error.
* Capture ratios divide the geometrically compounded portfolio return by the
  geometrically compounded benchmark return over the periods where the
  benchmark rose (upside) or fell (downside). Periods with a zero benchmark
  return belong to neither set. Ratios and percentages are both reported.
* Hit rate is the percentage of aligned periods where R_p > R_b.
* Active share is 0.5 * sum(|w_p - w_b|) over the union of holdings.
* Multi-factor exposures come from an ordinary least squares regression of
  portfolio excess returns on factor excess returns plus an intercept.

Undefined statistics (zero-variance benchmark, zero tracking error, no up or
down benchmark periods, collinear factors) are returned as None with an
explanatory note rather than raising. Illustrations only; not investment
advice.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import cast

ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
DEFAULT_PERIODS_PER_YEAR = 252
DEFAULT_WEIGHT_TOLERANCE = Decimal("0.000001")
PRECISION = 50

ReturnPoint = tuple[object, object]
ReturnSeries = Sequence[ReturnPoint]


class BenchmarkInputError(ValueError):
    """Raised when an input cannot be interpreted safely."""


# ---------------------------------------------------------------------------
# Input helpers and serialisation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a float; pass Decimal, int or str")
    if isinstance(value, bool) or value is None:
        raise BenchmarkInputError(f"{name} must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise BenchmarkInputError(
                f"{name} is not a valid decimal: {value!r}"
            ) from exc
    else:
        raise BenchmarkInputError(f"{name} must be a decimal number")
    if not result.is_finite():
        raise BenchmarkInputError(f"{name} must be finite")
    return result


def _return(value: object, name: str) -> Decimal:
    result = _decimal(value, name)
    if result < -ONE:
        raise BenchmarkInputError(f"{name} must be greater than or equal to -1 (-100%)")
    return result


def _int(value: object, name: str, *, minimum: int, maximum: int = 100_000) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BenchmarkInputError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise BenchmarkInputError(f"{name} must be between {minimum} and {maximum}")
    return value


def _date(value: object, name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError as exc:
            raise BenchmarkInputError(
                f"{name} must be an ISO date (YYYY-MM-DD)"
            ) from exc
    raise BenchmarkInputError(f"{name} must be a date or ISO date string")


def _series(series: object, name: str) -> dict[date, Decimal]:
    if isinstance(series, (str, bytes, Mapping)) or not isinstance(series, Sequence):
        raise BenchmarkInputError(f"{name} must be a sequence of (date, return) pairs")
    out: dict[date, Decimal] = {}
    for index, point in enumerate(cast(Sequence[object], series)):
        if isinstance(point, (str, bytes)) or not isinstance(point, Sequence):
            raise BenchmarkInputError(f"{name}[{index}] must be a (date, return) pair")
        pair = cast(Sequence[object], point)
        if len(pair) != 2:
            raise BenchmarkInputError(f"{name}[{index}] must be a (date, return) pair")
        day = _date(pair[0], f"{name}[{index}].date")
        if day in out:
            raise BenchmarkInputError(f"{name} has a duplicate date {day.isoformat()}")
        out[day] = _return(pair[1], f"{name}[{index}].return")
    return out


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(k): _jsonable(v) for k, v in mapping.items()}
    if isinstance(value, (list, tuple)):
        items = cast("list[object] | tuple[object, ...]", value)
        return [_jsonable(v) for v in items]
    return value


class _Serialisable:
    def to_dict(self) -> dict[str, object]:
        return cast(dict[str, object], _jsonable(self))


# ---------------------------------------------------------------------------
# Decimal statistics
# ---------------------------------------------------------------------------


def _mean(values: Sequence[Decimal]) -> Decimal:
    return sum(values, ZERO) / Decimal(len(values))


def _covariance(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal:
    mx, my = _mean(xs), _mean(ys)
    total = sum(((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)), ZERO)
    return total / Decimal(len(xs) - 1)


def _variance(xs: Sequence[Decimal]) -> Decimal:
    value = _covariance(xs, xs)
    return value if value > ZERO else ZERO


def _sqrt(value: Decimal) -> Decimal:
    return value.sqrt() if value > ZERO else ZERO


def _compound(returns: Iterable[Decimal]) -> Decimal:
    growth = ONE
    for r in returns:
        growth *= ONE + r
    return growth - ONE


def _annualise(cumulative: Decimal, n: int, periods_per_year: int) -> Decimal:
    growth = ONE + cumulative
    if growth == ZERO:
        return -ONE
    exponent = Decimal(periods_per_year) / Decimal(n)
    return growth**exponent - ONE


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator == ZERO:
        return None
    return numerator / denominator


# ---------------------------------------------------------------------------
# Alignment
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Aligned:
    dates: tuple[date, ...]
    portfolio: tuple[Decimal, ...]
    benchmark: tuple[Decimal, ...]
    risk_free: tuple[Decimal, ...]
    risk_free_annual: Decimal | None
    periods_per_year: int

    @property
    def n(self) -> int:
        return len(self.dates)


def _risk_free_inputs(
    risk_free_series: object,
    risk_free_annual: object,
    periods_per_year: int,
) -> tuple[dict[date, Decimal] | None, Decimal | None, Decimal]:
    """Return (series map or None, constant annual rate or None, per-period rate)."""
    if risk_free_series is not None and risk_free_annual is not None:
        raise BenchmarkInputError(
            "pass either risk_free_series or risk_free_annual, not both"
        )
    if risk_free_series is not None:
        return _series(risk_free_series, "risk_free_series"), None, ZERO
    if risk_free_annual is None:
        return None, ZERO, ZERO
    annual = _decimal(risk_free_annual, "risk_free_annual")
    if annual <= -ONE:
        raise BenchmarkInputError("risk_free_annual must be greater than -1 (-100%)")
    per_period = (ONE + annual) ** (ONE / Decimal(periods_per_year)) - ONE
    return None, annual, per_period


def _align(
    portfolio_series: object,
    benchmark_series: object,
    risk_free_series: object,
    risk_free_annual: object,
    periods_per_year: object,
    *,
    benchmark_name: str = "benchmark_series",
) -> _Aligned:
    ppy = _int(periods_per_year, "periods_per_year", minimum=1, maximum=10_000)
    portfolio = _series(portfolio_series, "portfolio_series")
    benchmark = _series(benchmark_series, benchmark_name)
    rf_map, rf_annual, rf_period = _risk_free_inputs(
        risk_free_series, risk_free_annual, ppy
    )
    common = set(portfolio) & set(benchmark)
    if rf_map is not None:
        common &= set(rf_map)
    dates = tuple(sorted(common))
    if len(dates) < 2:
        raise BenchmarkInputError(
            f"at least 2 overlapping observations are required; found {len(dates)}"
        )
    if rf_map is not None:
        risk_free = tuple(rf_map[d] for d in dates)
    else:
        risk_free = tuple(rf_period for _ in dates)
    return _Aligned(
        dates=dates,
        portfolio=tuple(portfolio[d] for d in dates),
        benchmark=tuple(benchmark[d] for d in dates),
        risk_free=risk_free,
        risk_free_annual=rf_annual,
        periods_per_year=ppy,
    )


@dataclass(frozen=True)
class _Core:
    beta: Decimal | None
    alpha_annualised: Decimal | None
    correlation: Decimal | None
    r_squared: Decimal | None
    tracking_error_annualised: Decimal
    notes: tuple[str, ...]


def _core_stats(
    portfolio: Sequence[Decimal],
    benchmark: Sequence[Decimal],
    risk_free: Sequence[Decimal],
    periods_per_year: int,
    alpha_inputs: tuple[Decimal, Decimal, Decimal] | None,
) -> _Core:
    """Beta, alpha, correlation, R-squared and tracking error for one sample.

    alpha_inputs is (portfolio_ann, benchmark_ann, rf_ann). When None, those
    annualised figures are derived from this sample, compounding a risk-free
    series.
    """
    notes: list[str] = []
    n = len(portfolio)
    p_excess = [p - f for p, f in zip(portfolio, risk_free, strict=True)]
    b_excess = [b - f for b, f in zip(benchmark, risk_free, strict=True)]

    var_b_excess = _variance(b_excess)
    beta: Decimal | None
    if var_b_excess == ZERO:
        beta = None
        notes.append(
            "CAPM beta is undefined because the benchmark excess return has "
            "zero variance."
        )
    else:
        beta = _covariance(p_excess, b_excess) / var_b_excess

    var_p = _variance(portfolio)
    var_b = _variance(benchmark)
    correlation: Decimal | None
    if var_p == ZERO or var_b == ZERO:
        correlation = None
        if var_p == ZERO and var_b == ZERO:
            which = "portfolio and benchmark"
        elif var_p == ZERO:
            which = "portfolio"
        else:
            which = "benchmark"
        notes.append(
            f"Correlation is undefined because the {which} return has zero variance."
        )
    else:
        correlation = _covariance(portfolio, benchmark) / _sqrt(var_p * var_b)
        correlation = max(-ONE, min(ONE, correlation))
    r_squared = None if correlation is None else correlation * correlation

    active = [p - b for p, b in zip(portfolio, benchmark, strict=True)]
    tracking_error = _sqrt(_variance(active)) * _sqrt(Decimal(periods_per_year))

    alpha: Decimal | None = None
    if beta is None:
        notes.append("Jensen's alpha is undefined because CAPM beta is undefined.")
    else:
        if alpha_inputs is None:
            p_ann = _annualise(_compound(portfolio), n, periods_per_year)
            b_ann = _annualise(_compound(benchmark), n, periods_per_year)
            f_ann = _annualise(_compound(risk_free), n, periods_per_year)
        else:
            p_ann, b_ann, f_ann = alpha_inputs
        alpha = (p_ann - f_ann) - beta * (b_ann - f_ann)

    return _Core(
        beta=beta,
        alpha_annualised=alpha,
        correlation=correlation,
        r_squared=r_squared,
        tracking_error_annualised=tracking_error,
        notes=tuple(notes),
    )


# ---------------------------------------------------------------------------
# 1. Core benchmark comparison
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CaptureRatio(_Serialisable):
    """Geometric capture over benchmark-up or benchmark-down periods."""

    periods: int
    portfolio_compounded_return: Decimal | None
    benchmark_compounded_return: Decimal | None
    ratio: Decimal | None
    percent: Decimal | None


@dataclass(frozen=True)
class BenchmarkComparison(_Serialisable):
    start_date: date
    end_date: date
    observations: int
    periods_per_year: int
    portfolio_cumulative_return: Decimal
    benchmark_cumulative_return: Decimal
    excess_cumulative_return: Decimal
    portfolio_annualised_return: Decimal
    benchmark_annualised_return: Decimal
    excess_annualised_return: Decimal
    risk_free_annualised_return: Decimal
    beta: Decimal | None
    alpha_annualised: Decimal | None
    correlation: Decimal | None
    r_squared: Decimal | None
    tracking_error_annualised: Decimal
    information_ratio: Decimal | None
    upside_capture: CaptureRatio
    downside_capture: CaptureRatio
    hit_rate_pct: Decimal
    outperforming_periods: int
    notes: tuple[str, ...] = field(default_factory=tuple)


def _capture(
    portfolio: Sequence[Decimal],
    benchmark: Sequence[Decimal],
    *,
    upside: bool,
) -> tuple[CaptureRatio, str | None]:
    label = "Upside" if upside else "Downside"
    idx = [i for i, b in enumerate(benchmark) if (b > ZERO if upside else b < ZERO)]
    if not idx:
        kind = "up" if upside else "down"
        return (
            CaptureRatio(0, None, None, None, None),
            f"{label} capture is undefined because the benchmark had no {kind} periods.",
        )
    p_geo = _compound(portfolio[i] for i in idx)
    b_geo = _compound(benchmark[i] for i in idx)
    ratio = _ratio(p_geo, b_geo)
    note = None
    if ratio is None:
        note = (
            f"{label} capture is undefined because the benchmark's compounded "
            "return over those periods is zero."
        )
    return (
        CaptureRatio(
            periods=len(idx),
            portfolio_compounded_return=p_geo,
            benchmark_compounded_return=b_geo,
            ratio=ratio,
            percent=None if ratio is None else ratio * HUNDRED,
        ),
        note,
    )


def _compare_aligned(data: _Aligned) -> BenchmarkComparison:
    n = data.n
    ppy = data.periods_per_year
    p_cum = _compound(data.portfolio)
    b_cum = _compound(data.benchmark)
    p_ann = _annualise(p_cum, n, ppy)
    b_ann = _annualise(b_cum, n, ppy)
    if data.risk_free_annual is not None:
        rf_ann = data.risk_free_annual
    else:
        rf_ann = _annualise(_compound(data.risk_free), n, ppy)

    core = _core_stats(
        data.portfolio,
        data.benchmark,
        data.risk_free,
        ppy,
        (p_ann, b_ann, rf_ann),
    )
    notes = list(core.notes)

    information_ratio = _ratio(p_ann - b_ann, core.tracking_error_annualised)
    if information_ratio is None:
        notes.append("Information ratio is undefined because tracking error is zero.")

    upside, up_note = _capture(data.portfolio, data.benchmark, upside=True)
    downside, down_note = _capture(data.portfolio, data.benchmark, upside=False)
    notes.extend(note for note in (up_note, down_note) if note is not None)

    hits = sum(1 for p, b in zip(data.portfolio, data.benchmark, strict=True) if p > b)

    return BenchmarkComparison(
        start_date=data.dates[0],
        end_date=data.dates[-1],
        observations=n,
        periods_per_year=ppy,
        portfolio_cumulative_return=p_cum,
        benchmark_cumulative_return=b_cum,
        excess_cumulative_return=p_cum - b_cum,
        portfolio_annualised_return=p_ann,
        benchmark_annualised_return=b_ann,
        excess_annualised_return=p_ann - b_ann,
        risk_free_annualised_return=rf_ann,
        beta=core.beta,
        alpha_annualised=core.alpha_annualised,
        correlation=core.correlation,
        r_squared=core.r_squared,
        tracking_error_annualised=core.tracking_error_annualised,
        information_ratio=information_ratio,
        upside_capture=upside,
        downside_capture=downside,
        hit_rate_pct=Decimal(hits) / Decimal(n) * HUNDRED,
        outperforming_periods=hits,
        notes=tuple(notes),
    )


def compare_against_benchmark(
    portfolio_series: ReturnSeries,
    benchmark_series: ReturnSeries,
    risk_free_series: ReturnSeries | None = None,
    *,
    risk_free_annual: object = None,
    periods_per_year: int = DEFAULT_PERIODS_PER_YEAR,
) -> BenchmarkComparison:
    """Compare a portfolio return series with one benchmark.

    risk_free_series is a dated series of per-period risk-free returns;
    risk_free_annual is a constant annual rate. Pass at most one. With
    neither, the risk-free rate is zero.
    """
    with localcontext() as ctx:
        ctx.prec = PRECISION
        data = _align(
            portfolio_series,
            benchmark_series,
            risk_free_series,
            risk_free_annual,
            periods_per_year,
        )
        return _compare_aligned(data)


# ---------------------------------------------------------------------------
# 2. Rolling window analytics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RollingBenchmarkPoint(_Serialisable):
    window_start: date
    window_end: date
    observations: int
    beta: Decimal | None
    alpha_annualised: Decimal | None
    tracking_error_annualised: Decimal
    correlation: Decimal | None
    notes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RollingBenchmarkStats(_Serialisable):
    window: int
    periods_per_year: int
    observations: int
    points: tuple[RollingBenchmarkPoint, ...]


def compute_rolling_benchmark_stats(
    portfolio_series: ReturnSeries,
    benchmark_series: ReturnSeries,
    window: int,
    risk_free_series: ReturnSeries | None = None,
    *,
    risk_free_annual: object = None,
    periods_per_year: int = DEFAULT_PERIODS_PER_YEAR,
) -> RollingBenchmarkStats:
    """Rolling beta, annualised alpha, tracking error and correlation.

    Each point covers window consecutive aligned observations and is labelled
    by the window's first and last dates. window must be at least 2 and no
    larger than the number of aligned observations. Within a window,
    annualised alpha uses returns annualised over that window; a constant
    annual risk-free rate is used as given.
    """
    size = _int(window, "window", minimum=2)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        data = _align(
            portfolio_series,
            benchmark_series,
            risk_free_series,
            risk_free_annual,
            periods_per_year,
        )
        if size > data.n:
            raise BenchmarkInputError(
                f"window ({size}) exceeds the {data.n} aligned observations"
            )
        points: list[RollingBenchmarkPoint] = []
        for start in range(0, data.n - size + 1):
            stop = start + size
            p = data.portfolio[start:stop]
            b = data.benchmark[start:stop]
            f = data.risk_free[start:stop]
            inputs: tuple[Decimal, Decimal, Decimal] | None = None
            if data.risk_free_annual is not None:
                inputs = (
                    _annualise(_compound(p), size, data.periods_per_year),
                    _annualise(_compound(b), size, data.periods_per_year),
                    data.risk_free_annual,
                )
            core = _core_stats(p, b, f, data.periods_per_year, inputs)
            points.append(
                RollingBenchmarkPoint(
                    window_start=data.dates[start],
                    window_end=data.dates[stop - 1],
                    observations=size,
                    beta=core.beta,
                    alpha_annualised=core.alpha_annualised,
                    tracking_error_annualised=core.tracking_error_annualised,
                    correlation=core.correlation,
                    notes=core.notes,
                )
            )
        return RollingBenchmarkStats(
            window=size,
            periods_per_year=data.periods_per_year,
            observations=data.n,
            points=tuple(points),
        )


# ---------------------------------------------------------------------------
# 3. Active share and multi-benchmark comparison
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActiveShareHolding(_Serialisable):
    holding: str
    portfolio_weight: Decimal
    benchmark_weight: Decimal
    difference: Decimal


@dataclass(frozen=True)
class ActiveShareResult(_Serialisable):
    active_share: Decimal
    active_share_pct: Decimal
    holdings: tuple[ActiveShareHolding, ...]
    portfolio_weight_sum: Decimal
    benchmark_weight_sum: Decimal


def _weights(weights: object, name: str) -> dict[str, Decimal]:
    if not isinstance(weights, Mapping):
        raise BenchmarkInputError(f"{name} must be a mapping of holding to weight")
    out: dict[str, Decimal] = {}
    for key, value in cast(Mapping[object, object], weights).items():
        if not isinstance(key, str) or not key.strip():
            raise BenchmarkInputError(f"{name} keys must be non-empty strings")
        holding = key.strip()
        if holding in out:
            raise BenchmarkInputError(f"{name} has duplicate holding {holding!r}")
        weight = _decimal(value, f"{name}[{holding}]")
        if weight < ZERO:
            raise BenchmarkInputError(f"{name}[{holding}] must be non-negative")
        out[holding] = weight
    if not out:
        raise BenchmarkInputError(f"{name} must contain at least one holding")
    return out


def compute_active_share(
    portfolio_weights: Mapping[str, object],
    benchmark_weights: Mapping[str, object],
    *,
    tolerance: object = DEFAULT_WEIGHT_TOLERANCE,
) -> ActiveShareResult:
    """Active share: 0.5 * sum(|w_p - w_b|) over the union of holdings.

    Weights are fractions (0.25 means 25%). Each side must sum to 1 within
    tolerance. Holdings absent from one side are treated as weight zero.
    The result lies in [0, 1] for non-negative weights that sum to 1.
    """
    tol = _decimal(tolerance, "tolerance")
    if tol < ZERO:
        raise BenchmarkInputError("tolerance must be non-negative")
    with localcontext() as ctx:
        ctx.prec = PRECISION
        p = _weights(portfolio_weights, "portfolio_weights")
        b = _weights(benchmark_weights, "benchmark_weights")
        p_sum = sum(p.values(), ZERO)
        b_sum = sum(b.values(), ZERO)
        for name, total in (
            ("portfolio_weights", p_sum),
            ("benchmark_weights", b_sum),
        ):
            if abs(total - ONE) > tol:
                raise BenchmarkInputError(
                    f"{name} must sum to 1 within {tol}; got {total}"
                )
        rows: list[ActiveShareHolding] = []
        total_abs = ZERO
        for holding in sorted(set(p) | set(b)):
            pw = p.get(holding, ZERO)
            bw = b.get(holding, ZERO)
            total_abs += abs(pw - bw)
            rows.append(ActiveShareHolding(holding, pw, bw, pw - bw))
        share = total_abs / 2
        share = max(ZERO, min(ONE, share))
        return ActiveShareResult(
            active_share=share,
            active_share_pct=share * HUNDRED,
            holdings=tuple(rows),
            portfolio_weight_sum=p_sum,
            benchmark_weight_sum=b_sum,
        )


@dataclass(frozen=True)
class BenchmarkScorecardRow(_Serialisable):
    rank: int
    benchmark: str
    comparison: BenchmarkComparison


@dataclass(frozen=True)
class MultiBenchmarkScorecard(_Serialisable):
    benchmarks: int
    ranked_by: str
    rows: tuple[BenchmarkScorecardRow, ...]


def compare_multi_benchmark(
    portfolio_series: ReturnSeries,
    benchmarks_by_name: Mapping[str, ReturnSeries],
    risk_free_series: ReturnSeries | None = None,
    *,
    risk_free_annual: object = None,
    periods_per_year: int = DEFAULT_PERIODS_PER_YEAR,
) -> MultiBenchmarkScorecard:
    """Score the portfolio against several named benchmarks.

    Rows are ranked by information ratio, highest first. Benchmarks whose
    information ratio is undefined are placed last, ordered by name. Each
    benchmark is aligned with the portfolio (and risk-free series)
    independently.
    """
    if not isinstance(benchmarks_by_name, Mapping):
        raise BenchmarkInputError(
            "benchmarks_by_name must be a mapping of name to series"
        )
    if not benchmarks_by_name:
        raise BenchmarkInputError(
            "benchmarks_by_name must contain at least one benchmark"
        )
    with localcontext() as ctx:
        ctx.prec = PRECISION
        results: list[tuple[str, BenchmarkComparison]] = []
        for name, series in benchmarks_by_name.items():
            if not isinstance(name, str) or not name.strip():
                raise BenchmarkInputError("benchmark names must be non-empty strings")
            data = _align(
                portfolio_series,
                series,
                risk_free_series,
                risk_free_annual,
                periods_per_year,
                benchmark_name=f"benchmarks_by_name[{name}]",
            )
            results.append((name, _compare_aligned(data)))

        def sort_key(
            item: tuple[str, BenchmarkComparison],
        ) -> tuple[int, Decimal, str]:
            ir = item[1].information_ratio
            if ir is None:
                return (1, ZERO, item[0])
            return (0, -ir, item[0])

        ordered = sorted(results, key=sort_key)
        rows = tuple(
            BenchmarkScorecardRow(rank=i + 1, benchmark=name, comparison=cmp)
            for i, (name, cmp) in enumerate(ordered)
        )
        return MultiBenchmarkScorecard(
            benchmarks=len(rows),
            ranked_by="information_ratio",
            rows=rows,
        )


# ---------------------------------------------------------------------------
# 4. Multi-factor exposure
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FactorExposure(_Serialisable):
    factor: str
    beta: Decimal


@dataclass(frozen=True)
class FactorExposureResult(_Serialisable):
    start_date: date
    end_date: date
    observations: int
    periods_per_year: int
    alpha_per_period: Decimal | None
    alpha_annualised: Decimal | None
    exposures: tuple[FactorExposure, ...]
    r_squared: Decimal | None
    adjusted_r_squared: Decimal | None
    residual_volatility_annualised: Decimal | None
    notes: tuple[str, ...] = field(default_factory=tuple)


def _solve(matrix: list[list[Decimal]], rhs: list[Decimal]) -> list[Decimal] | None:
    """Solve a square linear system by Gaussian elimination with partial pivoting."""
    n = len(rhs)
    # Decimal division rounds, so an exactly singular system can leave a tiny
    # residual pivot instead of zero. Treat pivots negligible relative to the
    # matrix scale as zero.
    scale = max((abs(v) for row in matrix for v in row), default=ZERO)
    threshold = scale * Decimal("1e-30")
    aug = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) <= threshold:
            return None
        aug[col], aug[pivot] = aug[pivot], aug[col]
        for r in range(col + 1, n):
            factor = aug[r][col] / aug[col][col]
            if factor != ZERO:
                for c in range(col, n + 1):
                    aug[r][c] -= factor * aug[col][c]
    solution = [ZERO] * n
    for row in range(n - 1, -1, -1):
        total = aug[row][n] - sum(
            (aug[row][c] * solution[c] for c in range(row + 1, n)), ZERO
        )
        solution[row] = total / aug[row][row]
    return solution


def estimate_factor_exposures(
    portfolio_series: ReturnSeries,
    factors_by_name: Mapping[str, ReturnSeries],
    risk_free_series: ReturnSeries | None = None,
    *,
    risk_free_annual: object = None,
    periods_per_year: int = DEFAULT_PERIODS_PER_YEAR,
) -> FactorExposureResult:
    """Ordinary least squares factor exposures of portfolio excess returns.

    Regresses R_p - R_f on a constant and each factor's excess return
    F_k - R_f over the dates common to all series. Reports each factor beta,
    the per-period and annualised intercept (alpha), R-squared, adjusted
    R-squared and annualised residual volatility. Each factor series is
    treated as a return series, so the risk-free rate is subtracted from it.
    For a long-short factor that is already an excess return, pass a zero
    risk-free rate.
    """
    if not isinstance(factors_by_name, Mapping):
        raise BenchmarkInputError("factors_by_name must be a mapping of name to series")
    if not factors_by_name:
        raise BenchmarkInputError("factors_by_name must contain at least one factor")
    ppy = _int(periods_per_year, "periods_per_year", minimum=1, maximum=10_000)
    with localcontext() as ctx:
        ctx.prec = PRECISION
        portfolio = _series(portfolio_series, "portfolio_series")
        factors: dict[str, dict[date, Decimal]] = {}
        for name, series in factors_by_name.items():
            if not isinstance(name, str) or not name.strip():
                raise BenchmarkInputError("factor names must be non-empty strings")
            factors[name] = _series(series, f"factors_by_name[{name}]")
        rf_map, _rf_annual, rf_period = _risk_free_inputs(
            risk_free_series, risk_free_annual, ppy
        )
        common = set(portfolio)
        for series_map in factors.values():
            common &= set(series_map)
        if rf_map is not None:
            common &= set(rf_map)
        dates = tuple(sorted(common))
        names = tuple(factors)
        k = len(names)
        if len(dates) < k + 2:
            raise BenchmarkInputError(
                f"at least {k + 2} overlapping observations are required for "
                f"{k} factor(s) plus an intercept; found {len(dates)}"
            )
        rf = [rf_map[d] if rf_map is not None else rf_period for d in dates]
        y = [portfolio[d] - f for d, f in zip(dates, rf, strict=True)]
        x = [
            [factors[name][d] - f for d, f in zip(dates, rf, strict=True)]
            for name in names
        ]
        n = len(dates)
        cols: list[list[Decimal]] = [[ONE] * n] + x
        size = k + 1
        xtx = [
            [
                sum((cols[i][t] * cols[j][t] for t in range(n)), ZERO)
                for j in range(size)
            ]
            for i in range(size)
        ]
        xty = [sum((cols[i][t] * y[t] for t in range(n)), ZERO) for i in range(size)]
        coef = _solve(xtx, xty)
        if coef is None:
            return FactorExposureResult(
                start_date=dates[0],
                end_date=dates[-1],
                observations=n,
                periods_per_year=ppy,
                alpha_per_period=None,
                alpha_annualised=None,
                exposures=(),
                r_squared=None,
                adjusted_r_squared=None,
                residual_volatility_annualised=None,
                notes=(
                    "Factor exposures are undefined because the factor returns "
                    "are collinear or constant.",
                ),
            )
        fitted = [
            sum((coef[i] * cols[i][t] for i in range(size)), ZERO) for t in range(n)
        ]
        residuals = [y[t] - fitted[t] for t in range(n)]
        y_mean = _mean(y)
        ss_tot = sum(((v - y_mean) ** 2 for v in y), ZERO)
        ss_res = sum((e * e for e in residuals), ZERO)
        notes: list[str] = []
        r_squared: Decimal | None
        adjusted: Decimal | None
        if ss_tot == ZERO:
            r_squared = None
            adjusted = None
            notes.append(
                "R-squared is undefined because the portfolio excess return "
                "has zero variance."
            )
        else:
            r_squared = ONE - ss_res / ss_tot
            adjusted = ONE - (ONE - r_squared) * Decimal(n - 1) / Decimal(n - size)
        resid_vol = _sqrt(ss_res / Decimal(n - size)) * _sqrt(Decimal(ppy))
        alpha = coef[0]
        alpha_ann = (ONE + alpha) ** ppy - ONE if alpha > -ONE else -ONE
        return FactorExposureResult(
            start_date=dates[0],
            end_date=dates[-1],
            observations=n,
            periods_per_year=ppy,
            alpha_per_period=alpha,
            alpha_annualised=alpha_ann,
            exposures=tuple(
                FactorExposure(name, coef[i + 1]) for i, name in enumerate(names)
            ),
            r_squared=r_squared,
            adjusted_r_squared=adjusted,
            residual_volatility_annualised=resid_vol,
            notes=tuple(notes),
        )
