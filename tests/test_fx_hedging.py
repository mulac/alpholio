"""Synthetic tests for the standalone FX hedging analytics engine."""

import json
import unittest
from typing import cast
from dataclasses import FrozenInstanceError
from decimal import Decimal as D
from decimal import localcontext

from alpholio.fx_hedging import (
    CurrencyHolding,
    FxHedgingInputError,
    compute_hedged_return_series,
    decompose_gbp_return,
    estimate_optimal_hedge_ratio,
    evaluate_fx_shock_on_target_gbp,
)

TOL = D("1e-40")

# Synthetic monthly series (percent). No real holdings or accounts.
LOCAL = [D("2"), D("-1"), D("3"), D("0.5"), D("-2"), D("1.5")]
FX = [D("-3"), D("2"), D("1"), D("-1.5"), D("4"), D("-0.5")]


def decs(values):
    return [D(v) for v in values]


class DecompositionTests(unittest.TestCase):
    def test_exact_multiplicative_identity(self):
        r = decompose_gbp_return(D("10"), D("5"))
        self.assertEqual(r.gbp_total_return_pct, D("15.5"))
        self.assertEqual(r.local_component_pct, D("10"))
        self.assertEqual(r.fx_component_pct, D("5"))
        self.assertEqual(r.interaction_component_pct, D("0.5"))

    def test_invariant_holds_for_mixed_signs(self):
        cases = [
            ("10", "-5"),
            ("-20", "15"),
            ("-100", "30"),
            ("0", "0"),
            ("7.25", "-3.125"),
            ("-4.5", "-6.75"),
        ]
        for local, fx in cases:
            with self.subTest(local=local, fx=fx):
                r = decompose_gbp_return(D(local), D(fx))
                expected = (1 + D(local) / 100) * (1 + D(fx) / 100) - 1
                self.assertEqual(r.gbp_total_return_pct, expected * 100)
                self.assertEqual(
                    r.local_component_pct
                    + r.fx_component_pct
                    + r.interaction_component_pct,
                    r.gbp_total_return_pct,
                )

    def test_int_and_str_inputs_are_accepted(self):
        r = decompose_gbp_return(10, "5")
        self.assertEqual(r.gbp_total_return_pct, D("15.5"))

    def test_float_inputs_raise_type_error(self):
        with self.assertRaises(TypeError):
            decompose_gbp_return(10.0, D("5"))
        with self.assertRaises(TypeError):
            decompose_gbp_return(D("10"), 5.0)

    def test_invalid_inputs_raise_input_error(self):
        for bad in (D("-100.01"), D("NaN"), D("Infinity"), "abc", True, None):
            with self.subTest(bad=bad), self.assertRaises(FxHedgingInputError):
                decompose_gbp_return(bad, D("1"))
        self.assertTrue(issubclass(FxHedgingInputError, ValueError))

    def test_result_is_frozen_and_serialisable(self):
        r = decompose_gbp_return(D("10"), D("5"))
        with self.assertRaises(FrozenInstanceError):
            r.gbp_total_return_pct = D(0)  # type: ignore[misc]
        data = r.to_dict()
        self.assertEqual(D(cast(str, data["gbp_total_return_pct"])), D("15.5"))
        self.assertEqual(json.loads(json.dumps(data)), data)


