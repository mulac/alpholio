"""Synthetic tests for the standalone tax-aware rebalancing planner."""

import json
import unittest
from decimal import Decimal as D

from alpholio.rebalance import (
    BedAndIsaPlan,
    ConcentrationTrimPlan,
    Holding,
    RebalanceInputError,
    RebalancePlan,
    effective_n,
    hhi,
    plan_bed_and_isa,
    plan_concentration_trim,
    plan_rebalance,
)

ISA = "SYN-ISA-1"
GIA = "SYN-GIA-1"
SIPP = "SYN-SIPP-1"


def h(symbol, account, wrapper, value, cost=None):
    row = {
        "symbol": symbol,
        "account_id": account,
        "wrapper": wrapper,
        "market_value_gbp": D(value),
    }
    if cost is not None:
        row["cost_basis_gbp"] = D(cost)
    return row


def sells(plan):
    return [o for o in plan.orders if o.action == "sell"]


def buys(plan):
    return [o for o in plan.orders if o.action == "buy"]


class InputValidationTests(unittest.TestCase):
    def test_float_market_value_rejected(self):
        bad = h("SYNA", ISA, "isa", "100")
        bad["market_value_gbp"] = 100.0
        with self.assertRaises(RebalanceInputError):
            plan_rebalance([bad], {"SYNA": D(1)})

    def test_float_target_weight_and_cash_rejected(self):
        rows = [h("SYNA", ISA, "isa", "100")]
        with self.assertRaises(RebalanceInputError):
            plan_rebalance(rows, {"SYNA": 1.0})
        with self.assertRaises(RebalanceInputError):
            plan_rebalance(rows, {"SYNA": D(1)}, new_cash_gbp=10.5)
        with self.assertRaises(RebalanceInputError):
            plan_bed_and_isa([], remaining_isa_allowance_gbp=100.0)
        with self.assertRaises(RebalanceInputError):
            plan_concentration_trim(rows, "SYNA", 0.25, 4, {"SYNB": D(1)})

    def test_bool_and_nan_rejected(self):
        rows = [h("SYNA", ISA, "isa", "100")]
        with self.assertRaises(RebalanceInputError):
            plan_rebalance(rows, {"SYNA": D(1)}, new_cash_gbp=True)
        with self.assertRaises(RebalanceInputError):
            plan_rebalance(rows, {"SYNA": D(1)}, drift_band=D("NaN"))

    def test_weights_must_sum_to_one(self):
        rows = [h("SYNA", ISA, "isa", "100")]
        for weights in ({"SYNA": D("0.6"), "SYNB": D("0.3")}, {"SYNA": D("1.2")}):
            with self.assertRaises(RebalanceInputError):
                plan_rebalance(rows, weights)
        with self.assertRaises(RebalanceInputError):
            plan_rebalance(rows, {"SYNA": D("1.1"), "SYNB": D("-0.1")})
        with self.assertRaises(RebalanceInputError):
            plan_concentration_trim(
                rows, "SYNA", D("0.5"), 2, {"SYNB": D("0.5"), "SYNC": D("0.2")}
            )

    def test_negative_cash_and_bad_wrapper_rejected(self):
        rows = [h("SYNA", ISA, "isa", "100")]
        with self.assertRaises(RebalanceInputError):
            plan_rebalance(rows, {"SYNA": D(1)}, new_cash_gbp=D(-1))
        with self.assertRaises(RebalanceInputError):
            plan_rebalance([h("SYNA", ISA, "offshore", "100")], {"SYNA": D(1)})

    def test_string_and_int_amounts_accepted(self):
        rows = [dict(h("SYNA", ISA, "isa", "100"), market_value_gbp="100")]
        plan = plan_rebalance(rows, {"SYNA": "1"}, new_cash_gbp=0)
        self.assertEqual(plan.orders, [])

    def test_dataclass_holdings_accepted(self):
        rows = [Holding("SYNA", ISA, "isa", D("100"), D("90"))]
        plan = plan_rebalance(rows, {"SYNA": D(1)})
        self.assertIsInstance(plan, RebalancePlan)


