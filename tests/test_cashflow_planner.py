"""Synthetic tests for the UK multi-goal household cashflow planner."""

import json
import unittest
from decimal import Decimal as D

from alpholio.cashflow_planner import (
    CashflowInputError,
    LumpSumEvent,
    RecurringStream,
    ReturnAssumptions,
    StartingBalances,
    WaterfallConfig,
    check_goal_feasibility,
    monthly_factor,
    simulate_cashflow_plan,
)

FLAT = ReturnAssumptions(
    annual_inflation=D(0),
    cash_nominal_return=D(0),
    isa_nominal_return=D(0),
    pension_nominal_return=D(0),
    gia_nominal_return=D(0),
)


def close(test, actual, expected, tol=D("0.000001")):
    test.assertLessEqual(abs(actual - D(expected)), tol, f"{actual} != {expected}")


class InputValidationTests(unittest.TestCase):
    def test_float_inputs_rejected(self):
        with self.assertRaises(TypeError):
            StartingBalances(cash_gbp=1.5)
        with self.assertRaises(TypeError):
            RecurringStream("salary", 1000.0, "inflow")
        with self.assertRaises(TypeError):
            LumpSumEvent("car", 3, 5000.5, "outflow")
        with self.assertRaises(TypeError):
            WaterfallConfig(emergency_fund_target_gbp=100.0)
        with self.assertRaises(TypeError):
            ReturnAssumptions(annual_inflation=0.02)
        with self.assertRaises(TypeError):
            monthly_factor(0.02)

    def test_invalid_values_rejected(self):
        with self.assertRaises(CashflowInputError):
            StartingBalances(isa_gbp=D(-1))
        with self.assertRaises(CashflowInputError):
            RecurringStream("x", D(1), "sideways")
        with self.assertRaises(CashflowInputError):
            RecurringStream("x", D(1), "inflow", start_month=5, end_month=2)
        with self.assertRaises(CashflowInputError):
            LumpSumEvent("x", 0, D(1), "outflow")
        with self.assertRaises(CashflowInputError):
            LumpSumEvent("x", 1, D(0), "outflow")
        with self.assertRaises(CashflowInputError):
            LumpSumEvent("x", 1, D(1), "outflow", funding_priority=("cash", "crypto"))
        with self.assertRaises(CashflowInputError):
            ReturnAssumptions(gia_exit_cgt_rate=D(1))
        with self.assertRaises(CashflowInputError):
            simulate_cashflow_plan(StartingBalances(), horizon_months=0)
        with self.assertRaises(CashflowInputError):
            simulate_cashflow_plan(StartingBalances(), start_calendar_month=13)
        with self.assertRaises(CashflowInputError):
            StartingBalances(cash_gbp=True)

    def test_int_and_str_accepted_and_defaults(self):
        b = StartingBalances(cash_gbp=100, isa_gbp="250.50")
        self.assertEqual(b.cash_gbp, D(100))
        self.assertEqual(b.isa_gbp, D("250.50"))
        g = StartingBalances(gia_gbp=D(10))
        self.assertEqual(g.gia_cost_basis_gbp, D(10))
        w = WaterfallConfig()
        self.assertEqual(w.annual_isa_allowance_gbp, D(20000))
        self.assertEqual(w.annual_pension_cap_gbp, D(60000))
        self.assertTrue(w.isa_priority_over_pension)
        self.assertEqual(ReturnAssumptions().gia_exit_cgt_rate, D("0.24"))


