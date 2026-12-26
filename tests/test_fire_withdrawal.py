"""Synthetic tests for the UK retirement withdrawal and SWR engine."""

import json
import unittest
from dataclasses import FrozenInstanceError
from decimal import Decimal as D
from decimal import localcontext

from alpholio.fire_withdrawal import (
    DEFAULT_NMPA_AGE,
    UK_FULL_NEW_STATE_PENSION_ANNUAL_GBP,
    UK_LUMP_SUM_ALLOWANCE_GBP,
    WithdrawalInputError,
    compute_coast_fire,
    simulate_withdrawal_plan,
    size_pre_pension_bridge,
    stress_test_historical_sequences,
)

Z = D(0)


def flat(pct, n):
    return [D(str(pct))] * n


class ConstantTests(unittest.TestCase):
    def test_uk_constants(self):
        self.assertEqual(UK_FULL_NEW_STATE_PENSION_ANNUAL_GBP, D("230.25") * 52)
        self.assertEqual(UK_LUMP_SUM_ALLOWANCE_GBP, D(268275))
        self.assertEqual(DEFAULT_NMPA_AGE, 57)


class BridgeTests(unittest.TestCase):
    def test_zero_return_is_undiscounted_sum(self):
        b = size_pre_pension_bridge(50, 57, D(20000), D(0))
        self.assertEqual(b.bridge_years, 7)
        self.assertEqual(b.bridge_required_gbp, D(140000))

    def test_positive_return_annuity_due(self):
        b = size_pre_pension_bridge(55, 57, D(10000), D(5))
        with localcontext() as ctx:
            ctx.prec = 50
            expected = D(10000) + D(10000) / D("1.05")
            self.assertAlmostEqual(b.bridge_required_gbp, expected, places=30)
        self.assertLess(b.bridge_required_gbp, b.undiscounted_bridge_gbp)

    def test_other_income_and_no_bridge(self):
        b = size_pre_pension_bridge(50, 55, D(20000), D(0), D(5000))
        self.assertEqual(b.net_annual_bridge_spend_gbp, D(15000))
        self.assertEqual(b.bridge_required_gbp, D(75000))
        none = size_pre_pension_bridge(60, 57, D(20000), D(3))
        self.assertEqual(none.bridge_years, 0)
        self.assertEqual(none.bridge_required_gbp, 0)
        covered = size_pre_pension_bridge(50, 57, D(10000), D(3), D(12000))
        self.assertEqual(covered.bridge_required_gbp, 0)

    def test_negative_return(self):
        b = size_pre_pension_bridge(55, 58, D(1000), D(-10))
        self.assertGreater(b.bridge_required_gbp, D(3000))

    def test_serialisation_and_frozen(self):
        b = size_pre_pension_bridge(50, 57, D(20000), D(2))
        d = b.to_dict()
        self.assertIsInstance(d["bridge_required_gbp"], str)
        json.dumps(d)
        with self.assertRaises(FrozenInstanceError):
            b.bridge_years = 1  # type: ignore[misc]


