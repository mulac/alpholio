"""Cash-flow backtesting against historical prices."""

from alpholio.backtest.engine import BacktestResult, compare_strategies, run
from alpholio.backtest.metrics import max_drawdown, twr, xirr

__all__ = ["BacktestResult", "compare_strategies", "run", "max_drawdown", "twr", "xirr"]
