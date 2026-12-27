"""Synthetic tests for the mortgage overpayment vs investing comparator."""

import dataclasses
import unittest
from decimal import Decimal as D
from typing import Any, cast

from alpholio.mortgage_overpay_vs_invest import (
    InvestmentOption,
    MonthlyMortgageRow,
    MortgageComparisonError,
    MortgageTerms,
    OverpayVsInvestComparison,
    SensitivityPoint,
    compare_overpay_vs_invest,
    monthly_repayment,
    run_sensitivity_grid,
    simulate_mortgage,
)


def terms(**kw: Any) -> MortgageTerms:
    base: dict[str, Any] = dict(
        principal_gbp=D("300000"),
        term_months=300,
        initial_rate_pct=D("4.5"),
        fixed_months=60,
        revert_rate_pct=D("6.5"),
    )
    base.update(kw)
    return MortgageTerms(**base)


def bad(value: object) -> Any:
    """Pass deliberately invalid runtime inputs past static type checks."""
    return cast(Any, value)


class RepaymentTests(unittest.TestCase):
    def test_known_payment(self):
        self.assertEqual(monthly_repayment(D("300000"), D("4.5"), 300), D("1667.50"))
        self.assertEqual(monthly_repayment(D("200000"), D("5"), 300), D("1169.18"))

    def test_zero_rate(self):
        self.assertEqual(monthly_repayment(D("120000"), D("0"), 240), D("500.00"))

    def test_rejects_float_and_bool(self):
        with self.assertRaises(TypeError):
            monthly_repayment(bad(300000.0), D("4.5"), 300)
        with self.assertRaises(TypeError):
            monthly_repayment(D("300000"), bad(4.5), 300)
        with self.assertRaises(TypeError):
            monthly_repayment(D("300000"), D("4.5"), bad(True))
        with self.assertRaises(TypeError):
            monthly_repayment(bad(True), D("4.5"), 300)


class TermsValidationTests(unittest.TestCase):
    def test_defaults(self):
        t = terms()
        self.assertEqual(t.annual_erc_free_pct, D("10"))
        self.assertEqual(t.erc_penalty_pct, D("3"))
        self.assertEqual(t.mode, "reduce_term")
        inv = InvestmentOption("isa", D("7"))
        self.assertEqual(inv.annual_fee_pct, D("0.15"))
        self.assertEqual(inv.dividend_yield_pct, D("2.0"))
        self.assertEqual(inv.dividend_tax_rate_pct, D("33.75"))
        self.assertEqual(inv.cgt_rate_pct, D("24"))
        self.assertEqual(inv.sipp_relief_rate_pct, D("45"))
        self.assertEqual(inv.sipp_exit_effective_tax_pct, D("30"))

    def test_int_inputs_converted(self):
        t = terms(principal_gbp=300000, initial_rate_pct=4)
        self.assertEqual(t.principal_gbp, D(300000))
        self.assertIsInstance(t.initial_rate_pct, D)

    def test_float_and_bool_rejected(self):
        for field in (
            "principal_gbp",
            "initial_rate_pct",
            "revert_rate_pct",
            "annual_erc_free_pct",
            "erc_penalty_pct",
        ):
            with self.assertRaises(TypeError, msg=field):
                terms(**{field: 1.5})
            with self.assertRaises(TypeError, msg=field):
                terms(**{field: True})
        for field in ("term_months", "fixed_months"):
            with self.assertRaises(TypeError, msg=field):
                terms(**{field: True})
        for field in (
            "expected_annual_return_pct",
            "annual_fee_pct",
            "dividend_yield_pct",
            "dividend_tax_rate_pct",
            "cgt_rate_pct",
            "sipp_relief_rate_pct",
            "sipp_exit_effective_tax_pct",
        ):
            with self.assertRaises(TypeError, msg=field):
                InvestmentOption(
                    **{"wrapper": "isa", "expected_annual_return_pct": D(5), field: 2.5}
                )
            with self.assertRaises(TypeError, msg=field):
                InvestmentOption(
                    **{
                        "wrapper": "isa",
                        "expected_annual_return_pct": D(5),
                        field: False,
                    }
                )

    def test_invalid_values(self):
        with self.assertRaises(MortgageComparisonError):
            terms(principal_gbp=D("0"))
        with self.assertRaises(MortgageComparisonError):
            terms(term_months=0)
        with self.assertRaises(MortgageComparisonError):
            terms(initial_rate_pct=D("-1"))
        with self.assertRaises(MortgageComparisonError):
            terms(mode="reduce_both")
        with self.assertRaises(MortgageComparisonError):
            InvestmentOption(bad("pension"), D("5"))
        with self.assertRaises(MortgageComparisonError):
            InvestmentOption("isa", D("-100"))
        with self.assertRaises(MortgageComparisonError):
            InvestmentOption("sipp", D("5"), sipp_relief_rate_pct=D("100"))

    def test_frozen(self):
        t = terms()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(t, "term_months", 12)
        row = simulate_mortgage(t, horizon_months=1)[0]
        self.assertIsInstance(row, MonthlyMortgageRow)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(row, "month", 2)


