"""Synthetic tests for the portfolio snapshot diff and alerting engine."""

import json
import unittest
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from decimal import localcontext
from typing import Any, cast

from alpholio.alerts import (
    AlertInputError,
    AlertRules,
    PortfolioSnapshot,
    PositionSnapshot,
    deduplicate_alerts,
    diff_portfolio_snapshots,
    evaluate_portfolio_alerts,
    uk_tax_year_end,
)


def pos(symbol, quantity, value, currency="GBP", cost=None):
    return PositionSnapshot(
        symbol=symbol,
        quantity=D(quantity),
        value_gbp=D(value),
        currency=currency,
        cost_basis_gbp=None if cost is None else D(cost),
    )


def snap(as_of, cash, total, positions=(), last_synced_at=None):
    return PortfolioSnapshot(
        as_of=as_of,
        cash_gbp=cash,
        total_value_gbp=total,
        positions=tuple(positions),
        last_synced_at=last_synced_at,
    )


PREV = snap(
    date(2026, 1, 1),
    "1000",
    "10000",
    [
        pos("ACME", "10", "5000"),
        pos("BETA", "5", "2000", "USD"),
        pos("OLD", "1", "2000"),
    ],
)
CURR = snap(
    date(2026, 2, 1),
    "800",
    "11000",
    [
        pos("ACME", "12", "6000"),
        pos("BETA", "5", "1500", "USD"),
        pos("NEW", "3", "2700"),
    ],
)


def rows_by_symbol(diff):
    return {row.symbol: row for row in diff.positions}


class InputValidationTests(unittest.TestCase):
    def test_float_position_values_are_rejected(self):
        with self.assertRaises(TypeError):
            PositionSnapshot("ACME", 1.5, D("10"))
        with self.assertRaises(TypeError):
            PositionSnapshot("ACME", D("1"), 10.0)
        with self.assertRaises(TypeError):
            PositionSnapshot("ACME", D("1"), D("10"), cost_basis_gbp=1.0)

    def test_float_snapshot_values_are_rejected(self):
        with self.assertRaises(TypeError):
            snap(date(2026, 1, 1), 1.0, "10")
        with self.assertRaises(TypeError):
            snap(date(2026, 1, 1), "1", 10.5)

    def test_float_thresholds_are_rejected(self):
        with self.assertRaises(TypeError):
            diff_portfolio_snapshots(PREV, CURR, material_move_pct=5.0)
        with self.assertRaises(TypeError):
            AlertRules(max_single_position_weight=20.0)
        with self.assertRaises(TypeError):
            evaluate_portfolio_alerts(CURR, peak_value_gbp=12000.0)
        with self.assertRaises(TypeError):
            evaluate_portfolio_alerts(CURR, isa_contributed_gbp=1.0)

    def test_invalid_values_raise_value_error(self):
        with self.assertRaises(ValueError):
            PositionSnapshot("ACME", "abc", D("1"))
        with self.assertRaises(ValueError):
            PositionSnapshot("ACME", D("NaN"), D("1"))
        with self.assertRaises(ValueError):
            PositionSnapshot("", D("1"), D("1"))
        with self.assertRaises(ValueError):
            snap("not-a-date", "1", "1")
        with self.assertRaises(AlertInputError):
            snap(
                date(2026, 1, 1),
                "0",
                "10",
                [pos("ACME", "1", "5"), pos("acme", "1", "5")],
            )
        with self.assertRaises(AlertInputError):
            diff_portfolio_snapshots(CURR, PREV)
        with self.assertRaises(AlertInputError):
            diff_portfolio_snapshots(cast(Any, {"as_of": "2026-01-01"}), CURR)
        with self.assertRaises(AlertInputError):
            AlertRules(
                max_single_position_weight=D("40"),
                critical_single_position_weight=D("30"),
            )

    def test_symbols_and_currencies_are_normalised(self):
        p = pos(" acme ", "1", "1", "usd")
        self.assertEqual(p.symbol, "ACME")
        self.assertEqual(p.currency, "USD")

    def test_int_and_str_inputs_become_decimals(self):
        p = PositionSnapshot("ACME", 3, "12.50")
        self.assertEqual(p.quantity, D(3))
        self.assertIsInstance(p.value_gbp, D)


