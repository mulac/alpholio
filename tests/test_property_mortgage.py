"""Synthetic tests for the UK property, mortgage and buy-vs-rent engine."""

import json
import unittest
from decimal import Decimal as D
from typing import Any, cast

from alpholio.property_mortgage import (
    PropertyInputError,
    build_mortgage_schedule,
    calculate_property_tax,
    compare_buy_vs_rent,
)


def tax(price, jurisdiction="england", **kw):
    return calculate_property_tax(D(str(price)), jurisdiction, **kw).total_tax_gbp


class SdltTests(unittest.TestCase):
    def test_standard_worked_examples(self):
        self.assertEqual(tax(125000), D(0))
        self.assertEqual(tax(250000), D(2500))
        self.assertEqual(tax(295000), D(4750))
        self.assertEqual(tax(500000), D(15000))
        self.assertEqual(tax(925000), D(36250))
        self.assertEqual(tax(1500000), D(93750))

    def test_three_and_a_half_million_house(self):
        result = calculate_property_tax(D(3500000))
        self.assertEqual(result.total_tax_gbp, D(333750))
        self.assertEqual(result.band_breakdown[-1].taxable_gbp, D(2000000))
        self.assertEqual(result.band_breakdown[-1].rate, D("0.12"))
        self.assertEqual(
            sum(b.tax_gbp for b in result.band_breakdown), result.total_tax_gbp
        )

    def test_northern_ireland_matches_england(self):
        self.assertEqual(tax(640000, "northern_ireland"), tax(640000, "england"))
        self.assertEqual(tax(640000, "NI"), D(2500) + D(390000) * D("0.05"))

    def test_first_time_buyer_relief_and_cliff(self):
        self.assertEqual(tax(300000, first_time_buyer=True), D(0))
        self.assertEqual(tax(400000, first_time_buyer=True), D(5000))
        self.assertEqual(tax(500000, first_time_buyer=True), D(10000))
        self.assertEqual(tax(500001, first_time_buyer=True), D("15000.05"))
        self.assertEqual(tax(500001, first_time_buyer=True), tax(500001))

    def test_first_time_buyer_relief_not_for_additional_property(self):
        self.assertEqual(
            tax(400000, first_time_buyer=True, additional_property=True),
            tax(400000, additional_property=True),
        )

    def test_additional_property_surcharge(self):
        # 5% on 125k + 7% on 125k
        self.assertEqual(tax(250000, additional_property=True), D(15000))
        self.assertEqual(tax(3500000, additional_property=True), D(333750) + D(175000))

    def test_additional_surcharge_threshold(self):
        self.assertEqual(tax(39999, additional_property=True), D(0))
        self.assertEqual(tax(40000, additional_property=True), D(2000))

    def test_non_uk_resident_surcharge(self):
        # 2% on 125k + 4% on 125k
        self.assertEqual(tax(250000, non_uk_resident=True), D(7500))

    def test_additional_and_non_resident_stack(self):
        # 7% on 125k + 9% on 125k
        self.assertEqual(
            tax(250000, additional_property=True, non_uk_resident=True), D(20000)
        )
        result = calculate_property_tax(
            3500000, additional_property=True, non_uk_resident=True
        )
        self.assertEqual(result.total_tax_gbp, D(333750) + D(3500000) * D("0.07"))
        self.assertLess(
            abs(result.effective_rate - result.total_tax_gbp / D(3500000)), D("1e-25")
        )

    def test_effective_rate_zero_price(self):
        self.assertEqual(calculate_property_tax(0).effective_rate, D(0))


class LbttTests(unittest.TestCase):
    def test_standard(self):
        self.assertEqual(tax(145000, "scotland"), D(0))
        self.assertEqual(tax(250000, "scotland"), D(2100))
        self.assertEqual(tax(325000, "scotland"), D(2100) + D(75000) * D("0.05"))
        # 2,100 + 3,750 + 42,500 + 12% of 250,000
        self.assertEqual(tax(1000000, "scotland"), D(78350))

    def test_first_time_buyer(self):
        self.assertEqual(tax(175000, "scotland", first_time_buyer=True), D(0))
        self.assertEqual(tax(200000, "scotland", first_time_buyer=True), D(500))
        self.assertEqual(tax(250000, "scotland", first_time_buyer=True), D(1500))

    def test_additional_dwelling_supplement(self):
        result = calculate_property_tax(250000, "scotland", additional_property=True)
        self.assertEqual(result.supplement_gbp, D(20000))
        self.assertEqual(result.total_tax_gbp, D(22100))
        self.assertEqual(tax(39999, "scotland", additional_property=True), D(0))

    def test_non_resident_surcharge_not_applied(self):
        result = calculate_property_tax(250000, "scotland", non_uk_resident=True)
        self.assertEqual(result.total_tax_gbp, D(2100))
        self.assertTrue(any("SDLT" in n for n in result.notes))