class RebalanceTests(unittest.TestCase):
    def test_already_balanced_produces_no_orders(self):
        rows = [h("SYNA", ISA, "isa", "600"), h("SYNB", ISA, "isa", "400")]
        plan = plan_rebalance(rows, {"SYNA": D("0.6"), "SYNB": D("0.4")})
        self.assertEqual(plan.orders, [])
        self.assertEqual(plan.total_turnover_gbp, D("0.00"))

    def test_cash_flow_only_deploys_into_underweight_sleeves(self):
        # 7000 / 3000 vs 50/50 target. 1000 new cash all goes to SYNB.
        rows = [h("SYNA", ISA, "isa", "7000"), h("SYNB", ISA, "isa", "3000")]
        plan = plan_rebalance(
            rows,
            {"SYNA": D("0.5"), "SYNB": D("0.5")},
            new_cash_gbp=D("1000"),
            allow_sells=False,
        )
        self.assertEqual(sells(plan), [])
        self.assertEqual(
            [(o.symbol, o.amount_gbp) for o in buys(plan)], [("SYNB", D("1000.00"))]
        )
        self.assertEqual(plan.post_trade_weights["SYNB"], D("0.36363636"))
        self.assertEqual(plan.cash_deployed_gbp, D("1000.00"))
        self.assertEqual(plan.undeployed_cash_gbp, D("0.00"))

    def test_cash_flow_splits_proportionally_across_underweights(self):
        rows = [
            h("SYNA", ISA, "isa", "8000"),
            h("SYNB", ISA, "isa", "1500"),
            h("SYNC", ISA, "isa", "500"),
        ]
        targets = {"SYNA": D("0.4"), "SYNB": D("0.3"), "SYNC": D("0.3")}
        # Total 11000. Targets 4400 / 3300 / 3300. Gaps: SYNB 1800, SYNC 2800.
        plan = plan_rebalance(rows, targets, new_cash_gbp=D("1000"), allow_sells=False)
        amounts = {o.symbol: o.amount_gbp for o in buys(plan)}
        self.assertEqual(amounts["SYNB"], D("391.30"))
        self.assertEqual(amounts["SYNC"], D("608.70"))
        self.assertNotIn("SYNA", amounts)

    def test_cash_closes_gap_without_sells(self):
        rows = [h("SYNA", ISA, "isa", "6000"), h("SYNB", ISA, "isa", "2000")]
        plan = plan_rebalance(
            rows, {"SYNA": D("0.6"), "SYNB": D("0.4")}, new_cash_gbp=D("2000")
        )
        self.assertEqual(sells(plan), [])
        self.assertEqual(plan.post_trade_weights["SYNA"], D("0.60000000"))
        self.assertEqual(plan.post_trade_weights["SYNB"], D("0.40000000"))

    def test_surplus_cash_invested_pro_rata(self):
        rows = [h("SYNA", ISA, "isa", "5000"), h("SYNB", ISA, "isa", "5000")]
        plan = plan_rebalance(
            rows, {"SYNA": D("0.5"), "SYNB": D("0.5")}, new_cash_gbp=D("2000")
        )
        amounts = {o.symbol: o.amount_gbp for o in buys(plan)}
        self.assertEqual(amounts, {"SYNA": D("1000.00"), "SYNB": D("1000.00")})
        self.assertEqual(plan.undeployed_cash_gbp, D("0.00"))

    def test_sells_restore_targets_when_cash_is_insufficient(self):
        rows = [h("SYNA", ISA, "isa", "8000"), h("SYNB", ISA, "isa", "2000")]
        plan = plan_rebalance(rows, {"SYNA": D("0.5"), "SYNB": D("0.5")})
        self.assertEqual(
            [(o.symbol, o.amount_gbp) for o in sells(plan)], [("SYNA", D("3000.00"))]
        )
        self.assertEqual(
            [(o.symbol, o.amount_gbp) for o in buys(plan)], [("SYNB", D("3000.00"))]
        )
        self.assertEqual(plan.post_trade_weights["SYNB"], D("0.50000000"))
        self.assertEqual(plan.total_turnover_gbp, D("6000.00"))

    def test_isa_trimmed_before_gia(self):
        rows = [
            h("SYNA", GIA, "gia", "4000", "1000"),
            h("SYNA", ISA, "isa", "4000", "3900"),
            h("SYNB", ISA, "isa", "2000"),
        ]
        plan = plan_rebalance(rows, {"SYNA": D("0.5"), "SYNB": D("0.5")})
        sold = sells(plan)
        self.assertEqual(len(sold), 1)
        self.assertEqual(sold[0].wrapper, "isa")
        self.assertEqual(sold[0].amount_gbp, D("3000.00"))
        self.assertEqual(sold[0].estimated_gain_gbp, D("0"))
        self.assertEqual(plan.estimated_realized_taxable_gain_gbp, D("0.00"))
        # Proceeds reinvested inside the same ISA account.
        self.assertEqual(buys(plan)[0].account_id, ISA)

    def test_sipp_counts_as_sheltered(self):
        rows = [
            h("SYNA", GIA, "gia", "3000", "1000"),
            h("SYNA", SIPP, "sipp", "3000"),
            h("SYNB", GIA, "gia", "2000"),
        ]
        plan = plan_rebalance(rows, {"SYNA": D("0.5"), "SYNB": D("0.5")})
        self.assertEqual([o.wrapper for o in sells(plan)], ["sipp"])

    def test_gia_loss_lots_sold_before_gain_lots(self):
        rows = [
            h("SYNA", "SYN-GIA-GAIN", "gia", "3000", "1500"),  # +50%
            h("SYNA", "SYN-GIA-LOSS", "gia", "3000", "3600"),  # -20%
            h("SYNA", "SYN-GIA-SMALL", "gia", "2000", "1800"),  # +10%
            h("SYNB", GIA, "gia", "0"),
        ]
        # SYNA 8000 of 8000. Target 50/50 -> sell 4000 of SYNA.
        plan = plan_rebalance(
            rows, {"SYNA": D("0.5"), "SYNB": D("0.5")}, drift_band=D("0")
        )
        sold = sells(plan)
        self.assertEqual(
            [(o.account_id, o.amount_gbp) for o in sold],
            [("SYN-GIA-LOSS", D("3000.00")), ("SYN-GIA-SMALL", D("1000.00"))],
        )
        self.assertEqual(sold[0].estimated_gain_gbp, D("-600.00"))
        self.assertEqual(sold[1].estimated_gain_gbp, D("100.00"))
        self.assertEqual(plan.estimated_realized_taxable_gain_gbp, D("-500.00"))

    def test_drift_band_skips_small_drift(self):
        rows = [h("SYNA", ISA, "isa", "5050"), h("SYNB", ISA, "isa", "4950")]
        plan = plan_rebalance(rows, {"SYNA": D("0.5"), "SYNB": D("0.5")})
        self.assertEqual(plan.orders, [])

    def test_min_trade_skips_tiny_trades(self):
        rows = [h("SYNA", ISA, "isa", "600"), h("SYNB", ISA, "isa", "400")]
        plan = plan_rebalance(
            rows,
            {"SYNA": D("0.5"), "SYNB": D("0.5")},
            min_trade_gbp=D("500"),
            drift_band=D("0"),
        )
        self.assertEqual(plan.orders, [])

    def test_new_cash_lands_in_requested_wrapper(self):
        rows = [h("SYNA", GIA, "gia", "6000"), h("SYNB", GIA, "gia", "2000")]
        plan = plan_rebalance(
            rows,
            {"SYNA": D("0.6"), "SYNB": D("0.4")},
            new_cash_gbp=D("2000"),
            new_cash_wrapper="gia",
        )
        self.assertEqual(buys(plan)[0].wrapper, "gia")
        self.assertEqual(buys(plan)[0].account_id, GIA)

    def test_hhi_improves_after_rebalance(self):
        rows = [h("SYNA", ISA, "isa", "9000"), h("SYNB", ISA, "isa", "1000")]
        plan = plan_rebalance(rows, {"SYNA": D("0.5"), "SYNB": D("0.5")})
        self.assertEqual(plan.pre_hhi, D("0.82000000"))
        self.assertEqual(plan.post_hhi, D("0.50000000"))
        self.assertEqual(plan.post_effective_n, D("2.00000000"))
        self.assertGreater(plan.post_effective_n, plan.pre_effective_n)

    def test_empty_portfolio_with_cash(self):
        plan = plan_rebalance(
            [], {"SYNA": D("0.5"), "SYNB": D("0.5")}, new_cash_gbp=D("1000")
        )
        self.assertEqual(sum((o.amount_gbp for o in buys(plan)), D(0)), D("1000.00"))

    def test_off_target_holding_is_sold_when_allowed(self):
        rows = [h("SYNA", ISA, "isa", "5000"), h("OLDX", ISA, "isa", "5000")]
        plan = plan_rebalance(rows, {"SYNA": D(1)})
        self.assertEqual(
            [(o.symbol, o.amount_gbp) for o in sells(plan)], [("OLDX", D("5000.00"))]
        )

    def test_dropped_small_reinvestment_buys_stay_as_cash(self):
        rows = [
            h("SYNA", ISA, "isa", "5000"),
            h("SYNB", GIA, "gia", "3000", "2000"),
            h("SYNC", ISA, "isa", "1000"),
            h("SYND", ISA, "isa", "1000"),
        ]
        targets = {s: D("0.25") for s in ("SYNA", "SYNB", "SYNC", "SYND")}
        plan = plan_rebalance(rows, targets, min_trade_gbp=D("300"), drift_band=D("0"))
        self.assertEqual(
            [o.amount_gbp for o in buys(plan)], [D("1250.00"), D("1250.00")]
        )
        self.assertEqual(plan.post_trade_weights["(new cash)"], D("0.05000000"))
        self.assertEqual(plan.post_trade_weights["SYNC"], D("0.22500000"))

    def test_to_dict_is_json_serializable(self):
        rows = [h("SYNA", ISA, "isa", "8000"), h("SYNB", GIA, "gia", "2000", "2500")]
        plan = plan_rebalance(rows, {"SYNA": D("0.5"), "SYNB": D("0.5")})
        encoded = json.dumps(plan.to_dict())
        decoded = json.loads(encoded)
        self.assertEqual(decoded["total_value_gbp"], "10000.00")
        self.assertIsInstance(decoded["orders"][0]["amount_gbp"], str)


