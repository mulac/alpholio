"""Synthetic tests for the Bed & ISA optimiser (no personal data)."""

import unittest
from dataclasses import FrozenInstanceError
from decimal import Decimal

from alpholio.bed_and_isa import (
    BedAndIsaConfig,
    GiaHolding,
    calculate_holding_gain_profile,
    compare_bed_and_isa_vs_hold,
    plan_bed_and_isa,
    project_multi_year_sheltering,
)


def holding(
    symbol="ETF-A",
    shares="100",
    price="100",
    cost="8000",
    div="2",
    growth="4",
    stamp="0",
    fx="0.15",
    eligible=True,
):
    return GiaHolding(
        symbol=symbol,
        shares=Decimal(shares),
        price_gbp=Decimal(price),
        section_104_cost_gbp=Decimal(cost),
        expected_dividend_yield_pct=Decimal(div),
        expected_annual_growth_pct=Decimal(growth),
        stamp_duty_pct=Decimal(stamp),
        fx_and_spread_cost_pct=Decimal(fx),
        is_isa_eligible=eligible,
    )


def is_penny(value):
    return value == value.quantize(Decimal("0.01"))


class DataclassTests(unittest.TestCase):
    def test_defaults_and_frozen(self):
        h = GiaHolding(
            symbol="ETF-A",
            shares=Decimal("10"),
            price_gbp=Decimal("5"),
            section_104_cost_gbp=Decimal("40"),
            expected_dividend_yield_pct=Decimal("1"),
            expected_annual_growth_pct=Decimal("3"),
        )
        self.assertEqual(h.stamp_duty_pct, Decimal("0"))
        self.assertEqual(h.fx_and_spread_cost_pct, Decimal("0.15"))
        self.assertTrue(h.is_isa_eligible)
        with self.assertRaises(FrozenInstanceError):
            h.shares = Decimal("1")  # pyright: ignore[reportAttributeAccessIssue]
        cfg = BedAndIsaConfig()
        self.assertEqual(cfg.isa_allowance_remaining_gbp, Decimal("20000"))
        self.assertEqual(cfg.cgt_annual_exempt_remaining_gbp, Decimal("3000"))
        self.assertEqual(cfg.cgt_rate_pct, Decimal("24"))
        self.assertEqual(cfg.dividend_tax_rate_pct, Decimal("35.75"))
        self.assertFalse(cfg.allow_taxable_gain)
        self.assertEqual(cfg.min_trade_gbp, Decimal("100"))

    def test_cgt_rate_validation(self):
        for bad in ("-1", "100.01"):
            with self.assertRaises(ValueError):
                BedAndIsaConfig(cgt_rate_pct=Decimal(bad))
        BedAndIsaConfig(cgt_rate_pct=Decimal("0"))
        BedAndIsaConfig(cgt_rate_pct=Decimal("100"))

    def test_float_rejected(self):
        with self.assertRaises(TypeError):
            GiaHolding(
                symbol="ETF-A",
                shares=1.5,  # pyright: ignore[reportArgumentType]
                price_gbp=Decimal("5"),
                section_104_cost_gbp=Decimal("40"),
                expected_dividend_yield_pct=Decimal("1"),
                expected_annual_growth_pct=Decimal("3"),
            )
        with self.assertRaises(TypeError):
            BedAndIsaConfig(isa_allowance_remaining_gbp=20000.0)  # pyright: ignore[reportArgumentType]

    def test_negative_inputs_rejected(self):
        with self.assertRaises(ValueError):
            holding(shares="-1")
        with self.assertRaises(ValueError):
            BedAndIsaConfig(isa_allowance_remaining_gbp=Decimal("-1"))