class SimulationTests(unittest.TestCase):
    def test_baseline_clears_at_term(self):
        rows = simulate_mortgage(terms())
        self.assertEqual(len(rows), 300)
        self.assertEqual(rows[-1].closing_balance_gbp, D("0"))
        self.assertEqual(rows[0].scheduled_payment_gbp, D("1667.50"))
        self.assertEqual(rows[0].interest_gbp, D("1125.00"))

    def test_row_identity(self):
        rows = simulate_mortgage(terms(), monthly_overpayment_gbp=D("400"))
        for prev, row in zip(rows, rows[1:]):
            self.assertEqual(row.opening_balance_gbp, prev.closing_balance_gbp)
        for row in rows:
            self.assertEqual(
                row.closing_balance_gbp,
                row.opening_balance_gbp - row.principal_paid_gbp,
            )
            self.assertEqual(
                row.principal_paid_gbp + row.interest_gbp,
                row.scheduled_payment_gbp + row.overpayment_gbp,
            )

    def test_fixed_to_revert_step(self):
        rows = simulate_mortgage(terms())
        self.assertEqual(rows[59].interest_rate_pct, D("4.5"))
        self.assertEqual(rows[60].interest_rate_pct, D("6.5"))
        self.assertEqual(rows[59].scheduled_payment_gbp, D("1667.50"))
        self.assertGreater(rows[60].scheduled_payment_gbp, D("1667.50"))
        self.assertEqual(rows[60].scheduled_payment_gbp, rows[61].scheduled_payment_gbp)

    def test_zero_fixed_period_uses_revert(self):
        rows = simulate_mortgage(terms(fixed_months=0), horizon_months=2)
        self.assertEqual(rows[0].interest_rate_pct, D("6.5"))

    def test_reduce_term_shortens_term_across_revert(self):
        rows = simulate_mortgage(terms(), monthly_overpayment_gbp=D("300"))
        self.assertLess(len(rows), 300)
        self.assertEqual(rows[-1].closing_balance_gbp, D("0"))
        lump = simulate_mortgage(
            terms(), lump_sum_overpayment_gbp=D("50000"), cap_at_erc_free=False
        )
        self.assertLess(len(lump), 300)

    def test_reduce_payment_lowers_payment_and_keeps_term(self):
        rows = simulate_mortgage(
            terms(mode="reduce_payment"), monthly_overpayment_gbp=D("300")
        )
        base = simulate_mortgage(terms())
        self.assertEqual(len(rows), 300)
        self.assertLess(rows[1].scheduled_payment_gbp, rows[0].scheduled_payment_gbp)
        self.assertLess(rows[30].scheduled_payment_gbp, base[30].scheduled_payment_gbp)
        self.assertEqual(rows[-1].closing_balance_gbp, D("0"))

    def test_erc_cap_limits_lump_sum(self):
        rows = simulate_mortgage(terms(), lump_sum_overpayment_gbp=D("50000"))
        self.assertEqual(rows[0].overpayment_gbp, D("30000.00"))
        self.assertEqual(rows[0].erc_fee_gbp, D("0"))

    def test_erc_penalty_when_not_capped(self):
        rows = simulate_mortgage(
            terms(), lump_sum_overpayment_gbp=D("50000"), cap_at_erc_free=False
        )
        self.assertEqual(rows[0].overpayment_gbp, D("50000"))
        self.assertEqual(rows[0].erc_fee_gbp, D("600.00"))

    def test_allowance_resets_each_mortgage_year(self):
        rows = simulate_mortgage(terms(), monthly_overpayment_gbp=D("5000"))
        year_one = sum(r.overpayment_gbp for r in rows[:12])
        self.assertEqual(year_one, D("30000.00"))
        self.assertEqual(rows[11].overpayment_gbp, D("0"))
        self.assertEqual(rows[12].overpayment_gbp, D("5000"))
        allowance_two = rows[12].opening_balance_gbp * D("0.10")
        year_two = sum(r.overpayment_gbp for r in rows[12:24])
        self.assertLessEqual(year_two, allowance_two + D("0.01"))
        self.assertGreater(year_two, allowance_two - D("5000"))

    def test_horizon_limits_rows(self):
        rows = simulate_mortgage(terms(), horizon_months=24)
        self.assertEqual(len(rows), 24)
        self.assertGreater(rows[-1].closing_balance_gbp, D("0"))

    def test_overpayment_never_exceeds_balance(self):
        rows = simulate_mortgage(
            terms(principal_gbp=D("10000"), term_months=24, fixed_months=24),
            lump_sum_overpayment_gbp=D("50000"),
            cap_at_erc_free=False,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].closing_balance_gbp, D("0"))
        self.assertEqual(
            rows[0].overpayment_gbp,
            rows[0].opening_balance_gbp
            - (rows[0].scheduled_payment_gbp - rows[0].interest_gbp),
        )

    def test_invalid_arguments(self):
        with self.assertRaises(TypeError):
            simulate_mortgage(terms(), monthly_overpayment_gbp=bad(100.0))
        with self.assertRaises(TypeError):
            simulate_mortgage(terms(), cap_at_erc_free=bad(1))
        with self.assertRaises(MortgageComparisonError):
            simulate_mortgage(terms(), lump_sum_overpayment_gbp=D("-1"))
        with self.assertRaises(MortgageComparisonError):
            simulate_mortgage(terms(), horizon_months=0)
        with self.assertRaises(TypeError):
            simulate_mortgage(bad("terms"))


