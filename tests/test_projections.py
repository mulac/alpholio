"""Tests for the standalone real-terms projection engine (synthetic data only)."""

import json
import math
import random
import time
import unittest

from alpholio.projections import (
    CashBucket,
    CashFlowSchedule,
    GiaBucket,
    IsaBucket,
    LumpSum,
    ProjectionConfig,
    ReturnModel,
    bootstrap_indices,
    percentile,
    project,
)

SYNTH_MONTHLY = (
    0.012,
    -0.034,
    0.021,
    0.005,
    -0.081,
    0.043,
    0.017,
    -0.012,
    0.009,
    0.026,
    -0.045,
    0.031,
    0.002,
    0.014,
    -0.022,
    0.038,
    -0.006,
    0.011,
    0.019,
    -0.057,
    0.028,
    0.007,
    -0.015,
    0.033,
)
SYNTH_ANNUAL = (0.08, -0.21, 0.15, 0.03, -0.35, 0.27, 0.11, -0.04, 0.19, 0.06)


def zero_vol(mean: float, **kw: object) -> ReturnModel:
    return ReturnModel(annual_real_mean=mean, annual_volatility=0.0, **kw)  # type: ignore[arg-type]


def fv_monthly(start: float, monthly: float, annual_rate: float, years: int) -> float:
    rm = (1.0 + annual_rate) ** (1.0 / 12.0) - 1.0
    n = 12 * years
    grown = start * (1.0 + rm) ** n
    if rm == 0.0:
        return grown + monthly * n
    return grown + monthly * ((1.0 + rm) ** n - 1.0) / rm


class DeterminismTests(unittest.TestCase):
    def test_same_seed_identical_gbm(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=15,
            paths=300,
            seed=42,
            isa=IsaBucket(balance=5_000),
            gia=GiaBucket(balance=2_000),
            cash=CashBucket(balance=1_000, annual_volatility=0.02),
            cash_flows=CashFlowSchedule(monthly_contribution=300),
            targets=(100_000,),
        )
        a = json.dumps(project(cfg).to_dict(), sort_keys=True)
        b = json.dumps(project(cfg).to_dict(), sort_keys=True)
        self.assertEqual(a, b)

    def test_same_seed_identical_bootstrap(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=10,
            paths=200,
            seed=3,
            returns=ReturnModel(
                mode="stationary_block", historical_returns=SYNTH_MONTHLY
            ),
            isa=IsaBucket(balance=1_000),
            targets=(50_000,),
        )
        self.assertEqual(project(cfg).to_dict(), project(cfg).to_dict())

    def test_different_seed_differs(self) -> None:
        base = dict(horizon_years=10, paths=200, isa=IsaBucket(balance=1_000))
        a = project(ProjectionConfig(seed=1, **base))  # type: ignore[arg-type]
        b = project(ProjectionConfig(seed=2, **base))  # type: ignore[arg-type]
        self.assertNotEqual(a.fan.real_pre_tax[-1], b.fan.real_pre_tax[-1])


