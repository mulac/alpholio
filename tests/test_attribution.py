"""Synthetic tests for the standalone return attribution engine."""

import json
import unittest
from typing import Any, cast
from decimal import getcontext
from datetime import date
from decimal import Decimal as D

from alpholio.attribution import (
    AttributionInputError,
    CashFlow,
    FxHolding,
    SegmentInput,
    brinson_multi_period,
    brinson_single_period,
    carino_factor,
    compute_timing_gap,
    decompose_fx_return,
    decompose_portfolio_fx,
    xirr,
)

TOL = D("1e-40")
# Compare identities at the engine working precision, not the 28-digit default.
getcontext().prec = 60


def seg(name, wp, wb, rp, rb):
    return SegmentInput(name, D(wp), D(wb), D(rp), D(rb))


# Classic textbook-style three-sector example (synthetic).
PERIOD_1 = [
    seg("Equity", "0.60", "0.50", "0.10", "0.08"),
    seg("Bonds", "0.30", "0.40", "0.02", "0.03"),
    seg("Cash", "0.10", "0.10", "0.01", "0.01"),
]
PERIOD_2 = [
    seg("Equity", "0.55", "0.50", "-0.04", "-0.05"),
    seg("Bonds", "0.35", "0.40", "0.03", "0.02"),
    seg("Cash", "0.10", "0.10", "0.01", "0.01"),
]
PERIOD_3 = [
    seg("Equity", "0.70", "0.50", "0.06", "0.05"),
    seg("Bonds", "0.20", "0.40", "0.01", "0.015"),
    seg("Cash", "0.10", "0.10", "0.005", "0.005"),
]


class FxDecompositionTests(unittest.TestCase):
    def test_exact_identity_with_dividends(self):
        # local: (110 + 2) / 100 - 1 = 0.12; fx: 0.75 / 0.80 - 1 = -0.0625
        r = decompose_fx_return(D(100), D(110), D("0.80"), D("0.75"), D(2))
        self.assertEqual(r.local_return, D("0.12"))
        self.assertEqual(r.fx_return, D("-0.0625"))
        self.assertEqual(r.interaction_return, D("0.12") * D("-0.0625"))
        self.assertEqual(r.base_return, D("1.12") * D("0.9375") - 1)
        self.assertEqual(
            r.local_return + r.fx_return + r.interaction_return, r.base_return
        )
        # Value check: start 80 GBP, end 112 * 0.75 = 84 GBP -> 5%.
        self.assertEqual(r.start_value_base, D(80))
        self.assertEqual(r.end_value_base, D(84))
        self.assertEqual(r.base_return, D("0.05"))

    def test_log_additive_view_sums_to_base(self):
        r = decompose_fx_return(D(100), D(110), D("0.80"), D("0.75"), D(2))
        self.assertLessEqual(
            abs(r.log_local_return + r.log_fx_return - r.base_return), TOL
        )
        scale = r.base_return / (D(1) + r.base_return).ln()
        self.assertLessEqual(abs(r.log_scaling_factor - scale), TOL)
        self.assertLessEqual(
            abs(r.log_local_return - (D(1) + r.local_return).ln() * scale), TOL
        )

    def test_log_view_zero_base_return_uses_limit(self):
        # local +10%, fx chosen so base return is exactly zero: fx = 1/1.1 - 1
        r = decompose_fx_return(D(100), D(110), D("1.1"), D(1))
        self.assertEqual(r.base_return, D(0))
        self.assertEqual(r.log_scaling_factor, D(1))
        self.assertLessEqual(abs(r.log_local_return + r.log_fx_return), TOL)
        self.assertLessEqual(abs(r.log_local_return - D("1.1").ln()), D("1e-45"))

    def test_gbp_holding_has_no_fx_effect(self):
        r = decompose_fx_return(D(50), D(55), D(1), D(1), D(0), name="GBP")
        self.assertEqual(r.fx_return, D(0))
        self.assertEqual(r.interaction_return, D(0))
        self.assertEqual(r.base_return, D("0.1"))
        self.assertEqual(r.name, "GBP")

    def test_accepts_int_and_str(self):
        r = decompose_fx_return(100, "110", "0.8", "0.75", "2")
        self.assertEqual(r.base_return, D("0.05"))

    def test_rejects_float(self):
        with self.assertRaises(TypeError):
            decompose_fx_return(100.0, D(110), D(1), D(1))
        with self.assertRaises(TypeError):
            decompose_fx_return(D(100), D(110), D(1), D(1), 0.5)

    def test_rejects_invalid_values(self):
        for args in [
            (D(0), D(1), D(1), D(1)),
            (D(1), D(-1), D(1), D(1)),
            (D(1), D(1), D(0), D(1)),
            (D(1), D(1), D(1), D(-1)),
            (D(1), D(0), D(1), D(1)),
            (D(1), D(1), D(1), D(1), D(-1)),
            (D("NaN"), D(1), D(1), D(1)),
            (True, D(1), D(1), D(1)),
        ]:
            with (
                self.subTest(args=args),
                self.assertRaises((AttributionInputError, TypeError)),
            ):
                decompose_fx_return(*args)

    def test_to_dict_json(self):
        r = decompose_fx_return(D(100), D(110), D("0.80"), D("0.75"), D(2))
        payload = json.loads(json.dumps(r.to_dict()))
        self.assertEqual(D(payload["base_return"]), D("0.05"))
        self.assertIsInstance(payload["log_local_return"], str)