class LttTests(unittest.TestCase):
    def test_main_rates(self):
        self.assertEqual(tax(225000, "wales"), D(0))
        self.assertEqual(tax(250000, "wales"), D(1500))
        self.assertEqual(tax(400000, "wales"), D(10500))
        # 10,500 + 7.5% of 350,000 + 10% of 250,000
        self.assertEqual(tax(1000000, "wales"), D(61750))
        # 61,750 + 10% of 500,000 + 12% of 500,000
        self.assertEqual(tax(2000000, "wales"), D(171750))

    def test_higher_rates(self):
        self.assertEqual(tax(180000, "wales", additional_property=True), D(9000))
        self.assertEqual(tax(250000, "wales", additional_property=True), D("14950"))
        # 14,950 + 10% of 150,000
        self.assertEqual(tax(400000, "wales", additional_property=True), D(29950))
        self.assertEqual(tax(30000, "wales", additional_property=True), D(0))

    def test_no_first_time_buyer_relief(self):
        self.assertEqual(tax(250000, "wales", first_time_buyer=True), D(1500))


class MortgageTests(unittest.TestCase):
    def test_standard_repayment_payment(self):
        m = build_mortgage_schedule(D(300000), D("0.045"), 25)
        self.assertEqual(m.monthly_payment_gbp, D("1667.50"))
        self.assertEqual(m.remaining_balance_at_term, D("0.00"))
        self.assertEqual(m.payoff_month, 300)
        self.assertEqual(len(m.annual_summary), 25)
        self.assertEqual(m.months_saved, 0)
        self.assertEqual(m.interest_saved, D(0))

    def test_annual_rows_reconcile(self):
        m = build_mortgage_schedule(
            250000,
            "0.039",
            30,
            monthly_overpayment_gbp=150,
            lump_sum_overpayments={18: 4000},
        )
        principal = D(0)
        over = D(0)
        for row in m.annual_summary:
            self.assertEqual(
                row.opening_balance - row.principal_paid - row.overpayment_paid,
                row.closing_balance,
            )
            principal += row.principal_paid
            over += row.overpayment_paid
        self.assertEqual(principal + over, D(250000))
        self.assertEqual(
            m.annual_summary[-1].closing_balance, m.remaining_balance_at_term
        )
        for prev, nxt in zip(m.annual_summary, m.annual_summary[1:]):
            self.assertEqual(prev.closing_balance, nxt.opening_balance)
        self.assertEqual(
            sum((r.interest_paid for r in m.annual_summary), D(0)),
            m.total_interest_paid,
        )

    def test_zero_interest(self):
        m = build_mortgage_schedule(120000, 0, 10)
        self.assertEqual(m.monthly_payment_gbp, D(1000))
        self.assertEqual(m.total_interest_paid, D(0))
        self.assertEqual(m.remaining_balance_at_term, D("0.00"))

    def test_overpayments_save_months_and_interest(self):
        base = build_mortgage_schedule(300000, "0.045", 25)
        m = build_mortgage_schedule(
            300000,
            "0.045",
            25,
            monthly_overpayment_gbp=200,
            lump_sum_overpayments={12: 5000},
        )
        self.assertLess(m.months_to_payoff, 300)
        self.assertEqual(m.months_saved, 300 - m.months_to_payoff)
        self.assertGreater(m.months_saved, 0)
        self.assertEqual(
            m.interest_saved, base.total_interest_paid - m.total_interest_paid
        )
        self.assertGreater(m.interest_saved, D(0))
        self.assertEqual(m.remaining_balance_at_term, D("0.00"))
        self.assertEqual(m.monthly_payment_gbp, base.monthly_payment_gbp)

    def test_fix_end_balance(self):
        m = build_mortgage_schedule(300000, "0.045", 25, fix_years=5)
        self.assertEqual(m.balance_at_fix_end, m.annual_summary[4].closing_balance)
        self.assertEqual(m.balance_at_fix_end, D("263573.55"))
        two = build_mortgage_schedule(300000, "0.045", 25, fix_years=2)
        self.assertEqual(two.balance_at_fix_end, two.monthly_balances[23])
        over = build_mortgage_schedule(
            300000, "0.045", 25, monthly_overpayment_gbp=500, fix_years=5
        )
        assert over.balance_at_fix_end is not None and m.balance_at_fix_end is not None
        self.assertLess(over.balance_at_fix_end, m.balance_at_fix_end)

    def test_interest_only(self):
        m = build_mortgage_schedule(300000, "0.045", 25, repayment_type="interest_only")
        self.assertEqual(m.monthly_payment_gbp, D("1125.00"))
        self.assertEqual(m.total_interest_paid, D("337500.00"))
        self.assertEqual(m.remaining_balance_at_term, D(300000))
        self.assertIsNone(m.payoff_month)
        self.assertTrue(all(r.principal_paid == 0 for r in m.annual_summary))

    def test_interest_only_with_overpayments(self):
        m = build_mortgage_schedule(
            120000,
            "0.06",
            10,
            repayment_type="interest_only",
            monthly_overpayment_gbp=1000,
            fix_years=5,
        )
        self.assertEqual(m.payoff_month, 120)
        self.assertEqual(m.remaining_balance_at_term, D(0))
        self.assertEqual(m.balance_at_fix_end, D(60000))
        self.assertLess(m.total_interest_paid, D(72000))
        self.assertGreater(m.interest_saved, D(0))

    def test_lump_sum_larger_than_balance_is_capped(self):
        m = build_mortgage_schedule(
            100000, "0.05", 20, lump_sum_overpayments={1: 500000}
        )
        self.assertEqual(m.payoff_month, 1)
        self.assertEqual(m.remaining_balance_at_term, D(0))
        self.assertEqual(
            sum((r.overpayment_paid for r in m.annual_summary), D(0)) < D(100000), True
        )


