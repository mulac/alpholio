import unittest
from datetime import date
from decimal import Decimal as D
from alpholio.backtest.engine import Strategy, simulate
from alpholio.backtest.metrics import xirr


def day(i):
    return date(2026, 1, i)


def flow(i, amount):
    return dict(
        day=day(i),
        amount=D(amount),
        flow_type="deposit" if amount > 0 else "withdrawal",
    )


def prices(*levels):
    return dict(
        currency="GBP",
        kind="total_return",
        closes={day(i): D(v) for i, v in enumerate(levels, 1)},
    )


class NetReturnTests(unittest.TestCase):
    def test_single_day_xirr_is_undefined(self):
        self.assertIsNone(xirr([(day(1), -100), (day(1), 100)]))

    def test_withdrawal_can_sell_to_cover_costs(self):
        book = simulate(
            [flow(1, 101), flow(2, -50)],
            {"A": prices(100, 100)},
            Strategy({"A": 1}, cost_bps=100),
        )
        self.assertEqual(
            D(book["metrics"]["terminal_value"]).quantize(D(".01")), D("49.49")
        )

    def test_return_index_does_not_repeat_last_return_after_exit(self):
        book = simulate(
            [flow(1, 100), flow(2, -110), flow(4, 100)],
            {"A": prices(100, 110, 110, 110)},
            Strategy({"A": 1}),
        )
        self.assertEqual(D(book["series"][-1]["index"]), 1 + D(book["metrics"]["twr"]))

    def test_zero_market_move_with_costs_has_negative_return(self):
        book = simulate(
            [flow(1, 101)],
            {"A": prices(100, 100, 100)},
            Strategy({"A": 1}, cost_bps=100),
        )
        self.assertLess(D(book["metrics"]["twr"]), 0)

    def test_full_net_liquidation_and_cost(self):
        book = simulate(
            [flow(1, 101), flow(2, -99)],
            {"A": prices(100, 100)},
            Strategy({"A": 1}, cost_bps=100),
        )
        self.assertEqual(book["metrics"]["terminal_value"], "0")
        self.assertAlmostEqual(float(book["metrics"]["twr"]), 99 / 101 - 1)
        with self.assertRaisesRegex(ValueError, "withdrawal"):
            simulate(
                [flow(1, 101), flow(2, -100)],
                {"A": prices(100, 100)},
                Strategy({"A": 1}, cost_bps=100),
            )

    def test_historical_income_and_fees_do_not_fund_hypothetical_book(self):
        from alpholio.backtest.engine import extract_flows

        rows = [
            dict(flow_type=k, amount_base=None)
            for k in ("buy", "sell", "fee", "interest", "dividend")
        ]
        self.assertEqual(extract_flows(rows), [])