class GrowthAndInflationTests(unittest.TestCase):
    def test_monthly_factor_compounds_to_annual(self):
        f = monthly_factor(D("0.05"))
        close(self, f**12, "1.05", D("1e-25"))

    def test_growth_applied_monthly(self):
        r = ReturnAssumptions(
            annual_inflation=D(0),
            cash_nominal_return=D(0),
            isa_nominal_return=D("0.05"),
            pension_nominal_return=D(0),
            gia_nominal_return=D(0),
        )
        res = simulate_cashflow_plan(
            StartingBalances(isa_gbp=D(10000)), returns=r, horizon_months=12
        )
        close(self, res.terminal_net_worth_gbp, "10500")
        close(self, res.terminal_real_net_worth_gbp, "10500")

    def test_real_terminal_net_worth_deflated(self):
        r = ReturnAssumptions(
            annual_inflation=D("0.025"),
            cash_nominal_return=D(0),
            isa_nominal_return=D(0),
            pension_nominal_return=D(0),
            gia_nominal_return=D(0),
        )
        res = simulate_cashflow_plan(
            StartingBalances(cash_gbp=D(1000)), returns=r, horizon_months=24
        )
        close(self, res.terminal_net_worth_gbp, "1000")
        close(self, res.terminal_real_net_worth_gbp, D(1000) / D("1.025") ** 2)

    def test_inflation_indexed_stream_escalates_monthly(self):
        r = ReturnAssumptions(
            annual_inflation=D("0.03"),
            cash_nominal_return=D(0),
            isa_nominal_return=D(0),
            pension_nominal_return=D(0),
            gia_nominal_return=D(0),
        )
        streams = [
            RecurringStream("spend", D(100), "outflow", inflation_indexed=True),
            RecurringStream("fixed", D(100), "outflow", inflation_indexed=False),
        ]
        res = simulate_cashflow_plan(
            StartingBalances(cash_gbp=D(100000)),
            streams,
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(1000000)),
            returns=r,
            horizon_months=13,
        )
        close(self, res.monthly[0].recurring_outflows_gbp, "200")
        close(self, res.monthly[12].recurring_outflows_gbp, D(100) * D("1.03") + D(100))

    def test_indexed_lump_sum(self):
        r = ReturnAssumptions(
            annual_inflation=D("0.04"),
            cash_nominal_return=D(0),
            isa_nominal_return=D(0),
            pension_nominal_return=D(0),
            gia_nominal_return=D(0),
        )
        res = simulate_cashflow_plan(
            StartingBalances(cash_gbp=D(100000)),
            events=[
                LumpSumEvent("wedding", 13, D(10000), "outflow", inflation_indexed=True)
            ],
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(1000000)),
            returns=r,
            horizon_months=13,
        )
        close(self, res.goals[0].required_gbp, "10400")
        self.assertTrue(res.goals[0].funded)


class WaterfallTests(unittest.TestCase):
    def test_emergency_fund_then_isa(self):
        streams = [RecurringStream("save", D(1000), "inflow", inflation_indexed=False)]
        res = simulate_cashflow_plan(
            StartingBalances(cash_gbp=D(2000)),
            streams,
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(5000)),
            returns=FLAT,
            horizon_months=6,
            start_calendar_month=4,
        )
        # Months 1-3 top cash from 2000 to 5000; months 4-6 go to the ISA.
        self.assertEqual(res.monthly[2].cash_gbp, D(5000))
        self.assertEqual(res.monthly[2].isa_gbp, D(0))
        self.assertEqual(res.monthly[5].cash_gbp, D(5000))
        self.assertEqual(res.monthly[5].isa_gbp, D(3000))
        self.assertEqual(res.terminal_net_worth_gbp, D(8000))

    def test_isa_allowance_resets_each_april_tax_year(self):
        streams = [RecurringStream("save", D(5000), "inflow", inflation_indexed=False)]
        res = simulate_cashflow_plan(
            StartingBalances(),
            streams,
            returns=FLAT,
            horizon_months=6,
            start_calendar_month=1,
        )
        months = res.monthly
        self.assertEqual([s.calendar_month for s in months], [1, 2, 3, 4, 5, 6])
        self.assertEqual([s.tax_year for s in months[:4]], ["-1", "-1", "-1", "0/01"])
        # Jan-Mar: 15,000 into ISA. April starts a new tax year allowance.
        self.assertEqual(months[2].isa_gbp, D(15000))
        self.assertEqual(months[3].to_isa_gbp, D(5000))
        self.assertEqual(months[5].isa_gbp, D(30000))
        self.assertEqual(months[5].pension_gbp, D(0))

    def test_allowance_overflow_to_pension_then_gia(self):
        streams = [RecurringStream("save", D(10000), "inflow", inflation_indexed=False)]
        res = simulate_cashflow_plan(
            StartingBalances(),
            streams,
            waterfall=WaterfallConfig(annual_pension_cap_gbp=D(15000)),
            returns=FLAT,
            horizon_months=5,
            start_calendar_month=4,
        )
        last = res.monthly[-1]
        self.assertEqual(last.isa_gbp, D(20000))
        self.assertEqual(last.pension_gbp, D(15000))
        self.assertEqual(last.gia_gbp, D(15000))
        self.assertEqual(last.gia_cost_basis_gbp, D(15000))
        self.assertEqual(last.cash_gbp, D(0))

    def test_pension_priority_over_isa(self):
        streams = [RecurringStream("save", D(1000), "inflow", inflation_indexed=False)]
        res = simulate_cashflow_plan(
            StartingBalances(),
            streams,
            waterfall=WaterfallConfig(
                annual_pension_cap_gbp=D(2500), isa_priority_over_pension=False
            ),
            returns=FLAT,
            horizon_months=4,
            start_calendar_month=4,
        )
        last = res.monthly[-1]
        self.assertEqual(last.pension_gbp, D(2500))
        self.assertEqual(last.isa_gbp, D(1500))

    def test_surplus_sweeps_existing_cash_above_target(self):
        res = simulate_cashflow_plan(
            StartingBalances(cash_gbp=D(30000)),
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(6000)),
            returns=FLAT,
            horizon_months=1,
            start_calendar_month=4,
        )
        m = res.monthly[0]
        self.assertEqual(m.cash_gbp, D(6000))
        self.assertEqual(m.isa_gbp, D(20000))
        self.assertEqual(m.pension_gbp, D(4000))