class BedAndIsaTests(unittest.TestCase):
    def lots(self):
        return [
            h("SYNGROW", GIA, "gia", "10000", "6000"),  # +40%
            h("SYNLOSS", GIA, "gia", "5000", "6000"),  # -20%
            h("SYNLOW", GIA, "gia", "8000", "7600"),  # +5%
        ]

    def test_losses_and_low_gains_first_full_mode(self):
        plan = plan_bed_and_isa(self.lots(), remaining_isa_allowance_gbp=D("12000"))
        self.assertEqual(
            [(s.symbol, s.sell_gbp) for s in plan.sales],
            [("SYNLOSS", D("5000.00")), ("SYNLOW", D("7000.00"))],
        )
        self.assertTrue(plan.sales[1].partial)
        self.assertEqual(plan.total_sheltered_gbp, D("12000.00"))
        self.assertEqual(plan.remaining_isa_allowance_gbp, D("0.00"))
        # Loss -1000, low gain 7000 * 0.05 = 350. Net -650.
        self.assertEqual(plan.realized_losses_gbp, D("1000.00"))
        self.assertEqual(plan.realized_gains_gbp, D("350.00"))
        self.assertEqual(plan.net_realized_gain_gbp, D("-650.00"))
        self.assertEqual(plan.estimated_cgt_gbp, D("0.00"))

    def test_full_mode_reports_cgt_above_aea(self):
        lots = [h("SYNGROW", GIA, "gia", "20000", "10000")]  # 50% gain
        plan = plan_bed_and_isa(lots)
        self.assertEqual(plan.total_sheltered_gbp, D("20000.00"))
        self.assertEqual(plan.net_realized_gain_gbp, D("10000.00"))
        self.assertEqual(plan.aea_used_gbp, D("3000.00"))
        self.assertEqual(plan.estimated_cgt_gbp, D("1680.00"))  # 7000 * 24%
        basic = plan_bed_and_isa(lots, cgt_rate=D("0.18"))
        self.assertEqual(basic.estimated_cgt_gbp, D("1260.00"))

    def test_zero_cgt_mode_caps_net_gain_at_aea(self):
        lots = [h("SYNGROW", GIA, "gia", "20000", "10000")]  # 50% gain
        plan = plan_bed_and_isa(lots, zero_cgt_only=True)
        # 3000 gain budget / 0.5 = 6000 sold.
        self.assertEqual(plan.total_sheltered_gbp, D("6000.00"))
        self.assertEqual(plan.net_realized_gain_gbp, D("3000.00"))
        self.assertEqual(plan.estimated_cgt_gbp, D("0.00"))
        self.assertEqual(plan.remaining_aea_gbp, D("0.00"))
        self.assertTrue(plan.sales[0].partial)

    def test_zero_cgt_mode_uses_losses_to_offset_gains(self):
        lots = [
            h("SYNLOSS", GIA, "gia", "4000", "5000"),  # -1000
            h("SYNGROW", GIA, "gia", "20000", "10000"),  # 50%
        ]
        plan = plan_bed_and_isa(lots, zero_cgt_only=True)
        by_symbol = {s.symbol: s.sell_gbp for s in plan.sales}
        self.assertEqual(by_symbol["SYNLOSS"], D("4000.00"))
        # Budget 3000 + 1000 loss = 4000 gain -> 8000 of the growth lot.
        self.assertEqual(by_symbol["SYNGROW"], D("8000.00"))
        self.assertEqual(plan.net_realized_gain_gbp, D("3000.00"))
        self.assertEqual(plan.estimated_cgt_gbp, D("0.00"))

    def test_priority_symbols_sheltered_first(self):
        plan = plan_bed_and_isa(
            self.lots(),
            remaining_isa_allowance_gbp=D("10000"),
            priority_symbols=["SYNGROW"],
        )
        self.assertEqual(plan.sales[0].symbol, "SYNGROW")
        self.assertTrue(plan.sales[0].priority)
        self.assertEqual(plan.total_sheltered_gbp, D("10000.00"))

    def test_zero_allowance_and_lisa_exhausted_allowance(self):
        plan = plan_bed_and_isa(self.lots(), remaining_isa_allowance_gbp=D(0))
        self.assertEqual(plan.sales, [])
        self.assertEqual(plan.total_sheltered_gbp, D("0.00"))
        self.assertEqual(plan.remaining_isa_allowance_gbp, D("0.00"))
        self.assertTrue(any("No ISA allowance" in n for n in plan.notes))
        self.assertEqual(plan.warnings, [])

    def test_partial_allowance_smaller_than_first_lot(self):
        lots = [h("SYNLOSS", GIA, "gia", "5000", "6000")]
        plan = plan_bed_and_isa(lots, remaining_isa_allowance_gbp=D("1500"))
        self.assertEqual(plan.sales[0].sell_gbp, D("1500.00"))
        self.assertTrue(plan.sales[0].partial)
        self.assertEqual(plan.realized_losses_gbp, D("300.00"))

    def test_bed_and_breakfast_note_and_gia_rebuy_warning(self):
        plan = plan_bed_and_isa(self.lots())
        self.assertTrue(any("s.106A" in n and "ISA" in n for n in plan.notes))
        self.assertTrue(any("30 days" in w and "GIA" in w for w in plan.warnings))

    def test_non_gia_or_missing_cost_rejected(self):
        with self.assertRaises(RebalanceInputError):
            plan_bed_and_isa([h("SYNA", ISA, "isa", "100", "50")])
        with self.assertRaises(RebalanceInputError):
            plan_bed_and_isa([h("SYNA", GIA, "gia", "100")])

    def test_to_dict_is_json_serializable(self):
        plan = plan_bed_and_isa(self.lots())
        self.assertIsInstance(plan, BedAndIsaPlan)
        decoded = json.loads(json.dumps(plan.to_dict()))
        self.assertIn("sales", decoded)
        self.assertIsInstance(decoded["estimated_cgt_gbp"], str)