class AnalyticalTests(unittest.TestCase):
    def test_zero_vol_compound_growth_isa(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=10,
            paths=3,
            seed=1,
            returns=zero_vol(0.05),
            isa=IsaBucket(balance=10_000),
            cash_flows=CashFlowSchedule(monthly_contribution=400),
        )
        res = project(cfg)
        expected = fv_monthly(10_000, 400, 0.05, 10)
        for key in ("p10", "p50", "p90"):
            self.assertAlmostEqual(
                res.fan.real_pre_tax[-1].percentiles[key], expected, places=6
            )
            self.assertAlmostEqual(
                res.fan.real_post_tax[-1].percentiles[key], expected, places=6
            )
        self.assertAlmostEqual(
            res.fan.real_pre_tax[5].percentiles["p50"],
            fv_monthly(10_000, 400, 0.05, 5),
            places=6,
        )

    def test_zero_vol_lump_sum_no_contributions(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=7,
            paths=1,
            returns=zero_vol(0.03),
            isa=IsaBucket(balance=20_000),
        )
        res = project(cfg)
        self.assertAlmostEqual(
            res.fan.real_pre_tax[-1].percentiles["p50"], 20_000 * 1.03**7, places=6
        )

    def test_zero_vol_gia_post_cgt(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=10,
            paths=2,
            returns=zero_vol(0.05),
            isa=IsaBucket(annual_cap=0.0),
            gia=GiaBucket(balance=50_000, cgt_rate=0.20, annual_exempt=3_000),
            cash_flows=CashFlowSchedule(annual_contribution=1_000),
        )
        res = project(cfg)
        value = 50_000 * 1.05**10 + 1_000 * (1.05**10 - 1.0) / 0.05
        basis = 50_000 + 10 * 1_000
        expected_post = value - 0.20 * max(0.0, value - basis - 3_000)
        self.assertAlmostEqual(
            res.fan.real_pre_tax[-1].percentiles["p50"], value, places=6
        )
        self.assertAlmostEqual(
            res.fan.real_post_tax[-1].percentiles["p50"], expected_post, places=6
        )
        self.assertLess(expected_post, value)

    def test_gia_loss_pays_no_cgt(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=5,
            paths=1,
            returns=zero_vol(-0.02),
            isa=IsaBucket(annual_cap=0.0),
            gia=GiaBucket(balance=10_000),
        )
        res = project(cfg)
        self.assertEqual(
            res.fan.real_pre_tax[-1].percentiles["p50"],
            res.fan.real_post_tax[-1].percentiles["p50"],
        )
        self.assertEqual(res.risk.probability_real_loss, 1.0)

    def test_nominal_scaling(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=4,
            paths=1,
            returns=zero_vol(0.0, annual_inflation=0.025),
            isa=IsaBucket(balance=1_000),
        )
        res = project(cfg)
        self.assertAlmostEqual(
            res.fan.nominal_pre_tax[4].percentiles["p50"], 1_000 * 1.025**4, places=9
        )
        self.assertAlmostEqual(
            res.fan.real_pre_tax[4].percentiles["p50"], 1_000, places=9
        )

    def test_cash_bucket_own_return(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=3,
            paths=1,
            returns=zero_vol(0.05),
            cash=CashBucket(balance=1_000, annual_real_mean=0.01),
        )
        res = project(cfg)
        self.assertAlmostEqual(
            res.fan.real_pre_tax[-1].percentiles["p50"], 1_000 * 1.01**3, places=6
        )


class IsaCapTests(unittest.TestCase):
    def test_overflow_into_gia(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=1,
            paths=1,
            returns=zero_vol(0.0),
            cash_flows=CashFlowSchedule(annual_contribution=30_000),
        )
        res = project(cfg)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["isa"], 20_000)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["gia"], 10_000)
        self.assertAlmostEqual(res.uninvested_contributions, 0.0)

    def test_no_overflow_leaves_uninvested(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=2,
            paths=1,
            returns=zero_vol(0.0),
            isa=IsaBucket(overflow_to_gia=False),
            cash_flows=CashFlowSchedule(monthly_contribution=2_500),
        )
        res = project(cfg)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["isa"], 40_000)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["gia"], 0.0)
        self.assertAlmostEqual(res.uninvested_contributions, 20_000)

    def test_monthly_cap_resets_each_year(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=3,
            paths=1,
            returns=zero_vol(0.0),
            cash_flows=CashFlowSchedule(monthly_contribution=2_000),
        )
        res = project(cfg)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["isa"], 60_000)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["gia"], 12_000)

    def test_lump_sum_destination_gia(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=3,
            paths=1,
            returns=zero_vol(0.0),
            cash_flows=CashFlowSchedule(
                lump_sums=(LumpSum(year=2, amount=5_000, destination="gia"),)
            ),
        )
        res = project(cfg)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["gia"], 5_000)
        self.assertAlmostEqual(res.fan.real_pre_tax[1].percentiles["p50"], 0.0)
        self.assertAlmostEqual(res.fan.real_pre_tax[2].percentiles["p50"], 5_000)

    def test_rebalance_to_cash_weight(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=2,
            paths=1,
            returns=zero_vol(0.0),
            isa=IsaBucket(balance=10_000),
            rebalance_annually=True,
            cash_target_weight=0.4,
        )
        res = project(cfg)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["cash"], 4_000)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["isa"], 6_000)


