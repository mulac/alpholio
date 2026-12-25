"""Cash-flow backtesting against historical prices."""

from alpholio.backtest.engine import BacktestResult, run
from alpholio.backtest.metrics import max_drawdown, twr, xirr

__all__ = ["BacktestResult", "run", "max_drawdown", "twr", "xirr"]