class HedgedSeriesTests(unittest.TestCase):
    def test_zero_hedge_ratio_matches_unhedged(self):
        r = compute_hedged_return_series(LOCAL, FX, hedge_ratio=D("0"))
        for p in r.periods:
            self.assertEqual(p.hedged_return_pct, p.unhedged_return_pct)
            self.assertEqual(p.carry_and_fee_pct, D(0))
        self.assertEqual(
            r.hedged_cumulative_return_pct, r.unhedged_cumulative_return_pct
        )
        self.assertEqual(r.total_carry_and_fee_drag_pct, D(0))
        self.assertEqual(r.vol_reduction_pp, D(0))

    def test_unhedged_period_return_is_multiplicative(self):
        r = compute_hedged_return_series(LOCAL, FX)
        for p, local, fx in zip(r.periods, LOCAL, FX, strict=True):
            expected = ((1 + local / 100) * (1 + fx / 100) - 1) * 100
            self.assertEqual(p.unhedged_return_pct, expected)

    def test_opening_forward_leaves_intra_period_gains_exposed(self):
        r = compute_hedged_return_series([10, 0], [10, 0], hedge_fee_annual_pct=0)
        self.assertEqual(r.periods[0].unhedged_return_pct, D(21))
        self.assertEqual(r.periods[0].forward_pnl_pct, D(-10))
        self.assertEqual(r.periods[0].hedged_return_pct, D(11))

    def test_full_opening_hedge_with_net_carry(self):
        r = compute_hedged_return_series(
            LOCAL,
            FX,
            hedge_ratio=D("1"),
            domestic_rate_annual_pct=D("4.5"),
            foreign_rate_annual_pct=D("4.5"),
            hedge_fee_annual_pct=D("0.12"),
            periods_per_year=12,
        )
        # Equal rates: carry is zero, fee is 0.12% / 12 = 0.01% per month.
        self.assertEqual(r.period_carry_pct, D(0))
        self.assertEqual(r.period_fee_pct, D("0.01"))
        self.assertEqual(r.net_period_carry_pct, D("-0.01"))
        for p, fx in zip(r.periods, FX, strict=True):
            expected = p.unhedged_return_pct - fx - D("0.01")
            self.assertEqual(p.hedged_return_pct, expected)
        drag = ((1 - D("0.0001")) ** len(LOCAL) - 1) * 100
        self.assertEqual(r.total_carry_and_fee_drag_pct, drag)

    def test_carry_follows_covered_interest_parity(self):
        r = compute_hedged_return_series(
            LOCAL,
            FX,
            domestic_rate_annual_pct=D("5"),
            foreign_rate_annual_pct=D("2"),
            hedge_fee_annual_pct=D("0"),
            periods_per_year=12,
        )
        with localcontext() as ctx:
            ctx.prec = 50
            expected = ((D("1.05") / D("1.02")) ** (D(1) / 12) - 1) * 100
            self.assertLess(abs(r.period_carry_pct - expected), TOL)
            self.assertEqual(r.period_fee_pct, D(0))
            # Compounding twelve monthly carries recovers the annual premium.
            annual = (1 + r.period_carry_pct / 100) ** 12 - 1
            self.assertLess(abs(annual - (D("1.05") / D("1.02") - 1)), TOL)

    def test_partial_hedge_interpolates_fx_exposure(self):
        r = compute_hedged_return_series(
            [D("1"), D("2")],
            [D("4"), D("-2")],
            hedge_ratio=D("0.5"),
            hedge_fee_annual_pct=D("0"),
        )
        # net carry is zero with equal default rates and no fee.
        first = D("3.04")
        second = D("0.96")
        self.assertEqual(r.periods[0].hedged_return_pct, first)
        self.assertEqual(r.periods[1].hedged_return_pct, second)

    def test_hedging_removes_fx_volatility_when_local_is_flat(self):
        local = [D("0")] * 6
        r = compute_hedged_return_series(local, FX, hedge_fee_annual_pct=D("0"))
        self.assertEqual(r.hedged_annualised_vol_pct, D(0))
        self.assertGreater(r.unhedged_annualised_vol_pct, D(0))
        self.assertEqual(r.vol_reduction_pp, r.unhedged_annualised_vol_pct)

    def test_cumulative_and_drawdown(self):
        r = compute_hedged_return_series(
            [D("0"), D("0"), D("0")],
            [D("10"), D("-20"), D("5")],
            hedge_ratio=D("0"),
        )
        expected = (D("1.1") * D("0.8") * D("1.05") - 1) * 100
        self.assertEqual(r.unhedged_cumulative_return_pct, expected)
        # Peak 1.1, trough 0.88 -> -20%.
        self.assertEqual(r.unhedged_max_drawdown_pct, D("-20"))
        self.assertEqual(
            r.periods[-1].unhedged_wealth_index, D("1.1") * D("0.8") * D("1.05")
        )

    def test_annualised_volatility_matches_sample_stdev(self):
        r = compute_hedged_return_series(
            [D("0"), D("0"), D("0")],
            [D("1"), D("3"), D("2")],
            hedge_ratio=D("0"),
            periods_per_year=4,
        )
        # Sample stdev of 1%, 3%, 2% is 1%; annualised by sqrt(4).
        self.assertEqual(r.unhedged_annualised_vol_pct, D(2))

    def test_invalid_series_inputs(self):
        with self.assertRaises(FxHedgingInputError):
            compute_hedged_return_series(LOCAL, FX[:-1])
        with self.assertRaises(FxHedgingInputError):
            compute_hedged_return_series([D("1")], [D("1")])
        with self.assertRaises(FxHedgingInputError):
            compute_hedged_return_series(LOCAL, FX, hedge_ratio=D("1.01"))
        with self.assertRaises(FxHedgingInputError):
            compute_hedged_return_series(LOCAL, FX, hedge_ratio=D("-0.1"))
        with self.assertRaises(FxHedgingInputError):
            compute_hedged_return_series(LOCAL, FX, periods_per_year=0)
        with self.assertRaises(FxHedgingInputError):
            compute_hedged_return_series(LOCAL, FX, periods_per_year=True)
        with self.assertRaises(FxHedgingInputError):
            compute_hedged_return_series(LOCAL, FX, foreign_rate_annual_pct=D("-100"))
        with self.assertRaises(FxHedgingInputError):
            compute_hedged_return_series([D("-101"), D("1")], [D("1"), D("1")])
        with self.assertRaises(TypeError):
            compute_hedged_return_series([1.0, D("1")], [D("1"), D("1")])
        with self.assertRaises(TypeError):
            compute_hedged_return_series(LOCAL, FX, hedge_ratio=0.5)

    def test_serialisation(self):
        data = compute_hedged_return_series(LOCAL, FX).to_dict()
        self.assertIsInstance(data["hedged_cumulative_return_pct"], str)
        self.assertEqual(len(cast("list[object]", data["periods"])), len(LOCAL))
        periods = cast("list[dict[str, object]]", data["periods"])
        self.assertIsInstance(periods[0]["hedged_return_pct"], str)
        json.dumps(data)


