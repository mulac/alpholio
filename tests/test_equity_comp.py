"""Synthetic tests for the UK equity compensation, options and tender modeller."""

import json
import unittest
from datetime import date
from decimal import Decimal as D

from alpholio.equity_comp import (
    EquityCompInputError,
    TenderLot,
    model_option_exercise,
    model_rsu_grant,
    model_tender_offer,
    plan_diversification_glidepath,
)


def rsu(**kw):
    args = dict(
        total_shares=1000,
        grant_date=date(2024, 1, 31),
        cliff_months=12,
        cliff_fraction="0.25",
        total_vesting_months=48,
        vesting_cadence="quarterly",
        share_price=10,
        marginal_income_tax_rate="0.45",
    )
    args.update(kw)
    return model_rsu_grant(**args)


class RsuTests(unittest.TestCase):
    def test_quarterly_schedule_with_cliff(self):
        result = rsu()
        self.assertEqual(len(result.tranches), 13)
        cliff = result.tranches[0]
        self.assertTrue(cliff.is_cliff)
        self.assertEqual(cliff.vest_date, date(2025, 1, 31))
        self.assertEqual(cliff.shares_vested, D(250))
        self.assertEqual(result.tranches[1].vest_date, date(2025, 4, 30))
        self.assertEqual(result.tranches[1].shares_vested, D("62.5"))
        self.assertEqual(result.tranches[-1].vest_date, date(2028, 1, 31))
        self.assertEqual(sum(t.shares_vested for t in result.tranches), D(1000))

    def test_cliff_tax_and_sell_to_cover(self):
        cliff = rsu().tranches[0]
        self.assertEqual(cliff.gross_value_gbp, D("2500.00"))
        self.assertEqual(cliff.income_tax_gbp, D("1125.00"))
        self.assertEqual(cliff.employee_nic_gbp, D("50.00"))
        self.assertEqual(cliff.transferred_employer_nic_gbp, D(0))
        self.assertEqual(cliff.total_tax_gbp, D("1175.00"))
        self.assertEqual(cliff.shares_sold_to_cover, D(118))
        self.assertEqual(cliff.net_shares_kept, D(132))
        self.assertEqual(cliff.cash_residual_gbp, D("5.00"))
        self.assertEqual(cliff.cgt_base_cost_per_share_gbp, D(10))

    def test_totals(self):
        result = rsu()
        self.assertEqual(result.total_gross_value_gbp, D("10000.00"))
        self.assertEqual(result.total_tax_gbp, D("4700.00"))
        self.assertEqual(
            result.total_shares_sold_to_cover + result.total_net_shares_kept, D(1000)
        )

    def test_fractional_sell_to_cover_has_no_residual(self):
        cliff = rsu(sell_to_cover_rounding="fractional").tranches[0]
        self.assertEqual(cliff.shares_sold_to_cover, D("117.5"))
        self.assertEqual(cliff.cash_residual_gbp, D(0))
        self.assertEqual(cliff.net_shares_kept, D("132.5"))

    def test_employer_nic_transfer_is_deductible_for_income_tax_only(self):
        cliff = rsu(employer_nic_transfer=True).tranches[0]
        self.assertEqual(cliff.transferred_employer_nic_gbp, D("375.00"))
        self.assertEqual(cliff.income_tax_gbp, D("956.25"))
        self.assertEqual(cliff.employee_nic_gbp, D("50.00"))
        self.assertEqual(cliff.total_tax_gbp, D("1381.25"))
        self.assertEqual(cliff.shares_sold_to_cover, D(139))
        self.assertEqual(cliff.cash_residual_gbp, D("8.75"))
        # TCGA 1992 s119A(4)(b): s428A relief does not reduce base cost.
        self.assertEqual(cliff.cgt_base_cost_per_share_gbp, D(10))

    def test_fx_conversion(self):
        cliff = rsu(share_price=20, fx_rate_to_gbp="0.5").tranches[0]
        self.assertEqual(cliff.share_price_gbp, D("10.0"))
        self.assertEqual(cliff.gross_value_gbp, D("2500.00"))

    def test_monthly_and_annual_cadence_without_cliff(self):
        monthly = rsu(cliff_months=0, cliff_fraction=0, vesting_cadence="monthly")
        self.assertEqual(len(monthly.tranches), 48)
        self.assertEqual(monthly.tranches[0].vest_date, date(2024, 2, 29))
        annual = rsu(cliff_months=0, cliff_fraction=0, vesting_cadence="annual")
        self.assertEqual(len(annual.tranches), 4)
        self.assertEqual([t.shares_vested for t in annual.tranches], [D(250)] * 4)

    def test_unaligned_cadence_adds_final_tranche(self):
        result = rsu(
            cliff_months=0,
            cliff_fraction=0,
            total_vesting_months=10,
            vesting_cadence="quarterly",
        )
        self.assertEqual([t.months_from_grant for t in result.tranches], [3, 6, 9, 10])
        self.assertEqual(sum(t.shares_vested for t in result.tranches), D(1000))

    def test_month_end_dates_clamp(self):
        result = rsu(grant_date="2023-11-30", cliff_months=3)
        self.assertEqual(result.tranches[0].vest_date, date(2024, 2, 29))

    def test_rejects_float_and_bad_inputs(self):
        with self.assertRaises(TypeError):
            rsu(share_price=10.0)
        with self.assertRaises(TypeError):
            rsu(marginal_income_tax_rate=0.45)
        with self.assertRaises(EquityCompInputError):
            rsu(vesting_cadence="weekly")
        with self.assertRaises(EquityCompInputError):
            rsu(cliff_months=60)
        with self.assertRaises(EquityCompInputError):
            rsu(total_shares=0)
        with self.assertRaises(EquityCompInputError):
            rsu(employer_nic_transfer="yes")
        with self.assertRaises(EquityCompInputError):
            rsu(cliff_fraction="1.5")


