"""Tests for the standalone stress-testing engine (synthetic portfolios only)."""

import json
import math
import unittest
from typing import Any, cast

from alpholio.scenarios import (
    STANDARD_SCENARIOS,
    CashHolding,
    EquityHolding,
    OptionHolding,
    StressScenario,
    analyze_concentration,
    black_scholes_price,
    holding_value_native,
    run_scenario,
    run_standard_scenarios,
)

FX_USD = 0.80  # synthetic GBP per USD


def option(kind: str = "call", **overrides: Any) -> OptionHolding:
    params = dict(
        underlying_symbol="CCC",
        option_type=kind,
        strike=100.0,
        time_to_expiry=1.0,
        implied_volatility=0.2,
        risk_free_rate=0.05,
        contracts=1.0,
        underlying_price=100.0,
        currency="USD",
        fx_rate_to_gbp=FX_USD,
    )
    params.update(overrides)
    return OptionHolding(**cast(Any, params))


def mixed_portfolio():
    return [
        EquityHolding("AAA", 100, 10.0, "GBP", 1.0),
        EquityHolding("BBB", 50, 20.0, "USD", FX_USD, beta=2.0),
        CashHolding("GBP", 500.0, 1.0),
        CashHolding("GBP", 1000.0, 1.0, modified_duration=8.0, symbol="GILT"),
        CashHolding("USD", 250.0, FX_USD),
        option("call", contracts=2),
        option("put", strike=90.0, contracts=-1),
    ]


class BlackScholesTests(unittest.TestCase):
    def test_known_reference_values(self):
        # Hull, Options, Futures and Other Derivatives: S=42, K=40, r=0.10,
        # sigma=0.20, T=0.5 -> call 4.76, put 0.81.
        call = black_scholes_price(42, 40, 0.5, 0.2, 0.10, "call")
        put = black_scholes_price(42, 40, 0.5, 0.2, 0.10, "put")
        self.assertAlmostEqual(call, 4.7594, places=4)
        self.assertAlmostEqual(put, 0.8086, places=4)

    def test_put_call_parity(self):
        for spot in (50.0, 80.0, 100.0, 120.0, 200.0):
            for t in (0.05, 0.5, 1.0, 3.0):
                for vol in (0.1, 0.25, 0.6):
                    for r in (-0.01, 0.0, 0.05):
                        call = black_scholes_price(spot, 100.0, t, vol, r, "call")
                        put = black_scholes_price(spot, 100.0, t, vol, r, "put")
                        self.assertAlmostEqual(
                            call - put, spot - 100.0 * math.exp(-r * t), places=10
                        )

    def test_deep_itm_and_otm_limits(self):
        k, t, r = 100.0, 1.0, 0.03
        dk = k * math.exp(-r * t)
        self.assertAlmostEqual(
            black_scholes_price(1000.0, k, t, 0.2, r, "call"), 1000.0 - dk, places=6
        )
        self.assertAlmostEqual(
            black_scholes_price(1000.0, k, t, 0.2, r, "put"), 0.0, places=9
        )
        self.assertAlmostEqual(
            black_scholes_price(5.0, k, t, 0.2, r, "call"), 0.0, places=9
        )
        self.assertAlmostEqual(
            black_scholes_price(5.0, k, t, 0.2, r, "put"), dk - 5.0, places=6
        )

    def test_expiry_boundary_is_intrinsic(self):
        self.assertEqual(
            black_scholes_price(120.0, 100.0, 0.0, 0.3, 0.05, "call"), 20.0
        )
        self.assertEqual(black_scholes_price(120.0, 100.0, 0.0, 0.3, 0.05, "put"), 0.0)
        self.assertEqual(black_scholes_price(80.0, 100.0, 0.0, 0.3, 0.05, "put"), 20.0)
        self.assertEqual(black_scholes_price(80.0, 100.0, 0.0, 0.3, 0.05, "call"), 0.0)
        self.assertEqual(black_scholes_price(100.0, 100.0, 0.0, 0.3, 0.05, "call"), 0.0)

    def test_zero_volatility_and_zero_spot(self):
        dk = 100.0 * math.exp(-0.05)
        self.assertAlmostEqual(
            black_scholes_price(110.0, 100.0, 1.0, 0.0, 0.05, "call"), 110.0 - dk
        )
        self.assertAlmostEqual(
            black_scholes_price(90.0, 100.0, 1.0, 0.0, 0.05, "put"), dk - 90.0
        )
        self.assertEqual(black_scholes_price(0.0, 100.0, 1.0, 0.2, 0.05, "call"), 0.0)
        self.assertAlmostEqual(
            black_scholes_price(0.0, 100.0, 1.0, 0.2, 0.05, "put"), dk
        )

    def test_prices_respect_no_arbitrage_bounds(self):
        call = black_scholes_price(100.0, 100.0, 1.0, 0.2, 0.05, "call")
        self.assertGreater(call, max(100.0 - 100.0 * math.exp(-0.05), 0.0))
        self.assertLess(call, 100.0)

    def test_option_holding_value_uses_contracts_and_multiplier(self):
        unit = black_scholes_price(100.0, 100.0, 1.0, 0.2, 0.05, "call")
        self.assertAlmostEqual(holding_value_native(option(contracts=3)), unit * 300.0)
        self.assertAlmostEqual(
            holding_value_native(option(contracts=3, multiplier=10)), unit * 30.0
        )