class ComparisonTests(unittest.TestCase):
    def test_isa_total_return_does_not_depend_on_dividend_split(self):
        for yield_pct in (0, 2, 5):
            option = InvestmentOption("isa", 5, annual_fee_pct=0, dividend_yield_pct=yield_pct)
            result = compare_overpay_vs_invest(
                terms(), option, lump_sum_gbp=10000, horizon_months=13
            )
            self.assertEqual(result.invest_gross_value_gbp, D("10500.00"))

    def compare(
        self, wrapper: str = "isa", ret: str = "7", **kw: Any
    ) -> OverpayVsInvestComparison:
        args: dict[str, Any] = dict(monthly_surplus_gbp=D("500"))
        args.update(kw)
        return compare_overpay_vs_invest(
            terms(), InvestmentOption(bad(wrapper), D(ret)), **args
        )

    def test_result_fields(self):
        c = self.compare()
        self.assertIsInstance(c, OverpayVsInvestComparison)
        self.assertEqual(c.horizon_months, 300)
        self.assertEqual(c.total_surplus_deployed_gbp, D("150000"))
        self.assertEqual(
            c.interest_saved_gbp,
            c.baseline_total_interest_gbp - c.overpay_total_interest_gbp,
        )
        self.assertGreater(c.interest_saved_gbp, D("0"))
        self.assertGreater(c.months_saved, 0)
        self.assertEqual(
            c.advantage_invest_over_overpay_gbp,
            c.invest_net_position_gbp - c.overpay_net_position_gbp,
        )
        self.assertIn(c.winner, ("invest", "overpay", "tie"))
        for name in (
            "baseline_total_interest_gbp",
            "overpay_net_position_gbp",
            "invest_after_tax_value_gbp",
            "advantage_invest_over_overpay_gbp",
        ):
            self.assertIsInstance(getattr(c, name), D)

    def test_high_return_favours_investing_low_favours_overpaying(self):
        high = self.compare(ret="12")
        low = self.compare(ret="1")
        self.assertEqual(high.winner, "invest")
        self.assertGreater(high.advantage_invest_over_overpay_gbp, D("0"))
        self.assertEqual(low.winner, "overpay")
        self.assertLess(low.advantage_invest_over_overpay_gbp, D("0"))

    def test_gia_tax_reduces_value(self):
        isa = self.compare("isa")
        gia = self.compare("gia")
        self.assertEqual(isa.invest_gross_value_gbp, isa.invest_after_tax_value_gbp)
        self.assertLess(gia.invest_after_tax_value_gbp, gia.invest_gross_value_gbp)
        self.assertLess(
            gia.advantage_invest_over_overpay_gbp,
            isa.advantage_invest_over_overpay_gbp,
        )

    def test_sipp_relief_grosses_up(self):
        isa = self.compare("isa")
        sipp = self.compare("sipp")
        ratio = sipp.invest_gross_value_gbp / isa.invest_gross_value_gbp
        self.assertAlmostEqual(ratio, D(1) / D("0.55"), places=3)
        self.assertAlmostEqual(
            sipp.invest_after_tax_value_gbp / sipp.invest_gross_value_gbp,
            D("0.70"),
            places=3,
        )

    def test_freed_payments_after_early_payoff_are_invested(self):
        c = self.compare(monthly_surplus_gbp=D("2000"))
        # Mortgage cleared early; the overpay side keeps accumulating the
        # freed contractual payments, so its net position exceeds the
        # interest saved alone.
        self.assertGreater(c.months_saved, 0)
        self.assertGreater(c.overpay_net_position_gbp, c.interest_saved_gbp)

    def test_horizon_before_term_subtracts_outstanding_debt(self):
        c = self.compare(
            horizon_months=60, monthly_surplus_gbp=D("0"), lump_sum_gbp=D("20000")
        )
        self.assertEqual(c.horizon_months, 60)
        self.assertEqual(c.total_surplus_deployed_gbp, D("20000"))
        self.assertLess(c.invest_net_position_gbp, D("0"))
        self.assertLess(c.overpay_net_position_gbp, D("0"))
        self.assertGreater(
            c.overpay_net_position_gbp, c.invest_net_position_gbp - D("100000")
        )

    def test_erc_fees_reported(self):
        capped = self.compare(
            monthly_surplus_gbp=D("0"), lump_sum_gbp=D("50000"), horizon_months=60
        )
        uncapped = self.compare(
            monthly_surplus_gbp=D("0"),
            lump_sum_gbp=D("50000"),
            horizon_months=60,
            cap_at_erc_free=False,
        )
        self.assertEqual(capped.erc_fees_paid_gbp, D("0.00"))
        self.assertEqual(uncapped.erc_fees_paid_gbp, D("600.00"))

    def test_breakeven_is_where_advantage_is_zero(self):
        for wrapper in ("isa", "gia", "sipp"):
            c = self.compare(wrapper)
            be = c.breakeven_gross_return_pct
            assert be is not None
            at = self.compare(wrapper, ret=str(be))
            self.assertLess(abs(at.advantage_invest_over_overpay_gbp), D("50"))
            below = self.compare(wrapper, ret=str(be - D("0.5")))
            above = self.compare(wrapper, ret=str(be + D("0.5")))
            self.assertEqual(below.winner, "overpay")
            self.assertEqual(above.winner, "invest")

    def test_no_surplus_is_tie_without_breakeven(self):
        c = self.compare(monthly_surplus_gbp=D("0"))
        self.assertEqual(c.winner, "tie")
        self.assertEqual(c.advantage_invest_over_overpay_gbp, D("0.00"))
        self.assertIsNone(c.breakeven_gross_return_pct)
        self.assertEqual(c.months_saved, 0)

    def test_reduce_payment_mode(self):
        c = compare_overpay_vs_invest(
            terms(mode="reduce_payment"),
            InvestmentOption("isa", D("7")),
            monthly_surplus_gbp=D("500"),
        )
        self.assertEqual(c.months_saved, 0)
        self.assertGreater(c.interest_saved_gbp, D("0"))
        # Reduced contractual payments are invested on the overpay path.
        self.assertGreater(c.overpay_net_position_gbp, D("0"))

    def test_invalid_arguments(self):
        with self.assertRaises(TypeError):
            self.compare(monthly_surplus_gbp=bad(500.0))
        with self.assertRaises(TypeError):
            self.compare(lump_sum_gbp=bad(False))
        with self.assertRaises(TypeError):
            compare_overpay_vs_invest(terms(), bad("isa"))
        with self.assertRaises(MortgageComparisonError):
            self.compare(monthly_surplus_gbp=D("-5"))