class PortfolioFxTests(unittest.TestCase):
    def holdings(self):
        return [
            FxHolding("UK", D(100), D(105), D(1), D(1), start_weight=D("0.5")),
            FxHolding(
                "US",
                D(200),
                D(210),
                D("0.80"),
                D("0.76"),
                D(2),
                start_weight=D("0.3"),
            ),
            FxHolding(
                "EU",
                D(50),
                D(48),
                D("0.85"),
                D("0.88"),
                start_weight=D("0.2"),
            ),
        ]

    def test_weighted_split_sums_to_base(self):
        res = decompose_portfolio_fx(self.holdings())
        self.assertEqual(res.weight_basis, "start_weight")
        self.assertLessEqual(
            abs(
                res.local_market_return
                + res.fx_impact
                + res.interaction_return
                - res.base_return
            ),
            TOL,
        )
        expected = sum((h.base_contribution for h in res.holdings), D(0))
        self.assertLessEqual(abs(res.base_return - expected), TOL)
        # Manual: UK 5%; US local 212/200-1 = 6%, fx 0.76/0.8-1 = -5%
        us = res.holdings[1].decomposition
        self.assertEqual(us.local_return, D("0.06"))
        self.assertEqual(us.fx_return, D("-0.05"))
        eu = res.holdings[2].decomposition
        base = (
            D("0.5") * D("0.05") + D("0.3") * us.base_return + D("0.2") * eu.base_return
        )
        self.assertEqual(res.base_return, base)

    def test_value_weights_from_quantity(self):
        res = decompose_portfolio_fx(
            [
                FxHolding("A", D(10), D(11), D(1), D(1), quantity=D(10)),
                FxHolding("B", D(100), D(90), D("0.5"), D("0.5"), quantity=D(2)),
            ]
        )
        self.assertEqual(res.weight_basis, "start_value")
        self.assertEqual(res.holdings[0].weight, D("0.5"))
        self.assertEqual(res.base_return, D(0))

    def test_mapping_input(self):
        res = decompose_portfolio_fx(
            [
                dict(
                    name="A",
                    start_local_price=D(10),
                    end_local_price=D(12),
                    start_fx_to_base=D(1),
                    end_fx_to_base=D(1),
                )
            ]
        )
        self.assertEqual(res.base_return, D("0.2"))

    def test_errors(self):
        with self.assertRaises(AttributionInputError):
            decompose_portfolio_fx([])
        bad = self.holdings()
        bad[0] = FxHolding("UK", D(100), D(105), D(1), D(1), start_weight=D("0.6"))
        with self.assertRaises(AttributionInputError):
            decompose_portfolio_fx(bad)
        partial = self.holdings()
        partial[0] = FxHolding("UK", D(100), D(105), D(1), D(1))
        with self.assertRaises(AttributionInputError):
            decompose_portfolio_fx(partial)
        with self.assertRaises(TypeError):
            decompose_portfolio_fx([FxHolding("A", cast(Any, 10.0), D(11), D(1), D(1))])
        dup = self.holdings()
        dup[1] = FxHolding("UK", D(1), D(1), D(1), D(1), start_weight=D("0.3"))
        with self.assertRaises(AttributionInputError):
            decompose_portfolio_fx(dup)

    def test_to_dict(self):
        payload = json.loads(
            json.dumps(decompose_portfolio_fx(self.holdings()).to_dict())
        )
        self.assertEqual(len(payload["holdings"]), 3)
        self.assertIsInstance(payload["holdings"][0]["decomposition"]["fx_return"], str)