class DeficitAndGoalTests(unittest.TestCase):
    def test_gia_cgt_gross_up_on_gain_portion(self):
        # GIA 100 with basis 50: full liquidation nets 100 - 0.24*50 = 88.
        res = simulate_cashflow_plan(
            StartingBalances(gia_gbp=D(100), gia_cost_basis_gbp=D(50)),
            events=[LumpSumEvent("bill", 1, D(44), "outflow")],
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(1000000)),
            returns=FLAT,
            horizon_months=1,
        )
        m = res.monthly[0]
        close(self, m.gia_gbp, "50")
        close(self, m.gia_cost_basis_gbp, "25")
        close(self, m.cgt_paid_gbp, "6")
        self.assertTrue(res.goals[0].funded)
        close(self, res.terminal_net_worth_gbp, "50")

    def test_gia_loss_has_no_cgt(self):
        res = simulate_cashflow_plan(
            StartingBalances(gia_gbp=D(80), gia_cost_basis_gbp=D(100)),
            events=[LumpSumEvent("bill", 1, D(30), "outflow")],
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(1000000)),
            returns=FLAT,
            horizon_months=1,
        )
        self.assertEqual(res.monthly[0].cgt_paid_gbp, D(0))
        self.assertEqual(res.monthly[0].gia_gbp, D(50))

    def test_priority_cash_gia_isa_and_shortfall(self):
        res = simulate_cashflow_plan(
            StartingBalances(cash_gbp=D(1000), isa_gbp=D(500), gia_gbp=D(2000)),
            events=[LumpSumEvent("deposit", 1, D(4000), "outflow")],
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(1000000)),
            returns=FLAT,
            horizon_months=2,
        )
        g = res.goals[0]
        self.assertFalse(g.funded)
        self.assertEqual(g.funded_gbp, D(3500))
        self.assertEqual(g.shortfall_gbp, D(500))
        self.assertEqual(res.first_shortfall_month, 1)
        self.assertEqual(res.total_shortfall_gbp, D(500))
        self.assertFalse(res.all_goals_funded)
        last = res.monthly[0]
        self.assertEqual(
            (last.cash_gbp, last.gia_gbp, last.isa_gbp), (D(0), D(0), D(0))
        )

    def test_custom_priority_uses_isa_before_gia(self):
        res = simulate_cashflow_plan(
            StartingBalances(isa_gbp=D(5000), gia_gbp=D(5000)),
            events=[
                LumpSumEvent(
                    "car", 1, D(3000), "outflow", funding_priority=("isa", "gia")
                )
            ],
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(1000000)),
            returns=FLAT,
            horizon_months=1,
        )
        self.assertEqual(res.monthly[0].isa_gbp, D(2000))
        self.assertEqual(res.monthly[0].gia_gbp, D(5000))

    def test_pension_never_raided_before_access(self):
        events = [
            LumpSumEvent(
                "house",
                2,
                D(5000),
                "outflow",
                funding_priority=("cash", "gia", "isa", "pension"),
            )
        ]
        start = StartingBalances(pension_gbp=D(50000))
        locked = simulate_cashflow_plan(
            start, events=events, returns=FLAT, horizon_months=3
        )
        self.assertEqual(locked.goals[0].shortfall_gbp, D(5000))
        self.assertEqual(locked.monthly[-1].pension_gbp, D(50000))
        opened = simulate_cashflow_plan(
            start,
            events=events,
            returns=FLAT,
            horizon_months=3,
            pension_access_month=2,
        )
        self.assertTrue(opened.goals[0].funded)
        self.assertEqual(opened.monthly[-1].pension_gbp, D(45000))

    def test_recurring_deficit_draws_liquid_buckets(self):
        streams = [
            RecurringStream(
                "pension income", D(500), "inflow", inflation_indexed=False
            ),
            RecurringStream("living", D(1500), "outflow", inflation_indexed=False),
        ]
        res = simulate_cashflow_plan(
            StartingBalances(cash_gbp=D(3000), isa_gbp=D(10000)),
            streams,
            returns=FLAT,
            horizon_months=6,
        )
        # Net deficit 1000/month: cash lasts 3 months, then ISA.
        self.assertEqual(res.monthly[2].cash_gbp, D(0))
        self.assertEqual(res.monthly[5].isa_gbp, D(7000))
        self.assertIsNone(res.first_shortfall_month)
        self.assertIsNotNone(res.emergency_fund_months_min)
        self.assertIsNotNone(res.liquid_runway_months_min)

    def test_multiple_goals_reported_and_beyond_horizon(self):
        events = [
            LumpSumEvent("car", 3, D(2000), "outflow"),
            LumpSumEvent("bonus", 2, D(1000), "inflow"),
            LumpSumEvent("kitchen", 6, D(9000), "outflow"),
            LumpSumEvent("later", 20, D(100), "outflow"),
        ]
        res = simulate_cashflow_plan(
            StartingBalances(cash_gbp=D(5000)),
            events=events,
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(100000)),
            returns=FLAT,
            horizon_months=8,
        )
        by_name = {g.name: g for g in res.goals}
        self.assertEqual(set(by_name), {"car", "kitchen", "later"})
        self.assertTrue(by_name["car"].funded)
        self.assertFalse(by_name["kitchen"].funded)
        self.assertEqual(by_name["kitchen"].shortfall_gbp, D(5000))
        self.assertTrue(by_name["later"].beyond_horizon)
        self.assertEqual(len(res.annual), 1)
        self.assertEqual(res.annual[0].last_month, 8)

    def test_annual_summaries_split_by_plan_year(self):
        streams = [RecurringStream("save", D(100), "inflow", inflation_indexed=False)]
        res = simulate_cashflow_plan(
            StartingBalances(), streams, returns=FLAT, horizon_months=30
        )
        self.assertEqual(len(res.monthly), 30)
        self.assertEqual([a.last_month for a in res.annual], [12, 24, 30])
        self.assertEqual(res.annual[0].inflows_gbp, D(1200))
        self.assertEqual(res.terminal_net_worth_gbp, D(3000))