class GainProfileTests(unittest.TestCase):
    def test_gain_profile(self):
        p = calculate_holding_gain_profile(holding())
        self.assertEqual(p["market_value_gbp"], Decimal("10000.00"))
        self.assertEqual(p["unrealised_gain_gbp"], Decimal("2000.00"))
        self.assertEqual(p["gain_ratio"], Decimal("0.200000"))
        self.assertEqual(p["friction_per_pound"], Decimal("0.001500"))
        # 2% * 35.75% + 4% * 24% = 0.00715 + 0.0096
        self.assertEqual(p["annual_tax_drag_per_pound"], Decimal("0.016750"))
        for v in p.values():
            self.assertIsInstance(v, Decimal)

    def test_loss_profile_and_zero_value(self):
        p = calculate_holding_gain_profile(holding(cost="12500"))
        self.assertEqual(p["unrealised_gain_gbp"], Decimal("-2500.00"))
        self.assertEqual(p["gain_ratio"], Decimal("-0.250000"))
        z = calculate_holding_gain_profile(holding(shares="0"))
        self.assertEqual(z["gain_ratio"], Decimal("0.000000"))


class PlanTests(unittest.TestCase):
    def test_cannot_cherry_pick_losses_within_one_pool(self):
        with self.assertRaisesRegex(ValueError, "one pooled"):
            plan_bed_and_isa([holding("ABC", cost="15000"), holding(" abc ", cost="5000")])

    def test_external_cgt_is_charged_once(self):
        external = compare_bed_and_isa_vs_hold(holding(), 5000, 1)
        internal = compare_bed_and_isa_vs_hold(holding(), 5000, 1, pay_cgt_from_proceeds=True)
        self.assertEqual(external["external_cash_gbp"], Decimal(240))
        self.assertEqual(internal["external_cash_gbp"], 0)
        self.assertEqual(external["advantage_gbp"] - internal["advantage_gbp"], Decimal("14.40"))

    def test_full_transfer_within_allowances(self):
        plan = plan_bed_and_isa([holding()])
        self.assertEqual(len(plan.transfers), 1)
        t = plan.transfers[0]
        self.assertEqual(t.shares_to_sell, Decimal("100"))
        self.assertEqual(t.gross_proceeds_gbp, Decimal("10000.00"))
        self.assertEqual(t.cost_basis_disposed_gbp, Decimal("8000.00"))
        self.assertEqual(t.realised_gain_gbp, Decimal("2000.00"))
        self.assertEqual(t.transaction_friction_gbp, Decimal("15.00"))
        self.assertEqual(t.net_isa_contribution_gbp, Decimal("9985.00"))
        self.assertEqual(t.taxable_gain_gbp, Decimal("0"))
        self.assertEqual(t.estimated_cgt_gbp, Decimal("0.00"))
        self.assertEqual(plan.isa_allowance_unused_gbp, Decimal("10000.00"))
        self.assertEqual(plan.cgt_exempt_used_gbp, Decimal("2000.00"))
        self.assertGreater(t.annual_tax_saved_gbp, Decimal("0"))
        self.assertIsNotNone(t.payback_years)

    def test_isa_allowance_caps_proportionally(self):
        plan = plan_bed_and_isa(
            [holding(cost="10000")],
            BedAndIsaConfig(isa_allowance_remaining_gbp=Decimal("5000")),
        )
        t = plan.transfers[0]
        self.assertLessEqual(t.gross_proceeds_gbp, Decimal("5000"))
        self.assertEqual(t.shares_to_sell, Decimal("50"))
        self.assertEqual(t.cost_basis_disposed_gbp, Decimal("5000.00"))
        self.assertEqual(plan.isa_allowance_unused_gbp, Decimal("0.00"))

    def test_cgt_exempt_limits_gain_proportionally(self):
        # Value 100000, cost 50000, gain ratio 0.5. Exempt 3000 => gain 3000
        # => gross 6000.
        h = holding(shares="1000", price="100", cost="50000")
        plan = plan_bed_and_isa([h])
        t = plan.transfers[0]
        self.assertEqual(t.gross_proceeds_gbp, Decimal("6000.00"))
        self.assertEqual(t.realised_gain_gbp, Decimal("3000.00"))
        self.assertEqual(plan.taxable_gain_gbp, Decimal("0"))
        self.assertEqual(plan.estimated_cgt_gbp, Decimal("0.00"))

    def test_allow_taxable_gain_uses_isa_allowance(self):
        h = holding(shares="1000", price="100", cost="50000")
        plan = plan_bed_and_isa([h], BedAndIsaConfig(allow_taxable_gain=True))
        t = plan.transfers[0]
        self.assertEqual(t.gross_proceeds_gbp, Decimal("20000.00"))
        self.assertEqual(t.realised_gain_gbp, Decimal("10000.00"))
        self.assertEqual(plan.taxable_gain_gbp, Decimal("7000.00"))
        self.assertEqual(plan.estimated_cgt_gbp, Decimal("1680.00"))

    def test_losses_realised_first_and_free_headroom(self):
        loss = holding(symbol="LOSS", shares="100", price="50", cost="8000", div="1")
        gain = holding(symbol="GAIN", shares="1000", price="100", cost="50000")
        plan = plan_bed_and_isa([gain, loss])
        self.assertEqual(plan.transfers[0].symbol, "LOSS")
        self.assertEqual(plan.total_realised_loss_gbp, Decimal("3000.00"))
        gain_t = [t for t in plan.transfers if t.symbol == "GAIN"][0]
        # Headroom = 3000 exempt + 3000 loss = 6000 gain => gross 12000.
        self.assertEqual(gain_t.realised_gain_gbp, Decimal("6000.00"))
        self.assertEqual(plan.net_realised_gain_gbp, Decimal("3000.00"))
        self.assertEqual(plan.taxable_gain_gbp, Decimal("0"))

    def test_priority_prefers_high_drag_low_gain(self):
        low = holding(symbol="LOW", cost="9900", div="0.5", growth="1")
        high = holding(symbol="HIGH", cost="9900", div="5", growth="5")
        plan = plan_bed_and_isa(
            [low, high], BedAndIsaConfig(isa_allowance_remaining_gbp=Decimal("10000"))
        )
        self.assertEqual(plan.transfers[0].symbol, "HIGH")

    def test_skips_ineligible_and_zero(self):
        plan = plan_bed_and_isa(
            [
                holding(symbol="NOPE", eligible=False),
                holding(symbol="EMPTY", shares="0"),
                holding(symbol="OK"),
            ]
        )
        self.assertEqual([t.symbol for t in plan.transfers], ["OK"])
        joined = " | ".join(plan.skipped_reasons)
        self.assertIn("NOPE: not ISA eligible", joined)
        self.assertIn("EMPTY: zero market value", joined)

    def test_min_trade_skips_small_holding(self):
        plan = plan_bed_and_isa([holding(shares="1", price="50", cost="50")])
        self.assertEqual(plan.transfers, ())
        self.assertTrue(any("minimum trade" in r for r in plan.skipped_reasons))

    def test_stamp_duty_included_in_friction(self):
        plan = plan_bed_and_isa([holding(stamp="0.5", cost="10000")])
        t = plan.transfers[0]
        self.assertEqual(t.transaction_friction_gbp, Decimal("65.00"))
        self.assertEqual(t.net_isa_contribution_gbp, Decimal("9935.00"))

    def test_money_fields_are_decimal_pennies(self):
        plan = plan_bed_and_isa(
            [holding(shares="33.333", price="77.77", cost="1234.56")]
        )
        for t in plan.transfers:
            for name in (
                "gross_proceeds_gbp",
                "cost_basis_disposed_gbp",
                "realised_gain_gbp",
                "transaction_friction_gbp",
                "net_isa_contribution_gbp",
                "estimated_cgt_gbp",
                "annual_tax_saved_gbp",
            ):
                v = getattr(t, name)
                self.assertIsInstance(v, Decimal)
                self.assertTrue(is_penny(v), name)
            self.assertEqual(
                t.realised_gain_gbp,
                t.gross_proceeds_gbp - t.cost_basis_disposed_gbp,
            )
            self.assertEqual(
                t.net_isa_contribution_gbp,
                t.gross_proceeds_gbp - t.transaction_friction_gbp,
            )

    def test_empty_holdings(self):
        plan = plan_bed_and_isa([])
        self.assertEqual(plan.transfers, ())
        self.assertEqual(plan.total_gross_sold_gbp, Decimal("0"))
        self.assertEqual(plan.isa_allowance_unused_gbp, Decimal("20000"))