class SequencingTests(unittest.TestCase):
    def test_bridge_draws_gia_then_isa_and_locks_sipp(self):
        r = simulate_withdrawal_plan(
            D(50000),
            D(10000),
            D(300000),
            55,
            3,
            D(12000),
            flat(0, 3),
            gia_effective_tax_rate_pct=D(0),
            state_pension_real_gbp=Z,
        )
        y0 = r.years[0]
        self.assertEqual(y0.from_gia_gross_real_gbp, D(10000))
        self.assertEqual(y0.from_isa_real_gbp, D(2000))
        self.assertEqual(y0.end_sipp_real_gbp, D(300000))
        self.assertEqual(r.years[1].from_isa_real_gbp, D(12000))
        self.assertEqual(r.years[1].from_gia_gross_real_gbp, 0)
        # Age 57 crystallises 25% of the SIPP.
        self.assertEqual(r.years[2].age, 57)
        self.assertEqual(r.years[2].pcls_crystallised_real_gbp, D(75000))
        self.assertTrue(r.survived)

    def test_gia_tax_gross_up(self):
        r = simulate_withdrawal_plan(
            D(0),
            D(100000),
            D(0),
            50,
            1,
            D(9000),
            flat(0, 1),
            gia_effective_tax_rate_pct=D(10),
        )
        y = r.years[0]
        self.assertEqual(y.from_gia_gross_real_gbp, D(10000))
        self.assertEqual(y.tax_paid_real_gbp, D(1000))
        self.assertEqual(y.end_gia_real_gbp, D(90000))

    def test_bridge_shortfall_when_isa_gia_deplete_early(self):
        r = simulate_withdrawal_plan(
            D(10000),
            D(0),
            D(500000),
            50,
            8,
            D(6000),
            flat(0, 8),
            state_pension_real_gbp=Z,
        )
        self.assertFalse(r.survived)
        self.assertTrue(r.bridge_shortfall)
        self.assertEqual(r.depletion_age, 51)
        self.assertTrue(r.years[1].bridge_shortfall)
        self.assertEqual(r.years[1].delivered_spend_real_gbp, D(4000))
        # SIPP untouched before access.
        self.assertEqual(r.years[6].end_sipp_real_gbp, D(500000))

    def test_pcls_capped_by_lump_sum_allowance(self):
        r = simulate_withdrawal_plan(
            D(0), D(0), D(2000000), 57, 1, D(1000), flat(0, 1), state_pension_real_gbp=Z
        )
        self.assertEqual(r.pcls_total_real_gbp, D(268275))
        self.assertEqual(r.years[0].from_tax_free_pot_real_gbp, D(1000))
        self.assertEqual(r.years[0].tax_paid_real_gbp, 0)

    def test_taxable_sipp_grossed_up_after_tax_free_pot(self):
        # SIPP 100k -> PCLS 25k, taxable 75k. Spend 30k: 25k tax free + 5k net from SIPP.
        r = simulate_withdrawal_plan(
            D(0),
            D(0),
            D(100000),
            60,
            1,
            D(30000),
            flat(0, 1),
            sipp_effective_tax_rate_pct=D(20),
            state_pension_real_gbp=Z,
        )
        y = r.years[0]
        self.assertEqual(y.from_tax_free_pot_real_gbp, D(25000))
        self.assertEqual(y.from_sipp_gross_real_gbp, D(6250))
        self.assertEqual(y.tax_paid_real_gbp, D(1250))
        self.assertEqual(r.ending_total_real_gbp, D(100000) - D(25000) - D(6250))
        self.assertEqual(r.total_tax_paid_real_gbp, D(1250))

    def test_state_pension_offsets_withdrawal(self):
        r = simulate_withdrawal_plan(
            D(500000),
            D(0),
            D(0),
            66,
            2,
            D(20000),
            flat(0, 2),
            state_pension_age=67,
            state_pension_real_gbp=D("11973.00"),
        )
        self.assertEqual(r.years[0].net_need_real_gbp, D(20000))
        self.assertEqual(r.years[1].state_pension_real_gbp, D("11973.00"))
        self.assertEqual(r.years[1].from_isa_real_gbp, D("8027.00"))
        self.assertEqual(r.total_state_pension_real_gbp, D("11973.00"))

    def test_state_pension_above_spend_needs_no_portfolio(self):
        r = simulate_withdrawal_plan(
            D(0),
            D(0),
            D(0),
            68,
            3,
            D(10000),
            flat(0, 3),
            state_pension_real_gbp=D(12000),
        )
        self.assertTrue(r.survived)
        self.assertEqual(r.years[0].delivered_spend_real_gbp, D(10000))

    def test_returns_apply_after_withdrawal(self):
        r = simulate_withdrawal_plan(
            D(100000), D(0), D(0), 60, 1, D(10000), [D(10)], state_pension_real_gbp=Z
        )
        self.assertEqual(r.ending_total_real_gbp, D(99000))

    def test_depletion_age_recorded(self):
        r = simulate_withdrawal_plan(
            D(25000), D(0), D(0), 60, 5, D(10000), flat(0, 5), state_pension_real_gbp=Z
        )
        self.assertFalse(r.survived)
        self.assertEqual(r.depletion_age, 62)
        self.assertEqual(r.ending_total_real_gbp, 0)
        self.assertEqual(r.min_portfolio_real_gbp, 0)


