"""Synthetic tests for the Decimal-exact UK fee drag engine."""

import dataclasses
import unittest
from decimal import Decimal
from typing import Any, cast

from alpholio.fee_drag import (
    FeeDragInputError,
    FeeTier,
    PlatformComparison,
    PlatformFeeSchedule,
    compare_uk_platforms,
    compute_annual_platform_cost,
    find_crossover_portfolio_gbp,
    project_fee_drag_over_horizon,
)

D = Decimal


def tiered() -> PlatformFeeSchedule:
    return PlatformFeeSchedule(
        name="Tiered Custody",
        custody_tiers=(
            FeeTier(D("10000"), D("0.35")),
            FeeTier(D("50000"), D("0.20")),
            FeeTier(None, D("0.10")),
        ),
        trade_commission_gbp=D("5"),
        fx_fee_bps=D("15"),
    )


def flat() -> PlatformFeeSchedule:
    return PlatformFeeSchedule(name="Flat Monthly", flat_monthly_gbp=D("10"))


def percent() -> PlatformFeeSchedule:
    return PlatformFeeSchedule(
        name="Percent Custody",
        custody_tiers=(FeeTier(None, D("0.25")),),
    )


class ScheduleValidationTests(unittest.TestCase):
    def test_float_inputs_raise_type_error(self):
        with self.assertRaises(TypeError):
            FeeTier(D("100"), cast(Any, 0.2))
        with self.assertRaises(TypeError):
            PlatformFeeSchedule(name="X", flat_monthly_gbp=cast(Any, 1.5))
        with self.assertRaises(TypeError):
            compute_annual_platform_cost(flat(), cast(Any, 1000.0))
        with self.assertRaises(TypeError):
            compute_annual_platform_cost(
                flat(), D("1000"), annual_fx_volume_gbp=cast(Any, 2.0)
            )

    def test_bool_is_rejected(self):
        with self.assertRaises(TypeError):
            compute_annual_platform_cost(flat(), cast(Any, True))
        with self.assertRaises(TypeError):
            compute_annual_platform_cost(flat(), D("100"), annual_trades=True)

    def test_invalid_values_raise_fee_drag_input_error(self):
        with self.assertRaises(FeeDragInputError):
            compute_annual_platform_cost(flat(), D("-1"))
        with self.assertRaises(FeeDragInputError):
            compute_annual_platform_cost(flat(), D("100"), annual_trades=-1)
        with self.assertRaises(FeeDragInputError):
            PlatformFeeSchedule(name="X", flat_monthly_gbp=D("-0.01"))
        with self.assertRaises(FeeDragInputError):
            PlatformFeeSchedule(name="  ")
        with self.assertRaises(FeeDragInputError):
            FeeTier(D("0"), D("0.1"))
        with self.assertRaises(FeeDragInputError):
            FeeTier(D("100"), D("-0.1"))
        with self.assertRaises(FeeDragInputError):
            PlatformFeeSchedule(
                name="Bad tiers",
                custody_tiers=(
                    FeeTier(D("5000"), D("0.2")),
                    FeeTier(D("1000"), D("0.1")),
                ),
            )
        with self.assertRaises(FeeDragInputError):
            PlatformFeeSchedule(
                name="Open middle",
                custody_tiers=(FeeTier(None, D("0.2")), FeeTier(D("1000"), D("0.1"))),
            )
        with self.assertRaises(FeeDragInputError):
            PlatformFeeSchedule(
                name="Cap below floor",
                annual_custody_cap_gbp=D("10"),
                annual_custody_floor_gbp=D("20"),
            )
        self.assertTrue(issubclass(FeeDragInputError, ValueError))

    def test_int_is_widened_to_decimal(self):
        schedule = PlatformFeeSchedule(name="Int", flat_monthly_gbp=cast(Any, 2))
        self.assertEqual(schedule.flat_monthly_gbp, D("2"))
        cost = compute_annual_platform_cost(schedule, cast(Any, 1000))
        self.assertEqual(cost.flat_fee_gbp, D("24"))

    def test_dataclasses_are_frozen_and_serialize_decimals_as_strings(self):
        schedule = tiered()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            schedule.name = "Other"  # type: ignore[misc]
        payload = schedule.to_dict()
        self.assertEqual(payload["trade_commission_gbp"], "5")
        self.assertIsNone(payload["custody_tiers"][2]["up_to_gbp"])
        self.assertEqual(payload["custody_tiers"][0]["annual_rate_pct"], "0.35")
        cost = compute_annual_platform_cost(schedule, D("20000"))
        encoded = cost.to_dict()
        self.assertIsInstance(encoded["total_annual_cost_gbp"], str)
        self.assertIsInstance(encoded["custody_fee_gbp"], str)


