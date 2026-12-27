import unittest
from datetime import date
from decimal import Decimal as D
from alpholio.fixed_income import GiltSpec, build_gilt_ladder, price_and_risk
from alpholio.gilts import gilt_comparison, FALLBACK_GILT_SNAPSHOT


class GiltTaxTests(unittest.TestCase):
    def test_equivalent_rate_reproduces_ten_year_outcome(self):
        args = dict(
            principal="50000",
            tax_band="higher",
            gilt_yields=FALLBACK_GILT_SNAPSHOT,
            macro={},
        )
        rate = gilt_comparison(**args)["horizons"][1]["tax_equivalent_savings_rate_pct"]
        result = gilt_comparison(**args, savings_rate_pct=rate)["horizons"][1]
        self.assertLess(abs(D(result["advantage_gbp"])), D(1))

    def test_gilt_ladder_of_one_is_one_bond(self):
        bond = GiltSpec("A", "Example", 4, date(2027, 6, 1), 100, 100000)
        args = dict(
            settlement_date=date(2026, 6, 1),
            marginal_income_tax_pct=40,
            psa_remaining_gbp=500,
        )
        direct = price_and_risk(bond, **args)
        ladder = build_gilt_ladder([bond], total_investment_gbp=100000, **args)
        self.assertEqual(direct.total_tax_gbp, D("1200"))
        self.assertEqual(ladder.total_tax_gbp, direct.total_tax_gbp)

    def test_splitting_a_holding_does_not_multiply_allowance(self):
        bond = GiltSpec("A", "Example", 4, date(2027, 6, 1), 100)
        for count in (1, 2, 4):
            result = build_gilt_ladder(
                [bond] * count,
                date(2026, 6, 1),
                100000,
                marginal_income_tax_pct=40,
                psa_remaining_gbp=500,
            )
            self.assertEqual(result.total_tax_gbp, D(1200))
            self.assertEqual(len({row.after_tax_ytm_pct for row in result.rungs}), 1)