def scenario(**kw: Any):
    args: dict[str, object] = dict(
        price_gbp=400000,
        deposit_gbp=80000,
        monthly_rent_gbp=1800,
        annual_interest_rate=D("0.045"),
        term_years=25,
        horizon_years=20,
        property_tax_gbp=10000,
        buying_fees_gbp=3000,
    )
    args.update(kw)
    return compare_buy_vs_rent(**cast(dict[str, Any], args))


class BuyVsRentTests(unittest.TestCase):
    def test_upfront_cash_and_rows(self):
        r = scenario()
        self.assertEqual(r.upfront_cash_gbp, D(93000))
        self.assertEqual([row.year for row in r.yearly], list(range(1, 21)))
        self.assertEqual(r.terminal_buy_net_worth, r.yearly[-1].buy_net_worth)
        self.assertLess(
            abs(
                r.net_advantage_gbp
                - (r.terminal_buy_net_worth - r.terminal_rent_net_worth)
            ),
            D("1e-20"),
        )

    def test_breakeven_year_is_first_year_buy_leads(self):
        r = scenario()
        self.assertIsNotNone(r.breakeven_year)
        assert r.breakeven_year is not None
        before = r.yearly[r.breakeven_year - 2]
        at = r.yearly[r.breakeven_year - 1]
        self.assertLess(before.advantage_buy, D(0))
        self.assertGreaterEqual(at.advantage_buy, D(0))

    def test_no_breakeven_when_renting_wins(self):
        r = scenario(monthly_rent_gbp=300, annual_portfolio_return_real="0.08")
        self.assertIsNone(r.breakeven_year)
        self.assertEqual(r.preferred, "rent_and_invest")
        self.assertLess(r.net_advantage_gbp, D(0))

    def test_buy_net_worth_identity(self):
        r = scenario(selling_fee_pct="0.015")
        for row in r.yearly:
            self.assertLess(
                abs(row.selling_cost - row.home_value * D("0.015")), D("1e-20")
            )
            self.assertLess(
                abs(
                    row.buy_net_worth
                    - (row.home_value - row.selling_cost - row.mortgage_balance)
                ),
                D("1e-20"),
            )
        self.assertEqual(r.yearly[0].home_value, D(400000) * D("1.01"))

    def test_cash_purchase_has_no_mortgage(self):
        r = scenario(deposit_gbp=400000)
        self.assertEqual(r.monthly_mortgage_payment_gbp, D(0))
        self.assertTrue(all(row.mortgage_balance == 0 for row in r.yearly))

    def test_horizon_beyond_mortgage_term(self):
        r = scenario(term_years=5, horizon_years=10)
        self.assertEqual(r.yearly[-1].mortgage_balance, D("0.00"))
        schedule = build_mortgage_schedule(320000, "0.045", 5)
        self.assertEqual(
            r.yearly[5].owner_outflow - r.yearly[5].home_value * 0,
            r.yearly[5].owner_outflow,
        )
        self.assertEqual(
            r.yearly[4].mortgage_balance, schedule.remaining_balance_at_term
        )
        # After the term the owner pays only maintenance and service charge.
        self.assertEqual(r.yearly[5].owner_outflow, D("0.01") * r.yearly[4].home_value)

    def test_cgt_reduces_rent_net_worth_only_on_gains(self):
        isa = scenario(effective_cgt_rate=0)
        gia = scenario(effective_cgt_rate="0.24")
        self.assertEqual(isa.terminal_buy_net_worth, gia.terminal_buy_net_worth)
        self.assertLess(gia.terminal_rent_net_worth, isa.terminal_rent_net_worth)
        for row in gia.yearly:
            gain = row.portfolio_value - (row.rent_net_worth + row.portfolio_cgt)
            self.assertLess(abs(gain), D("1e-20"))
            self.assertGreaterEqual(row.portfolio_cgt, D(0))

    def test_sensitivity_higher_rent_favours_buying(self):
        low = scenario(monthly_rent_gbp=1200)
        high = scenario(monthly_rent_gbp=2400)
        self.assertGreater(high.net_advantage_gbp, low.net_advantage_gbp)
        self.assertIsNotNone(high.breakeven_year)
        assert high.breakeven_year is not None
        if low.breakeven_year is not None:
            self.assertLessEqual(high.breakeven_year, low.breakeven_year)

    def test_sensitivity_higher_portfolio_return_favours_renting(self):
        low = scenario(annual_portfolio_return_real="0.02")
        high = scenario(annual_portfolio_return_real="0.07")
        self.assertGreater(low.net_advantage_gbp, high.net_advantage_gbp)

    def test_rent_growth_increases_rent(self):
        r = scenario(annual_rent_growth_real="0.02")
        self.assertEqual(r.yearly[0].rent_monthly, D(1800))
        self.assertEqual(r.yearly[1].rent_monthly, D(1800) * D("1.02"))

    def test_interest_only_leaves_balance(self):
        r = scenario(repayment_type="interest_only", horizon_years=10)
        self.assertEqual(r.yearly[-1].mortgage_balance, D(320000))