class SensitivityTests(unittest.TestCase):
    def test_grid_order_and_values(self):
        grid = run_sensitivity_grid(
            terms(),
            InvestmentOption("isa", D("7")),
            return_rates_pct=[D("3"), D("7")],
            mortgage_rates_pct=[D("2"), D("6")],
            monthly_surplus_gbp=D("500"),
        )
        self.assertEqual(len(grid), 4)
        self.assertTrue(all(isinstance(p, SensitivityPoint) for p in grid))
        self.assertEqual(
            [(p.expected_return_pct, p.mortgage_rate_pct) for p in grid],
            [(D("3"), D("2")), (D("3"), D("6")), (D("7"), D("2")), (D("7"), D("6"))],
        )
        direct = compare_overpay_vs_invest(
            terms(initial_rate_pct=D("6"), revert_rate_pct=D("6")),
            InvestmentOption("isa", D("3")),
            monthly_surplus_gbp=D("500"),
        )
        self.assertEqual(
            grid[1].advantage_invest_over_overpay_gbp,
            direct.advantage_invest_over_overpay_gbp,
        )
        self.assertEqual(grid[1].winner, direct.winner)
        # Higher mortgage rates make overpaying relatively better.
        self.assertLess(
            grid[1].advantage_invest_over_overpay_gbp,
            grid[0].advantage_invest_over_overpay_gbp,
        )

    def test_grid_validation(self):
        with self.assertRaises(TypeError):
            run_sensitivity_grid(
                terms(),
                InvestmentOption("isa", D("7")),
                return_rates_pct=bad([3.0]),
                mortgage_rates_pct=[D("2")],
            )
        with self.assertRaises(TypeError):
            run_sensitivity_grid(
                terms(),
                InvestmentOption("isa", D("7")),
                return_rates_pct=bad("57"),
                mortgage_rates_pct=[D("2")],
            )
        empty = run_sensitivity_grid(
            terms(),
            InvestmentOption("isa", D("7")),
            return_rates_pct=[],
            mortgage_rates_pct=[D("2")],
        )
        self.assertEqual(empty, ())


if __name__ == "__main__":
    unittest.main()
