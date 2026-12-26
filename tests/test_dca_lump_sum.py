"""Synthetic tests for the UK lump-sum vs DCA and windfall deployment engine."""

import json
import statistics
import unittest
from dataclasses import FrozenInstanceError
from datetime import date, datetime
from decimal import Decimal as D
from decimal import localcontext
from typing import Any, cast

from alpholio.dca_lump_sum import (
    DebtTarget,
    DeploymentInputError,
    compare_lump_sum_vs_dca,
    next_tax_year_start,
    plan_windfall_deployment,
    rolling_lump_sum_vs_dca,
)

Z = D(0)


def pcts(*values: str) -> list[D]:
    return [D(v) for v in values]


def flat(value: str, n: int) -> list[D]:
    return [D(value)] * n


def close(test: unittest.TestCase, a: D, b: D, places: int = 30) -> None:
    test.assertAlmostEqual(a, b, places=places)


class CompareTests(unittest.TestCase):
    def test_lump_sum_compounds_all_returns(self):
        r = compare_lump_sum_vs_dca(D(1000), pcts("10", "-5", "2"), 3)
        with localcontext() as ctx:
            ctx.prec = 50
            expected = D(1000) * D("1.10") * D("0.95") * D("1.02")
        close(self, r.lump_sum_ending_gbp, expected)
        self.assertEqual(r.horizon_months, 3)
        self.assertEqual(len(r.path), 3)
        self.assertEqual([p.month for p in r.path], [1, 2, 3])

    def test_single_month_dca_matches_lump_sum(self):
        r = compare_lump_sum_vs_dca(D("1234.56"), pcts("3", "1", "-2"), 1)
        self.assertEqual(r.lump_sum_ending_gbp, r.dca_ending_gbp)
        self.assertEqual(r.winner, "tie")
        self.assertEqual(r.lump_sum_advantage_gbp, 0)
        self.assertEqual(r.cash_interest_earned_gbp, 0)

    def test_dca_tranches_and_cash_interest(self):
        # 1200 over 3 months: 400 per month. Flat 0% market, 12% cash yield
        # is not exactly 1% a month; check against the documented formula.
        r = compare_lump_sum_vs_dca(D(1200), flat("0", 4), 3, D(12))
        with localcontext() as ctx:
            ctx.prec = 50
            m = (D("1.12").ln() / 12).exp() - 1
            # Month 0: invest 400, cash 800 earns interest.
            cash = D(800) * (1 + m)
            # Month 1: invest 400, cash earns interest.
            cash = (cash - 400) * (1 + m)
            # Month 2: invest 400; leftover interest stays in cash.
            cash = (cash - 400) * (1 + m)
            # Month 3: nothing left to invest; residual cash keeps compounding.
            cash = cash * (1 + m)
            expected_dca = D(1200) + cash
        close(self, r.monthly_cash_rate_pct, m * 100, places=25)
        close(self, r.dca_ending_gbp, expected_dca, places=25)
        close(self, r.path[3].dca_cash_gbp, cash, places=25)
        self.assertEqual(r.lump_sum_ending_gbp, D(1200))
        self.assertEqual(r.winner, "dca")
        self.assertGreater(r.cash_interest_earned_gbp, 0)
        self.assertEqual(
            [p.dca_contribution_gbp for p in r.path], [D(400), D(400), D(400), D(0)]
        )

    def test_upfront_fraction(self):
        full = compare_lump_sum_vs_dca(D(900), pcts("5", "5", "5"), 3, Z, D(1))
        self.assertEqual(full.lump_sum_ending_gbp, full.dca_ending_gbp)
        half = compare_lump_sum_vs_dca(D(900), flat("0", 3), 3, Z, D("0.5"))
        # 450 upfront + 150 at month 0 => 600 invested immediately; rest 150, 150.
        self.assertEqual(
            [p.dca_contribution_gbp for p in half.path], [D(600), D(150), D(150)]
        )
        self.assertEqual(half.dca_ending_gbp, D(900))

    def test_rising_market_favours_lump_sum(self):
        r = compare_lump_sum_vs_dca(D(12000), flat("1", 12), 6)
        self.assertEqual(r.winner, "lump_sum")
        self.assertGreater(r.lump_sum_advantage_gbp, 0)
        self.assertGreater(r.lump_sum_advantage_pct, 0)
        with localcontext() as ctx:
            ctx.prec = 50
            expected = r.lump_sum_advantage_gbp / r.dca_ending_gbp * 100
        close(self, r.lump_sum_advantage_pct, expected)

    def test_falling_market_favours_dca_and_reduces_drawdown(self):
        r = compare_lump_sum_vs_dca(D(12000), flat("-2", 12), 6)
        self.assertEqual(r.winner, "dca")
        self.assertLess(r.lump_sum_advantage_gbp, 0)
        self.assertGreater(r.lump_sum_max_drawdown_pct, r.dca_max_drawdown_pct)
        self.assertEqual(
            r.drawdown_reduction_pp,
            r.lump_sum_max_drawdown_pct - r.dca_max_drawdown_pct,
        )
        with localcontext() as ctx:
            ctx.prec = 50
            expected_dd = (1 - D("0.98") ** 12) * 100
        close(self, r.lump_sum_max_drawdown_pct, expected_dd, places=25)

    def test_drawdown_from_peak(self):
        r = compare_lump_sum_vs_dca(D(100), pcts("10", "-20", "5"), 1)
        # Peak 110, trough 88 -> 20%.
        close(self, r.lump_sum_max_drawdown_pct, D(20))
        close(self, r.path[1].lump_sum_drawdown_pct, D(20))

    def test_zero_amount(self):
        r = compare_lump_sum_vs_dca(Z, flat("1", 3), 2)
        self.assertEqual(r.lump_sum_ending_gbp, 0)
        self.assertEqual(r.winner, "tie")
        self.assertEqual(r.lump_sum_advantage_pct, 0)

    def test_total_loss(self):
        r = compare_lump_sum_vs_dca(D(100), pcts("-100", "0"), 2)
        self.assertEqual(r.lump_sum_ending_gbp, 0)
        self.assertEqual(r.lump_sum_max_drawdown_pct, D(100))

    def test_results_are_decimal_and_frozen(self):
        r = compare_lump_sum_vs_dca(D(100), flat("1", 3), 2)
        for name in (
            "lump_sum_ending_gbp",
            "dca_ending_gbp",
            "lump_sum_advantage_gbp",
            "lump_sum_advantage_pct",
            "lump_sum_max_drawdown_pct",
            "dca_max_drawdown_pct",
            "drawdown_reduction_pp",
            "cash_interest_earned_gbp",
        ):
            self.assertIsInstance(getattr(r, name), D, name)
        with self.assertRaises(FrozenInstanceError):
            r.winner = "tie"  # type: ignore[misc]

    def test_to_dict_serialises_decimal_as_string(self):
        r = compare_lump_sum_vs_dca(D(100), flat("1", 3), 2)
        d = r.to_dict()
        self.assertIsInstance(d["lump_sum_ending_gbp"], str)
        path = cast(list[dict[str, object]], d["path"])
        self.assertIsInstance(path[0]["dca_total_gbp"], str)
        json.dumps(d)

    def test_float_inputs_raise_type_error(self):
        bad: list[tuple[Any, ...]] = [
            (1000.0, flat("1", 3), 2),
            (D(1000), [1.0, D(1)], 2),
            (D(1000), flat("1", 3), 2, 1.5),
            (D(1000), flat("1", 3), 2, Z, 0.5),
        ]
        for args in bad:
            with self.subTest(args=args), self.assertRaises(TypeError):
                compare_lump_sum_vs_dca(*args)

    def test_invalid_inputs(self):
        cases: list[tuple[Any, ...]] = [
            (D(-1), flat("1", 3), 2),
            (D(1), [], 1),
            (D(1), flat("1", 3), 0),
            (D(1), flat("1", 3), 4),
            (D(1), flat("1", 3), True),
            (D(1), flat("1", 3), 2, D(-101)),
            (D(1), flat("1", 3), 2, Z, D("1.5")),
            (D(1), flat("1", 3), 2, Z, D("-0.1")),
            (D(1), pcts("-100.01", "1"), 1),
            (D(1), [D("NaN")], 1),
            (D("Infinity"), flat("1", 2), 1),
            (D(1), "1,2", 1),
            (True, flat("1", 2), 1),
            (None, flat("1", 2), 1),
            ("abc", flat("1", 2), 1),
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(DeploymentInputError):
                compare_lump_sum_vs_dca(*args)
        self.assertTrue(issubclass(DeploymentInputError, ValueError))


class RollingTests(unittest.TestCase):
    HISTORY = pcts("2", "-3", "1", "4", "-6", "2", "3", "-1", "0.5", "1.5", "-2", "2")

    def test_window_count_and_consistency(self):
        r = rolling_lump_sum_vs_dca(D(1000), self.HISTORY, 6, 3)
        self.assertEqual(r.window_count, len(self.HISTORY) - 6 + 1)
        self.assertEqual(len(r.windows), r.window_count)
        self.assertEqual(
            r.lump_sum_win_count + r.dca_win_count + r.tie_count, r.window_count
        )
        for w in r.windows:
            direct = compare_lump_sum_vs_dca(
                D(1000), self.HISTORY[w.start_index : w.start_index + 6], 3
            )
            self.assertEqual(w.lump_sum_ending_gbp, direct.lump_sum_ending_gbp)
            self.assertEqual(w.winner, direct.winner)
        self.assertEqual(
            r.lump_sum_win_rate_pct + r.dca_win_rate_pct,
            D(r.lump_sum_win_count + r.dca_win_count) / r.window_count * 100,
        )

    def test_percentiles_match_statistics(self):
        r = rolling_lump_sum_vs_dca(D(1000), self.HISTORY, 6, 3)
        adv = [float(w.lump_sum_advantage_pct) for w in r.windows]
        q = statistics.quantiles(adv, n=10, method="inclusive")
        self.assertAlmostEqual(float(r.p10_lump_sum_advantage_pct), q[0], places=9)
        self.assertAlmostEqual(float(r.median_lump_sum_advantage_pct), q[4], places=9)
        self.assertAlmostEqual(float(r.p90_lump_sum_advantage_pct), q[8], places=9)
        self.assertAlmostEqual(
            float(r.median_drawdown_reduction_pp),
            statistics.median(float(w.drawdown_reduction_pp) for w in r.windows),
            places=9,
        )
        close(
            self,
            r.worst_lump_sum_underperformance_pct,
            max(Z, -min(w.lump_sum_advantage_pct for w in r.windows)),
            places=25,
        )
        close(
            self,
            r.worst_dca_underperformance_pct,
            max(Z, max(w.lump_sum_advantage_pct for w in r.windows)),
            places=25,
        )

    def test_all_rising_lump_sum_always_wins(self):
        r = rolling_lump_sum_vs_dca(D(500), flat("1", 10), 4, 2)
        self.assertEqual(r.lump_sum_win_rate_pct, D(100))
        self.assertEqual(r.dca_win_rate_pct, 0)
        self.assertEqual(r.worst_lump_sum_underperformance_pct, 0)
        self.assertGreater(r.worst_dca_underperformance_pct, 0)

    def test_all_falling_dca_always_wins(self):
        r = rolling_lump_sum_vs_dca(D(500), flat("-1", 10), 4, 2)
        self.assertEqual(r.dca_win_rate_pct, D(100))
        self.assertEqual(r.worst_dca_underperformance_pct, 0)
        self.assertGreater(r.worst_lump_sum_underperformance_pct, 0)

    def test_single_window(self):
        r = rolling_lump_sum_vs_dca(D(500), flat("1", 3), 3, 2)
        self.assertEqual(r.window_count, 1)
        self.assertEqual(r.p10_lump_sum_advantage_pct, r.p90_lump_sum_advantage_pct)

    def test_to_dict(self):
        d = rolling_lump_sum_vs_dca(D(500), flat("1", 5), 3, 2).to_dict()
        self.assertIsInstance(d["median_lump_sum_advantage_pct"], str)
        json.dumps(d)

    def test_invalid(self):
        cases: list[tuple[Any, ...]] = [
            (D(1), flat("1", 3), 4, 1),
            (D(1), flat("1", 3), 2, 3),
            (D(1), flat("1", 3), 0, 1),
            (D(1), [], 1, 1),
            (D(-1), flat("1", 3), 2, 1),
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(DeploymentInputError):
                rolling_lump_sum_vs_dca(*args)
        with self.assertRaises(TypeError):
            rolling_lump_sum_vs_dca(cast(D, 1.0), flat("1", 3), 2, 1)
        with self.assertRaises(TypeError):
            rolling_lump_sum_vs_dca(D(1), [cast(D, 0.5), D(1)], 2, 1)


class WindfallTests(unittest.TestCase):
    START = date(2026, 12, 26)

    def destinations(self, plan):
        return [t.destination for t in plan.tranches]

    def assert_balanced(self, plan):
        total = sum((t.amount_gbp for t in plan.tranches), Z)
        self.assertEqual(total, plan.windfall_gbp)
        self.assertEqual(plan.scheduled_total_gbp, plan.windfall_gbp)
        self.assertTrue(plan.balanced_to_penny)

    def test_next_tax_year_start(self):
        self.assertEqual(next_tax_year_start(date(2026, 12, 26)), date(2027, 4, 6))
        self.assertEqual(next_tax_year_start(date(2027, 4, 5)), date(2027, 4, 6))
        self.assertEqual(next_tax_year_start(date(2027, 4, 6)), date(2028, 4, 6))
        self.assertEqual(next_tax_year_start(date(2027, 1, 1)), date(2027, 4, 6))

    def test_full_waterfall_order(self):
        debts = [
            DebtTarget("Card A", D(1000), D("19.9")),
            DebtTarget("Loan B", D(2000), D("7.5")),
            DebtTarget("Cheap loan", D(5000), D("3.0")),
            DebtTarget("Card C", D(500), D("24.9")),
        ]
        plan = plan_windfall_deployment(
            D(60000),
            self.START,
            emergency_fund_gap_gbp=D(3000),
            debts=debts,
            isa_remaining_this_year_gbp=D(8000),
            sipp_remaining_this_year_gbp=D(4000),
            isa_annual_allowance_gbp=D(20000),
            sipp_annual_allowance_gbp=D(10000),
            expected_after_tax_return_pct=D("5.0"),
        )
        self.assertEqual(
            self.destinations(plan),
            [
                "emergency_fund",
                "debt",
                "debt",
                "debt",
                "isa",
                "sipp",
                "isa_next_tax_year",
                "sipp_next_tax_year",
                "gia",
            ],
        )
        self.assertEqual(
            [t.target for t in plan.tranches[1:4]], ["Card C", "Card A", "Loan B"]
        )
        self.assertEqual(plan.emergency_fund_gbp, D(3000))
        self.assertEqual(plan.debt_repayment_gbp, D(3500))
        self.assertEqual(plan.isa_this_year_gbp, D(8000))
        self.assertEqual(plan.sipp_this_year_gbp, D(4000))
        self.assertEqual(plan.isa_next_tax_year_gbp, D(20000))
        self.assertEqual(plan.sipp_next_tax_year_gbp, D(10000))
        self.assertEqual(plan.gia_gbp, D(11500))
        for t in plan.tranches:
            if t.destination in ("isa_next_tax_year", "sipp_next_tax_year"):
                self.assertEqual(t.scheduled_date, date(2027, 4, 6))
            else:
                self.assertEqual(t.scheduled_date, self.START)
        self.assertTrue(plan.reserved_next_tax_year_wrappers)
        self.assert_balanced(plan)

    def test_debt_equal_to_expected_return_is_not_repaid(self):
        plan = plan_windfall_deployment(
            D(1000),
            self.START,
            debts=[DebtTarget("Equal", D(500), D("5.0"))],
            isa_remaining_this_year_gbp=Z,
            reserve_next_tax_year_wrappers=False,
        )
        self.assertEqual(plan.debt_repayment_gbp, 0)
        self.assertEqual(plan.gia_gbp, D(1000))

    def test_partial_allocations_stop_when_exhausted(self):
        plan = plan_windfall_deployment(
            D(2500),
            self.START,
            emergency_fund_gap_gbp=D(1000),
            debts=[DebtTarget("Card", D(5000), D(20))],
        )
        self.assertEqual(plan.emergency_fund_gbp, D(1000))
        self.assertEqual(plan.debt_repayment_gbp, D(1500))
        self.assertEqual(plan.isa_this_year_gbp, 0)
        self.assert_balanced(plan)

    def test_no_reserve(self):
        plan = plan_windfall_deployment(
            D(50000),
            self.START,
            isa_remaining_this_year_gbp=D(20000),
            reserve_next_tax_year_wrappers=False,
        )
        self.assertFalse(plan.reserved_next_tax_year_wrappers)
        self.assertEqual(self.destinations(plan), ["isa", "gia"])
        self.assertEqual(plan.gia_gbp, D(30000))
        self.assert_balanced(plan)

    def test_gia_dca_tranches_penny_exact(self):
        plan = plan_windfall_deployment(
            D("10000.01"),
            date(2026, 1, 31),
            isa_remaining_this_year_gbp=Z,
            reserve_next_tax_year_wrappers=False,
            dca_gia_months=3,
        )
        gia = [t for t in plan.tranches if t.destination == "gia"]
        self.assertEqual(
            [t.amount_gbp for t in gia], [D("3333.33"), D("3333.33"), D("3333.35")]
        )
        self.assertEqual(
            [t.scheduled_date for t in gia],
            [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31)],
        )
        self.assert_balanced(plan)

    def test_zero_windfall(self):
        plan = plan_windfall_deployment(Z, self.START)
        self.assertEqual(plan.tranches, ())
        self.assert_balanced(plan)

    def test_defaults(self):
        plan = plan_windfall_deployment(D(15000), self.START)
        self.assertEqual(self.destinations(plan), ["isa"])
        self.assertEqual(plan.isa_this_year_gbp, D(15000))

    def test_to_dict_dates_iso(self):
        plan = plan_windfall_deployment(D(45000), self.START)
        d = plan.to_dict()
        self.assertEqual(d["start_date"], "2026-12-26")
        self.assertEqual(d["next_tax_year_start"], "2027-04-06")
        self.assertIsInstance(d["windfall_gbp"], str)
        tranches = cast(list[dict[str, object]], d["tranches"])
        self.assertEqual(tranches[1]["destination"], "isa_next_tax_year")
        self.assertEqual(tranches[1]["scheduled_date"], "2027-04-06")
        self.assertEqual(tranches[-1]["destination"], "gia")
        json.dumps(d)
        with self.assertRaises(FrozenInstanceError):
            plan.gia_gbp = Z  # type: ignore[misc]

    def test_float_inputs_raise_type_error(self):
        with self.assertRaises(TypeError):
            plan_windfall_deployment(cast(D, 1000.0), self.START)
        with self.assertRaises(TypeError):
            plan_windfall_deployment(
                D(1), self.START, emergency_fund_gap_gbp=cast(D, 1.0)
            )
        with self.assertRaises(TypeError):
            plan_windfall_deployment(
                D(1), self.START, debts=[DebtTarget("X", cast(D, 1.0), D(9))]
            )

    def test_invalid_inputs(self):
        bad_calls = [
            lambda: plan_windfall_deployment(D(-1), self.START),
            lambda: plan_windfall_deployment(D(1), cast(date, datetime(2026, 1, 1))),
            lambda: plan_windfall_deployment(D(1), cast(date, "2026-01-01")),
            lambda: plan_windfall_deployment(D(1), self.START, dca_gia_months=0),
            lambda: plan_windfall_deployment(
                D(1), self.START, isa_remaining_this_year_gbp=D(-1)
            ),
            lambda: plan_windfall_deployment(
                D(1), self.START, debts=[cast(DebtTarget, ("x", 1))]
            ),
            lambda: plan_windfall_deployment(
                D(1), self.START, debts=[DebtTarget("", D(1), D(9))]
            ),
            lambda: plan_windfall_deployment(
                D(1),
                self.START,
                reserve_next_tax_year_wrappers=cast(bool, 1),
            ),
        ]
        for i, call in enumerate(bad_calls):
            with self.subTest(i=i), self.assertRaises(DeploymentInputError):
                call()


if __name__ == "__main__":
    unittest.main()