class OptimalHedgeTests(unittest.TestCase):
    def test_uncorrelated_fx_gives_full_hedge(self):
        # local = fx^2 pattern constructed so covariance is exactly zero.
        fx = decs(["-2", "-1", "0", "1", "2"])
        local = decs(["1", "-1", "-1", "-1", "1"])
        r = estimate_optimal_hedge_ratio(local, fx)
        self.assertEqual(r.local_fx_covariance, D(0))
        self.assertEqual(r.unconstrained_hedge_ratio, D(1))
        self.assertEqual(r.recommended_hedge_ratio, D(1))

    def test_formula_and_variance_minimum(self):
        r = estimate_optimal_hedge_ratio(LOCAL, FX)
        with localcontext() as ctx:
            ctx.prec = 50
            expected = 1 + r.local_fx_covariance / r.fx_variance
        self.assertLess(abs(r.unconstrained_hedge_ratio - expected), TOL)
        # Brute-force check: nearby ratios have no lower linear variance.
        best = r.unconstrained_hedged_variance
        for step in range(-20, 21):
            h = r.unconstrained_hedge_ratio + D(step) / 10
            series = [
                loc / 100 + (1 - h) * f / 100 for loc, f in zip(LOCAL, FX, strict=True)
            ]
            mean = sum(series, D(0)) / len(series)
            var = sum(((x - mean) ** 2 for x in series), D(0)) / (len(series) - 1)
            self.assertGreaterEqual(var + TOL, best)
        self.assertLessEqual(r.optimal_hedged_variance, r.unhedged_variance)

    def test_positive_covariance_clamps_to_one(self):
        fx = decs(["-2", "-1", "1", "2"])
        local = decs(["-1", "-0.5", "0.5", "1"])
        r = estimate_optimal_hedge_ratio(local, fx)
        self.assertGreater(r.unconstrained_hedge_ratio, D(1))
        self.assertEqual(r.recommended_hedge_ratio, D(1))

    def test_strong_negative_covariance_clamps_to_zero(self):
        fx = decs(["-2", "-1", "1", "2"])
        local = decs(["6", "3", "-3", "-6"])
        r = estimate_optimal_hedge_ratio(local, fx)
        self.assertLess(r.unconstrained_hedge_ratio, D(0))
        self.assertEqual(r.recommended_hedge_ratio, D(0))
        self.assertEqual(r.optimal_hedged_variance, r.unhedged_variance)

    def test_volatility_is_sqrt_of_variance(self):
        r = estimate_optimal_hedge_ratio(LOCAL, FX)
        with localcontext() as ctx:
            ctx.prec = 50
            self.assertLess(
                abs(r.unhedged_volatility_pct - r.unhedged_variance.sqrt() * 100),
                TOL,
            )

    def test_invalid_inputs(self):
        with self.assertRaises(FxHedgingInputError):
            estimate_optimal_hedge_ratio(LOCAL, [D("1")] * len(LOCAL))
        with self.assertRaises(FxHedgingInputError):
            estimate_optimal_hedge_ratio([D("1")], [D("1")])
        with self.assertRaises(FxHedgingInputError):
            estimate_optimal_hedge_ratio(LOCAL, FX[:-1])
        with self.assertRaises(TypeError):
            estimate_optimal_hedge_ratio([1.0, 2.0], [1.0, 3.0])

    def test_serialisation(self):
        data = estimate_optimal_hedge_ratio(LOCAL, FX).to_dict()
        self.assertIsInstance(data["recommended_hedge_ratio"], str)
        json.dumps(data)