class AnnualCostTests(unittest.TestCase):
    def test_marginal_tiers(self):
        cost = compute_annual_platform_cost(tiered(), D("60000"))
        # 10000*0.35% + 40000*0.20% + 10000*0.10% = 35 + 80 + 10
        self.assertEqual(cost.custody_fee_gbp, D("125"))
        self.assertEqual(cost.flat_fee_gbp, D("0"))
        self.assertEqual(cost.total_annual_cost_gbp, D("125"))

    def test_closed_final_tier_continues_at_last_rate(self):
        schedule = PlatformFeeSchedule(
            name="Closed",
            custody_tiers=(FeeTier(D("10000"), D("0.50")),),
        )
        cost = compute_annual_platform_cost(schedule, D("20000"))
        self.assertEqual(cost.custody_fee_gbp, D("100"))

    def test_floor_and_cap(self):
        schedule = PlatformFeeSchedule(
            name="Floor cap",
            custody_tiers=(FeeTier(None, D("0.25")),),
            annual_custody_floor_gbp=D("48"),
            annual_custody_cap_gbp=D("120"),
        )
        small = compute_annual_platform_cost(schedule, D("1000"))
        self.assertEqual(small.custody_fee_gbp, D("48"))
        mid = compute_annual_platform_cost(schedule, D("30000"))
        self.assertEqual(mid.custody_fee_gbp, D("75"))
        large = compute_annual_platform_cost(schedule, D("100000"))
        self.assertEqual(large.custody_fee_gbp, D("120"))
        zero = compute_annual_platform_cost(schedule, D("0"))
        self.assertEqual(zero.custody_fee_gbp, D("0"))
        self.assertIsNone(zero.effective_fee_bps)

    def test_trading_fx_and_effective_bps(self):
        cost = compute_annual_platform_cost(
            tiered(),
            D("20000"),
            annual_trades=4,
            annual_fx_volume_gbp=D("10000"),
        )
        # custody: 10000*0.35% + 10000*0.20% = 35 + 20 = 55
        self.assertEqual(cost.custody_fee_gbp, D("55"))
        self.assertEqual(cost.trading_fee_gbp, D("20"))
        self.assertEqual(cost.fx_fee_gbp, D("15"))
        self.assertEqual(cost.total_annual_cost_gbp, D("90"))
        self.assertEqual(cost.effective_fee_bps, D("45"))

    def test_flat_monthly_is_annualised(self):
        cost = compute_annual_platform_cost(flat(), D("12000"))
        self.assertEqual(cost.flat_fee_gbp, D("120"))
        self.assertEqual(cost.effective_fee_bps, D("100"))


