"""The replay owns the inflation assumption, including the opening unit."""

import unittest
from datetime import date

from alpholio.backtest.engine import compare_strategies
from alpholio.backtest.prices import load_fixture
from alpholio.backtest.yearly import yearly_analytics
from alpholio.macro import load_macro
from alpholio.sample import build_sample_db


class InflationParityTests(unittest.TestCase):
    def test_yearly_uses_comparison_inflation_with_entry_cost(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        macro = load_macro()
        for cpi in (0, "0.10", None):
            with self.subTest(cpi=cpi):
                compared = compare_strategies(
                    db, load_fixture(), as_of=date(2026, 1, 2), cost_bps=100,
                    macro=macro, cpi=cpi,
                )
                report = yearly_analytics(compared, snapshot=macro)
                self.assertEqual(report["inflation_index"], "CPIH" if cpi is None else "fixed")
                self.assertEqual("inflation_as_of" in report, cpi is None)
                for book, annual in zip(compared["strategies"], report["strategies"], strict=True):
                    self.assertEqual(book["metrics"]["real_max_drawdown"], annual["max_drawdown_real"])
                    if cpi == 0:
                        for row in annual["calendar_returns"]:
                            self.assertEqual(row["real"], row["nominal"])
                        for point in annual["underwater"]:
                            self.assertEqual(point["drawdown"], point["real_drawdown"])