class FxShockTests(unittest.TestCase):
    HOLDINGS = [
        CurrencyHolding("GBP", D("40000")),
        CurrencyHolding("USD", D("40000"), D("0.5")),
        CurrencyHolding("eur", D("20000")),
    ]

    def test_default_scenarios(self):
        r = evaluate_fx_shock_on_target_gbp(self.HOLDINGS, D("100000"))
        self.assertEqual(r.base_portfolio_gbp, D("100000"))
        self.assertEqual(r.base_funding_ratio_pct, D("100"))
        self.assertEqual(
            [s.shock_pct for s in r.scenarios],
            [D("-20"), D("-10"), D("0"), D("10"), D("20")],
        )
        by_shock = {s.shock_pct: s for s in r.scenarios}
        # -10%: USD loses 10% of the unhedged half (2000); EUR loses 10% (2000).
        down = by_shock[D("-10")]
        self.assertEqual(down.portfolio_gbp, D("96000"))
        self.assertEqual(down.gbp_delta, D("-4000"))
        self.assertEqual(down.funding_ratio_pct, D("96"))
        self.assertEqual(down.shortfall_gbp, D("4000"))
        up = by_shock[D("20")]
        self.assertEqual(up.portfolio_gbp, D("108000"))
        self.assertEqual(up.shortfall_gbp, D(0))
        flat = by_shock[D("0")]
        self.assertEqual(flat.portfolio_gbp, D("100000"))
        self.assertEqual(flat.gbp_delta, D(0))

    def test_fully_hedged_and_gbp_holdings_are_immune(self):
        holdings = [
            CurrencyHolding("GBP", D("50000"), D("0")),
            CurrencyHolding("USD", D("50000"), D("1")),
        ]
        r = evaluate_fx_shock_on_target_gbp(holdings, D("80000"))
        for s in r.scenarios:
            self.assertEqual(s.portfolio_gbp, D("100000"))
            self.assertEqual(s.funding_ratio_pct, D("125"))
            self.assertEqual(s.shortfall_gbp, D(0))

    def test_currency_codes_are_normalised(self):
        r = evaluate_fx_shock_on_target_gbp(
            [CurrencyHolding(" gbp ", D("100"))], D("100"), [D("-50")]
        )
        self.assertEqual(r.holdings[0].currency, "GBP")
        self.assertEqual(r.scenarios[0].portfolio_gbp, D("100"))

    def test_invalid_inputs(self):
        with self.assertRaises(FxHedgingInputError):
            evaluate_fx_shock_on_target_gbp(self.HOLDINGS, D("0"))
        with self.assertRaises(FxHedgingInputError):
            evaluate_fx_shock_on_target_gbp(
                [CurrencyHolding("USD", D("1"), D("1.5"))], D("1")
            )
        with self.assertRaises(FxHedgingInputError):
            evaluate_fx_shock_on_target_gbp([CurrencyHolding("USD", D("-1"))], D("1"))
        with self.assertRaises(FxHedgingInputError):
            evaluate_fx_shock_on_target_gbp([CurrencyHolding("", D("1"))], D("1"))
        with self.assertRaises(FxHedgingInputError):
            evaluate_fx_shock_on_target_gbp([("USD", D("1"))], D("1"))
        with self.assertRaises(FxHedgingInputError):
            evaluate_fx_shock_on_target_gbp(self.HOLDINGS, D("1"), [])
        with self.assertRaises(TypeError):
            evaluate_fx_shock_on_target_gbp(self.HOLDINGS, 100000.0)
        with self.assertRaises(TypeError):
            evaluate_fx_shock_on_target_gbp(
                [CurrencyHolding("USD", cast(D, 1.5))], D("1")
            )

    def test_serialisation(self):
        data = evaluate_fx_shock_on_target_gbp(self.HOLDINGS, D("100000")).to_dict()
        self.assertEqual(data["base_portfolio_gbp"], "100000")
        holdings = cast("list[dict[str, object]]", data["holdings"])
        self.assertEqual(holdings[1]["hedged_fraction"], "0.5")
        json.dumps(data)


if __name__ == "__main__":
    unittest.main()