class SerialisationTests(unittest.TestCase):
    def test_to_dict_is_json_serialisable_with_decimal_strings(self):
        res = simulate_cashflow_plan(
            StartingBalances(cash_gbp=D(1000), gia_gbp=D(500)),
            [RecurringStream("save", D(200), "inflow")],
            [LumpSumEvent("trip", 2, D(300), "outflow")],
            horizon_months=14,
        )
        data = res.to_dict()
        text = json.dumps(data)
        self.assertIn('"terminal_net_worth_gbp"', text)
        self.assertIsInstance(data["terminal_net_worth_gbp"], str)
        self.assertIsInstance(data["monthly"][0]["cash_gbp"], str)
        self.assertIsInstance(data["assumptions"]["returns"]["annual_inflation"], str)
        for obj in (
            StartingBalances(),
            RecurringStream("a", D(1), "inflow"),
            LumpSumEvent("b", 1, D(1), "inflow"),
            WaterfallConfig(),
            ReturnAssumptions(),
        ):
            json.dumps(obj.to_dict())


class FeasibilityTests(unittest.TestCase):
    def test_extra_monthly_savings_exact_with_zero_returns(self):
        goal = LumpSumEvent("deposit", 12, D(12000), "outflow")
        res = check_goal_feasibility(
            StartingBalances(),
            goal=goal,
            returns=FLAT,
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(0)),
        )
        base = res.scenarios["base"]
        self.assertFalse(base.funded)
        self.assertEqual(base.shortfall_gbp, D(12000))
        self.assertEqual(base.extra_monthly_savings_gbp, D(1000))
        self.assertEqual(res.goal_month, 12)
        self.assertFalse(res.feasible_in_all_scenarios)
        json.dumps(res.to_dict())

    def test_extra_savings_rounds_up_to_penny(self):
        goal = LumpSumEvent("deposit", 7, D(1000), "outflow")
        res = check_goal_feasibility(StartingBalances(), goal=goal, returns=FLAT)
        extra = res.scenarios["base"].extra_monthly_savings_gbp
        self.assertEqual(extra, D("142.86"))
        # One penny less is not enough.
        check = simulate_cashflow_plan(
            StartingBalances(),
            [
                RecurringStream(
                    "x", D("142.85"), "inflow", end_month=7, inflation_indexed=False
                )
            ],
            [goal],
            returns=FLAT,
            horizon_months=7,
        )
        self.assertFalse(check.goals[0].funded)

    def test_funded_goal_needs_no_extra_and_scenarios_order(self):
        streams = [RecurringStream("save", D(2000), "inflow")]
        events = [LumpSumEvent("deposit and SDLT", 24, D(30000), "outflow", True)]
        res = check_goal_feasibility(
            StartingBalances(cash_gbp=D(10000)),
            streams,
            events,
            WaterfallConfig(emergency_fund_target_gbp=D(5000)),
            ReturnAssumptions(),
            goal_name="deposit and SDLT",
            start_calendar_month=4,
        )
        self.assertEqual(set(res.scenarios), {"base", "downside", "upside"})
        self.assertTrue(res.scenarios["base"].funded)
        self.assertEqual(res.scenarios["base"].extra_monthly_savings_gbp, D(0))
        self.assertTrue(res.feasible_in_all_scenarios)
        down = res.scenarios["downside"].returns
        self.assertEqual(down.isa_nominal_return, D("0.03"))
        self.assertEqual(down.annual_inflation, D("0.035"))
        up = res.scenarios["upside"].returns
        self.assertEqual(up.isa_nominal_return, D("0.07"))
        self.assertEqual(up.annual_inflation, D("0.015"))

    def test_downside_shortfall_requires_more_saving(self):
        streams = [
            RecurringStream("income", D(3000), "inflow"),
            RecurringStream("spend", D(2200), "outflow"),
        ]
        goal = LumpSumEvent("deposit", 36, D(40000), "outflow", inflation_indexed=True)
        res = check_goal_feasibility(
            StartingBalances(cash_gbp=D(8000), isa_gbp=D(5000)),
            streams,
            goal=goal,
            waterfall=WaterfallConfig(emergency_fund_target_gbp=D(6000)),
            returns=ReturnAssumptions(),
        )
        extras = {k: v.extra_monthly_savings_gbp for k, v in res.scenarios.items()}
        for v in extras.values():
            self.assertIsNotNone(v)
        self.assertGreaterEqual(extras["downside"], extras["base"])
        self.assertGreaterEqual(extras["base"], extras["upside"])
        # Verify the base extra is sufficient and minimal to the penny.
        extra = extras["base"]
        if extra > 0:
            for amount, expect in ((extra, True), (extra - D("0.01"), False)):
                check = simulate_cashflow_plan(
                    StartingBalances(cash_gbp=D(8000), isa_gbp=D(5000)),
                    streams
                    + [
                        RecurringStream(
                            "extra",
                            amount,
                            "inflow",
                            end_month=36,
                            inflation_indexed=False,
                        )
                    ],
                    [goal],
                    WaterfallConfig(emergency_fund_target_gbp=D(6000)),
                    ReturnAssumptions(),
                    36,
                )
                self.assertEqual(check.goals[0].funded, expect)

    def test_goal_selection_errors(self):
        with self.assertRaises(CashflowInputError):
            check_goal_feasibility(StartingBalances())
        events = [
            LumpSumEvent("a", 2, D(1), "outflow"),
            LumpSumEvent("b", 3, D(1), "outflow"),
        ]
        with self.assertRaises(CashflowInputError):
            check_goal_feasibility(StartingBalances(), events=events)
        res = check_goal_feasibility(
            StartingBalances(cash_gbp=D(5)), events=events, goal_name="b"
        )
        self.assertEqual(res.goal_name, "b")
        with self.assertRaises(CashflowInputError):
            check_goal_feasibility(
                StartingBalances(), goal=LumpSumEvent("in", 2, D(1), "inflow")
            )


if __name__ == "__main__":
    unittest.main()
