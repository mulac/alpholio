"""Synthetic tests for the benchmark and factor exposure analytics engine."""

import json
import math
import statistics
import unittest
from datetime import date, timedelta
from decimal import Decimal as D

from alpholio.benchmarks import (
    BenchmarkInputError,
    compare_against_benchmark,
    compare_multi_benchmark,
    compute_active_share,
    compute_rolling_benchmark_stats,
    estimate_factor_exposures,
)

BENCH = [
    "0.020",
    "-0.010",
    "0.030",
    "0.000",
    "-0.020",
    "0.015",
    "0.010",
    "-0.025",
    "0.005",
    "0.012",
    "-0.008",
    "0.018",
]
PORT = [
    "0.025",
    "-0.008",
    "0.028",
    "0.004",
    "-0.030",
    "0.020",
    "0.006",
    "-0.020",
    "0.009",
    "0.010",
    "-0.012",
    "0.022",
]
RF = [
    "0.002",
    "0.002",
    "0.0021",
    "0.0022",
    "0.002",
    "0.0019",
    "0.002",
    "0.002",
    "0.0021",
    "0.002",
    "0.0018",
    "0.002",
]


def month_ends(count, year=2024, month=1):
    out = []
    for i in range(count):
        m = month - 1 + i
        out.append(date(year + m // 12, m % 12 + 1, 28))
    return out


def series(values, dates=None) -> list[tuple[object, object]]:
    dates = dates or month_ends(len(values))
    return [
        (d, D(v) if not isinstance(v, D) else v)
        for d, v in zip(dates, values, strict=True)
    ]


def close(test, actual, expected, tol="1e-12"):
    test.assertIsNotNone(actual)
    test.assertLessEqual(
        abs(actual - D(str(expected))), D(tol), f"{actual} != {expected}"
    )


def floats(values):
    return [float(v) for v in values]


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.result = compare_against_benchmark(
            series(PORT), series(BENCH), series(RF), periods_per_year=12
        )
        self.p = floats(PORT)
        self.b = floats(BENCH)
        self.f = floats(RF)

    def test_alignment_metadata(self):
        r = self.result
        self.assertEqual(r.observations, 12)
        self.assertEqual(r.start_date, date(2024, 1, 28))
        self.assertEqual(r.end_date, date(2024, 12, 28))
        self.assertEqual(r.periods_per_year, 12)

    def test_cumulative_and_annualised_returns(self):
        p_cum = math.prod(1 + x for x in self.p) - 1
        b_cum = math.prod(1 + x for x in self.b) - 1
        close(self, self.result.portfolio_cumulative_return, p_cum)
        close(self, self.result.benchmark_cumulative_return, b_cum)
        close(self, self.result.excess_cumulative_return, p_cum - b_cum)
        p_ann = (1 + p_cum) ** (12 / 12) - 1
        b_ann = (1 + b_cum) ** (12 / 12) - 1
        close(self, self.result.portfolio_annualised_return, p_ann)
        close(self, self.result.benchmark_annualised_return, b_ann)
        close(self, self.result.excess_annualised_return, p_ann - b_ann)

    def test_beta_alpha_correlation(self):
        pe = [p - f for p, f in zip(self.p, self.f, strict=True)]
        be = [b - f for b, f in zip(self.b, self.f, strict=True)]
        beta = statistics.covariance(pe, be) / statistics.variance(be)
        close(self, self.result.beta, beta)
        rf_cum = math.prod(1 + x for x in self.f) - 1
        p_ann = float(self.result.portfolio_annualised_return)
        b_ann = float(self.result.benchmark_annualised_return)
        alpha = (p_ann - rf_cum) - beta * (b_ann - rf_cum)
        close(self, self.result.risk_free_annualised_return, rf_cum)
        close(self, self.result.alpha_annualised, alpha)
        corr = statistics.correlation(self.p, self.b)
        close(self, self.result.correlation, corr)
        close(self, self.result.r_squared, corr * corr)

    def test_tracking_error_and_information_ratio(self):
        active = [p - b for p, b in zip(self.p, self.b, strict=True)]
        te = statistics.stdev(active) * math.sqrt(12)
        close(self, self.result.tracking_error_annualised, te)
        expected = (
            float(self.result.portfolio_annualised_return)
            - float(self.result.benchmark_annualised_return)
        ) / te
        close(self, self.result.information_ratio, expected)

    def test_capture_ratios_and_hit_rate(self):
        up = [i for i, b in enumerate(self.b) if b > 0]
        down = [i for i, b in enumerate(self.b) if b < 0]
        self.assertEqual(self.result.upside_capture.periods, len(up))
        self.assertEqual(self.result.downside_capture.periods, len(down))
        up_ratio = (math.prod(1 + self.p[i] for i in up) - 1) / (
            math.prod(1 + self.b[i] for i in up) - 1
        )
        down_ratio = (math.prod(1 + self.p[i] for i in down) - 1) / (
            math.prod(1 + self.b[i] for i in down) - 1
        )
        close(self, self.result.upside_capture.ratio, up_ratio)
        close(self, self.result.upside_capture.percent, up_ratio * 100)
        close(self, self.result.downside_capture.ratio, down_ratio)
        close(self, self.result.downside_capture.percent, down_ratio * 100)
        hits = sum(1 for p, b in zip(self.p, self.b, strict=True) if p > b)
        self.assertEqual(self.result.outperforming_periods, hits)
        close(self, self.result.hit_rate_pct, hits / 12 * 100)

    def test_identical_series_has_unit_beta_and_zero_tracking_error(self):
        r = compare_against_benchmark(series(BENCH), series(BENCH), periods_per_year=12)
        close(self, r.beta, 1)
        close(self, r.alpha_annualised, 0)
        close(self, r.correlation, 1)
        close(self, r.r_squared, 1)
        self.assertEqual(r.tracking_error_annualised, D(0))
        self.assertIsNone(r.information_ratio)
        self.assertEqual(r.hit_rate_pct, D(0))
        close(self, r.upside_capture.ratio, 1)
        close(self, r.downside_capture.ratio, 1)
        self.assertTrue(any("tracking error is zero" in n for n in r.notes))

    def test_double_benchmark_has_beta_two_without_risk_free(self):
        doubled = [D(v) * 2 for v in BENCH]
        r = compare_against_benchmark(
            series(doubled), series(BENCH), periods_per_year=12
        )
        close(self, r.beta, 2)
        close(self, r.correlation, 1)

    def test_constant_annual_risk_free_rate(self):
        r = compare_against_benchmark(
            series(PORT), series(BENCH), risk_free_annual="0.04", periods_per_year=12
        )
        self.assertEqual(r.risk_free_annualised_return, D("0.04"))
        per_period = 1.04 ** (1 / 12) - 1
        pe = [p - per_period for p in self.p]
        be = [b - per_period for b in self.b]
        beta = statistics.covariance(pe, be) / statistics.variance(be)
        close(self, r.beta, beta)
        alpha = (float(r.portfolio_annualised_return) - 0.04) - beta * (
            float(r.benchmark_annualised_return) - 0.04
        )
        close(self, r.alpha_annualised, alpha)

    def test_alignment_uses_common_dates_and_sorts(self):
        p = series(PORT)
        shifted_dates = month_ends(len(BENCH), month=3)
        b_shifted = list(reversed(series(BENCH, shifted_dates)))
        r = compare_against_benchmark(p, b_shifted, periods_per_year=12)
        self.assertEqual(r.observations, 10)
        self.assertEqual(r.start_date, date(2024, 3, 28))
        self.assertEqual(r.end_date, date(2024, 12, 28))
        direct = compare_against_benchmark(
            series(PORT[2:], month_ends(10, month=3)),
            series(BENCH[:10], month_ends(10, month=3)),
            periods_per_year=12,
        )
        self.assertEqual(
            r.portfolio_cumulative_return, direct.portfolio_cumulative_return
        )
        self.assertEqual(r.beta, direct.beta)

    def test_iso_strings_and_int_returns_are_accepted(self):
        p = [("2024-01-31", 0), ("2024-02-29", "0.01"), ("2024-03-31", D("0.02"))]
        b = [("2024-01-31", "0.01"), ("2024-02-29", 0), ("2024-03-31", "-0.01")]
        r = compare_against_benchmark(p, b, periods_per_year=12)
        self.assertEqual(r.observations, 3)

    def test_zero_variance_benchmark_is_safe(self):
        flat = ["0.001"] * 6
        r = compare_against_benchmark(
            series(PORT[:6]), series(flat), periods_per_year=12
        )
        self.assertIsNone(r.beta)
        self.assertIsNone(r.alpha_annualised)
        self.assertIsNone(r.correlation)
        self.assertIsNone(r.r_squared)
        self.assertTrue(any("zero variance" in n for n in r.notes))

    def test_all_up_and_all_down_benchmarks(self):
        up_b = ["0.01", "0.02", "0.03", "0.01"]
        up_p = ["0.02", "0.01", "0.04", "0.00"]
        r = compare_against_benchmark(series(up_p), series(up_b), periods_per_year=12)
        self.assertIsNotNone(r.upside_capture.ratio)
        self.assertIsNone(r.downside_capture.ratio)
        self.assertEqual(r.downside_capture.periods, 0)
        self.assertTrue(any("no down periods" in n for n in r.notes))
        r = compare_against_benchmark(
            series(["-0.01", "-0.02", "0.01"]), series(["-0.02", "-0.03", "-0.01"])
        )
        self.assertIsNone(r.upside_capture.ratio)
        self.assertIsNotNone(r.downside_capture.ratio)
        self.assertTrue(any("no up periods" in n for n in r.notes))

    def test_total_loss_annualises_to_minus_one(self):
        r = compare_against_benchmark(
            series(["-1", "0.5", "0.1"]), series(BENCH[:3]), periods_per_year=12
        )
        self.assertEqual(r.portfolio_cumulative_return, D(-1))
        self.assertEqual(r.portfolio_annualised_return, D(-1))

    def test_rejects_insufficient_overlap(self):
        with self.assertRaises(ValueError):
            compare_against_benchmark(series(PORT[:1]), series(BENCH[:1]))
        other = series(BENCH, [date(2030, 1, 1) + timedelta(days=i) for i in range(12)])
        with self.assertRaises(BenchmarkInputError):
            compare_against_benchmark(series(PORT), other)

    def test_rejects_float_inputs(self):
        bad = series(PORT)
        bad[0] = (bad[0][0], 0.025)
        with self.assertRaises(TypeError):
            compare_against_benchmark(bad, series(BENCH))
        with self.assertRaises(TypeError):
            compare_against_benchmark(
                series(PORT), series(BENCH), risk_free_annual=0.04
            )
        with self.assertRaises(TypeError):
            compute_active_share({"A": 0.5, "B": 0.5}, {"A": 1})

    def test_rejects_bad_series(self):
        dup = series(PORT[:3]) + [series(PORT[:3])[0]]
        with self.assertRaises(BenchmarkInputError):
            compare_against_benchmark(dup, series(BENCH))
        with self.assertRaises(BenchmarkInputError):
            compare_against_benchmark(series(["-1.5", "0.1", "0.2"]), series(BENCH[:3]))
        with self.assertRaises(BenchmarkInputError):
            compare_against_benchmark(series(PORT), series(BENCH), periods_per_year=0)
        with self.assertRaises(BenchmarkInputError):
            compare_against_benchmark(
                series(PORT), series(BENCH), series(RF), risk_free_annual="0.01"
            )
        with self.assertRaises(BenchmarkInputError):
            compare_against_benchmark(
                [("not-a-date", "0.1"), ("2024-01-01", "0.1")], series(BENCH)
            )

    def test_to_dict_is_json_serialisable_with_decimal_strings(self):
        payload = self.result.to_dict()
        text = json.dumps(payload)
        loaded = json.loads(text)
        self.assertIsInstance(loaded["beta"], str)
        self.assertEqual(loaded["start_date"], "2024-01-28")
        self.assertIsInstance(loaded["upside_capture"]["ratio"], str)
        self.assertEqual(D(loaded["beta"]), self.result.beta)


class RollingTests(unittest.TestCase):
    def test_rolling_matches_window_comparisons(self):
        rolling = compute_rolling_benchmark_stats(
            series(PORT), series(BENCH), 6, series(RF), periods_per_year=12
        )
        self.assertEqual(len(rolling.points), 7)
        self.assertEqual(rolling.points[0].window_start, date(2024, 1, 28))
        self.assertEqual(rolling.points[0].window_end, date(2024, 6, 28))
        self.assertEqual(rolling.points[-1].window_end, date(2024, 12, 28))
        for i, point in enumerate(rolling.points):
            direct = compare_against_benchmark(
                series(PORT[i : i + 6]),
                series(BENCH[i : i + 6]),
                series(RF[i : i + 6]),
                periods_per_year=12,
            )
            self.assertEqual(point.beta, direct.beta)
            self.assertEqual(point.alpha_annualised, direct.alpha_annualised)
            self.assertEqual(point.correlation, direct.correlation)
            self.assertEqual(
                point.tracking_error_annualised, direct.tracking_error_annualised
            )

    def test_rolling_with_constant_risk_free(self):
        rolling = compute_rolling_benchmark_stats(
            series(PORT),
            series(BENCH),
            12,
            risk_free_annual="0.03",
            periods_per_year=12,
        )
        self.assertEqual(len(rolling.points), 1)
        direct = compare_against_benchmark(
            series(PORT), series(BENCH), risk_free_annual="0.03", periods_per_year=12
        )
        self.assertEqual(rolling.points[0].alpha_annualised, direct.alpha_annualised)

    def test_rolling_window_validation(self):
        with self.assertRaises(BenchmarkInputError):
            compute_rolling_benchmark_stats(series(PORT), series(BENCH), 1)
        with self.assertRaises(BenchmarkInputError):
            compute_rolling_benchmark_stats(series(PORT), series(BENCH), 13)
        with self.assertRaises(BenchmarkInputError):
            compute_rolling_benchmark_stats(series(PORT), series(BENCH), True)

    def test_rolling_to_dict(self):
        rolling = compute_rolling_benchmark_stats(series(PORT), series(BENCH), 4)
        loaded = json.loads(json.dumps(rolling.to_dict()))
        self.assertEqual(loaded["window"], 4)
        self.assertEqual(len(loaded["points"]), 9)
        self.assertIsInstance(loaded["points"][0]["tracking_error_annualised"], str)


class ActiveShareTests(unittest.TestCase):
    def test_identical_weights_have_zero_active_share(self):
        r = compute_active_share(
            {"AAA": "0.6", "BBB": "0.4"}, {"BBB": "0.4", "AAA": "0.6"}
        )
        self.assertEqual(r.active_share, D(0))

    def test_disjoint_weights_have_unit_active_share(self):
        r = compute_active_share({"AAA": 1}, {"BBB": 1})
        self.assertEqual(r.active_share, D(1))
        self.assertEqual(r.active_share_pct, D(100))

    def test_partial_overlap_uses_union(self):
        r = compute_active_share(
            {"AAA": "0.5", "BBB": "0.3", "CCC": "0.2"},
            {"AAA": "0.4", "BBB": "0.4", "DDD": "0.2"},
        )
        # |0.1| + |0.1| + |0.2| + |0.2| = 0.6, halved = 0.3
        self.assertEqual(r.active_share, D("0.3"))
        self.assertEqual([h.holding for h in r.holdings], ["AAA", "BBB", "CCC", "DDD"])

    def test_weight_sum_validation_and_tolerance(self):
        with self.assertRaises(BenchmarkInputError):
            compute_active_share({"AAA": "0.5"}, {"AAA": 1})
        r = compute_active_share({"AAA": "0.5000005", "BBB": "0.5"}, {"AAA": 1})
        self.assertGreaterEqual(r.active_share, D(0))
        self.assertLessEqual(r.active_share, D(1))
        with self.assertRaises(BenchmarkInputError):
            compute_active_share({"AAA": "-0.2", "BBB": "1.2"}, {"AAA": 1})
        with self.assertRaises(BenchmarkInputError):
            compute_active_share({}, {"AAA": 1})

    def test_active_share_to_dict(self):
        loaded = json.loads(
            json.dumps(compute_active_share({"A": 1}, {"B": 1}).to_dict())
        )
        self.assertEqual(loaded["active_share"], "1")


class MultiBenchmarkTests(unittest.TestCase):
    def test_scorecard_ranks_by_information_ratio(self):
        cash = ["0.003"] * 12
        us = [str(D(v) + D("0.002")) for v in BENCH]
        benchmarks = {
            "Global Equity": series(BENCH),
            "US Equity": series(us),
            "Cash Hurdle": series(cash),
            "Portfolio Clone": series(PORT),
        }
        card = compare_multi_benchmark(
            series(PORT), benchmarks, series(RF), periods_per_year=12
        )
        self.assertEqual(card.benchmarks, 4)
        self.assertEqual(card.ranked_by, "information_ratio")
        self.assertEqual([row.rank for row in card.rows], [1, 2, 3, 4])
        self.assertEqual(card.rows[-1].benchmark, "Portfolio Clone")
        self.assertIsNone(card.rows[-1].comparison.information_ratio)
        irs = [row.comparison.information_ratio for row in card.rows[:-1]]
        self.assertTrue(all(ir is not None for ir in irs))
        defined = [ir for ir in irs if ir is not None]
        self.assertEqual(defined, sorted(defined, reverse=True))
        for row in card.rows:
            direct = compare_against_benchmark(
                series(PORT), benchmarks[row.benchmark], series(RF), periods_per_year=12
            )
            self.assertEqual(row.comparison, direct)
        loaded = json.loads(json.dumps(card.to_dict()))
        self.assertEqual(len(loaded["rows"]), 4)

    def test_multi_benchmark_validation(self):
        with self.assertRaises(BenchmarkInputError):
            compare_multi_benchmark(series(PORT), {})
        with self.assertRaises(BenchmarkInputError):
            compare_multi_benchmark(series(PORT), ["not", "a", "mapping"])  # type: ignore[arg-type]


class FactorExposureTests(unittest.TestCase):
    def test_single_factor_matches_capm_beta(self):
        result = estimate_factor_exposures(
            series(PORT), {"Market": series(BENCH)}, series(RF), periods_per_year=12
        )
        direct = compare_against_benchmark(
            series(PORT), series(BENCH), series(RF), periods_per_year=12
        )
        self.assertEqual(len(result.exposures), 1)
        close(self, result.exposures[0].beta, direct.beta)
        # Regression R-squared is the squared correlation of excess returns,
        # which differs slightly from the raw-return correlation when the
        # risk-free series varies.
        pe = [float(a) - float(f) for a, f in zip(PORT, RF, strict=True)]
        be = [float(b) - float(f) for b, f in zip(BENCH, RF, strict=True)]
        corr = statistics.correlation(pe, be)
        close(self, result.r_squared, corr * corr)
        self.assertEqual(result.observations, 12)

    def test_two_factor_regression_recovers_known_coefficients(self):
        f1 = [D(v) for v in BENCH]
        f2 = [
            D(v)
            for v in [
                "0.01",
                "0.02",
                "-0.01",
                "0.005",
                "0.03",
                "-0.02",
                "0.004",
                "0.015",
                "-0.03",
                "0.02",
                "0.01",
                "-0.005",
            ]
        ]
        noise = [
            D(v)
            for v in [
                "0.001",
                "-0.002",
                "0.0015",
                "0",
                "0.002",
                "-0.001",
                "0.0005",
                "-0.0015",
                "0.001",
                "0.002",
                "-0.002",
                "0.001",
            ]
        ]
        port = [
            D("0.002") + D("0.8") * a + D("0.3") * b + e
            for a, b, e in zip(f1, f2, noise, strict=True)
        ]
        result = estimate_factor_exposures(
            series(port),
            {"Market": series(f1), "Size": series(f2)},
            periods_per_year=12,
        )
        betas = {e.factor: float(e.beta) for e in result.exposures}
        # Independent normal-equation solve in floats.
        y = [float(v) for v in port]
        cols = [[1.0] * 12, [float(v) for v in f1], [float(v) for v in f2]]
        xtx = [
            [sum(cols[i][t] * cols[j][t] for t in range(12)) for j in range(3)]
            for i in range(3)
        ]
        xty = [sum(cols[i][t] * y[t] for t in range(12)) for i in range(3)]
        coef = _gauss(xtx, xty)
        assert result.alpha_per_period is not None
        self.assertAlmostEqual(float(result.alpha_per_period), coef[0], places=12)
        self.assertAlmostEqual(betas["Market"], coef[1], places=12)
        self.assertAlmostEqual(betas["Size"], coef[2], places=12)
        self.assertAlmostEqual(betas["Market"], 0.8, delta=0.1)
        self.assertAlmostEqual(betas["Size"], 0.3, delta=0.1)
        assert result.r_squared is not None
        self.assertGreater(result.r_squared, D("0.9"))
        loaded = json.loads(json.dumps(result.to_dict()))
        self.assertIsInstance(loaded["exposures"][0]["beta"], str)

    def test_collinear_factors_are_safe(self):
        result = estimate_factor_exposures(
            series(PORT),
            {"A": series(BENCH), "B": series([D(v) * 2 for v in BENCH])},
            periods_per_year=12,
        )
        self.assertIsNone(result.alpha_per_period)
        self.assertEqual(result.exposures, ())
        self.assertTrue(result.notes)

    def test_factor_validation(self):
        with self.assertRaises(BenchmarkInputError):
            estimate_factor_exposures(series(PORT), {})
        with self.assertRaises(TypeError):
            bad = series(BENCH)
            bad[1] = (bad[1][0], 0.1)
            estimate_factor_exposures(series(PORT), {"M": bad})
        with self.assertRaises(BenchmarkInputError):
            estimate_factor_exposures(
                series(PORT[:2]), {"A": series(BENCH[:2]), "B": series(PORT[:2])}
            )


def _gauss(matrix, rhs):
    n = len(rhs)
    aug = [row[:] + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        aug[col], aug[pivot] = aug[pivot], aug[col]
        for r in range(col + 1, n):
            factor = aug[r][col] / aug[col][col]
            for c in range(col, n + 1):
                aug[r][c] -= factor * aug[col][c]
    out = [0.0] * n
    for row in range(n - 1, -1, -1):
        out[row] = (
            aug[row][n] - sum(aug[row][c] * out[c] for c in range(row + 1, n))
        ) / aug[row][row]
    return out


if __name__ == "__main__":
    unittest.main()