class MultiYearTests(unittest.TestCase):
    def test_projection_shelters_over_years(self):
        hs = [
            holding(symbol="BIG", shares="1000", price="100", cost="50000"),
            holding(symbol="SMALL", shares="50", price="100", cost="5000"),
        ]
        sched = project_multi_year_sheltering(hs, 5)
        self.assertEqual(len(sched.years), 5)
        self.assertEqual([y.year for y in sched.years], [1, 2, 3, 4, 5])
        for y in sched.years:
            self.assertLessEqual(y.plan.total_gross_sold_gbp, Decimal("20000"))
            self.assertEqual(y.plan.taxable_gain_gbp, Decimal("0"))
        self.assertGreater(sched.total_net_isa_funded_gbp, Decimal("0"))
        self.assertGreaterEqual(
            sched.years[-1].cumulative_tax_saved_gbp,
            sched.years[0].cumulative_tax_saved_gbp,
        )
        self.assertEqual(
            sched.cumulative_tax_saved_gbp, sched.years[-1].cumulative_tax_saved_gbp
        )

    def test_small_portfolio_fully_sheltered(self):
        sched = project_multi_year_sheltering([holding(cost="10000")], 2)
        self.assertTrue(sched.fully_sheltered)
        self.assertEqual(sched.gia_remaining_gbp, Decimal("0.00"))
        self.assertEqual(sched.years[1].plan.transfers, ())

    def test_invalid_years(self):
        with self.assertRaises(ValueError):
            project_multi_year_sheltering([holding()], 0)
        with self.assertRaises(TypeError):
            project_multi_year_sheltering([holding()], 1.5)  # pyright: ignore[reportArgumentType]


