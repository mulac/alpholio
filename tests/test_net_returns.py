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

    def test_target_weights_and_costs_do_not_depend_on_ticker_order(self):
        quotes = {"A": prices(100, 120), "B": prices(100, 80)}
        for weights in ({"A": 1, "B": 1}, {"B": 1, "A": 1}):
            book = simulate(
                [flow(1, 101), flow(2, -10)], quotes, Strategy(weights, cost_bps=100)
            )
            first, last = book["series"]
            self.assertEqual(first["holdings"], {"A": "0.5", "B": "0.5"})
            # Opening holdings are now worth 60 and 40. Equalising requires
            # 20 of net turnover, hence a 20p fee regardless of the withdrawal.
            self.assertEqual(D(last["nav"]), D("89.8"))
            self.assertEqual(D(book["metrics"]["trading_cost_gbp"]), D("1.20"))
            self.assertEqual(D(book["metrics"]["market_gain_gbp"]), D(0))

    def test_reconciliation_across_all_rebalance_policies(self):
        for policy in ("monthly", "never", "on_flow"):
            book = simulate(
                [flow(1, 101), flow(2, -10), flow(3, 25)],
                {"A": prices(100, 110, 113), "B": prices(80, 80, 83)},
                Strategy({"A": 1, "B": 2}, rebalance=policy, cost_bps=50),
            )
            m = book["metrics"]
            self.assertAlmostEqual(
                D(m["terminal_value"]),
                D(116) + D(m["market_gain_gbp"]) - D(m["trading_cost_gbp"]),
                places=12,
            )

    def test_entry_cost_is_present_in_the_first_year_and_drawdown(self):
        from alpholio.backtest.yearly import calendar_year_return, drawdown_stats
        from alpholio.backtest.risk import compute_risk_metrics

        book = simulate(
            [flow(1, 101)],
            {"A": prices(100, 100, 100)},
            Strategy({"A": 1}, cost_bps=100),
        )
        series = book["series"]
        expected = D(100) / 101 - 1
        self.assertAlmostEqual(
            D(calendar_year_return(series, 2026)["nominal"]), expected
        )
        self.assertAlmostEqual(D(drawdown_stats(series)["max_drawdown"]), expected)
        self.assertAlmostEqual(D(book["metrics"]["max_drawdown"]), expected)
        self.assertLess(D(compute_risk_metrics(series)["cagr"]), 0)

    def test_real_drawdown_ignores_withdrawal(self):
        from alpholio.backtest.engine import apply_real_terms

        book = simulate(
            [flow(1, 100), flow(2, -90)], {"A": prices(100, 100)}, Strategy({"A": 1})
        )
        _, metrics = apply_real_terms(
            book["series"], book["metrics"], book["investor"], "0"
        )
        self.assertEqual(metrics["real_max_drawdown"], "0")
        self.assertEqual(metrics["real_profit"], "0")

    def test_each_contribution_has_its_own_purchasing_power_date(self):
        from alpholio.backtest.engine import apply_real_terms

        end = date(2027, 1, 1)
        investor = [(day(1), -100), (end, -110), (end, 210)]
        _, metrics = apply_real_terms(
            [], {"terminal_value": "210"}, investor, "0.10", as_of=end
        )
        self.assertEqual(metrics["real_net_contributions"], "200")
        self.assertAlmostEqual(D(metrics["real_profit"]), D(210) / D("1.1") - 200)
