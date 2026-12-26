"""Synthetic tests for the UK Inheritance Tax and estate planning engine."""

import json
import unittest
from decimal import Decimal as D

from alpholio.estate_iht import (
    EstateIHTInputError,
    LifetimeGift,
    calculate_uk_iht,
    model_gifting_plan,
    taper_relief_tax_rate,
)


def iht(gross, **kw):
    return calculate_uk_iht(D(str(gross)), **kw)


class InputValidationTests(unittest.TestCase):
    def test_float_inputs_rejected(self):
        with self.assertRaises(EstateIHTInputError):
            calculate_uk_iht(500000.0)
        for key in (
            "liabilities_gbp",
            "main_residence_net_value_gbp",
            "spouse_exemption_gbp",
            "charity_legacy_gbp",
            "unused_dc_pension_gbp",
            "transferred_nrb_gbp",
            "transferred_rnrb_gbp",
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                iht(500000, **{key: 1.5})
        with self.assertRaises(ValueError):
            iht(
                500000, lifetime_gifts=[{"amount_gbp": 1000.0, "years_before_death": 1}]
            )
        with self.assertRaises(ValueError):
            model_gifting_plan(D(1), 5, annual_surplus_income_gift_gbp=2.0)

    def test_bool_negative_and_non_finite_rejected(self):
        for bad in (True, None, D(-1), D("NaN"), D("Infinity"), "abc", [1]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                calculate_uk_iht(bad)

    def test_int_and_str_accepted(self):
        self.assertEqual(calculate_uk_iht(500000).total_iht_payable_gbp, D("70000.00"))
        self.assertEqual(
            calculate_uk_iht("500000").total_iht_payable_gbp, D("70000.00")
        )

    def test_flags_and_limits(self):
        with self.assertRaises(EstateIHTInputError):
            iht(500000, left_to_direct_descendants=1)
        with self.assertRaises(EstateIHTInputError):
            iht(500000, include_pensions_in_estate="yes")
        with self.assertRaises(EstateIHTInputError):
            iht(500000, transferred_nrb_gbp=D(325001))
        with self.assertRaises(EstateIHTInputError):
            iht(500000, transferred_rnrb_gbp=D(175001))
        with self.assertRaises(EstateIHTInputError):
            iht(100000, liabilities_gbp=D(100001))
        with self.assertRaises(EstateIHTInputError):
            iht(500000, spouse_exemption_gbp=D(400000), charity_legacy_gbp=D(200000))
        with self.assertRaises(EstateIHTInputError):
            iht(500000, lifetime_gifts="gift")
        with self.assertRaises(EstateIHTInputError):
            iht(500000, lifetime_gifts=[{"amount_gbp": D(1)}])
        with self.assertRaises(EstateIHTInputError):
            iht(
                500000,
                lifetime_gifts=[
                    LifetimeGift(D(100), D(1), annual_exempt_used_gbp=D(200))
                ],
            )

    def test_results_are_json_serialisable_with_decimal_strings(self):
        result = iht(
            900000,
            lifetime_gifts=[LifetimeGift(D(400000), D("4.5"))],
        )
        payload = json.loads(json.dumps(result.to_dict()))
        self.assertEqual(payload["total_iht_payable_gbp"], "378000.00")
        self.assertIsInstance(payload["lifetime_gifts"][0]["tax_gbp"], str)
        plan = model_gifting_plan(D(900000), 3, annual_exemption_gift_gbp=D(3000))
        json.dumps(plan.to_dict())


class NilRateBandTests(unittest.TestCase):
    def test_estate_within_nrb_pays_nothing(self):
        r = iht(325000)
        self.assertEqual(r.estate_taxable_amount_gbp, D("0.00"))
        self.assertEqual(r.total_iht_payable_gbp, D("0.00"))
        self.assertEqual(r.net_inheritance_to_heirs_gbp, D("325000.00"))

    def test_estate_above_nrb_at_40_percent(self):
        r = iht(500000)
        self.assertEqual(r.effective_nrb_gbp, D("325000.00"))
        self.assertEqual(r.estate_taxable_amount_gbp, D("175000.00"))
        self.assertEqual(r.applicable_rate, D("0.400000"))
        self.assertEqual(r.total_iht_payable_gbp, D("70000.00"))
        self.assertEqual(r.net_inheritance_to_heirs_gbp, D("430000.00"))
        self.assertEqual(r.effective_iht_rate, D("0.140000"))

    def test_liabilities_reduce_estate(self):
        r = iht(600000, liabilities_gbp=D(100000))
        self.assertEqual(r.net_estate_gbp, D("500000.00"))
        self.assertEqual(r.total_iht_payable_gbp, D("70000.00"))

    def test_residence_to_descendants_adds_rnrb(self):
        r = iht(
            500000,
            main_residence_net_value_gbp=D(300000),
            left_to_direct_descendants=True,
        )
        self.assertEqual(r.effective_rnrb_gbp, D("175000.00"))
        self.assertEqual(r.total_iht_payable_gbp, D("0.00"))

    def test_residence_not_left_to_descendants_gets_no_rnrb(self):
        r = iht(500000, main_residence_net_value_gbp=D(300000))
        self.assertEqual(r.effective_rnrb_gbp, D("0.00"))
        self.assertEqual(r.total_iht_payable_gbp, D("70000.00"))

    def test_rnrb_limited_to_residence_value(self):
        r = iht(
            600000,
            main_residence_net_value_gbp=D(100000),
            left_to_direct_descendants=True,
        )
        self.assertEqual(r.effective_rnrb_gbp, D("100000.00"))
        self.assertEqual(r.estate_taxable_amount_gbp, D("175000.00"))

    def test_transferred_bands(self):
        r = iht(
            1000000,
            main_residence_net_value_gbp=D(400000),
            left_to_direct_descendants=True,
            transferred_nrb_gbp=D(325000),
            transferred_rnrb_gbp=D(175000),
        )
        self.assertEqual(r.total_nrb_gbp, D("650000.00"))
        self.assertEqual(r.effective_rnrb_gbp, D("350000.00"))
        self.assertEqual(r.estate_taxable_amount_gbp, D("0.00"))


class TaperTests(unittest.TestCase):
    def test_taper_reduces_rnrb_by_half_the_excess(self):
        r = iht(
            2150000,
            main_residence_net_value_gbp=D(500000),
            left_to_direct_descendants=True,
        )
        self.assertEqual(r.rnrb_before_taper_gbp, D("175000.00"))
        self.assertEqual(r.rnrb_taper_lost_gbp, D("75000.00"))
        self.assertEqual(r.effective_rnrb_gbp, D("100000.00"))
        # (2,150,000 - 325,000 - 100,000) * 40%
        self.assertEqual(r.total_iht_payable_gbp, D("690000.00"))

    def test_rnrb_fully_tapered_at_2350000(self):
        r = iht(
            2350000,
            main_residence_net_value_gbp=D(500000),
            left_to_direct_descendants=True,
        )
        self.assertEqual(r.effective_rnrb_gbp, D("0.00"))
        self.assertEqual(r.rnrb_taper_lost_gbp, D("175000.00"))

    def test_full_transferred_rnrb_gone_at_2700000(self):
        kw = dict(
            main_residence_net_value_gbp=D(500000),
            left_to_direct_descendants=True,
            transferred_rnrb_gbp=D(175000),
        )
        self.assertEqual(iht(2699998, **kw).effective_rnrb_gbp, D("1.00"))
        self.assertEqual(iht(2700000, **kw).effective_rnrb_gbp, D("0.00"))

    def test_spouse_exemption_does_not_reduce_taper_estate(self):
        r = iht(
            2200000,
            main_residence_net_value_gbp=D(500000),
            left_to_direct_descendants=True,
            spouse_exemption_gbp=D(500000),
        )
        self.assertEqual(r.taper_estate_value_gbp, D("2200000.00"))
        self.assertEqual(r.rnrb_taper_lost_gbp, D("100000.00"))

    def test_lifetime_gifts_not_in_taper_estate(self):
        r = iht(
            1900000,
            main_residence_net_value_gbp=D(500000),
            left_to_direct_descendants=True,
            lifetime_gifts=[LifetimeGift(D(300000), D(2))],
        )
        self.assertEqual(r.rnrb_taper_lost_gbp, D("0.00"))


class ExemptionTests(unittest.TestCase):
    def test_spouse_exemption(self):
        r = iht(1000000, spouse_exemption_gbp=D(400000))
        self.assertEqual(r.estate_after_exemptions_gbp, D("600000.00"))
        self.assertEqual(r.total_iht_payable_gbp, D("110000.00"))

    def test_whole_estate_to_spouse_is_exempt(self):
        r = iht(3000000, spouse_exemption_gbp=D(3000000))
        self.assertEqual(r.total_iht_payable_gbp, D("0.00"))

    def test_charity_baseline_hmrc_example(self):
        # IHTM45011: estate 750,000, charity 50,000, gift 150,000 four years
        # before death; baseline 575,000, so 50,000 is below 10%.
        r = iht(
            750000,
            charity_legacy_gbp=D(50000),
            lifetime_gifts=[LifetimeGift(D(150000), D(4))],
        )
        self.assertEqual(r.charity_baseline_amount_gbp, D("575000.00"))
        self.assertFalse(r.charity_qualifies_for_reduced_rate)
        self.assertEqual(r.applicable_rate, D("0.400000"))
        self.assertEqual(r.failed_pet_tax_gbp, D("0.00"))
        self.assertEqual(r.estate_taxable_amount_gbp, D("525000.00"))
        self.assertEqual(r.total_iht_payable_gbp, D("210000.00"))

    def test_charity_ten_percent_gives_36_percent(self):
        # Baseline 1,000,000 - 325,000 = 675,000; 10% is 67,500.
        r = iht(1000000, charity_legacy_gbp=D(67500))
        self.assertEqual(r.charity_baseline_amount_gbp, D("675000.00"))
        self.assertTrue(r.charity_qualifies_for_reduced_rate)
        self.assertEqual(r.applicable_rate, D("0.360000"))
        self.assertEqual(r.estate_taxable_amount_gbp, D("607500.00"))
        self.assertEqual(r.estate_iht_gbp, D("218700.00"))
        below = iht(1000000, charity_legacy_gbp=D("67499.99"))
        self.assertEqual(below.applicable_rate, D("0.400000"))

    def test_rnrb_not_deducted_in_charity_baseline(self):
        r = iht(
            1000000,
            charity_legacy_gbp=D(60000),
            main_residence_net_value_gbp=D(300000),
            left_to_direct_descendants=True,
        )
        self.assertEqual(r.charity_baseline_amount_gbp, D("675000.00"))
        self.assertFalse(r.charity_qualifies_for_reduced_rate)


class PensionTests(unittest.TestCase):
    def test_pension_toggle(self):
        included = iht(400000, unused_dc_pension_gbp=D(200000))
        excluded = iht(
            400000, unused_dc_pension_gbp=D(200000), include_pensions_in_estate=False
        )
        self.assertEqual(included.net_estate_gbp, D("600000.00"))
        self.assertEqual(included.total_iht_payable_gbp, D("110000.00"))
        self.assertEqual(excluded.net_estate_gbp, D("400000.00"))
        self.assertEqual(excluded.pension_included_gbp, D("0.00"))
        self.assertEqual(excluded.total_iht_payable_gbp, D("30000.00"))

    def test_pension_counts_towards_taper(self):
        kw = dict(
            unused_dc_pension_gbp=D(200000),
            main_residence_net_value_gbp=D(500000),
            left_to_direct_descendants=True,
        )
        included = iht(1900000, **kw)
        excluded = iht(1900000, include_pensions_in_estate=False, **kw)
        self.assertEqual(included.rnrb_taper_lost_gbp, D("50000.00"))
        self.assertEqual(included.effective_rnrb_gbp, D("125000.00"))
        self.assertEqual(excluded.effective_rnrb_gbp, D("175000.00"))


class LifetimeGiftTests(unittest.TestCase):
    def test_taper_relief_rates(self):
        expected = {
            "0": "0.400000",
            "2.99": "0.400000",
            "3": "0.320000",
            "4": "0.240000",
            "5": "0.160000",
            "6": "0.080000",
            "6.99": "0.080000",
            "7": "0.000000",
            "12": "0.000000",
        }
        for years, rate in expected.items():
            with self.subTest(years=years):
                self.assertEqual(taper_relief_tax_rate(D(years)), D(rate))

    def test_gifts_consume_nrb_chronologically(self):
        # Input order is newest first; the older gift must use the NRB first.
        r = iht(
            500000,
            lifetime_gifts=[
                LifetimeGift(D(200000), D(1)),
                LifetimeGift(D(200000), D("5.5")),
            ],
        )
        newer, older = r.lifetime_gifts
        self.assertEqual(older.nrb_allocated_gbp, D("200000.00"))
        self.assertEqual(older.tax_gbp, D("0.00"))
        self.assertEqual(newer.nrb_allocated_gbp, D("125000.00"))
        self.assertEqual(newer.taxable_excess_gbp, D("75000.00"))
        self.assertEqual(newer.tax_gbp, D("30000.00"))
        self.assertEqual(r.effective_nrb_gbp, D("0.00"))
        self.assertEqual(r.estate_taxable_amount_gbp, D("500000.00"))
        self.assertEqual(r.estate_iht_gbp, D("200000.00"))
        self.assertEqual(r.failed_pet_tax_gbp, D("30000.00"))
        self.assertEqual(r.total_iht_payable_gbp, D("230000.00"))

    def test_taper_relief_on_excess_only(self):
        r = iht(
            100000,
            lifetime_gifts=[LifetimeGift(D(425000), D("5.5"))],
        )
        gift = r.lifetime_gifts[0]
        self.assertEqual(gift.taxable_excess_gbp, D("100000.00"))
        self.assertEqual(gift.tax_rate, D("0.160000"))
        self.assertEqual(gift.taper_relief_fraction, D("0.600000"))
        self.assertEqual(gift.tax_gbp, D("16000.00"))
        self.assertEqual(r.estate_iht_gbp, D("40000.00"))

    def test_gift_within_nrb_pays_no_tax_despite_taper(self):
        r = iht(400000, lifetime_gifts=[LifetimeGift(D(300000), D("6.5"))])
        self.assertEqual(r.failed_pet_tax_gbp, D("0.00"))
        self.assertEqual(r.effective_nrb_gbp, D("25000.00"))
        self.assertEqual(r.estate_taxable_amount_gbp, D("375000.00"))

    def test_gift_seven_years_before_death_is_exempt(self):
        r = iht(500000, lifetime_gifts=[LifetimeGift(D(1000000), D(7))])
        gift = r.lifetime_gifts[0]
        self.assertFalse(gift.within_seven_years)
        self.assertEqual(gift.nrb_allocated_gbp, D("0.00"))
        self.assertEqual(r.effective_nrb_gbp, D("325000.00"))
        self.assertEqual(r.total_iht_payable_gbp, D("70000.00"))

    def test_annual_and_normal_expenditure_exemptions(self):
        r = iht(
            0,
            lifetime_gifts=[
                LifetimeGift(D(331000), D(2), annual_exempt_used_gbp=D(6000)),
                LifetimeGift(D(50000), D(1), normal_expenditure_exempt=True),
            ],
        )
        first, second = r.lifetime_gifts
        self.assertEqual(first.chargeable_amount_gbp, D("325000.00"))
        self.assertEqual(first.tax_gbp, D("0.00"))
        self.assertEqual(second.chargeable_amount_gbp, D("0.00"))
        self.assertEqual(r.nrb_used_by_lifetime_gifts_gbp, D("325000.00"))

    def test_mapping_gifts_accepted(self):
        r = iht(
            0,
            lifetime_gifts=[{"amount_gbp": "425000", "years_before_death": 1}],
        )
        self.assertEqual(r.failed_pet_tax_gbp, D("40000.00"))


class GiftingPlanTests(unittest.TestCase):
    def test_plan_saves_iht_and_reports_timeline(self):
        plan = model_gifting_plan(
            D(1000000),
            10,
            annual_surplus_income_gift_gbp=D(10000),
            annual_exemption_gift_gbp=D(3000),
            periodic_pet_gbp=D(20000),
        )
        self.assertEqual(len(plan.timeline), 10)
        self.assertEqual(plan.total_gifts_gbp, D("330000.00"))
        self.assertEqual(plan.total_exempt_gifts_gbp, D("130000.00"))
        self.assertEqual(plan.total_pet_gifts_gbp, D("200000.00"))
        # Doing nothing: (1,000,000 - 325,000) * 40% = 270,000.
        self.assertEqual(plan.iht_without_plan_at_horizon_gbp, D("270000.00"))
        last = plan.timeline[-1]
        self.assertEqual(last.estate_at_death_gbp, D("670000.00"))
        # PETs of 20,000 in years 1-3 are 9, 8 and 7 years before death.
        self.assertEqual(last.gifts_outside_seven_years_gbp, D("132000.00"))
        self.assertEqual(plan.iht_with_plan_at_horizon_gbp, D("186000.00"))
        self.assertEqual(plan.iht_saved_at_horizon_gbp, D("84000.00"))
        self.assertEqual(last.net_to_heirs_with_plan_gbp, D("814000.00"))
        self.assertEqual(last.net_to_heirs_without_plan_gbp, D("730000.00"))

    def test_annual_exemption_carry_forward(self):
        plan = model_gifting_plan(
            D(100000),
            3,
            periodic_pet_gbp=D(10000),
            unused_annual_exemption_brought_forward_gbp=D(3000),
        )
        gifts = plan.planned_gifts
        self.assertEqual(gifts[0].exempt_amount_gbp, D("6000.00"))
        self.assertEqual(gifts[0].pet_amount_gbp, D("4000.00"))
        self.assertEqual(gifts[1].exempt_amount_gbp, D("3000.00"))
        self.assertEqual(gifts[2].exempt_amount_gbp, D("3000.00"))

    def test_unused_exemption_carries_one_year_only(self):
        plan = model_gifting_plan(
            D(100000),
            4,
            annual_exemption_gift_gbp=D(0),
            periodic_pet_gbp=D(9000),
            pet_interval_years=3,
        )
        by_year = {g.year: g for g in plan.planned_gifts}
        self.assertEqual(by_year[1].exempt_amount_gbp, D("3000.00"))
        # Year 2 unused carries into year 3, giving 6,000; year 3 unused
        # carries into year 4 but no gift is made then.
        self.assertEqual(by_year[4].exempt_amount_gbp, D("6000.00"))

    def test_gifts_capped_at_estate(self):
        plan = model_gifting_plan(D(5000), 3, annual_surplus_income_gift_gbp=D(4000))
        self.assertEqual(plan.total_gifts_gbp, D("5000.00"))
        self.assertEqual(plan.timeline[-1].estate_at_death_gbp, D("0.00"))

    def test_invalid_plan_inputs(self):
        with self.assertRaises(EstateIHTInputError):
            model_gifting_plan(D(1000), 0)
        with self.assertRaises(EstateIHTInputError):
            model_gifting_plan(D(1000), 2.5)
        with self.assertRaises(EstateIHTInputError):
            model_gifting_plan(1000.0, 2)
        with self.assertRaises(EstateIHTInputError):
            model_gifting_plan(
                D(1000), 2, unused_annual_exemption_brought_forward_gbp=D(3001)
            )


if __name__ == "__main__":
    unittest.main()