class ConcentrationTests(unittest.TestCase):
    def test_single_stock_is_fully_concentrated(self):
        report = analyze_concentration([EquityHolding("AAA", 10, 5.0, "GBP", 1.0)])
        self.assertEqual(report.total_value_gbp, 50.0)
        self.assertEqual(report.hhi, 1.0)
        self.assertEqual(report.effective_n, 1.0)
        self.assertEqual(report.top1_weight, 1.0)
        self.assertEqual(report.top3_weight, 1.0)
        self.assertEqual(report.top5_weight, 1.0)

    def test_four_equal_weight_stocks(self):
        holdings = [
            EquityHolding(s, 10, 10.0, "GBP", 1.0) for s in ("AAA", "BBB", "CCC", "DDD")
        ]
        report = analyze_concentration(holdings)
        self.assertAlmostEqual(report.hhi, 0.25)
        self.assertAlmostEqual(report.effective_n, 4.0)
        self.assertAlmostEqual(report.top1_weight, 0.25)
        self.assertAlmostEqual(report.top3_weight, 0.75)
        self.assertAlmostEqual(report.top5_weight, 1.0)

    def test_lots_of_same_symbol_are_aggregated(self):
        holdings = [
            EquityHolding("AAA", 5, 10.0, "GBP", 1.0),
            EquityHolding("aaa", 5, 10.0, "GBP", 1.0),
            EquityHolding("BBB", 10, 10.0, "GBP", 1.0),
        ]
        report = analyze_concentration(holdings)
        self.assertAlmostEqual(report.hhi, 0.5)
        self.assertEqual(dict(report.weights), {"AAA": 0.5, "BBB": 0.5})

    def test_top_weights_with_unequal_positions(self):
        values = [40, 25, 15, 10, 6, 4]
        holdings = [
            EquityHolding(f"S{i}", 1, float(v), "GBP", 1.0)
            for i, v in enumerate(values)
        ]
        report = analyze_concentration(holdings)
        self.assertAlmostEqual(report.top1_weight, 0.40)
        self.assertAlmostEqual(report.top3_weight, 0.80)
        self.assertAlmostEqual(report.top5_weight, 0.96)
        self.assertAlmostEqual(report.hhi, sum((v / 100) ** 2 for v in values))

    def test_currency_exposure_in_gbp(self):
        holdings = [
            EquityHolding("AAA", 100, 10.0, "GBP", 1.0),  # 1000 GBP
            EquityHolding("BBB", 50, 20.0, "USD", FX_USD),  # 800 GBP
            CashHolding("EUR", 250.0, 0.8),  # 200 GBP
        ]
        report = analyze_concentration(holdings)
        self.assertAlmostEqual(report.total_value_gbp, 2000.0)
        exposure = {c.currency: c for c in report.currency_exposure}
        self.assertAlmostEqual(exposure["GBP"].value_gbp, 1000.0)
        self.assertAlmostEqual(exposure["USD"].value_gbp, 800.0)
        self.assertAlmostEqual(exposure["EUR"].value_gbp, 200.0)
        self.assertAlmostEqual(exposure["GBP"].weight, 0.5)
        self.assertAlmostEqual(exposure["USD"].weight, 0.4)
        self.assertAlmostEqual(exposure["EUR"].weight, 0.1)

    def test_fx_grid_all_gbp_portfolio_has_zero_impact(self):
        report = analyze_concentration(
            [
                EquityHolding("AAA", 100, 10.0, "GBP", 1.0),
                CashHolding("GBP", 300.0, 1.0),
            ]
        )
        self.assertEqual(
            [p.gbp_move_vs_usd for p in report.fx_sensitivity_gbp_usd],
            [-0.20, -0.10, -0.05, 0.05, 0.10, 0.20],
        )
        for point in report.fx_sensitivity_gbp_usd:
            self.assertEqual(point.pnl_gbp, 0.0)
            self.assertEqual(point.post_value_gbp, 1300.0)

    def test_fx_grid_all_usd_portfolio_uses_reciprocal(self):
        value = 100 * 10.0 * FX_USD  # 800 GBP
        report = analyze_concentration([EquityHolding("BBB", 100, 10.0, "USD", FX_USD)])
        for point in report.fx_sensitivity_gbp_usd:
            g = point.gbp_move_vs_usd
            self.assertAlmostEqual(
                point.pnl_gbp, value * (1.0 / (1.0 + g) - 1.0), places=12
            )
        by_move = {p.gbp_move_vs_usd: p for p in report.fx_sensitivity_gbp_usd}
        # GBP +10% vs USD -> USD holdings lose 1 - 1/1.1 of their GBP value.
        self.assertAlmostEqual(by_move[0.10].pnl_gbp, -value / 11.0)
        # GBP -10% vs USD -> USD holdings gain 1/0.9 - 1.
        self.assertAlmostEqual(by_move[-0.10].pnl_gbp, value / 9.0)
        self.assertLess(by_move[0.20].pnl_gbp, 0.0)
        self.assertGreater(by_move[-0.20].pnl_gbp, 0.0)

    def test_fx_grid_only_moves_usd_exposure(self):
        holdings = [
            EquityHolding("AAA", 100, 10.0, "GBP", 1.0),
            EquityHolding("EEE", 10, 10.0, "EUR", 0.85),
            CashHolding("USD", 100.0, FX_USD),
        ]
        report = analyze_concentration(holdings)
        point = next(
            p for p in report.fx_sensitivity_gbp_usd if p.gbp_move_vs_usd == 0.20
        )
        self.assertAlmostEqual(point.pnl_gbp, 80.0 * (1 / 1.2 - 1))

    def test_report_is_json_serializable(self):
        payload = json.loads(
            json.dumps(analyze_concentration(mixed_portfolio()).to_dict())
        )
        self.assertIn("hhi", payload)
        self.assertEqual(len(payload["fx_sensitivity_gbp_usd"]), 6)


