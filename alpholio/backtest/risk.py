"""Portfolio risk-adjusted performance metrics from a backtest TWR series.

Formulas match portfolio_risk_report.py:
- Daily TWR returns from the strategy unit TWR index (fallback nav).
- Annualised volatility: sample standard deviation (ddof=1) * sqrt(periods/yr).
- Risk-free period return: BoE Bank Rate compounded over calendar days (dt/365).
- Sharpe ratio: annualised mean daily excess return / annualised volatility.
- Sortino ratio: annualised mean daily excess return / annualised downside
  deviation of daily excess returns below Bank Rate (MAR = Bank Rate).
- Calmar ratio: CAGR / |max drawdown|.
"""

from __future__ import annotations

import math
from datetime import date
from decimal import Decimal

from alpholio.database import number
from alpholio.macro import cash_closes, load_macro


def _float(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return float(Decimal(str(value)))


def _round_str(value, places=6):
    if value is None or not math.isfinite(value):
        return None
    return number(Decimal(f"{value:.{places}f}"))


def _is_pure_cash(book):
    weights = (book or {}).get("weights") or {}
    if not weights:
        return False
    keys = {str(k).strip().upper() for k, v in weights.items() if _float(v) and _float(v) > 0}
    return keys in ({"CASH"}, {"BOE_CASH"})


def _extract_index(series):
    points = []
    for point in series or []:
        raw_date = point.get("date")
        raw_val = point.get("index") if point.get("index") not in (None, "") else point.get("nav")
        level = _float(raw_val)
        if not raw_date or level is None or level <= 0 or not math.isfinite(level):
            continue
        points.append((date.fromisoformat(raw_date), level))
    return points


def compute_risk_metrics(series, *, snapshot=None, is_risk_free=False):
    """Compute annualised volatility, Sharpe, Sortino, CAGR and Calmar from a TWR series."""
    points = _extract_index(series)
    if len(points) < 3:
        return dict(
            available=False,
            observations=max(0, len(points) - 1),
            years=None,
            periods_per_year=None,
            cagr=None,
            annualized_volatility=None,
            downside_deviation=None,
            excess_return_annualized=None,
            sharpe=None,
            sortino=None,
            calmar=None,
            is_risk_free=bool(is_risk_free),
        )

    snapshot = snapshot if snapshot is not None else load_macro()
    start_day, start_val = points[0]
    end_day, end_val = points[-1]
    span_days = (end_day - start_day).days
    if span_days <= 0:
        return dict(
            available=False,
            observations=0,
            years=None,
            periods_per_year=None,
            cagr=None,
            annualized_volatility=None,
            downside_deviation=None,
            excess_return_annualized=None,
            sharpe=None,
            sortino=None,
            calmar=None,
            is_risk_free=bool(is_risk_free),
        )

    start_val = float(series[0].get("opening_index", start_val))
    cash = cash_closes([day for day, _ in points], snapshot)
    years = span_days / 365.25
    rets = []
    excess = []
    for i in range(1, len(points)):
        prev_day, prev_val = points[i - 1]
        day, val = points[i]
        ret = val / (start_val if i == 1 else prev_val) - 1.0
        rf = float(cash[day] / cash[prev_day] - 1)
        rets.append(ret)
        excess.append(ret - rf)

    n = len(rets)
    ppy = n / years
    mean_ret = sum(rets) / n
    var_ret = sum((r - mean_ret) ** 2 for r in rets) / (n - 1) if n > 1 else 0.0
    vol = math.sqrt(max(var_ret, 0.0)) * math.sqrt(ppy)

    ex_ann = (sum(excess) / n) * ppy
    downside_sq = sum((min(e, 0.0) ** 2) for e in excess) / n
    downside_dev = math.sqrt(max(downside_sq, 0.0)) * math.sqrt(ppy)

    cagr = (end_val / start_val) ** (1.0 / years) - 1.0

    peak = start_val
    worst_dd = 0.0
    for _, val in points:
        if val > peak:
            peak = val
        dd = (val / peak) - 1.0
        if dd < worst_dd:
            worst_dd = dd

    if is_risk_free:
        sharpe = None
        sortino = None
    else:
        sharpe = (ex_ann / vol) if vol > 1e-12 else None
        sortino = (ex_ann / downside_dev) if downside_dev > 1e-12 else None

    calmar = (cagr / abs(worst_dd)) if abs(worst_dd) > 1e-12 else None

    return dict(
        available=True,
        observations=n,
        years=_round_str(years, 4),
        periods_per_year=_round_str(ppy, 3),
        cagr=_round_str(cagr, 6),
        annualized_volatility=_round_str(vol, 6),
        downside_deviation=_round_str(downside_dev, 6),
        excess_return_annualized=_round_str(ex_ann, 6),
        sharpe=_round_str(sharpe, 4),
        sortino=_round_str(sortino, 4),
        calmar=_round_str(calmar, 4),
        is_risk_free=bool(is_risk_free),
    )


def strategy_risk(book, *, snapshot=None):
    """Compute risk metrics for a single strategy or actual portfolio book."""
    return compute_risk_metrics(
        (book or {}).get("series") or [],
        snapshot=snapshot,
        is_risk_free=_is_pure_cash(book),
    )