class OptionTests(unittest.TestCase):
    def test_unapproved_same_day_sale(self):
        result = model_option_exercise(
            1000, 1, 1, 10, "unapproved", sale_fmv=12, annual_cgt_exempt_amount=3000
        )
        self.assertEqual(result.exercise_cost_gbp, D("1000.00"))
        self.assertEqual(result.income_taxable_amount_gbp, D("9000.00"))
        self.assertEqual(result.income_tax_gbp, D("3600.00"))
        self.assertEqual(result.employee_nic_gbp, D("180.00"))
        self.assertEqual(result.tax_at_exercise_gbp, D("3780.00"))
        self.assertEqual(result.cgt_base_cost_per_share_gbp, D(10))
        self.assertEqual(result.capital_gain_gbp, D("2000.00"))
        self.assertEqual(result.cgt_gbp, D("0.00"))
        self.assertEqual(result.net_cash_proceeds_gbp, D("7220.00"))
        self.assertEqual(result.post_tax_gain_gbp, D("7220.00"))

    def test_unapproved_cgt_above_exempt_amount(self):
        result = model_option_exercise(
            1000, 1, 1, 10, sale_fmv=15, annual_cgt_exempt_amount=3000
        )
        self.assertEqual(result.capital_gain_gbp, D("5000.00"))
        self.assertEqual(result.cgt_gbp, D("480.00"))
        self.assertEqual(result.total_tax_gbp, D("4260.00"))
        self.assertEqual(result.effective_tax_rate, D(4260) / D(14000))

    def test_not_readily_convertible_has_no_nic(self):
        result = model_option_exercise(1000, 1, 1, 10, readily_convertible_asset=False)
        self.assertEqual(result.employee_nic_gbp, D(0))
        self.assertEqual(result.tax_at_exercise_gbp, D("3600.00"))

    def test_emi_at_market_value(self):
        result = model_option_exercise(
            1000, 1, 1, 10, "emi", sale_fmv=12, annual_cgt_exempt_amount=3000
        )
        self.assertEqual(result.treatment, "emi_granted_at_market_value")
        self.assertEqual(result.tax_at_exercise_gbp, D(0))
        self.assertEqual(result.cgt_base_cost_per_share_gbp, D(1))
        self.assertEqual(result.capital_gain_gbp, D("11000.00"))
        self.assertEqual(result.cgt_gbp, D("1920.00"))
        self.assertEqual(result.net_cash_proceeds_gbp, D("9080.00"))

    def test_emi_badr_rates(self):
        for rate, expected in (("0.14", D("1120.00")), ("0.18", D("1440.00"))):
            result = model_option_exercise(
                1000,
                1,
                1,
                10,
                "emi",
                sale_fmv=12,
                annual_cgt_exempt_amount=3000,
                qualifies_for_badr=True,
                badr_rate=rate,
            )
            self.assertEqual(result.cgt_rate_applied, D(rate))
            self.assertEqual(result.cgt_gbp, expected)

    def test_discounted_emi(self):
        result = model_option_exercise(1000, "0.5", 1, 10, "emi", sale_fmv=12)
        self.assertEqual(result.treatment, "emi_discounted")
        self.assertEqual(result.income_taxable_amount_gbp, D("500.00"))
        self.assertEqual(result.tax_at_exercise_gbp, D("210.00"))
        self.assertEqual(result.cgt_base_cost_per_share_gbp, D(1))
        self.assertEqual(result.capital_gain_gbp, D("11000.00"))
        self.assertEqual(result.cgt_gbp, D("2640.00"))

    def test_emi_exercise_and_hold(self):
        result = model_option_exercise(1000, 1, 1, 10, "emi")
        self.assertFalse(result.sold_on_exercise)
        self.assertEqual(result.net_cash_required_gbp, D("1000.00"))
        self.assertIsNone(result.net_cash_proceeds_gbp)
        self.assertEqual(result.cgt_gbp, D(0))
        self.assertEqual(result.post_tax_gain_gbp, D("9000.00"))

    def test_csop_qualifying_and_disqualifying(self):
        ok = model_option_exercise(1000, 1, 1, 10, "csop", sale_fmv=12, months_held=36)
        self.assertEqual(ok.treatment, "csop_qualifying")
        self.assertEqual(ok.tax_at_exercise_gbp, D(0))
        self.assertEqual(ok.cgt_base_cost_per_share_gbp, D(1))
        early = model_option_exercise(
            1000, 1, 1, 10, "csop", sale_fmv=12, months_held=24
        )
        self.assertEqual(early.treatment, "csop_disqualifying")
        self.assertEqual(early.tax_at_exercise_gbp, D("3780.00"))
        self.assertEqual(early.cgt_base_cost_per_share_gbp, D(10))
        self.assertEqual(early.cgt_gbp, D("480.00"))
        late = model_option_exercise(1000, 1, 1, 10, "csop", months_held=121)
        self.assertEqual(late.treatment, "csop_disqualifying")
        discounted = model_option_exercise(1000, "0.5", 1, 10, "csop", months_held=48)
        self.assertEqual(discounted.treatment, "csop_disqualifying")

    def test_badr_ignored_outside_emi(self):
        result = model_option_exercise(
            1000,
            1,
            1,
            10,
            "csop",
            sale_fmv=12,
            qualifies_for_badr=True,
            badr_rate="0.14",
        )
        self.assertEqual(result.cgt_rate_applied, D("0.24"))

    def test_rejects_bad_inputs(self):
        with self.assertRaises(TypeError):
            model_option_exercise(1000, 1.0, 1, 10)
        with self.assertRaises(EquityCompInputError):
            model_option_exercise(1000, 1, 1, 10, "saye")
        with self.assertRaises(EquityCompInputError):
            model_option_exercise(0, 1, 1, 10)