class BootstrapTests(unittest.TestCase):
    def test_indices_within_range_and_length(self) -> None:
        rng = random.Random(0)
        for mode in ("moving_block", "stationary_block"):
            idx = bootstrap_indices(7, 100, 4, rng, mode)  # type: ignore[arg-type]
            self.assertEqual(len(idx), 100)
            self.assertTrue(all(0 <= i < 7 for i in idx))

    def test_moving_blocks_are_contiguous(self) -> None:
        idx = bootstrap_indices(10, 12, 3, random.Random(5), "moving_block")
        for b in range(4):
            block = idx[3 * b : 3 * b + 3]
            self.assertEqual(block[1], (block[0] + 1) % 10)
            self.assertEqual(block[2], (block[0] + 2) % 10)

    def test_sampled_wealth_within_historical_bounds(self) -> None:
        for mode in ("moving_block", "stationary_block"):
            for freq, series in (("monthly", SYNTH_MONTHLY), ("annual", SYNTH_ANNUAL)):
                cfg = ProjectionConfig(
                    horizon_years=6,
                    paths=400,
                    seed=11,
                    returns=ReturnModel(
                        mode=mode,
                        historical_returns=series,  # type: ignore[arg-type]
                        frequency=freq,  # type: ignore[arg-type]
                        block_length=3,
                    ),  # type: ignore[arg-type]
                    isa=IsaBucket(balance=1_000),
                )
                res = project(cfg)
                lo = 1_000 * (1 + min(series)) ** (6 * (12 if freq == "monthly" else 1))
                hi = 1_000 * (1 + max(series)) ** (6 * (12 if freq == "monthly" else 1))
                for point in res.fan.real_pre_tax:
                    for value in point.percentiles.values():
                        self.assertGreaterEqual(value, lo - 1e-6)
                        self.assertLessEqual(value, hi + 1e-6)

    def test_constant_series_matches_compounding(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=5,
            paths=5,
            returns=ReturnModel(mode="moving_block", historical_returns=(0.01,) * 12),
            isa=IsaBucket(balance=1_000),
        )
        res = project(cfg)
        self.assertAlmostEqual(
            res.fan.real_pre_tax[-1].percentiles["p50"], 1_000 * 1.01**60, places=6
        )

    def test_short_series(self) -> None:
        for series in ((0.02,), (0.02, -0.01)):
            for mode in ("moving_block", "stationary_block"):
                cfg = ProjectionConfig(
                    horizon_years=3,
                    paths=20,
                    returns=ReturnModel(
                        mode=mode,
                        historical_returns=series,  # type: ignore[arg-type]
                        frequency="annual",
                        block_length=12,
                    ),
                    isa=IsaBucket(balance=100),
                )
                res = project(cfg)
                self.assertEqual(len(res.fan.real_pre_tax), 4)
                self.assertEqual(res.steps_per_year, 1)

    def test_paired_cash_history(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=3,
            paths=20,
            returns=ReturnModel(
                mode="stationary_block",
                historical_returns=SYNTH_ANNUAL,
                frequency="annual",
            ),
            cash=CashBucket(
                balance=500, historical_returns=tuple(0.0 for _ in SYNTH_ANNUAL)
            ),
        )
        res = project(cfg)
        self.assertAlmostEqual(res.terminal_buckets_real_p50["cash"], 500)

    def test_annual_frequency_monthly_contributions(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=2,
            paths=1,
            returns=ReturnModel(
                mode="moving_block", historical_returns=(0.0,), frequency="annual"
            ),
            cash_flows=CashFlowSchedule(monthly_contribution=100),
        )
        res = project(cfg)
        self.assertAlmostEqual(res.fan.real_pre_tax[-1].percentiles["p50"], 2_400)