class SnapshotDiffTests(unittest.TestCase):
    def setUp(self):
        self.diff = diff_portfolio_snapshots(PREV, CURR)
        self.rows = rows_by_symbol(self.diff)

    def test_added_and_removed_positions(self):
        self.assertEqual(self.diff.added, ("NEW",))
        self.assertEqual(self.diff.removed, ("OLD",))
        self.assertEqual(self.rows["NEW"].change, "added")
        self.assertIsNone(self.rows["NEW"].prev_quantity)
        self.assertEqual(self.rows["NEW"].prev_weight_pct, D(0))
        self.assertEqual(self.rows["OLD"].change, "removed")
        self.assertEqual(self.rows["OLD"].curr_weight_pct, D(0))
        self.assertEqual(self.rows["OLD"].value_change_pct, D(-100))

    def test_quantity_changes(self):
        self.assertEqual(self.diff.quantity_changed, ("ACME",))
        acme = self.rows["ACME"]
        self.assertEqual(acme.change, "increased")
        self.assertEqual(acme.quantity_delta, D(2))
        self.assertTrue(acme.quantity_changed)
        beta = self.rows["BETA"]
        self.assertEqual(beta.change, "unchanged")
        self.assertFalse(beta.quantity_changed)

    def test_value_deltas_and_percentages(self):
        self.assertEqual(self.rows["ACME"].value_delta_gbp, D(1000))
        self.assertEqual(self.rows["ACME"].value_change_pct, D(20))
        self.assertEqual(self.rows["BETA"].value_delta_gbp, D(-500))
        self.assertEqual(self.rows["BETA"].value_change_pct, D(-25))

    def test_weight_shifts_in_percentage_points(self):
        acme = self.rows["ACME"]
        self.assertEqual(acme.prev_weight_pct, D(50))
        self.assertEqual(
            cast(D, acme.curr_weight_pct).quantize(D("0.000001")), D("54.545455")
        )
        assert acme.curr_weight_pct is not None and acme.prev_weight_pct is not None
        with localcontext() as ctx:
            ctx.prec = 50
            expected_shift = acme.curr_weight_pct - acme.prev_weight_pct
        self.assertEqual(acme.weight_shift_pp, expected_shift)
        self.assertEqual(self.rows["OLD"].weight_shift_pp, D(-20))
        self.assertEqual(
            self.rows["NEW"].weight_shift_pp, self.rows["NEW"].curr_weight_pct
        )
        with localcontext() as ctx:
            ctx.prec = 50
            expected_cash_shift = D(800) / D(11000) * 100 - D(10)
        self.assertEqual(self.diff.cash_weight_shift_pp, expected_cash_shift)

    def test_portfolio_and_cash_deltas(self):
        self.assertEqual(self.diff.total_delta_gbp, D(1000))
        self.assertEqual(self.diff.total_delta_pct, D(10))
        self.assertEqual(self.diff.cash_delta_gbp, D(-200))

    def test_material_move_threshold(self):
        self.assertEqual(self.diff.material_moves, ("ACME", "BETA", "NEW", "OLD"))
        loose = diff_portfolio_snapshots(PREV, CURR, material_move_pct=D("21"))
        self.assertEqual(loose.material_moves, ("BETA", "NEW"))
        exact = diff_portfolio_snapshots(PREV, CURR, material_move_pct="20")
        self.assertIn("ACME", exact.material_moves)

    def test_small_added_position_is_not_material(self):
        curr = snap(
            date(2026, 2, 1),
            "1000",
            "10000",
            [pos("ACME", "10", "5000"), pos("TINY", "1", "100")],
        )
        prev = snap(date(2026, 1, 1), "1000", "10000", [pos("ACME", "10", "5000")])
        diff = diff_portfolio_snapshots(prev, curr)
        self.assertEqual(diff.added, ("TINY",))
        self.assertEqual(diff.material_moves, ())

    def test_summary_bullets(self):
        summary = self.diff.summary
        self.assertEqual(
            summary[0],
            "Portfolio value rose by \u00a31,000.00 (+10.00%) from 2026-01-01 to "
            "2026-02-01, to \u00a311,000.00.",
        )
        self.assertEqual(summary[1], "Cash fell by \u00a3200.00 to \u00a3800.00.")
        self.assertIn(
            "ACME: quantity 10 to 12, value +\u00a31,000.00 (+20.00%), weight +4.55 pp.",
            summary,
        )
        self.assertIn(
            "Removed OLD: previously 1 unit worth \u00a32,000.00 "
            "(20.00% of the portfolio).",
            summary,
        )
        self.assertTrue(summary[-1].startswith("Material moves"))

    def test_identical_snapshots_have_no_changes(self):
        diff = diff_portfolio_snapshots(PREV, PREV)
        self.assertEqual(diff.total_delta_gbp, D(0))
        self.assertEqual(diff.added, ())
        self.assertEqual(diff.removed, ())
        self.assertEqual(diff.material_moves, ())
        self.assertTrue(all(r.change == "unchanged" for r in diff.positions))
        self.assertIn("unchanged", diff.summary[0])

    def test_zero_previous_total_gives_no_percentage(self):
        prev = snap(date(2026, 1, 1), "0", "0")
        curr = snap(date(2026, 1, 2), "100", "100")
        diff = diff_portfolio_snapshots(prev, curr)
        self.assertIsNone(diff.total_delta_pct)
        self.assertIsNone(diff.cash_weight_shift_pp)

    def test_positions_are_sorted_by_symbol(self):
        symbols = [r.symbol for r in self.diff.positions]
        self.assertEqual(symbols, sorted(symbols))

    def test_diff_to_dict_is_json_serialisable(self):
        payload = self.diff.to_dict()
        text = json.dumps(payload)
        self.assertEqual(json.loads(text)["total_delta_gbp"], "1000")
        self.assertEqual(payload["curr_as_of"], "2026-02-01")
        positions = cast("list[dict[str, object]]", payload["positions"])
        self.assertIsInstance(positions[0]["value_delta_gbp"], str)