class ValidationTests(unittest.TestCase):
    def test_float_rejected_everywhere(self):
        with self.assertRaises(PropertyInputError):
            calculate_property_tax(250000.0)
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(300000.0, "0.04", 25)
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(300000, 0.04, 25)
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(300000, "0.04", 25, monthly_overpayment_gbp=10.5)
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(300000, "0.04", 25, lump_sum_overpayments={3: 1.0})
        with self.assertRaises(PropertyInputError):
            scenario(price_gbp=400000.0)
        with self.assertRaises(PropertyInputError):
            scenario(annual_home_growth_real=0.01)
        with self.assertRaises(PropertyInputError):
            scenario(effective_cgt_rate=0.24)

    def test_invalid_inputs(self):
        with self.assertRaises(PropertyInputError):
            calculate_property_tax(-1)
        with self.assertRaises(PropertyInputError):
            calculate_property_tax(100000, "france")
        with self.assertRaises(PropertyInputError):
            calculate_property_tax(100000, first_time_buyer=cast(bool, 1))
        with self.assertRaises(PropertyInputError):
            calculate_property_tax("abc")
        with self.assertRaises(PropertyInputError):
            calculate_property_tax(D("NaN"))
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(0, "0.04", 25)
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(100000, "0.04", 0)
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(100000, "0.04", 25, repayment_type="balloon")
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(100000, "0.04", 25, lump_sum_overpayments={0: 100})
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(
                100000, "0.04", 25, lump_sum_overpayments={301: 100}
            )
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(100000, "0.04", 25, fix_years=26)
        with self.assertRaises(PropertyInputError):
            build_mortgage_schedule(100000, True, 25)
        with self.assertRaises(PropertyInputError):
            scenario(deposit_gbp=500000)
        with self.assertRaises(PropertyInputError):
            scenario(horizon_years=0)

    def test_to_dict_is_json_serialisable(self):
        results = [
            calculate_property_tax(
                3500000, additional_property=True, non_uk_resident=True
            ),
            calculate_property_tax(250000, "scotland", additional_property=True),
            build_mortgage_schedule(
                300000, "0.045", 25, monthly_overpayment_gbp=100, fix_years=5
            ),
            scenario(effective_cgt_rate="0.24"),
        ]
        for result in results:
            payload = result.to_dict()
            encoded = json.dumps(payload)
            decoded = json.loads(encoded)
            self.assertIsInstance(decoded, dict)
        tax_payload = results[0].to_dict()
        self.assertEqual(tax_payload["total_tax_gbp"], "578750.00")
        self.assertIsInstance(tax_payload["band_breakdown"], list)
        mortgage_payload = results[2].to_dict()
        self.assertEqual(mortgage_payload["fix_years"], 5)
        self.assertIsInstance(mortgage_payload["annual_summary"], list)


if __name__ == "__main__":
    unittest.main()