class BrinsonTests(unittest.TestCase):
    def test_single_period_known_values(self):
        r = brinson_single_period(PERIOD_1)
        # Rp = .6*.1 + .3*.02 + .1*.01 = .067; Rb = .5*.08 + .4*.03 + .1*.01 = .053
        self.assertEqual(r.portfolio_return, D("0.067"))
        self.assertEqual(r.benchmark_return, D("0.053"))
        self.assertEqual(r.active_return, D("0.014"))
        eq = r.segments[0]
        self.assertEqual(eq.allocation_effect, D("0.10") * D("0.08"))
        self.assertEqual(eq.selection_effect, D("0.50") * D("0.02"))
        self.assertEqual(eq.interaction_effect, D("0.10") * D("0.02"))
        self.assertEqual(
            r.allocation_effect + r.selection_effect + r.interaction_effect,
            r.active_return,
        )
        self.assertEqual(r.total_effect, r.active_return)

    def test_mapping_segments(self):
        rows = [
            dict(
                name=s.name,
                portfolio_weight=s.portfolio_weight,
                benchmark_weight=s.benchmark_weight,
                portfolio_return=s.portfolio_return,
                benchmark_return=s.benchmark_return,
            )
            for s in PERIOD_1
        ]
        self.assertEqual(brinson_single_period(rows).active_return, D("0.014"))

    def test_weight_validation(self):
        with self.assertRaises(AttributionInputError):
            brinson_single_period(
                [seg("A", "0.6", "0.5", "0.1", "0.1"), seg("B", "0.3", "0.5", "0", "0")]
            )
        with self.assertRaises(AttributionInputError):
            brinson_single_period(
                [seg("A", "0.6", "0.6", "0.1", "0.1"), seg("B", "0.4", "0.5", "0", "0")]
            )
        with self.assertRaises(AttributionInputError):
            brinson_single_period([])
        with self.assertRaises(AttributionInputError):
            brinson_single_period(
                [seg("A", "0.5", "0.5", "0", "0"), seg("A", "0.5", "0.5", "0", "0")]
            )
        with self.assertRaises(AttributionInputError):
            brinson_single_period(
                [seg("A", "-0.1", "1", "0", "0"), seg("B", "1.1", "0", "0", "0")]
            )
        with self.assertRaises(TypeError):
            brinson_single_period([SegmentInput("A", cast(Any, 1.0), D(1), D(0), D(0))])

    def test_tolerance(self):
        r = brinson_single_period(
            [
                seg("A", "0.5", "0.5", "0.1", "0.1"),
                seg("B", "0.5000000001", "0.5", "0", "0"),
            ]
        )
        self.assertEqual(len(r.segments), 2)

    def test_identical_portfolio_zero_active(self):
        r = brinson_single_period(
            [
                seg("A", "0.5", "0.5", "0.1", "0.1"),
                seg("B", "0.5", "0.5", "0.02", "0.02"),
            ]
        )
        self.assertEqual(r.total_effect, D(0))