class StrategyTests(unittest.TestCase):
    def test_percent_of_portfolio(self):
        r = simulate_withdrawal_plan(
            D(100000),
            D(0),
            D(0),
            60,
            3,
            D(4000),
            flat(0, 3),
            "percent_of_portfolio",
            state_pension_real_gbp=Z,
        )
        spends = [y.desired_spend_real_gbp for y in r.years]
        self.assertEqual(spends, [D(4000), D(3840), D("3686.40")])
        self.assertTrue(r.survived)
        self.assertEqual(r.initial_withdrawal_rate_pct, D(4))

    def test_guyton_klinger_capital_preservation(self):
        # Year 0: 100k, spend 5k (5%). Crash -50% -> 47.5k; 5k/47.5k > 6% -> cut 10%.
        r = simulate_withdrawal_plan(
            D(100000),
            D(0),
            D(0),
            60,
            2,
            D(5000),
            [D(-50), D(0)],
            "guyton_klinger",
            state_pension_real_gbp=Z,
        )
        self.assertEqual(r.years[0].guyton_klinger_action, "initial")
        self.assertEqual(
            r.years[1].guyton_klinger_action, "down_year_freeze+capital_preservation"
        )
        self.assertEqual(r.years[1].desired_spend_real_gbp, D(4500))

    def test_guyton_klinger_prosperity(self):
        # Boom +100%: 95k -> 190k; 5k/190k < 4% -> raise 10%.
        r = simulate_withdrawal_plan(
            D(100000),
            D(0),
            D(0),
            60,
            2,
            D(5000),
            [D(100), D(0)],
            "guyton_klinger",
            state_pension_real_gbp=Z,
        )
        self.assertEqual(r.years[1].guyton_klinger_action, "prosperity")
        self.assertEqual(r.years[1].desired_spend_real_gbp, D(5500))
        self.assertEqual(r.max_annual_spend_real_gbp, D(5500))
        self.assertEqual(r.min_annual_spend_real_gbp, D(5000))

    def test_guyton_klinger_maintain_within_guardrails(self):
        r = simulate_withdrawal_plan(
            D(100000),
            D(0),
            D(0),
            60,
            3,
            D(5000),
            flat(0, 3),
            "guyton_klinger",
            state_pension_real_gbp=Z,
        )
        self.assertEqual(
            [y.guyton_klinger_action for y in r.years],
            ["initial", "maintain", "maintain"],
        )
        self.assertEqual(r.years[2].desired_spend_real_gbp, D(5000))

    def test_guyton_klinger_down_year_freeze(self):
        # Mild loss keeps rate above initial but below the upper guardrail.
        r = simulate_withdrawal_plan(
            D(100000),
            D(0),
            D(0),
            60,
            2,
            D(5000),
            [D(-8), D(0)],
            "guyton_klinger",
            state_pension_real_gbp=Z,
            gk_inflation_pct=D(3),
        )
        self.assertEqual(r.years[1].guyton_klinger_action, "down_year_freeze")
        with localcontext() as ctx:
            ctx.prec = 50
            self.assertEqual(r.years[1].desired_spend_real_gbp, D(5000) / D("1.03"))
        # Default inflation of zero records the freeze without changing real spend.
        d = simulate_withdrawal_plan(
            D(100000),
            D(0),
            D(0),
            60,
            2,
            D(5000),
            [D(-8), D(0)],
            "guyton_klinger",
            state_pension_real_gbp=Z,
        )
        self.assertEqual(d.years[1].guyton_klinger_action, "down_year_freeze")
        self.assertEqual(d.years[1].desired_spend_real_gbp, D(5000))

    def test_result_serialises_decimals_as_strings(self):
        r = simulate_withdrawal_plan(
            D(100000), D(0), D(0), 60, 2, D(5000), flat(1, 2), state_pension_real_gbp=Z
        )
        d = r.to_dict()
        self.assertIsInstance(d["ending_total_real_gbp"], str)
        years = d["years"]
        assert isinstance(years, list)
        self.assertIsInstance(years[0]["start_total_real_gbp"], str)
        json.dumps(d)
        with self.assertRaises(FrozenInstanceError):
            r.survived = False  # type: ignore[misc]