class ScenarioTests(unittest.TestCase):
    def test_standard_scenarios_present(self):
        self.assertEqual(
            set(STANDARD_SCENARIOS),
            {
                "gfc_2008",
                "covid_2020",
                "rate_shock_2022",
                "uk_mini_budget_2022",
                "single_name_halving",
            },
        )
        results = run_standard_scenarios(mixed_portfolio())
        self.assertEqual(set(results), set(STANDARD_SCENARIOS))
        for result in results.values():
            json.dumps(result.to_dict())

    def test_gfc_equity_and_fx(self):
        holdings = [
            EquityHolding("AAA", 100, 10.0, "GBP", 1.0),  # 1000
            EquityHolding("BBB", 100, 10.0, "USD", FX_USD),  # 800
        ]
        result = run_scenario(holdings, "gfc_2008")
        gbp, usd = result.holdings
        self.assertAlmostEqual(gbp.post_value_gbp, 1000.0 * 0.55)
        self.assertAlmostEqual(usd.post_value_gbp, 800.0 * 0.55 * 1.20)
        self.assertAlmostEqual(result.pre_shock_value_gbp, 1800.0)
        self.assertAlmostEqual(result.post_shock_value_gbp, 550.0 + 528.0)
        self.assertAlmostEqual(result.pnl_gbp, 1078.0 - 1800.0)
        self.assertAlmostEqual(result.return_pct, (1078.0 - 1800.0) / 1800.0 * 100.0)

    def test_rate_shock_scales_by_beta(self):
        holdings = [
            EquityHolding("AAA", 100, 10.0, "GBP", 1.0, beta=1.0),
            EquityHolding("GRW", 100, 10.0, "GBP", 1.0, beta=2.0),
            EquityHolding("DEF", 100, 10.0, "GBP", 1.0, beta=0.5),
        ]
        result = run_scenario(holdings, "rate_shock_2022")
        moves = {h.symbol: h.price_shock for h in result.holdings}
        self.assertAlmostEqual(moves["AAA"], -0.20)
        self.assertAlmostEqual(moves["GRW"], -0.40)
        self.assertAlmostEqual(moves["DEF"], -0.10)

    def test_beta_not_applied_without_scaling(self):
        result = run_scenario(
            [EquityHolding("GRW", 100, 10.0, "GBP", 1.0, beta=2.0)], "covid_2020"
        )
        self.assertAlmostEqual(result.holdings[0].price_shock, -0.30)

    def test_mini_budget_gbp_weakens_twelve_percent_vs_usd(self):
        result = run_scenario(
            [CashHolding("USD", 100.0, FX_USD)], "uk_mini_budget_2022"
        )
        self.assertAlmostEqual(result.holdings[0].fx_shock, 1 / 0.88 - 1)
        self.assertAlmostEqual(result.post_shock_value_gbp, 80.0 / 0.88)

    def test_single_name_halving(self):
        holdings = [
            EquityHolding("AAA", 100, 10.0, "GBP", 1.0),  # 1000
            EquityHolding("BBB", 100, 30.0, "USD", FX_USD),  # 2400 largest
            EquityHolding("BBB", 10, 30.0, "USD", FX_USD),  # second lot, same symbol
            CashHolding("GBP", 5000.0, 1.0),  # larger but not equity
        ]
        result = run_scenario(holdings, "single_name_halving")
        aaa, bbb1, bbb2, cash = result.holdings
        self.assertEqual(aaa.post_value_gbp, aaa.pre_value_gbp)
        self.assertAlmostEqual(bbb1.post_value_gbp, bbb1.pre_value_gbp * 0.5)
        self.assertAlmostEqual(bbb2.post_value_gbp, bbb2.pre_value_gbp * 0.5)
        self.assertEqual(cash.post_value_gbp, cash.pre_value_gbp)
        self.assertAlmostEqual(result.pnl_gbp, -1320.0)

    def test_custom_scenario_symbol_override_and_fx(self):
        scenario = StressScenario(
            name="custom",
            market_shock=-0.10,
            symbol_shocks={"bbb": -0.50},
            fx_shocks={"usd": 0.25, "EUR": -0.05},
        )
        holdings = [
            EquityHolding("AAA", 10, 10.0, "GBP", 1.0),
            EquityHolding("BBB", 10, 10.0, "USD", FX_USD),
            EquityHolding("EEE", 10, 10.0, "EUR", 0.80),
        ]
        aaa, bbb, eee = run_scenario(holdings, scenario).holdings
        self.assertAlmostEqual(aaa.post_value_gbp, 90.0)
        self.assertAlmostEqual(bbb.post_value_gbp, 80.0 * 0.5 * 1.25)
        self.assertAlmostEqual(eee.post_value_gbp, 80.0 * 0.9 * 0.95)

    def test_gbp_fx_shock_is_ignored_for_gbp_holdings(self):
        scenario = StressScenario(name="gbp_fx", fx_shocks={"GBP": 0.5})
        result = run_scenario([CashHolding("GBP", 100.0, 1.0)], scenario)
        self.assertEqual(result.pnl_gbp, 0.0)

    def test_decomposition_sums_to_total_pnl(self):
        for name in STANDARD_SCENARIOS:
            result = run_scenario(mixed_portfolio(), name)
            for h in result.holdings:
                self.assertAlmostEqual(
                    h.price_effect_gbp + h.fx_effect_gbp, h.pnl_gbp, places=9, msg=name
                )
                self.assertAlmostEqual(
                    h.post_value_gbp - h.pre_value_gbp, h.pnl_gbp, places=9
                )
            self.assertAlmostEqual(
                result.price_effect_gbp + result.fx_effect_gbp, result.pnl_gbp, places=9
            )
            self.assertAlmostEqual(
                math.fsum(h.pnl_gbp for h in result.holdings), result.pnl_gbp, places=9
            )

    def test_decomposition_values_for_usd_equity(self):
        # USD equity -45% then USD +20% vs GBP: price effect at old FX, FX on shocked value.
        result = run_scenario(
            [EquityHolding("BBB", 100, 10.0, "USD", FX_USD)], "gfc_2008"
        )
        h = result.holdings[0]
        self.assertAlmostEqual(h.price_effect_gbp, 800.0 * -0.45)
        self.assertAlmostEqual(h.fx_effect_gbp, 800.0 * 0.55 * 0.20)

    def test_gilt_duration_shock(self):
        gilt = CashHolding("GBP", 1000.0, 1.0, modified_duration=8.0, symbol="GILT")
        up = run_scenario([gilt], StressScenario(name="rates_up", rate_shift_bps=100.0))
        self.assertAlmostEqual(up.holdings[0].price_shock, -8.0 * 0.01)
        self.assertAlmostEqual(up.post_shock_value_gbp, 920.0)
        down = run_scenario([gilt], "gfc_2008")  # -200 bps
        self.assertAlmostEqual(down.post_shock_value_gbp, 1160.0)
        mini = run_scenario([gilt], "uk_mini_budget_2022")  # +150 bps
        self.assertAlmostEqual(mini.post_shock_value_gbp, 1000.0 * (1 - 8.0 * 0.015))

    def test_cash_is_unaffected_by_rates_and_market(self):
        result = run_scenario([CashHolding("GBP", 1000.0, 1.0)], "rate_shock_2022")
        self.assertEqual(result.pnl_gbp, 0.0)
        self.assertEqual(result.holdings[0].kind, "cash")

    def test_usd_cash_moves_only_with_fx(self):
        result = run_scenario([CashHolding("USD", 100.0, FX_USD)], "covid_2020")
        self.assertAlmostEqual(result.post_shock_value_gbp, 88.0)
        self.assertEqual(result.holdings[0].price_effect_gbp, 0.0)

    def test_option_convexity_under_large_underlying_shock(self):
        call = option("call", currency="GBP", fx_rate_to_gbp=1.0)
        base = holding_value_native(call)
        down = run_scenario([call], StressScenario(name="down", market_shock=-0.20))
        up = run_scenario([call], StressScenario(name="up", market_shock=0.20))
        loss = base - down.post_shock_value_gbp
        gain = up.post_shock_value_gbp - base
        # Long call: convex, so the gain from +20% exceeds the loss from -20%,
        # and the loss is smaller than the linear delta approximation.
        self.assertGreater(gain, loss)
        self.assertGreater(down.post_shock_value_gbp, 0.0)
        self.assertLess(loss / base, 0.20 * 5)  # bounded, sanity

        put = option("put", currency="GBP", fx_rate_to_gbp=1.0)
        put_base = holding_value_native(put)
        put_down = run_scenario([put], StressScenario(name="down", market_shock=-0.20))
        put_up = run_scenario([put], StressScenario(name="up", market_shock=0.20))
        self.assertGreater(
            put_down.post_shock_value_gbp - put_base,
            put_base - put_up.post_shock_value_gbp,
        )

    def test_option_matches_black_scholes_under_joint_shock(self):
        call = option("call", contracts=2)
        scenario = StressScenario(
            name="joint",
            market_shock=-0.30,
            fx_shocks={"USD": 0.10},
            rate_shift_bps=-100.0,
            vol_shift=0.30,
        )
        expected_unit = black_scholes_price(70.0, 100.0, 1.0, 0.5, 0.04, "call")
        result = run_scenario([call], scenario)
        self.assertAlmostEqual(
            result.post_shock_value_gbp, expected_unit * 200.0 * FX_USD * 1.10, places=9
        )

    def test_vol_shock_raises_long_option_value(self):
        call = option("call", currency="GBP", fx_rate_to_gbp=1.0)
        result = run_scenario([call], StressScenario(name="vol", vol_shift=0.25))
        self.assertGreater(result.pnl_gbp, 0.0)

    def test_short_option_gains_when_underlying_falls(self):
        short_call = option("call", contracts=-1, currency="GBP", fx_rate_to_gbp=1.0)
        result = run_scenario(
            [short_call], StressScenario(name="down", market_shock=-0.30)
        )
        self.assertGreater(result.pnl_gbp, 0.0)

    def test_option_underlying_override(self):
        call = option("call", currency="GBP", fx_rate_to_gbp=1.0)
        scenario = StressScenario(
            name="ovr", market_shock=-0.10, symbol_shocks={"CCC": -0.50}
        )
        expected = black_scholes_price(50.0, 100.0, 1.0, 0.2, 0.05, "call") * 100.0
        self.assertAlmostEqual(
            run_scenario([call], scenario).post_shock_value_gbp, expected
        )

    def test_result_is_json_serializable(self):
        payload = json.loads(
            json.dumps(run_scenario(mixed_portfolio(), "covid_2020").to_dict())
        )
        self.assertEqual(payload["scenario"], "covid_2020")
        self.assertEqual(len(payload["holdings"]), 7)