class CarinoTests(unittest.TestCase):
    def test_factor_limit_when_equal(self):
        self.assertEqual(carino_factor(D("0.25"), D("0.25")), D(1) / D("1.25"))

    def test_factor_definition(self):
        k = carino_factor(D("0.10"), D("0.04"))
        expected = (D("1.10").ln() - D("1.04").ln()) / D("0.06")
        self.assertLessEqual(abs(k - expected), TOL)

    def test_factor_rejects_total_loss(self):
        with self.assertRaises(AttributionInputError):
            carino_factor(D(-1), D(0))

    def test_multi_period_links_exactly(self):
        res = brinson_multi_period([PERIOD_1, PERIOD_2, PERIOD_3])
        gp = D(1)
        gb = D(1)
        for p in res.periods:
            gp *= 1 + p.result.portfolio_return
            gb *= 1 + p.result.benchmark_return
        self.assertLessEqual(abs(res.portfolio_return - (gp - 1)), TOL)
        self.assertLessEqual(abs(res.benchmark_return - (gb - 1)), TOL)
        self.assertEqual(res.cumulative_active_return, gp - gb)
        linked = res.allocation_effect + res.selection_effect + res.interaction_effect
        self.assertLessEqual(abs(linked - (gp - gb)), D("1e-40"))
        self.assertLessEqual(abs(res.total_effect - res.active_return), D("1e-40"))
        seg_sum = sum((s.total_effect for s in res.segments), D(0))
        self.assertLessEqual(abs(seg_sum - res.total_effect), TOL)
        self.assertEqual(len(res.segments), 3)

    def test_accepts_results(self):
        singles = [brinson_single_period(p) for p in (PERIOD_1, PERIOD_2)]
        a = brinson_multi_period(singles)
        b = brinson_multi_period([PERIOD_1, PERIOD_2])
        self.assertEqual(a.total_effect, b.total_effect)

    def test_single_period_link_matches_single(self):
        res = brinson_multi_period([PERIOD_1])
        single = brinson_single_period(PERIOD_1)
        self.assertLessEqual(
            abs(res.allocation_effect - single.allocation_effect), D("1e-40")
        )
        self.assertLessEqual(
            abs(res.selection_effect - single.selection_effect), D("1e-40")
        )

    def test_equal_cumulative_returns(self):
        # Portfolio equals benchmark in aggregate but differs by period.
        p1 = [
            seg("A", "0.6", "0.5", "0.10", "0.10"),
            seg("B", "0.4", "0.5", "0.00", "0.00"),
        ]
        p2 = [
            seg("A", "0.4", "0.5", "0.00", "0.00"),
            seg("B", "0.6", "0.5", "0.10", "0.10"),
        ]
        res = brinson_multi_period([p1, p2])
        # Rp: 1.06 * 1.06 - 1; Rb: 1.05 * 1.05 - 1 -> not equal. Build equal case:
        q1 = [seg("A", "1", "1", "0.10", "0.05")]
        q2 = [seg("A", "1", "1", "0.05", "0.10")]
        res = brinson_multi_period([q1, q2])
        self.assertEqual(res.portfolio_return, res.benchmark_return)
        self.assertLessEqual(
            abs(res.carino_factor - D(1) / (1 + res.portfolio_return)), TOL
        )
        linked = res.allocation_effect + res.selection_effect + res.interaction_effect
        self.assertLessEqual(abs(linked), D("1e-40"))
        self.assertEqual(res.cumulative_active_return, D(0))

    def test_errors(self):
        with self.assertRaises(AttributionInputError):
            brinson_multi_period([])
        with self.assertRaises(AttributionInputError):
            brinson_multi_period(cast(Any, ["bad"]))
        with self.assertRaises(AttributionInputError):
            brinson_multi_period([[seg("A", "1", "1", "-1", "0")]])

    def test_to_dict(self):
        payload = json.loads(
            json.dumps(brinson_multi_period([PERIOD_1, PERIOD_2]).to_dict())
        )
        self.assertIsInstance(payload["total_effect"], str)
        self.assertEqual(len(payload["periods"]), 2)