class TargetTests(unittest.TestCase):
    def _cfg(
        self, targets: tuple[float, ...], monthly: float = 500
    ) -> ProjectionConfig:
        return ProjectionConfig(
            horizon_years=20,
            paths=800,
            seed=9,
            isa=IsaBucket(balance=10_000),
            cash_flows=CashFlowSchedule(monthly_contribution=monthly),
            targets=targets,
        )

    def test_higher_target_lower_probability(self) -> None:
        res = project(self._cfg((50_000, 150_000, 250_000, 400_000, 1_000_000)))
        probs = [t.probability_by_horizon for t in res.targets]
        for a, b in zip(probs, probs[1:]):
            self.assertGreaterEqual(a, b)
        for t in res.targets:
            self.assertGreaterEqual(
                t.probability_ever_touched, t.probability_terminal_at_or_above
            )
            self.assertTrue(0.0 <= t.probability_by_horizon <= 1.0)

    def test_higher_contribution_higher_probability(self) -> None:
        probs = [
            project(self._cfg((300_000,), monthly=m)).targets[0].probability_by_horizon
            for m in (100, 400, 800, 1_500)
        ]
        for a, b in zip(probs, probs[1:]):
            self.assertLessEqual(a, b)

    def test_already_reached_target(self) -> None:
        res = project(self._cfg((5_000,)))
        t = res.targets[0]
        self.assertEqual(t.probability_by_horizon, 1.0)
        self.assertEqual(t.median_year_to_reach, 0.0)

    def test_unreachable_target_has_no_median_year(self) -> None:
        res = project(self._cfg((1e12,)))
        self.assertEqual(res.targets[0].probability_by_horizon, 0.0)
        self.assertIsNone(res.targets[0].median_year_to_reach)

    def test_deterministic_target_year(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=10,
            paths=1,
            returns=zero_vol(0.0),
            cash_flows=CashFlowSchedule(annual_contribution=1_000),
            targets=(3_000,),
        )
        self.assertEqual(project(cfg).targets[0].median_year_to_reach, 3.0)


class ValidationTests(unittest.TestCase):
    def assertInvalid(self, cfg: ProjectionConfig, fragment: str = "") -> None:
        with self.assertRaises(ValueError) as ctx:
            project(cfg)
        if fragment:
            self.assertIn(fragment, str(ctx.exception))

    def test_negative_horizon(self) -> None:
        self.assertInvalid(ProjectionConfig(horizon_years=-1), "horizon_years")

    def test_non_integer_horizon(self) -> None:
        self.assertInvalid(ProjectionConfig(horizon_years=2.5))  # type: ignore[arg-type]

    def test_bad_path_counts(self) -> None:
        self.assertInvalid(ProjectionConfig(horizon_years=1, paths=0), "paths")
        self.assertInvalid(ProjectionConfig(horizon_years=1, paths=-5), "paths")

    def test_negative_balances(self) -> None:
        self.assertInvalid(
            ProjectionConfig(horizon_years=1, isa=IsaBucket(balance=-1)), "isa"
        )
        self.assertInvalid(
            ProjectionConfig(horizon_years=1, gia=GiaBucket(balance=-1)), "gia"
        )
        self.assertInvalid(
            ProjectionConfig(horizon_years=1, cash=CashBucket(balance=-1)), "cash"
        )

    def test_invalid_percentiles(self) -> None:
        self.assertInvalid(
            ProjectionConfig(horizon_years=1, percentiles=(10, 101)), "percentiles"
        )
        self.assertInvalid(
            ProjectionConfig(horizon_years=1, percentiles=(-1,)), "percentiles"
        )
        self.assertInvalid(
            ProjectionConfig(horizon_years=1, percentiles=()), "percentiles"
        )
        with self.assertRaises(ValueError):
            percentile([], 50)

    def test_bootstrap_requires_history(self) -> None:
        self.assertInvalid(
            ProjectionConfig(horizon_years=1, returns=ReturnModel(mode="moving_block"))
        )
        self.assertInvalid(
            ProjectionConfig(
                horizon_years=1,
                returns=ReturnModel(mode="stationary_block", historical_returns=()),
            )
        )

    def test_bad_returns_and_params(self) -> None:
        self.assertInvalid(
            ProjectionConfig(
                horizon_years=1, returns=ReturnModel(annual_volatility=-0.1)
            )
        )
        self.assertInvalid(
            ProjectionConfig(
                horizon_years=1, returns=ReturnModel(annual_real_mean=-1.0)
            )
        )
        self.assertInvalid(
            ProjectionConfig(
                horizon_years=1,
                returns=ReturnModel(
                    mode="moving_block", historical_returns=(0.1, -1.2)
                ),
            )
        )
        self.assertInvalid(
            ProjectionConfig(horizon_years=1, returns=ReturnModel(mode="nope")),  # type: ignore[arg-type]
        )
        self.assertInvalid(
            ProjectionConfig(
                horizon_years=1, returns=ReturnModel(equity_cash_correlation=1.5)
            )
        )
        self.assertInvalid(
            ProjectionConfig(horizon_years=1, gia=GiaBucket(cgt_rate=1.5))
        )
        self.assertInvalid(ProjectionConfig(horizon_years=1, rebalance_annually=True))
        self.assertInvalid(ProjectionConfig(horizon_years=1, targets=(-5,)))
        self.assertInvalid(
            ProjectionConfig(
                horizon_years=1,
                cash_flows=CashFlowSchedule(monthly_contribution=math.nan),
            )
        )

    def test_bad_lump_sums(self) -> None:
        self.assertInvalid(
            ProjectionConfig(
                horizon_years=2,
                cash_flows=CashFlowSchedule(lump_sums=(LumpSum(year=3, amount=1),)),
            )
        )
        self.assertInvalid(
            ProjectionConfig(
                horizon_years=2,
                cash_flows=CashFlowSchedule(lump_sums=(LumpSum(year=1, amount=-1),)),
            )
        )

    def test_horizon_zero(self) -> None:
        res = project(
            ProjectionConfig(horizon_years=0, paths=2, isa=IsaBucket(balance=10))
        )
        self.assertEqual(len(res.fan.real_pre_tax), 1)
        self.assertEqual(res.fan.real_pre_tax[0].percentiles["p50"], 10)