LOTS = [
    dict(lot_id="ACME-A", shares=500, cost_basis_per_share=2, acquired_on="2021-01-01"),
    dict(lot_id="ACME-B", shares=500, cost_basis_per_share=8, acquired_on="2023-01-01"),
    dict(
        lot_id="ACME-C",
        shares=200,
        acquisition_type="unapproved_option_unexercised",
        strike_price=1,
    ),
]


class TenderTests(unittest.TestCase):
    def test_highest_base_cost_first_with_cap(self):
        result = model_tender_offer(
            LOTS,
            10,
            "0.2",
            fee_percentage="0.01",
            annual_cgt_exempt_amount=3000,
            other_portfolio_value=1000,
        )
        self.assertEqual(result.tender_cap_shares, D("240.0"))
        self.assertEqual(
            [(s.lot_id, s.shares_sold) for s in result.lots_sold], [("ACME-B", D(240))]
        )
        self.assertEqual(result.gross_proceeds_gbp, D("2400.00"))
        self.assertEqual(result.fees_gbp, D("24.00"))
        # Gain 240 * 2 - 24 fee = 456, within the £3,000 exempt amount.
        self.assertEqual(result.net_capital_gain_gbp, D("456.00"))
        self.assertEqual(result.cgt_gbp, D("0.00"))
        self.assertEqual(result.net_cash_proceeds_gbp, D("2376.00"))
        self.assertEqual(result.remaining_shares, D(960))
        expected = D(9600) / (D(9600) + D(1000) + D(2376))
        self.assertEqual(result.remaining_single_stock_weight, expected)

    def test_fifo_selects_oldest_lot(self):
        result = model_tender_offer(LOTS, 10, "0.2", selection_strategy="fifo")
        self.assertEqual(result.lots_sold[0].lot_id, "ACME-A")
        self.assertEqual(result.lots_sold[0].capital_gain_gbp, D("1920.00"))
        self.assertEqual(result.cgt_gbp, D("460.80"))

    def test_lowest_tax_drag_avoids_untaxed_options(self):
        lots = LOTS + [
            TenderLot("WIDGET-D", D(100), D(10), "purchase", date(2024, 6, 1)),
        ]
        result = model_tender_offer(
            lots, 10, "0.05", selection_strategy="lowest_tax_drag"
        )
        self.assertEqual(result.lots_sold[0].lot_id, "WIDGET-D")
        self.assertEqual(result.cgt_gbp, D(0))

    def test_untaxed_unapproved_options_charged_to_income_tax(self):
        lots = [LOTS[2]]
        result = model_tender_offer(lots, 10, 1, marginal_income_tax_rate="0.45")
        self.assertEqual(result.shares_sold, D(200))
        self.assertEqual(result.income_tax_gbp, D("810.00"))
        self.assertEqual(result.employee_nic_gbp, D("36.00"))
        self.assertEqual(result.cgt_gbp, D(0))
        self.assertEqual(result.net_cash_proceeds_gbp, D("1154.00"))

    def test_partial_lot_and_requested_shares(self):
        result = model_tender_offer(LOTS, 10, "0.5", shares_to_tender=550)
        self.assertEqual(
            [(s.lot_id, s.shares_sold) for s in result.lots_sold],
            [("ACME-B", D(500)), ("ACME-A", D(50))],
        )

    def test_losses_offset_gains(self):
        lots = [
            dict(lot_id="EXAMPLE-1", shares=100, cost_basis_per_share=12),
            dict(lot_id="EXAMPLE-2", shares=100, cost_basis_per_share=4),
        ]
        result = model_tender_offer(lots, 10, 1)
        self.assertEqual(result.net_capital_gain_gbp, D("400.00"))
        self.assertEqual(result.cgt_gbp, D("96.00"))

    def test_rejects_bad_inputs(self):
        with self.assertRaises(TypeError):
            model_tender_offer(LOTS, 10.0)
        with self.assertRaises(EquityCompInputError):
            model_tender_offer([], 10)
        with self.assertRaises(EquityCompInputError):
            model_tender_offer(LOTS, 10, selection_strategy="lifo")
        with self.assertRaises(EquityCompInputError):
            model_tender_offer([dict(lot_id="X", shares=1)], 10)
        with self.assertRaises(TypeError):
            model_tender_offer(
                [dict(lot_id="X", shares=1.5, cost_basis_per_share=1)], 10
            )