class ConcentrationTrimTests(unittest.TestCase):
    def rows(self):
        return [
            h("SYNBIG", GIA, "gia", "6000", "3000"),
            h("SYNWIDE", ISA, "isa", "3000"),
            h("SYNBOND", ISA, "isa", "1000"),
        ]

    def test_four_tranche_glidepath(self):
        plan = plan_concentration_trim(
            self.rows(),
            "SYNBIG",
            D("0.25"),
            4,
            {"SYNWIDE": D("0.75"), "SYNBOND": D("0.25")},
        )
        self.assertIsInstance(plan, ConcentrationTrimPlan)
        self.assertEqual(plan.start_weight, D("0.60000000"))
        self.assertEqual(len(plan.tranches), 4)
        weights = [t.target_weight for t in plan.tranches]
        expected = [D("0.5125"), D("0.4250"), D("0.3375"), D("0.2500")]
        for got, want in zip(weights, expected, strict=True):
            self.assertAlmostEqual(got, want, places=6)
        for t in plan.tranches:
            self.assertEqual(t.sell_gbp, D("875.00"))
            self.assertEqual(t.reinvest["SYNWIDE"], D("656.25"))
            self.assertEqual(t.reinvest["SYNBOND"], D("218.75"))
        self.assertEqual(plan.total_sold_gbp, D("3500.00"))
        self.assertEqual(plan.end_weight, D("0.25000000"))

    def test_hhi_decreases_monotonically(self):
        # Reinvest across four diversified synthetic funds so no sleeve dominates.
        plan = plan_concentration_trim(
            self.rows(),
            "SYNBIG",
            D("0.25"),
            4,
            {
                "SYNWIDE": D("0.25"),
                "SYNBOND": D("0.25"),
                "SYNGLOB": D("0.25"),
                "SYNEMRG": D("0.25"),
            },
        )
        series = [plan.start_hhi] + [t.hhi for t in plan.tranches]
        for before, after in zip(series, series[1:], strict=False):
            self.assertLess(after, before)
        ns = [t.effective_n for t in plan.tranches]
        self.assertEqual(ns, sorted(ns))

    def test_cgt_zero_inside_isa_and_aea_applied_in_gia(self):
        isa_rows = [
            h("SYNBIG", ISA, "isa", "6000", "1000"),
            h("SYNWIDE", ISA, "isa", "4000"),
        ]
        plan = plan_concentration_trim(
            isa_rows, "SYNBIG", D("0.2"), 2, {"SYNWIDE": D(1)}
        )
        self.assertEqual(
            [t.estimated_cgt_gbp for t in plan.tranches], [D("0.00"), D("0.00")]
        )

        gia_rows = [
            h("SYNBIG", GIA, "gia", "6000", "3000"),
            h("SYNWIDE", ISA, "isa", "4000"),
        ]
        plan = plan_concentration_trim(
            gia_rows,
            "SYNBIG",
            D("0.2"),
            2,
            {"SYNWIDE": D(1)},
            remaining_cgt_aea_gbp=D("500"),
        )
        # Each tranche sells 2000 with 50% gain = 1000 gain.
        first, second = plan.tranches
        self.assertEqual(first.realized_taxable_gain_gbp, D("1000.00"))
        self.assertEqual(first.aea_used_gbp, D("500.00"))
        self.assertEqual(first.estimated_cgt_gbp, D("120.00"))
        self.assertEqual(second.aea_used_gbp, D("0.00"))
        self.assertEqual(second.estimated_cgt_gbp, D("240.00"))
        self.assertEqual(plan.total_estimated_cgt_gbp, D("360.00"))

    def test_sheltered_lots_trimmed_before_gia_lots(self):
        rows = [
            h("SYNBIG", GIA, "gia", "3000", "1000"),
            h("SYNBIG", ISA, "isa", "3000", "1000"),
            h("SYNWIDE", ISA, "isa", "4000"),
        ]
        plan = plan_concentration_trim(rows, "SYNBIG", D("0.3"), 1, {"SYNWIDE": D(1)})
        self.assertEqual(plan.tranches[0].sold_by_wrapper, {"isa": D("3000.00")})
        self.assertEqual(plan.tranches[0].estimated_cgt_gbp, D("0.00"))

    def test_already_below_cap_returns_no_tranches(self):
        rows = [h("SYNBIG", ISA, "isa", "1000"), h("SYNWIDE", ISA, "isa", "9000")]
        plan = plan_concentration_trim(rows, "SYNBIG", D("0.25"), 4, {"SYNWIDE": D(1)})
        self.assertEqual(plan.tranches, [])
        self.assertEqual(plan.start_weight, plan.end_weight)

    def test_invalid_tranches_rejected(self):
        with self.assertRaises(RebalanceInputError):
            plan_concentration_trim(
                self.rows(),
                "SYNBIG",
                D("0.25"),
                "4",  # pyright: ignore[reportArgumentType]
                {"SYNWIDE": D(1)},
            )
        for bad in (0, -1, True):
            with self.assertRaises(RebalanceInputError):
                plan_concentration_trim(
                    self.rows(), "SYNBIG", D("0.25"), bad, {"SYNWIDE": D(1)}
                )

    def test_reinvesting_into_target_is_compensated(self):
        plan = plan_concentration_trim(
            self.rows(),
            "SYNBIG",
            D("0.25"),
            1,
            {"SYNBIG": D("0.2"), "SYNWIDE": D("0.8")},
        )
        # Selling 3500 / 0.8 = 4375, of which 875 is rebought into SYNBIG.
        self.assertEqual(plan.tranches[0].sell_gbp, D("4375.00"))
        self.assertAlmostEqual(plan.end_weight, D("0.25"), places=6)

    def test_to_dict_is_json_serializable(self):
        plan = plan_concentration_trim(
            self.rows(), "SYNBIG", D("0.25"), 3, {"SYNWIDE": D(1)}
        )
        decoded = json.loads(json.dumps(plan.to_dict()))
        self.assertEqual(len(decoded["tranches"]), 3)


class MetricTests(unittest.TestCase):
    def test_hhi_and_effective_n(self):
        self.assertEqual(hhi({"A": D(1), "B": D(1)}), D("0.50000000"))
        self.assertEqual(effective_n(D("0.5")), D("2.00000000"))
        self.assertEqual(hhi({}), D(0))


if __name__ == "__main__":
    unittest.main()