class OutputAndPerformanceTests(unittest.TestCase):
    def test_json_serialisable_and_fan_shape(self) -> None:
        res = project(ProjectionConfig(horizon_years=5, paths=50, targets=(1_000,)))
        payload = json.loads(json.dumps(res.to_dict()))
        for fan in (
            "real_pre_tax",
            "real_post_tax",
            "nominal_pre_tax",
            "nominal_post_tax",
        ):
            self.assertEqual(len(payload["fan"][fan]), 6)
            self.assertEqual(
                set(payload["fan"][fan][0]["percentiles"]),
                {"p10", "p25", "p50", "p75", "p90"},
            )
        for point in res.fan.real_pre_tax:
            vals = [point.percentiles[k] for k in ("p10", "p25", "p50", "p75", "p90")]
            self.assertEqual(vals, sorted(vals))

    def test_drawdown_ordering(self) -> None:
        res = project(ProjectionConfig(horizon_years=20, paths=500, seed=4))
        self.assertGreaterEqual(res.risk.p90_max_drawdown, res.risk.median_max_drawdown)
        self.assertTrue(0.0 <= res.risk.median_max_drawdown <= 1.0)

    def test_performance_2000_paths_20_years(self) -> None:
        cfg = ProjectionConfig(
            horizon_years=20,
            paths=2000,
            seed=1,
            isa=IsaBucket(balance=10_000),
            gia=GiaBucket(balance=5_000),
            cash=CashBucket(balance=2_000, annual_volatility=0.03),
            cash_flows=CashFlowSchedule(monthly_contribution=500),
            targets=(100_000, 250_000, 500_000),
        )
        project(cfg)
        best = math.inf
        for _ in range(3):
            t0 = time.perf_counter()
            project(cfg)
            best = min(best, time.perf_counter() - t0)
        print(f"\nprojection benchmark: 2000 paths x 20 years = {best:.3f}s")
        self.assertLess(best, 1.0)


if __name__ == "__main__":
    unittest.main()