class TimingGapTests(unittest.TestCase):
    def test_positive_timing(self):
        r = compute_timing_gap(D("0.08"), D("0.10"))
        self.assertEqual(r.arithmetic_timing_gap, D("0.02"))
        self.assertLessEqual(
            abs(r.geometric_timing_gap - (D("1.10") / D("1.08") - 1)), TOL
        )
        self.assertEqual(r.label, "positive_timing")
        self.assertIn("buying dips", r.interpretation)
        self.assertEqual(r.return_basis, "period")

    def test_negative_timing(self):
        r = compute_timing_gap(twr_annualized=D("0.10"), mwr_annualized=D("0.06"))
        self.assertEqual(r.label, "negative_timing")
        self.assertIn("cash drag", r.interpretation)
        self.assertEqual(r.return_basis, "annualized")
        self.assertLess(r.geometric_timing_gap, 0)

    def test_neutral(self):
        r = compute_timing_gap(D("0.05"), D("0.05"))
        self.assertEqual(r.label, "neutral")
        self.assertEqual(r.geometric_timing_gap, 0)

    def test_xirr_from_cashflows(self):
        flows = [
            CashFlow(date(2025, 1, 1), D(-1000)),
            CashFlow(date(2026, 1, 1), D(1100)),
        ]
        rate = xirr(flows)
        self.assertLessEqual(abs(rate - D("0.1")), D("1e-12"))
        r = compute_timing_gap(D("0.08"), cashflows=flows)
        self.assertEqual(r.mwr_source, "xirr")
        self.assertEqual(r.label, "positive_timing")

    def test_xirr_with_interim_contribution(self):
        flows = [
            ("2025-01-01", D(-1000)),
            {"date": "2025-07-02", "amount": D(-500)},
            (date(2026, 1, 1), D(1600)),
        ]
        rate = xirr(flows)
        # NPV at the solution is ~0.
        t0 = date(2025, 1, 1)
        npv = sum(
            (
                amt / (1 + rate) ** (D((d - t0).days) / D(365))
                for d, amt in [
                    (date(2025, 1, 1), D(-1000)),
                    (date(2025, 7, 2), D(-500)),
                    (date(2026, 1, 1), D(1600)),
                ]
            ),
            D(0),
        )
        self.assertLess(abs(npv), D("1e-20"))
        self.assertGreater(rate, 0)

    def test_errors(self):
        with self.assertRaises(TypeError):
            compute_timing_gap(0.05, D("0.05"))
        with self.assertRaises(AttributionInputError):
            compute_timing_gap(D("0.05"))
        with self.assertRaises(AttributionInputError):
            compute_timing_gap()
        with self.assertRaises(AttributionInputError):
            compute_timing_gap(D("0.05"), D("0.05"), twr_annualized=D("0.05"))
        with self.assertRaises(AttributionInputError):
            compute_timing_gap(D("-1"), D(0))
        with self.assertRaises(AttributionInputError):
            xirr([CashFlow(date(2025, 1, 1), D(1)), CashFlow(date(2026, 1, 1), D(1))])
        with self.assertRaises(AttributionInputError):
            compute_timing_gap(
                D("0.05"),
                D("0.05"),
                cashflows=[CashFlow(date(2025, 1, 1), D(1))],
            )

    def test_to_dict(self):
        payload = json.loads(
            json.dumps(compute_timing_gap(D("0.08"), D("0.1")).to_dict())
        )
        self.assertIsInstance(payload["geometric_timing_gap"], str)
        self.assertEqual(payload["label"], "positive_timing")


if __name__ == "__main__":
    unittest.main()