class ValidationTests(unittest.TestCase):
    def test_empty_portfolio_rejected(self):
        with self.assertRaises(ValueError):
            analyze_concentration([])
        with self.assertRaises(ValueError):
            run_scenario([], "gfc_2008")
        with self.assertRaises(ValueError):
            run_standard_scenarios([])

    def test_zero_gross_exposure_rejected(self):
        with self.assertRaises(ValueError):
            analyze_concentration([CashHolding("GBP", 0.0, 1.0)])

    def test_negative_strike_rejected(self):
        with self.assertRaises(ValueError):
            option(strike=-100.0)
        with self.assertRaises(ValueError):
            option(strike=0.0)
        with self.assertRaises(ValueError):
            black_scholes_price(100.0, -1.0, 1.0, 0.2, 0.05)

    def test_negative_expiry_rejected(self):
        with self.assertRaises(ValueError):
            option(time_to_expiry=-0.5)
        with self.assertRaises(ValueError):
            black_scholes_price(100.0, 100.0, -1.0, 0.2, 0.05)

    def test_negative_fx_rate_rejected(self):
        with self.assertRaises(ValueError):
            EquityHolding("AAA", 1, 1.0, "USD", -0.8)
        with self.assertRaises(ValueError):
            CashHolding("USD", 1.0, 0.0)
        with self.assertRaises(ValueError):
            option(fx_rate_to_gbp=-1.0)
        with self.assertRaises(ValueError):
            EquityHolding("AAA", 1, 1.0, "GBP", 1.2)

    def test_other_invalid_inputs(self):
        with self.assertRaises(ValueError):
            option(option_type="straddle")
        with self.assertRaises(ValueError):
            option(implied_volatility=-0.2)
        with self.assertRaises(ValueError):
            EquityHolding("AAA", 1, -1.0, "GBP", 1.0)
        with self.assertRaises(ValueError):
            EquityHolding("", 1, 1.0, "GBP", 1.0)
        with self.assertRaises(ValueError):
            StressScenario(name="bad", market_shock=-1.5)
        with self.assertRaises(ValueError):
            StressScenario(name="bad", fx_shocks={"USD": -1.0})
        with self.assertRaises(ValueError):
            run_scenario(mixed_portfolio(), "not_a_scenario")
        with self.assertRaises(TypeError):
            run_scenario(cast(Any, ["not a holding"]), "gfc_2008")
        with self.assertRaises(ValueError):
            EquityHolding("AAA", 1, math.nan, "GBP", 1.0)


if __name__ == "__main__":
    unittest.main()
