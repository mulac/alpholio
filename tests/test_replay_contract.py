import unittest
from datetime import date
from decimal import Decimal as D

from alpholio.backtest.engine import Strategy, simulate, extract_flows
from alpholio.backtest.prices import PriceError, load_prices


def flow(day, value, kind="deposit"):
    return dict(day=date(2026, 1, day), amount=D(value), flow_type=kind)


class ReplayContract(unittest.TestCase):
    def setUp(self):
        self.prices = {"A": dict(currency="GBP", kind="total_return",
                                 closes={date(2026, 1, i): D(100) for i in (2, 5, 6)})}

    def replay(self, *items, **kwargs):
        return simulate(list(items), self.prices, Strategy({"A": 1}, **kwargs))

    def test_weekend_is_invested_once_on_monday(self):
        result = self.replay(flow(2, 100), flow(3, 20), flow(4, 30), flow(5, 10))
        self.assertEqual([D(r["nav"]) for r in result["series"]], [100, 160, 160])
        self.assertEqual(D(result["metrics"]["twr"]), 0)

    def test_unpriced_tail_fails(self):
        with self.assertRaises(PriceError):
            self.replay(flow(2, 100), flow(7, 1))

    def test_costs_reduce_performance_and_sales_cover_fees(self):
        result = self.replay(flow(2, 101), flow(5, -50, "withdrawal"), cost_bps=100)
        self.assertAlmostEqual(float(result["metrics"]["terminal_value"]), 100 - 50 / .99)
        self.assertLess(D(result["metrics"]["twr"]), 0)

    def test_production_requires_prices(self):
        with self.assertRaises(PriceError):
            load_prices(symbols=["VWRL"])

    def test_irrelevant_fx_and_historical_income_do_not_fund_strategy(self):
        self.assertEqual(extract_flows([dict(amount_base=None, flow_type=k)
                                        for k in ("buy", "dividend", "fee", "interest")]), [])

    def test_transfer_requires_reconciliation(self):
        with self.assertRaisesRegex(ValueError, "transfer"):
            extract_flows([dict(flow_type="transfer", amount_base="10")])

    def test_explicit_price_metadata(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as root:
            path = Path(root) / "rates.csv"
            for kind in ("", "price", "total_return"):
                path.write_text(f"date,symbol,currency,close,kind\n2026-01-02,A,GBP,10,{kind}\n")
                if kind == "total_return":
                    self.assertIn("A", load_prices(symbols=["A"], csv_path=path))
                else:
                    with self.assertRaises(PriceError):
                        load_prices(symbols=["A"], csv_path=path)