class GlidepathTests(unittest.TestCase):
    def test_reaches_target(self):
        result = plan_diversification_glidepath(
            800000,
            200000,
            "0.2",
            "0.2",
            concentrated_growth_rate="0.10",
            diversified_growth_rate="0.05",
            cost_basis_fraction="0.1",
            share_price=10,
        )
        self.assertEqual(result.starting_single_stock_weight, D("0.8"))
        self.assertTrue(result.target_reached)
        self.assertEqual(result.years_to_target, 8)
        self.assertEqual(result.years[0].value_sold_gbp, D("176000.00"))
        self.assertEqual(result.years[0].shares_sold, D(16000))
        self.assertEqual(result.years[0].tax_paid_gbp, D("38400.00"))
        self.assertLessEqual(
            result.years[-1].closing_single_stock_weight, D("0.20000001")
        )
        for year in result.years:
            self.assertLessEqual(
                year.value_sold_gbp,
                year.position_value_before_sale_gbp * D("0.2") + D("0.01"),
            )

    def test_already_diversified(self):
        result = plan_diversification_glidepath(10000, 90000, "0.2", "0.2")
        self.assertEqual(result.years_to_target, 0)
        self.assertEqual(result.years, ())

    def test_unreachable_within_horizon(self):
        result = plan_diversification_glidepath(100000, 0, "0.2", 0, max_years=3)
        self.assertFalse(result.target_reached)
        self.assertIsNone(result.years_to_target)
        self.assertEqual(len(result.years), 3)

    def test_absolute_liquidity_cap(self):
        result = plan_diversification_glidepath(
            100000,
            0,
            "0.5",
            10000,
            annual_liquidity_cap_is_fraction=False,
            max_years=20,
        )
        self.assertTrue(all(y.value_sold_gbp <= D(10000) for y in result.years))
        self.assertTrue(result.target_reached)

    def test_rejects_bad_inputs(self):
        with self.assertRaises(TypeError):
            plan_diversification_glidepath(1.0, 0, "0.2", "0.2")
        with self.assertRaises(EquityCompInputError):
            plan_diversification_glidepath(100, 0, 0, "0.2")


class SerialisationTests(unittest.TestCase):
    def test_to_dict_is_json_serialisable(self):
        results = [
            rsu(employer_nic_transfer=True),
            model_option_exercise(1000, 1, 1, 10, "emi", sale_fmv=12),
            model_tender_offer(LOTS, 10, "0.2"),
            plan_diversification_glidepath(
                800000, 200000, "0.2", "0.2", share_price=10
            ),
        ]
        for result in results:
            decoded = json.loads(json.dumps(result.to_dict()))
            self.assertIsInstance(decoded, dict)
        rsu_payload = results[0].to_dict()
        self.assertEqual(rsu_payload["grant_date"], "2024-01-31")
        self.assertEqual(rsu_payload["tranches"][0]["vest_date"], "2025-01-31")
        self.assertIsInstance(rsu_payload["tranches"][0]["total_tax_gbp"], str)
        self.assertIsInstance(results[2].to_dict()["lots_sold"], list)


if __name__ == "__main__":
    unittest.main()
