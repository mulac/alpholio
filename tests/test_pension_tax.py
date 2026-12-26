"""Synthetic tests for the UK pension and tax wrapper optimiser."""

import json
import unittest
from decimal import Decimal as D

from alpholio.pension_tax import (
    PensionTaxInputError,
    calculate_pension_allowance,
    calculate_uk_income_tax,
    compare_contribution_methods,
    compare_tax_wrappers,
    optimize_pa_taper_contribution,
    personal_allowance,
    tapered_annual_allowance,
)


def tax(income, year="2026/27", region="rUK", **kw):
    return calculate_uk_income_tax(D(str(income)), year, region, **kw)


class InputValidationTests(unittest.TestCase):
    def test_float_inputs_rejected(self):
        with self.assertRaises(PensionTaxInputError):
            calculate_uk_income_tax(50000.0)
        with self.assertRaises(PensionTaxInputError):
            calculate_pension_allowance(D(1), 2.5)
        with self.assertRaises(PensionTaxInputError):
            compare_tax_wrappers(D(1000), D(50000), 10, 0.05)
        with self.assertRaises(PensionTaxInputError):
            optimize_pa_taper_contribution(120000.0)

    def test_bool_negative_and_non_finite_rejected(self):
        for bad in (True, None, D(-1), D("NaN"), D("Infinity"), "abc", [1]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                calculate_uk_income_tax(bad)

    def test_int_and_str_accepted(self):
        self.assertEqual(tax(60000).income_tax_gbp, D("11432.00"))
        self.assertEqual(calculate_uk_income_tax("60000").income_tax_gbp, D("11432.00"))
        self.assertEqual(calculate_uk_income_tax(60000).income_tax_gbp, D("11432.00"))

    def test_unknown_year_region_and_method(self):
        with self.assertRaises(PensionTaxInputError):
            tax(50000, "2024/25")
        with self.assertRaises(PensionTaxInputError):
            tax(50000, region="france")
        with self.assertRaises(PensionTaxInputError):
            optimize_pa_taper_contribution(D(120000), method="cash")

    def test_region_aliases(self):
        self.assertEqual(tax(50000, region="England").region, "rUK")
        self.assertEqual(tax(50000, region="Scotland").region, "scotland")


class IncomeTaxTests(unittest.TestCase):
    def test_ruk_worked_examples(self):
        self.assertEqual(tax(12570).income_tax_gbp, D("0.00"))
        self.assertEqual(tax(30000).income_tax_gbp, D("3486.00"))
        self.assertEqual(tax(50270).income_tax_gbp, D("7540.00"))
        self.assertEqual(tax(60000).income_tax_gbp, D("11432.00"))
        self.assertEqual(tax(125140).income_tax_gbp, D("42516.00"))
        self.assertEqual(tax(150000).income_tax_gbp, D("53703.00"))

    def test_personal_allowance_taper(self):
        self.assertEqual(personal_allowance(D(100000)), D(12570))
        self.assertEqual(personal_allowance(D(110000)), D(7570))
        self.assertEqual(personal_allowance(D(125140)), D(0))
        self.assertEqual(personal_allowance(D(200000)), D(0))
        result = tax(110000)
        self.assertEqual(result.personal_allowance_gbp, D(7570))
        self.assertEqual(result.taxable_income_gbp, D(102430))
        self.assertEqual(result.income_tax_gbp, D("33432.00"))

    def test_ruk_band_breakdown(self):
        result = tax(150000)
        bands = [(s.band, s.taxable_gbp, s.tax_gbp) for s in result.band_breakdown]
        self.assertEqual(
            bands,
            [
                ("basic", D(37700), D("7540.00")),
                ("higher", D(87440), D("34976.00")),
                ("additional", D(24860), D("11187.00")),
            ],
        )

    def test_nic(self):
        self.assertEqual(tax(30000).employee_nic_gbp, D("1394.40"))
        self.assertEqual(tax(50270).employee_nic_gbp, D("3016.00"))
        self.assertEqual(tax(60000).employee_nic_gbp, D("3210.60"))
        self.assertEqual(tax(4000).employer_nic_gbp, D("0.00"))
        self.assertEqual(tax(50270).employer_nic_gbp, D("6790.50"))
        self.assertEqual(tax(60000).employer_nic_gbp, D("8250.00"))

    def test_take_home_and_effective_rate(self):
        result = tax(50270)
        self.assertEqual(result.net_take_home_gbp, D("39714.00"))
        self.assertEqual(result.total_deductions_gbp, D("10556.00"))
        self.assertEqual(result.effective_tax_rate, D("0.209986"))
        self.assertIsNone(tax(0).effective_tax_rate)

    def test_ruk_marginal_rates(self):
        self.assertEqual(tax(30000).marginal_combined_rate, D("0.280000"))
        self.assertEqual(tax(60000).marginal_combined_rate, D("0.420000"))
        self.assertEqual(tax(110000).marginal_income_tax_rate, D("0.600000"))
        self.assertEqual(tax(110000).marginal_combined_rate, D("0.620000"))
        self.assertEqual(tax(150000).marginal_combined_rate, D("0.470000"))

    def test_scotland_2025_26(self):
        self.assertEqual(tax(20000, "2025/26", "scotland").income_tax_gbp, D("1457.73"))
        self.assertEqual(tax(50000, "2025/26", "scotland").income_tax_gbp, D("9013.80"))
        self.assertEqual(
            tax(110000, "2025/26", "scotland").income_tax_gbp, D("37513.80")
        )
        self.assertEqual(
            tax(130000, "2025/26", "scotland").income_tax_gbp, D("50066.10")
        )

    def test_scotland_2026_27(self):
        self.assertEqual(tax(20000, "2026/27", "scotland").income_tax_gbp, D("1446.33"))
        self.assertEqual(tax(30000, "2026/27", "scotland").income_tax_gbp, D("3451.07"))
        self.assertEqual(tax(50000, "2026/27", "scotland").income_tax_gbp, D("8982.05"))
        self.assertEqual(
            tax(80000, "2026/27", "scotland").income_tax_gbp, D("21732.05")
        )
        self.assertEqual(
            tax(130000, "2026/27", "scotland").income_tax_gbp, D("50034.35")
        )

    def test_scotland_bands_and_marginal(self):
        result = tax(50000, "2025/26", "scotland")
        self.assertEqual(
            [s.band for s in result.band_breakdown],
            ["starter", "basic", "intermediate", "higher"],
        )
        self.assertEqual(
            tax(30000, region="scotland").marginal_income_tax_rate, D("0.21")
        )
        self.assertEqual(
            tax(110000, region="scotland").marginal_income_tax_rate, D("0.675000")
        )
        self.assertEqual(
            tax(110000, region="scotland").marginal_combined_rate, D("0.695000")
        )
        self.assertEqual(
            tax(130000, region="scotland").marginal_income_tax_rate, D("0.48")
        )

    def test_scotland_nic_matches_ruk(self):
        self.assertEqual(
            tax(60000, region="scotland").employee_nic_gbp,
            tax(60000).employee_nic_gbp,
        )

    def test_relief_at_source_extends_basic_band(self):
        result = tax(60000, relief_at_source_gross=D(5000))
        # ANI 55,000; basic band 37,700 + 5,000 = 42,700 at 20%.
        taxable = D(60000) - D(12570)
        expected = D(42700) * D("0.2") + (taxable - D(42700)) * D("0.4")
        self.assertEqual(result.income_tax_gbp, expected)
        self.assertEqual(result.adjusted_net_income_gbp, D(55000))

    def test_to_dict_is_json_serialisable(self):
        payload = tax(110000).to_dict()
        text = json.dumps(payload)
        self.assertIn('"income_tax_gbp": "33432.00"', text)
        self.assertIsInstance(payload["band_breakdown"], list)


class ContributionMethodTests(unittest.TestCase):
    def setUp(self):
        self.result = compare_contribution_methods(
            D(110000), D(10000), employer_nic_pass_through=D("0.5")
        )
        self.by_method = {m.method: m for m in self.result.methods}

    def test_salary_sacrifice_in_taper_zone(self):
        sac = self.by_method["salary_sacrifice"]
        self.assertEqual(sac.income_tax_saving_gbp, D("6000.00"))
        self.assertEqual(sac.employee_nic_saving_gbp, D("200.00"))
        self.assertEqual(sac.employer_nic_saving_gbp, D("1500.00"))
        self.assertEqual(sac.employer_nic_passed_through_gbp, D("750.00"))
        self.assertEqual(sac.pension_pot_added_gbp, D("10750.00"))
        self.assertEqual(sac.net_cost_gbp, D("3800.00"))

    def test_relief_at_source_and_net_pay(self):
        ras = self.by_method["relief_at_source"]
        net_pay = self.by_method["net_pay"]
        self.assertEqual(ras.employee_net_payment_gbp, D("8000.00"))
        self.assertEqual(ras.income_tax_saving_gbp, D("4000.00"))
        self.assertEqual(ras.net_cost_gbp, D("4000.00"))
        self.assertEqual(ras.effective_relief_rate, D("0.600000"))
        self.assertEqual(net_pay.net_cost_gbp, D("4000.00"))
        self.assertEqual(net_pay.employee_nic_saving_gbp, D(0))
        self.assertEqual(self.result.best_method, "salary_sacrifice")

    def test_basic_rate_relief_at_source(self):
        result = compare_contribution_methods(D(30000), D(1000))
        ras = {m.method: m for m in result.methods}["relief_at_source"]
        self.assertEqual(ras.income_tax_saving_gbp, D("0.00"))
        self.assertEqual(ras.net_cost_gbp, D("800.00"))

    def test_contribution_cannot_exceed_income(self):
        with self.assertRaises(PensionTaxInputError):
            compare_contribution_methods(D(1000), D(2000))

    def test_json(self):
        json.dumps(self.result.to_dict())


class PensionAllowanceTests(unittest.TestCase):
    def test_standard_allowance(self):
        result = calculate_pension_allowance(D(80000), D(90000), D(20000))
        self.assertEqual(result.annual_allowance_gbp, D(60000))
        self.assertFalse(result.tapered)
        self.assertEqual(result.unused_current_year_gbp, D(40000))

    def test_taper(self):
        self.assertEqual(tapered_annual_allowance(D(210000), D(300000))[0], D(40000))
        self.assertEqual(tapered_annual_allowance(D(250000), D(360000))[0], D(10000))
        self.assertEqual(tapered_annual_allowance(D(400000), D(500000))[0], D(10000))
        # Both conditions are required.
        self.assertEqual(tapered_annual_allowance(D(200000), D(300000))[0], D(60000))
        self.assertEqual(tapered_annual_allowance(D(210000), D(260000))[0], D(60000))
        # Reduction rounded down to the pound.
        self.assertEqual(tapered_annual_allowance(D(210000), D(260003))[0], D(59999))

    def test_carry_forward_oldest_first(self):
        result = calculate_pension_allowance(
            D(100000),
            D(120000),
            D(90000),
            prior_years=[
                ("2023/24", D(10000)),
                {"tax_year": "2024/25", "unused_allowance": "15000"},
                ("2025/26", D(20000)),
            ],
        )
        used = [y.used_gbp for y in result.carry_forward_years]
        self.assertEqual(used, [D(10000), D(15000), D(5000)])
        self.assertEqual(result.current_year_used_gbp, D(60000))
        self.assertEqual(result.excess_over_allowance_gbp, D(0))
        self.assertEqual(result.total_available_allowance_gbp, D(105000))

    def test_carry_forward_requires_membership(self):
        result = calculate_pension_allowance(
            D(210000),
            D(300000),
            D(80000),
            prior_years=[
                ("2023/24", "10000"),
                ("2024/25", "15000", False),
                ("2025/26", "5000"),
            ],
            relevant_uk_earnings=D(90000),
        )
        self.assertEqual(result.annual_allowance_gbp, D(40000))
        self.assertEqual(result.carry_forward_available_gbp, D(15000))
        self.assertEqual(result.excess_over_allowance_gbp, D(25000))
        self.assertEqual(result.tax_relieved_personal_limit_gbp, D(90000))
        json.dumps(result.to_dict())

    def test_minimum_earnings_limit(self):
        result = calculate_pension_allowance(D(0), D(0), relevant_uk_earnings=D(0))
        self.assertEqual(result.tax_relieved_personal_limit_gbp, D(3600))

    def test_too_many_prior_years(self):
        with self.assertRaises(PensionTaxInputError):
            calculate_pension_allowance(
                D(1), D(1), prior_years=[("a", 1), ("b", 1), ("c", 1), ("d", 1)]
            )


class TaperTrapTests(unittest.TestCase):
    def test_salary_sacrifice_from_120k(self):
        result = optimize_pa_taper_contribution(D(120000))
        self.assertEqual(result.gross_contribution_needed_gbp, D(20000))
        self.assertTrue(result.in_taper_zone)
        assert result.contribution is not None
        self.assertEqual(result.contribution.net_cost_gbp, D("7600.00"))
        self.assertEqual(result.contribution.effective_relief_rate, D("0.620000"))
        self.assertEqual(result.income_tax_before_gbp, D("39432.00"))
        self.assertEqual(result.income_tax_after_gbp, D("27432.00"))

    def test_relief_at_source(self):
        result = optimize_pa_taper_contribution(D(110000), method="relief_at_source")
        self.assertEqual(result.gross_contribution_needed_gbp, D(10000))
        assert result.contribution is not None
        self.assertEqual(result.contribution.net_cost_gbp, D("4000.00"))
        self.assertEqual(result.income_tax_after_gbp, D("29432.00"))

    def test_scotland_net_pay(self):
        result = optimize_pa_taper_contribution(
            D(110000), "2026/27", "scotland", method="net_pay"
        )
        assert result.contribution is not None
        self.assertEqual(result.marginal_income_tax_rate_before, D("0.675000"))
        # 10,000 gross at 67.5% relief: net cost 3,250.
        self.assertEqual(result.contribution.net_cost_gbp, D("3250.00"))

    def test_below_threshold(self):
        result = optimize_pa_taper_contribution(D(90000))
        self.assertEqual(result.gross_contribution_needed_gbp, D(0))
        self.assertIsNone(result.contribution)
        self.assertFalse(result.in_taper_zone)

    def test_above_taper_end(self):
        result = optimize_pa_taper_contribution(D(140000))
        self.assertEqual(result.gross_contribution_needed_gbp, D(40000))
        self.assertFalse(result.in_taper_zone)
        json.dumps(result.to_dict())


class WrapperComparisonTests(unittest.TestCase):
    def test_higher_rate_salary_sacrifice(self):
        result = compare_tax_wrappers(
            D(10000),
            D(80000),
            20,
            D("0.05"),
            dividend_yield=D("0.02"),
            employer_nic_pass_through=D(1),
        )
        by = {w.wrapper: w for w in result.wrappers}
        self.assertEqual(by["ISA"].initial_investment_gbp, D("5800.00"))
        self.assertEqual(by["SIPP"].initial_investment_gbp, D("11500.00"))
        self.assertEqual(by["SIPP"].net_out_of_pocket_gbp, D("5800.00"))
        self.assertEqual(by["SIPP"].gross_terminal_gbp, D("30512.92"))
        self.assertEqual(by["SIPP"].details["tax_free_lump_sum_gbp"], D("7628.23"))
        self.assertEqual(by["SIPP"].terminal_net_gbp, D("25935.98"))
        self.assertEqual(by["ISA"].terminal_net_gbp, D("15389.13"))
        self.assertEqual(by["GIA"].terminal_net_gbp, D("13807.74"))
        self.assertEqual(result.ranking, ("SIPP", "ISA", "GIA"))
        self.assertEqual(result.recommended, "SIPP")
        self.assertEqual([w.rank for w in result.wrappers], [1, 2, 3])

    def test_gia_dividend_drag_applies_above_allowance(self):
        result = compare_tax_wrappers(
            D(30000), D(90000), 10, D("0.06"), dividend_yield=D("0.03")
        )
        gia = {w.wrapper: w for w in result.wrappers}["GIA"]
        isa = {w.wrapper: w for w in result.wrappers}["ISA"]
        self.assertGreater(D(str(gia.details["dividend_tax_paid_gbp"])), D(0))
        self.assertLess(gia.gross_terminal_gbp, isa.gross_terminal_gbp)
        self.assertEqual(gia.details["cgt_rate"], D("0.24"))

    def test_lump_sum_allowance_cap(self):
        result = compare_tax_wrappers(
            D(60000),
            D(150000),
            50,
            D("0.07"),
            retirement_marginal_rate=D("0.40"),
        )
        sipp = {w.wrapper: w for w in result.wrappers}["SIPP"]
        self.assertGreater(sipp.gross_terminal_gbp * D("0.25"), D(268275))
        self.assertEqual(sipp.details["tax_free_lump_sum_gbp"], D(268275))
        expected_tax = ((sipp.gross_terminal_gbp - D(268275)) * D("0.40")).quantize(
            D("0.01")
        )
        self.assertEqual(sipp.tax_on_exit_gbp, expected_tax)

    def test_relief_at_source_and_retirement_income(self):
        result = compare_tax_wrappers(
            D(10000),
            D(60000),
            10,
            D("0.04"),
            sipp_method="relief_at_source",
            retirement_income=D(30000),
        )
        sipp = {w.wrapper: w for w in result.wrappers}["SIPP"]
        self.assertEqual(sipp.initial_investment_gbp, D(10000))
        self.assertEqual(sipp.details["retirement_marginal_rate"], D("0.200000"))
        json.dumps(result.to_dict())

    def test_zero_years_and_validation(self):
        result = compare_tax_wrappers(D(1000), D(30000), 0, D("0.05"))
        isa = {w.wrapper: w for w in result.wrappers}["ISA"]
        self.assertEqual(isa.terminal_net_gbp, isa.initial_investment_gbp)
        with self.assertRaises(PensionTaxInputError):
            compare_tax_wrappers(D(0), D(30000), 1, D("0.05"))
        with self.assertRaises(PensionTaxInputError):
            compare_tax_wrappers(D(1000), D(30000), 1.5, D("0.05"))
        with self.assertRaises(PensionTaxInputError):
            compare_tax_wrappers(D(40000), D(30000), 1, D("0.05"))
        with self.assertRaises(PensionTaxInputError):
            compare_tax_wrappers(
                D(1000), D(30000), 1, D("0.02"), dividend_yield=D("0.03")
            )


if __name__ == "__main__":
    unittest.main()