class ComparisonTests(unittest.TestCase):
    def test_ranks_cheapest_first_and_reports_savings(self):
        comparison = compare_uk_platforms(
            [percent(), flat(), tiered()],
            D("20000"),
        )
        names = [row.schedule_name for row in comparison.ranked]
        costs = [row.cost.total_annual_cost_gbp for row in comparison.ranked]
        self.assertEqual(costs, sorted(costs))
        self.assertEqual(comparison.cheapest_name, names[0])
        self.assertEqual(comparison.most_expensive_name, names[-1])
        self.assertEqual(
            comparison.annual_savings_vs_most_expensive_gbp,
            costs[-1] - costs[0],
        )
        self.assertEqual(
            comparison.annual_savings_vs_second_cheapest_gbp,
            costs[1] - costs[0],
        )
        self.assertEqual(comparison.second_cheapest_name, names[1])
        payload = comparison.to_dict()
        self.assertIsInstance(payload["annual_savings_vs_most_expensive_gbp"], str)
        self.assertIsInstance(payload["ranked"][0]["cost"]["flat_fee_gbp"], str)

    def test_single_schedule_has_no_second_cheapest(self):
        comparison = compare_uk_platforms([flat()], D("5000"))
        self.assertIsNone(comparison.second_cheapest_name)
        self.assertIsNone(comparison.annual_savings_vs_second_cheapest_gbp)
        self.assertEqual(comparison.annual_savings_vs_most_expensive_gbp, D("0"))

    def test_empty_and_duplicate_schedules_are_invalid(self):
        with self.assertRaises(FeeDragInputError):
            compare_uk_platforms([], D("1000"))
        with self.assertRaises(FeeDragInputError):
            compare_uk_platforms([flat(), flat()], D("1000"))

    def test_crossover_flat_versus_percent(self):
        # Flat £120/year equals 0.25% at £48,000.
        crossover = find_crossover_portfolio_gbp(flat(), percent())
        self.assertEqual(crossover, D("48000.00"))
        below = compare_uk_platforms([flat(), percent()], D("20000"))
        above = compare_uk_platforms([flat(), percent()], D("80000"))
        self.assertEqual(below.cheapest_name, "Percent Custody")
        self.assertEqual(above.cheapest_name, "Flat Monthly")
        via_class = PlatformComparison.find_crossover_portfolio_gbp(flat(), percent())
        self.assertEqual(via_class, crossover)

    def test_no_crossover_when_one_schedule_is_always_cheaper(self):
        cheaper = PlatformFeeSchedule(name="Always cheap", flat_monthly_gbp=D("1"))
        dearer = PlatformFeeSchedule(name="Always dear", flat_monthly_gbp=D("5"))
        self.assertIsNone(find_crossover_portfolio_gbp(cheaper, dearer))
        self.assertIsNone(find_crossover_portfolio_gbp(flat(), flat()))

    def test_crossover_respects_cap(self):
        capped = PlatformFeeSchedule(
            name="Capped",
            custody_tiers=(FeeTier(None, D("0.25")),),
            annual_custody_cap_gbp=D("100"),
        )
        subscription = PlatformFeeSchedule(
            name="Subscription", flat_monthly_gbp=D("10")
        )
        # 0.25% reaches the £100 cap at £40,000 and stays there, below £120.
        self.assertIsNone(find_crossover_portfolio_gbp(subscription, capped))
        lower_flat = PlatformFeeSchedule(name="Lower flat", flat_monthly_gbp=D("5"))
        # £60/year equals 0.25% at £24,000, before the cap.
        self.assertEqual(
            find_crossover_portfolio_gbp(lower_flat, capped),
            D("24000.00"),
        )