def keys(alerts):
    return [a.alert_key for a in alerts]


class AlertRuleTests(unittest.TestCase):
    def test_concentration_warning_and_critical(self):
        warn = snap(
            date(2026, 6, 1),
            "0",
            "1000",
            [pos("ACME", "1", "250"), pos("BETA", "1", "750")][:1]
            + [
                pos("BETA", "1", "150"),
                pos("GAMMA", "1", "150"),
                pos("DELTA", "1", "150"),
                pos("EPS", "1", "150"),
                pos("ZETA", "1", "150"),
            ],
        )
        # ACME 25%, others 15% each.
        alerts = evaluate_portfolio_alerts(warn)
        self.assertEqual(keys(alerts), ["concentration:ACME:warning"])
        self.assertEqual(alerts[0].metric_value, D(25))
        self.assertEqual(alerts[0].threshold_value, D(20))

        crit = snap(
            date(2026, 6, 1),
            "0",
            "1000",
            [pos("ACME", "1", "400")]
            + [pos(s, "1", "150") for s in ("BETA", "GAMMA", "DELTA", "EPS")],
        )
        alerts = evaluate_portfolio_alerts(crit)
        self.assertEqual(keys(alerts), ["concentration:ACME:critical"])
        self.assertEqual(alerts[0].severity, "critical")

    def test_concentration_at_limit_is_not_a_breach(self):
        s = snap(
            date(2026, 6, 1),
            "0",
            "1000",
            [pos("ACME", "1", "200")] + [pos(x, "1", "200") for x in "BCDE"],
        )
        self.assertEqual(evaluate_portfolio_alerts(s), ())

    def test_currency_exposure_warning_and_critical(self):
        warn = snap(
            date(2026, 6, 1),
            "0",
            "1000",
            [
                pos("USA", "1", "350", "USD"),
                pos("USB", "1", "300", "USD"),
                pos("UK", "1", "350"),
            ],
        )
        rules = AlertRules(
            max_single_position_weight=None, critical_single_position_weight=None
        )
        alerts = evaluate_portfolio_alerts(warn, rules)
        self.assertEqual(keys(alerts), ["currency:USD:warning"])
        self.assertEqual(alerts[0].metric_value, D(65))

        crit = snap(
            date(2026, 6, 1),
            "0",
            "1000",
            [pos("USA", "1", "850", "USD"), pos("UK", "1", "150")],
        )
        alerts = evaluate_portfolio_alerts(crit, rules)
        self.assertEqual(keys(alerts), ["currency:USD:critical"])

    def test_base_currency_is_never_flagged(self):
        s = snap(date(2026, 6, 1), "0", "1000", [pos("UK", "1", "1000")])
        rules = AlertRules(
            max_single_position_weight=None, critical_single_position_weight=None
        )
        self.assertEqual(evaluate_portfolio_alerts(s, rules), ())

    def test_drawdown_warning_and_critical(self):
        s = snap(date(2026, 6, 1), "1000", "1000")
        warn = evaluate_portfolio_alerts(s, peak_value_gbp=D("1200"))
        self.assertEqual(keys(warn), ["drawdown:portfolio:warning"])
        self.assertEqual(
            cast(D, warn[0].metric_value).quantize(D("0.0001")), D("16.6667")
        )
        crit = evaluate_portfolio_alerts(s, peak_value_gbp="1250")
        self.assertEqual(keys(crit), ["drawdown:portfolio:critical"])
        self.assertEqual(crit[0].metric_value, D(20))
        none = evaluate_portfolio_alerts(s, peak_value_gbp=D("1050"))
        self.assertEqual(none, ())
        above_peak = evaluate_portfolio_alerts(s, peak_value_gbp=D("900"))
        self.assertEqual(above_peak, ())

    def test_cash_drag_by_weight_and_amount(self):
        s = snap(date(2026, 6, 1), "300", "1000", [pos("UK", "1", "700")])
        rules_cash = AlertRules(
            max_single_position_weight=None, critical_single_position_weight=None
        )
        by_weight = evaluate_portfolio_alerts(
            s, replace(rules_cash, max_cash_weight=D("10"))
        )
        self.assertEqual(keys(by_weight), ["cash_drag:cash:warning"])
        self.assertEqual(by_weight[0].metric_value, D(30))
        by_amount = evaluate_portfolio_alerts(
            s, replace(rules_cash, max_cash_gbp=D("250"))
        )
        self.assertEqual(keys(by_amount), ["cash_drag:cash:warning"])
        self.assertEqual(by_amount[0].metric_value, D(300))
        ok = evaluate_portfolio_alerts(
            s,
            replace(rules_cash, max_cash_weight=D("30"), max_cash_gbp=D("300")),
        )
        self.assertEqual(ok, ())
        self.assertEqual(evaluate_portfolio_alerts(s, rules_cash), ())

    def test_isa_over_contribution_and_near_cap(self):
        s = snap(date(2026, 6, 1), "0", "1000")
        over = evaluate_portfolio_alerts(s, isa_contributed_gbp=D("20500"))
        self.assertEqual(keys(over), ["isa_allowance:allowance:critical"])
        near = evaluate_portfolio_alerts(s, isa_contributed_gbp="18000")
        self.assertEqual(keys(near), ["isa_allowance:allowance:warning"])
        self.assertEqual(near[0].threshold_value, D(18000))
        fine = evaluate_portfolio_alerts(s, isa_contributed_gbp=D("5000"))
        self.assertEqual(fine, ())

    def test_isa_deadline_for_unused_allowance(self):
        info = evaluate_portfolio_alerts(
            snap(date(2027, 3, 10), "0", "1000"), isa_contributed_gbp=D("5000")
        )
        self.assertEqual(keys(info), ["isa_deadline:unused:info"])
        self.assertEqual(info[0].metric_value, D(15000))
        self.assertIn("2027-04-05", info[0].message)
        warn = evaluate_portfolio_alerts(
            snap(date(2027, 4, 1), "0", "1000"), isa_contributed_gbp=D("5000")
        )
        self.assertEqual(keys(warn), ["isa_deadline:unused:warning"])
        far = evaluate_portfolio_alerts(
            snap(date(2027, 3, 5), "0", "1000"), isa_contributed_gbp=D("5000")
        )
        self.assertEqual(far, ())
        edge = evaluate_portfolio_alerts(
            snap(date(2027, 3, 7), "0", "1000"), isa_contributed_gbp=D("5000")
        )
        self.assertEqual(keys(edge), ["isa_deadline:unused:info"])

    def test_isa_deadline_skipped_when_allowance_used_or_not_tracked(self):
        s = snap(date(2027, 4, 1), "0", "1000")
        used = evaluate_portfolio_alerts(s, isa_contributed_gbp=D("20000"))
        self.assertEqual(keys(used), ["isa_allowance:allowance:warning"])
        self.assertEqual(evaluate_portfolio_alerts(s), ())

    def test_explicit_tax_year_end_and_custom_allowance(self):
        s = snap(date(2026, 6, 1), "0", "1000")
        alerts = evaluate_portfolio_alerts(
            s,
            isa_contributed_gbp=D("1000"),
            isa_allowance_gbp=D("4000"),
            tax_year_end_date="2026-06-20",
        )
        self.assertEqual(keys(alerts), ["isa_deadline:unused:info"])

    def test_uk_tax_year_end(self):
        self.assertEqual(uk_tax_year_end(date(2027, 4, 5)), date(2027, 4, 5))
        self.assertEqual(uk_tax_year_end(date(2027, 4, 6)), date(2028, 4, 5))
        self.assertEqual(uk_tax_year_end(date(2026, 12, 26)), date(2027, 4, 5))

    def test_stale_sync(self):
        synced = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
        s = snap(date(2026, 6, 3), "0", "1000", last_synced_at=synced)
        rules = AlertRules(max_sync_age_hours=D("24"))
        now = datetime(2026, 6, 3, 9, 0, tzinfo=UTC)
        alerts = evaluate_portfolio_alerts(s, rules, now=now)
        self.assertEqual(keys(alerts), ["stale_sync:custodian:warning"])
        self.assertEqual(alerts[0].metric_value, D(49))
        fresh = evaluate_portfolio_alerts(s, rules, now=synced + timedelta(hours=24))
        self.assertEqual(fresh, ())
        explicit = evaluate_portfolio_alerts(
            snap(date(2026, 6, 3), "0", "1000"),
            rules,
            last_synced_at="2026-06-01T08:00:00+00:00",
            now=now,
        )
        self.assertEqual(keys(explicit), ["stale_sync:custodian:warning"])
        # Without now, the end of the snapshot day is the reference.
        default_ref = evaluate_portfolio_alerts(s, rules)
        self.assertEqual(keys(default_ref), ["stale_sync:custodian:warning"])
        disabled = evaluate_portfolio_alerts(s, now=now)
        self.assertEqual(disabled, ())

    def test_mixed_timezones_are_rejected(self):
        s = snap(
            date(2026, 6, 3),
            "0",
            "1000",
            last_synced_at=datetime(2026, 6, 1, 8, 0, tzinfo=UTC),
        )
        with self.assertRaises(AlertInputError):
            evaluate_portfolio_alerts(
                s,
                AlertRules(max_sync_age_hours=D("1")),
                now=datetime(2026, 6, 3, 9, 0),
            )

    def test_alerts_are_deterministic_and_serialisable(self):
        s = snap(
            date(2027, 4, 1),
            "500",
            "1000",
            [
                pos("ACME", "1", "400", "USD"),
                pos("USA", "1", "150", "USD"),
                pos("USB", "1", "150", "USD"),
            ],
            last_synced_at=datetime(2027, 3, 1, 0, 0),
        )
        rules = AlertRules(max_cash_weight=D("10"), max_sync_age_hours=D("48"))
        first = evaluate_portfolio_alerts(
            s, rules, peak_value_gbp=D("2000"), isa_contributed_gbp=D("21000")
        )
        second = evaluate_portfolio_alerts(
            s, rules, peak_value_gbp=D("2000"), isa_contributed_gbp=D("21000")
        )
        self.assertEqual(first, second)
        self.assertEqual(
            keys(first),
            [
                "concentration:ACME:critical",
                "currency:USD:warning",
                "drawdown:portfolio:critical",
                "cash_drag:cash:warning",
                "isa_allowance:allowance:critical",
                "stale_sync:custodian:warning",
            ],
        )
        payload = [a.to_dict() for a in first]
        json.dumps(payload)
        self.assertIsInstance(payload[0]["metric_value"], str)
        self.assertEqual(json.dumps(s.to_dict()).count("ACME"), 1)

    def test_disabled_rules(self):
        s = snap(date(2026, 6, 1), "0", "1000", [pos("ACME", "1", "1000", "USD")])
        rules = AlertRules(
            max_single_position_weight=None,
            critical_single_position_weight=None,
            max_non_base_currency_weight=None,
            critical_non_base_currency_weight=None,
            drawdown_warning_pct=None,
            drawdown_critical_pct=None,
        )
        self.assertEqual(
            evaluate_portfolio_alerts(s, rules, peak_value_gbp=D("5000")), ()
        )