class CompareTests(unittest.TestCase):
    def test_compare_returns_decimals(self):
        out = compare_bed_and_isa_vs_hold(holding(), Decimal("5000"), 10)
        for v in out.values():
            self.assertIsInstance(v, Decimal)
        self.assertEqual(
            out["advantage_gbp"],
            out["bed_and_isa_terminal_gbp"] - out["hold_terminal_gbp"],
        )
        self.assertEqual(out["friction_gbp"], Decimal("7.50"))
        self.assertEqual(out["realised_gain_gbp"], Decimal("1000.00"))
        self.assertEqual(out["cgt_paid_now_gbp"], Decimal("240.00"))

    def test_long_horizon_high_yield_favours_isa(self):
        out = compare_bed_and_isa_vs_hold(
            holding(div="5", growth="3", cost="10000"), Decimal("10000"), 25
        )
        self.assertGreater(out["advantage_gbp"], Decimal("0"))

    def test_zero_years_costs_friction_and_cgt(self):
        out = compare_bed_and_isa_vs_hold(holding(), Decimal("10000"), 0)
        self.assertEqual(out["bed_and_isa_terminal_gbp"], Decimal("9505.00"))
        self.assertEqual(out["hold_terminal_gbp"], Decimal("9520.00"))

    def test_invalid_transfer(self):
        with self.assertRaises(ValueError):
            compare_bed_and_isa_vs_hold(holding(), Decimal("0"), 5)
        with self.assertRaises(ValueError):
            compare_bed_and_isa_vs_hold(holding(), Decimal("10000.01"), 5)


if __name__ == "__main__":
    unittest.main()