class ProjectionTests(unittest.TestCase):
    def test_only_contribution_at_horizon_has_no_return(self):
        result = project_fee_drag_over_horizon(0, 1000, 1, 5, 0)
        self.assertIsNone(result.effective_net_cagr_pct)
        self.assertEqual(result.net_final_gbp, 1000)

    def test_one_year_separates_direct_fees_from_compounding(self):
        result = project_fee_drag_over_horizon(
            D("10000"),
            D("0"),
            1,
            D("10"),
            D("1"),
        )
        self.assertEqual(result.gross_final_gbp, D("11000"))
        self.assertEqual(result.net_final_gbp, D("10890"))
        self.assertEqual(result.total_direct_fees_paid_gbp, D("110"))
        self.assertEqual(result.total_wealth_drag_gbp, D("110"))
        self.assertEqual(result.lost_compounding_gbp, D("0"))
        self.assertEqual(result.wealth_drag_pct_of_gross_gain, D("11"))
        self.assertEqual(result.effective_net_cagr_pct, D("8.900000"))

    def test_second_year_lost_compounding(self):
        result = project_fee_drag_over_horizon(
            D("10000"),
            D("0"),
            2,
            D("10"),
            D("1"),
        )
        self.assertEqual(result.gross_final_gbp, D("12100"))
        self.assertEqual(result.net_final_gbp, D("11859.21"))
        self.assertEqual(result.total_direct_fees_paid_gbp, D("229.79"))
        self.assertEqual(result.total_wealth_drag_gbp, D("240.79"))
        self.assertEqual(result.lost_compounding_gbp, D("11"))
        self.assertEqual(
            result.lost_compounding_gbp,
            result.total_wealth_drag_gbp - result.total_direct_fees_paid_gbp,
        )
        self.assertEqual(len(result.yearly), 2)
        self.assertEqual(result.yearly[1].year, 2)

    def test_contribution_is_added_after_fees(self):
        result = project_fee_drag_over_horizon(
            D("1000"),
            D("100"),
            1,
            D("0"),
            D("0"),
            platform_flat_annual_gbp=D("10"),
        )
        self.assertEqual(result.gross_final_gbp, D("1100"))
        self.assertEqual(result.net_final_gbp, D("1090"))
        self.assertEqual(result.total_direct_fees_paid_gbp, D("10"))
        self.assertEqual(result.total_contributions_gbp, D("1100"))

    def test_flat_fee_cannot_exceed_balance(self):
        result = project_fee_drag_over_horizon(
            D("5"),
            D("0"),
            1,
            D("0"),
            D("0"),
            platform_flat_annual_gbp=D("50"),
        )
        self.assertEqual(result.net_final_gbp, D("0"))
        self.assertEqual(result.total_direct_fees_paid_gbp, D("5"))

    def test_zero_fees_match_gross(self):
        result = project_fee_drag_over_horizon(
            D("1000"),
            D("100"),
            5,
            D("7"),
            D("0"),
        )
        self.assertEqual(result.gross_final_gbp, result.net_final_gbp)
        self.assertEqual(result.total_wealth_drag_gbp, D("0"))
        self.assertEqual(result.total_direct_fees_paid_gbp, D("0"))
        self.assertEqual(result.lost_compounding_gbp, D("0"))

    def test_projection_rejects_float_and_invalid_years(self):
        with self.assertRaises(TypeError):
            project_fee_drag_over_horizon(
                cast(Any, 1000.0), D("0"), 1, D("5"), D("0.2")
            )
        with self.assertRaises(FeeDragInputError):
            project_fee_drag_over_horizon(D("1000"), D("0"), 0, D("5"), D("0.2"))
        with self.assertRaises(FeeDragInputError):
            project_fee_drag_over_horizon(D("1000"), D("0"), 1, D("-100"), D("0.2"))
        with self.assertRaises(TypeError):
            bad_years: Any = 1.5
            project_fee_drag_over_horizon(
                D("1000"), D("0"), bad_years, D("5"), D("0.2")
            )

    def test_projection_serializes_decimals_as_strings(self):
        result = project_fee_drag_over_horizon(
            D("10000"),
            D("1200"),
            3,
            D("6"),
            D("0.22"),
            platform_annual_pct=D("0.15"),
            platform_flat_annual_gbp=D("24"),
        )
        payload = result.to_dict()
        self.assertIsInstance(payload["net_final_gbp"], str)
        self.assertIsInstance(payload["yearly"][0]["fees_paid_gbp"], str)
        self.assertGreater(result.total_direct_fees_paid_gbp, D("0"))
        self.assertGreaterEqual(result.lost_compounding_gbp, D("0"))
        self.assertIsNotNone(result.effective_net_cagr_pct)


if __name__ == "__main__":
    unittest.main()