class StressTests(unittest.TestCase):
    HISTORY = tuple(D(x) for x in ("5", "-10", "7", "3", "-20", "12", "4", "6"))

    def test_rolling_windows(self):
        s = stress_test_historical_sequences(
            D(100000), D(4000), 5, self.HISTORY, state_pension_real_gbp=Z
        )
        self.assertEqual(s.window_count, 4)
        self.assertEqual(len(s.windows), 4)
        self.assertEqual(s.success_count, sum(w.survived for w in s.windows))
        endings = [w.ending_total_real_gbp for w in s.windows]
        self.assertEqual(s.worst_ending_real_gbp, min(endings))
        self.assertEqual(s.worst_start_index, endings.index(min(endings)))
        ordered = sorted(endings)
        self.assertEqual(s.median_ending_real_gbp, (ordered[1] + ordered[2]) / 2)
        self.assertEqual(
            s.success_rate_pct, (D(s.success_count) / 4 * 100).quantize(D("0.01"))
        )
        json.dumps(s.to_dict())

    def test_swr_is_maximal_to_two_decimals(self):
        s = stress_test_historical_sequences(
            D(100000), D(4000), 5, self.HISTORY, state_pension_real_gbp=Z
        )
        swr = s.max_safe_withdrawal_rate_pct
        self.assertEqual(swr, swr.quantize(D("0.01")))
        self.assertGreater(swr, 0)

        def survives(rate):
            return (
                stress_test_historical_sequences(
                    D(100000),
                    D(100000) * rate / 100,
                    5,
                    self.HISTORY,
                    state_pension_real_gbp=Z,
                ).success_count
                == 4
            )

        self.assertTrue(survives(swr))
        self.assertFalse(survives(swr + D("0.01")))

    def test_zero_return_swr_is_one_over_horizon(self):
        s = stress_test_historical_sequences(
            D(100000), D(1000), 4, flat(0, 6), state_pension_real_gbp=Z
        )
        self.assertEqual(s.window_count, 3)
        self.assertEqual(s.max_safe_withdrawal_rate_pct, D("25.00"))
        self.assertEqual(s.success_rate_pct, D("100.00"))

    def test_wrapper_split_must_sum(self):
        with self.assertRaises(WithdrawalInputError):
            stress_test_historical_sequences(
                D(100000), D(1000), 2, flat(0, 3), initial_isa_gbp=D(50000)
            )
        ok = stress_test_historical_sequences(
            D(100000),
            D(1000),
            2,
            flat(0, 3),
            initial_isa_gbp=D(60000),
            initial_gia_gbp=D(40000),
            state_pension_real_gbp=Z,
        )
        self.assertEqual(ok.window_count, 2)