class DeduplicationTests(unittest.TestCase):
    def setUp(self):
        warn_snap = snap(
            date(2026, 6, 1),
            "0",
            "1000",
            [pos("ACME", "1", "250")] + [pos(x, "1", "150") for x in "BCDEF"],
        )
        crit_snap = snap(
            date(2026, 6, 1),
            "0",
            "1000",
            [pos("ACME", "1", "400")] + [pos(x, "1", "150") for x in "BCDE"],
        )
        calm = snap(date(2026, 6, 1), "1000", "1000")
        self.warning = evaluate_portfolio_alerts(warn_snap)
        self.critical = evaluate_portfolio_alerts(crit_snap)
        self.drawdown = evaluate_portfolio_alerts(calm, peak_value_gbp=D("1200"))
        self.assertEqual(keys(self.warning), ["concentration:ACME:warning"])
        self.assertEqual(keys(self.critical), ["concentration:ACME:critical"])
        self.assertEqual(keys(self.drawdown), ["drawdown:portfolio:warning"])

    def test_new_alerts_notify(self):
        result = deduplicate_alerts((), self.warning)
        self.assertEqual(result.new_alerts, self.warning)
        self.assertTrue(result.should_notify)

    def test_unchanged_alerts_stay_quiet(self):
        result = deduplicate_alerts(self.warning, self.warning)
        self.assertEqual(result.unchanged_alerts, self.warning)
        self.assertEqual(result.new_alerts, ())
        self.assertFalse(result.should_notify)
        empty = deduplicate_alerts((), ())
        self.assertFalse(empty.should_notify)

    def test_escalation_matches_on_category_and_subject(self):
        result = deduplicate_alerts(self.warning, self.critical)
        self.assertEqual(result.escalated_alerts, self.critical)
        self.assertEqual(result.new_alerts, ())
        self.assertEqual(result.resolved_alerts, ())
        self.assertTrue(result.should_notify)

    def test_deescalation_does_not_notify(self):
        result = deduplicate_alerts(self.critical, self.warning)
        self.assertEqual(result.deescalated_alerts, self.warning)
        self.assertFalse(result.should_notify)

    def test_resolved_alerts_notify(self):
        result = deduplicate_alerts(self.warning, ())
        self.assertEqual(result.resolved_alerts, self.warning)
        self.assertTrue(result.should_notify)

    def test_mixed_changes(self):
        result = deduplicate_alerts(self.warning + self.drawdown, self.critical)
        self.assertEqual(result.escalated_alerts, self.critical)
        self.assertEqual(result.resolved_alerts, self.drawdown)
        self.assertTrue(result.should_notify)
        result = deduplicate_alerts(self.warning, self.warning + self.drawdown)
        self.assertEqual(result.new_alerts, self.drawdown)
        self.assertEqual(result.unchanged_alerts, self.warning)

    def test_duplicate_identity_is_rejected(self):
        with self.assertRaises(AlertInputError):
            deduplicate_alerts(self.warning + self.critical, ())
        with self.assertRaises(AlertInputError):
            deduplicate_alerts((), cast(Any, ["not an alert"]))

    def test_result_to_dict_is_json_serialisable(self):
        payload = deduplicate_alerts(self.warning, self.critical).to_dict()
        json.dumps(payload)
        self.assertTrue(payload["should_notify"])
        escalated = cast("list[dict[str, object]]", payload["escalated_alerts"])
        self.assertEqual(escalated[0]["alert_key"], "concentration:ACME:critical")


if __name__ == "__main__":
    unittest.main()