class CoastFireTests(unittest.TestCase):
    def test_basic(self):
        c = compute_coast_fire(35, 55, D(100000), D(35000))
        self.assertEqual(c.target_corpus_gbp, D(1000000))
        self.assertEqual(c.years_to_retirement, 20)
        with localcontext() as ctx:
            ctx.prec = 50
            self.assertAlmostEqual(
                c.coast_number_today_gbp, D(1000000) / D("1.05") ** 20, places=30
            )
            self.assertAlmostEqual(
                c.projected_corpus_at_retirement_no_new_savings_gbp,
                D(100000) * D("1.05") ** 20,
                places=30,
            )
        self.assertFalse(c.already_coast_fire)
        with localcontext() as ctx:
            ctx.prec = 50
            self.assertEqual(c.gap_to_coast_gbp, c.coast_number_today_gbp - D(100000))

    def test_already_coast_and_state_pension(self):
        c = compute_coast_fire(
            40, 60, D(900000), D(35000), state_pension_real_gbp=D(11973)
        )
        with localcontext() as ctx:
            ctx.prec = 50
            self.assertEqual(c.target_corpus_gbp, (D(35000) - D(11973)) / D("0.035"))
        self.assertTrue(c.already_coast_fire)
        self.assertEqual(c.gap_to_coast_gbp, 0)
        same = compute_coast_fire(60, 60, D(10), D(35000))
        self.assertEqual(same.coast_number_today_gbp, D(1000000))
        json.dumps(c.to_dict())


class ValidationTests(unittest.TestCase):
    def test_float_inputs_raise_type_error(self):
        with self.assertRaises(TypeError):
            size_pre_pension_bridge(50, 57, 20000.0, D(0))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            simulate_withdrawal_plan(1.0, D(0), D(0), 60, 1, D(1), [D(0)])  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            simulate_withdrawal_plan(D(1), D(0), D(0), 60, 1, D(1), [0.5])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            stress_test_historical_sequences(D(1), 0.1, 1, [D(0)])  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            compute_coast_fire(30, 60, D(1), D(1), swr_pct=3.5)  # type: ignore[arg-type]

    def test_invalid_inputs(self):
        bad = [
            lambda: size_pre_pension_bridge(50, 57, D(-1), D(0)),
            lambda: size_pre_pension_bridge(50, 57, D(1), D(-100)),
            lambda: size_pre_pension_bridge(50, 57, D("NaN"), D(0)),
            lambda: size_pre_pension_bridge(True, 57, D(1), D(0)),
            lambda: simulate_withdrawal_plan(D(1), D(0), D(0), 60, 0, D(1), [D(0)]),
            lambda: simulate_withdrawal_plan(D(1), D(0), D(0), 60, 3, D(1), [D(0)]),
            lambda: simulate_withdrawal_plan(
                D(1),
                D(0),
                D(0),
                60,
                1,
                D(1),
                [D(0)],
                "other",  # type: ignore[arg-type]
            ),
            lambda: simulate_withdrawal_plan(
                D(1),
                D(0),
                D(0),
                60,
                1,
                D(1),
                [D(0)],
                sipp_effective_tax_rate_pct=D(100),
            ),
            lambda: simulate_withdrawal_plan(
                D(1),
                D(0),
                D(0),
                60,
                1,
                D(1),
                [D(0)],
                gk_lower_guardrail_ratio=D("1.5"),
            ),
            lambda: simulate_withdrawal_plan(D(1), D(0), D(0), 60, 1, D(1), [D(-101)]),
            lambda: simulate_withdrawal_plan(D(-1), D(0), D(0), 60, 1, D(0), [D(0)]),
            lambda: stress_test_historical_sequences(D(0), D(1), 1, [D(0)]),
            lambda: stress_test_historical_sequences(D(1), D(1), 3, [D(0)]),
            lambda: compute_coast_fire(60, 50, D(1), D(1)),
            lambda: compute_coast_fire(30, 50, D(1), D(1), swr_pct=D(0)),
            lambda: compute_coast_fire(
                30, 50, D(1), D(1), expected_real_return_pct=D(-100)
            ),
        ]
        for i, fn in enumerate(bad):
            with self.subTest(i=i), self.assertRaises(WithdrawalInputError):
                fn()
        self.assertTrue(issubclass(WithdrawalInputError, ValueError))


if __name__ == "__main__":
    unittest.main()
