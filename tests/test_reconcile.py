"""Synthetic tests for the standalone reconciliation and ISA auditor."""

import json
import unittest
from datetime import datetime, timedelta
from decimal import Decimal as D

from alpholio.reconcile import (
    Finding,
    ReconcileInputError,
    audit_isa_allowance,
    build_report,
    check_ledger_hygiene,
    reconcile_cash,
    reconcile_positions,
    replay_cash,
    replay_positions,
    tax_year_label,
)

ACC = "ACC-SYNTH-1"


def ev(event_type, when, **kw):
    row = {"event_type": event_type, "occurred_at": when, "account_id": ACC}
    row.update(kw)
    return row


def codes(findings):
    return sorted(f.code for f in findings)


class PositionTests(unittest.TestCase):
    def test_buys_sells_and_fractional_shares_match(self):
        events = [
            ev("buy", "2026-01-05", symbol="SYN1", quantity="10.5", price="2"),
            ev("buy", "2026-02-05", symbol="SYN1", quantity="0.25", price="2"),
            ev("sell", "2026-03-05", symbol="SYN1", quantity="0.75", price="2"),
        ]
        result = reconcile_positions(
            events, [{"account_id": ACC, "symbol": "SYN1", "quantity": "10"}]
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.positions[0].ledger_qty, D("10.00"))
        self.assertEqual(result.positions[0].status, "matched")

    def test_fractional_tolerance(self):
        events = [
            ev("buy", "2026-01-05", symbol="SYN1", quantity="1.0000004", price="1")
        ]
        reported = [{"account_id": ACC, "symbol": "SYN1", "quantity": "1"}]
        self.assertTrue(reconcile_positions(events, reported).ok)
        strict = reconcile_positions(events, reported, tolerance=D("0.0000001"))
        self.assertFalse(strict.ok)
        self.assertEqual(strict.positions[0].diff_qty, D("0.0000004"))

    def test_split_and_reverse_split(self):
        events = [
            ev("buy", "2026-01-05", symbol="SYN1", quantity="10", price="100"),
            ev("split", "2026-02-01", symbol="SYN1", ratio="4:1"),
            ev("buy", "2026-03-05", symbol="SYN2", quantity="100", price="1"),
            ev("reverse_split", "2026-04-01", symbol="SYN2", ratio="10"),
            ev("reverse_split", "2026-04-02", symbol="SYN1", ratio="1:2"),
        ]
        ledger, findings = replay_positions(events)
        self.assertEqual(findings, [])
        self.assertEqual(ledger[(ACC, "SYN1")], D("20"))
        self.assertEqual(ledger[(ACC, "SYN2")], D("10"))

    def test_transfers_corporate_actions_and_options(self):
        events = [
            ev("transfer_in", "2026-01-05", symbol="SYN1", quantity="50"),
            ev("transfer_out", "2026-01-06", symbol="SYN1", quantity="20"),
            ev("corporate_action", "2026-01-07", symbol="SYN1", quantity_delta="5"),
            ev("buy", "2026-01-08", symbol="SYNOPT", quantity="3", price="1"),
            ev("option_exercise", "2026-01-09", symbol="SYNOPT", quantity="1"),
            ev("exercise_delivery", "2026-01-09", symbol="SYN1", quantity_delta="100"),
            ev("buy", "2026-01-10", symbol="SYNEXP", quantity="2", price="1"),
            ev("option_expiry", "2026-01-20", symbol="SYNEXP"),
            ev("sell", "2026-01-11", symbol="SYNSHORTOPT", quantity="2", price="1"),
            ev("option_assignment", "2026-01-21", symbol="SYNSHORTOPT", quantity="2"),
        ]
        ledger, _ = replay_positions(events)
        self.assertEqual(ledger[(ACC, "SYN1")], D("135"))
        self.assertEqual(ledger[(ACC, "SYNOPT")], D("2"))
        self.assertEqual(ledger[(ACC, "SYNEXP")], D("0"))
        self.assertEqual(ledger[(ACC, "SYNSHORTOPT")], D("0"))

    def test_mismatch_and_missing_positions(self):
        events = [
            ev("buy", "2026-01-05", symbol="SYN1", quantity="10", price="1"),
            ev("buy", "2026-01-05", symbol="SYN2", quantity="4", price="1"),
            ev("buy", "2026-01-05", symbol="SYN4", quantity="1", price="1"),
            ev("sell", "2026-01-06", symbol="SYN4", quantity="1", price="1"),
        ]
        reported = [
            {"account_id": ACC, "symbol": "SYN1", "quantity": "9"},
            {"account_id": ACC, "symbol": "SYN3", "quantity": "7"},
            {"account_id": ACC, "symbol": "SYN4", "quantity": "0"},
        ]
        result = reconcile_positions(events, reported)
        by_symbol = {p.symbol: p for p in result.positions}
        self.assertEqual(by_symbol["SYN1"].status, "mismatch")
        self.assertEqual(by_symbol["SYN1"].diff_qty, D("1"))
        self.assertEqual(by_symbol["SYN2"].status, "missing_at_custodian")
        self.assertIsNone(by_symbol["SYN2"].custodian_qty)
        self.assertEqual(by_symbol["SYN3"].status, "missing_in_ledger")
        self.assertEqual(by_symbol["SYN3"].diff_qty, D("-7"))
        self.assertNotIn("SYN4", by_symbol)  # closed on both sides
        self.assertEqual(
            codes(result.findings),
            [
                "position_mismatch",
                "position_missing_at_custodian",
                "position_missing_in_ledger",
            ],
        )

    def test_accounts_are_separate_and_as_of_cutoff(self):
        events = [
            ev("buy", "2026-01-05", symbol="SYN1", quantity="10", price="1"),
            ev("buy", "2026-06-05", symbol="SYN1", quantity="5", price="1"),
            ev(
                "buy",
                "2026-01-05",
                symbol="SYN1",
                quantity="3",
                price="1",
                account_id="ACC-2",
            ),
        ]
        result = reconcile_positions(
            events,
            [
                {"account_id": ACC, "symbol": "SYN1", "quantity": "10"},
                {"account_id": "ACC-2", "symbol": "SYN1", "quantity": "3"},
            ],
            as_of="2026-03-01",
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(result.positions), 2)

    def test_invalid_split_ratio_and_missing_symbol(self):
        events = [
            ev("split", "2026-01-05", symbol="SYN1", ratio="0"),
            ev("buy", "2026-01-06", quantity="1", price="1"),
        ]
        result = reconcile_positions(events, [])
        self.assertEqual(
            codes(result.findings), ["invalid_split_ratio", "missing_symbol"]
        )

    def test_float_inputs_rejected(self):
        with self.assertRaises(ReconcileInputError):
            replay_positions([ev("buy", "2026-01-05", symbol="SYN1", quantity=0.1)])
        with self.assertRaises(ReconcileInputError):
            replay_positions([ev("buy", "not a date", symbol="SYN1", quantity="1")])


class CashTests(unittest.TestCase):
    def test_multi_currency_with_fx(self):
        events = [
            ev("deposit", "2026-01-02", amount="1000", currency="GBP"),
            ev(
                "fx_conversion",
                "2026-01-03",
                amount="500",
                currency="GBP",
                to_currency="USD",
                fx_rate="1.25",
            ),
            ev(
                "buy",
                "2026-01-04",
                symbol="SYNU",
                quantity="2",
                price="100",
                currency="USD",
                fees="1",
                fx_rate="0.8",
            ),
            ev(
                "dividend",
                "2026-02-01",
                symbol="SYNU",
                amount="10",
                currency="USD",
                fx_rate="0.8",
            ),
            ev("tax", "2026-02-01", amount="1.5", currency="USD", fx_rate="0.8"),
            ev("interest", "2026-03-01", amount="2.25", currency="GBP"),
            ev("fee", "2026-03-02", amount="3", currency="GBP"),
            ev("withdrawal", "2026-03-03", amount="100", currency="GBP"),
        ]
        balances = replay_cash(
            events, [{"account_id": ACC, "currency": "EUR", "amount": "5"}]
        )
        self.assertEqual(balances[(ACC, "GBP")], D("399.25"))
        self.assertEqual(balances[(ACC, "USD")], D("432.5"))
        result = reconcile_cash(
            events,
            [
                {"account_id": ACC, "currency": "GBP", "amount": "399.25"},
                {"account_id": ACC, "currency": "USD", "amount": "432.50"},
                {"account_id": ACC, "currency": "EUR", "amount": "5"},
            ],
            [{"account_id": ACC, "currency": "EUR", "amount": "5"}],
        )
        self.assertTrue(result.ok)
        self.assertEqual([b.status for b in result.balances], ["matched"] * 3)

    def test_fx_with_explicit_received_amount(self):
        events = [
            ev(
                "fx_conversion",
                "2026-01-03",
                amount="100",
                currency="GBP",
                to_currency="EUR",
                to_amount="115.1234",
            ),
        ]
        balances = replay_cash(events)
        self.assertEqual(balances[(ACC, "GBP")], D("-100"))
        self.assertEqual(balances[(ACC, "EUR")], D("115.1234"))

    def test_cash_discrepancies_and_tolerance(self):
        events = [
            ev("deposit", "2026-01-02", amount="100", currency="GBP"),
            ev("deposit", "2026-01-02", amount="50", currency="USD"),
        ]
        reported = [
            {"account_id": ACC, "currency": "GBP", "amount": "100.01"},
            {"account_id": ACC, "currency": "USD", "amount": "45"},
            {"account_id": ACC, "currency": "JPY", "amount": "900"},
        ]
        result = reconcile_cash(events, reported)
        rows = {b.currency: b for b in result.balances}
        self.assertEqual(rows["GBP"].status, "matched")
        self.assertEqual(rows["USD"].status, "mismatch")
        self.assertEqual(rows["USD"].diff_amount, D("5"))
        self.assertEqual(rows["JPY"].status, "missing_in_ledger")
        self.assertFalse(result.ok)

        missing = reconcile_cash(
            events, [{"account_id": ACC, "currency": "GBP", "amount": "100"}]
        )
        self.assertEqual(
            {b.currency: b.status for b in missing.balances}["USD"],
            "missing_at_custodian",
        )

    def test_cash_transfers_and_adjustments(self):
        events = [
            ev("transfer_in", "2026-01-02", amount="200", currency="GBP"),
            ev("transfer_out", "2026-01-03", amount="50", currency="GBP"),
            ev("transfer_in", "2026-01-04", symbol="SYN1", quantity="3"),
            ev("adjustment", "2026-01-05", amount="-1.25", currency="GBP"),
            ev(
                "corporate_action",
                "2026-01-06",
                symbol="SYN1",
                cash_amount="4",
                currency="GBP",
            ),
        ]
        self.assertEqual(replay_cash(events)[(ACC, "GBP")], D("152.75"))


class HygieneTests(unittest.TestCase):
    def test_duplicate_ids_and_near_duplicates(self):
        events = [
            ev(
                "deposit",
                "2026-01-02T10:00:00",
                amount="100",
                currency="GBP",
                event_id="d1",
            ),
            ev(
                "deposit",
                "2026-01-02T10:00:00",
                amount="100",
                currency="GBP",
                event_id="d1",
            ),
            ev(
                "buy",
                "2026-01-03T09:00:00",
                symbol="SYN1",
                quantity="1",
                price="5",
                amount="5",
                currency="GBP",
                event_id="b1",
            ),
            ev(
                "buy",
                "2026-01-03T09:04:00",
                symbol="SYN1",
                quantity="1",
                price="5",
                amount="5",
                currency="GBP",
                event_id="b2",
            ),
            ev(
                "buy",
                "2026-01-03T09:30:00",
                symbol="SYN1",
                quantity="1",
                price="5",
                amount="5",
                currency="GBP",
                event_id="b3",
            ),
            ev(
                "fee",
                "2026-02-01",
                amount="3",
                currency="GBP",
                event_id="f1",
                recurring=True,
            ),
            ev(
                "fee",
                "2026-02-01",
                amount="3",
                currency="GBP",
                event_id="f2",
                recurring=True,
            ),
        ]
        findings = check_ledger_hygiene(events)
        self.assertEqual(
            codes(findings), ["duplicate_event_id", "near_duplicate_event"]
        )
        near = [f for f in findings if f.code == "near_duplicate_event"][0]
        self.assertEqual(near.details["event_ids"], ["b1", "b2"])
        wide = check_ledger_hygiene(events, duplicate_window=timedelta(hours=1))
        self.assertEqual(codes(wide).count("near_duplicate_event"), 3)

    def test_negative_cash_and_short_without_margin(self):
        events = [
            ev(
                "buy",
                "2026-01-02",
                symbol="SYN1",
                quantity="10",
                price="5",
                currency="GBP",
            ),
            ev(
                "sell",
                "2026-01-03",
                symbol="SYN1",
                quantity="12",
                price="5",
                currency="GBP",
            ),
        ]
        findings = check_ledger_hygiene(events)
        self.assertIn("negative_cash", codes(findings))
        self.assertIn("short_without_margin", codes(findings))
        allowed = check_ledger_hygiene(
            events,
            opening_balances=[{"account_id": ACC, "currency": "GBP", "amount": "100"}],
            margin_accounts=[ACC],
        )
        self.assertNotIn("negative_cash", codes(allowed))
        self.assertNotIn("short_without_margin", codes(allowed))

    def test_missing_fx_invalid_trades_future_and_stale(self):
        events = [
            ev(
                "buy",
                "2026-01-02",
                symbol="SYNU",
                quantity="1",
                price="5",
                currency="USD",
            ),
            ev(
                "buy",
                "2026-01-03",
                symbol="SYN1",
                quantity="0",
                price="5",
                currency="GBP",
            ),
            ev(
                "sell",
                "2026-01-04",
                symbol="SYN1",
                quantity="1",
                price="-5",
                currency="GBP",
            ),
            ev(
                "sell",
                "2026-01-05",
                symbol="SYN1",
                quantity="-1",
                price="5",
                currency="GBP",
            ),
            ev("deposit", "2026-12-31", amount="1", currency="GBP"),
        ]
        findings = check_ledger_hygiene(
            events,
            as_of="2026-06-30",
            valuation_dates=[
                {
                    "account_id": ACC,
                    "symbol": "SYN1",
                    "quantity": "1",
                    "as_of": "2026-06-01",
                },
                {
                    "account_id": ACC,
                    "currency": "GBP",
                    "amount": "1",
                    "as_of": "2026-06-29",
                },
            ],
        )
        found = codes(findings)
        for code in (
            "missing_fx_rate",
            "invalid_trade_quantity",
            "invalid_trade_price",
            "negative_trade_quantity",
            "future_dated_event",
            "stale_valuation",
        ):
            self.assertIn(code, found)
        self.assertEqual(found.count("stale_valuation"), 1)

    def test_base_currency_needs_no_fx_and_clean_ledger_has_no_findings(self):
        events = [
            ev("deposit", "2026-01-02", amount="100", currency="GBP", event_id="a"),
            ev(
                "buy",
                "2026-01-03",
                symbol="SYN1",
                quantity="1",
                price="5",
                currency="GBP",
                event_id="b",
            ),
        ]
        self.assertEqual(check_ledger_hygiene(events, as_of="2026-01-31"), [])


def isa(account_id, flexible=False, isa_type="stocks_and_shares"):
    return {"account_id": account_id, "is_flexible": flexible, "isa_type": isa_type}


def flow(account_id, kind, when, amount, **kw):
    row = {
        "account_id": account_id,
        "event_type": kind,
        "occurred_at": when,
        "amount": amount,
        "currency": "GBP",
    }
    row.update(kw)
    return row


class IsaTests(unittest.TestCase):
    def test_tax_year_boundary(self):
        self.assertEqual(tax_year_label(datetime(2026, 4, 5).date()), "2025/26")
        self.assertEqual(tax_year_label(datetime(2026, 4, 6).date()), "2026/27")
        audit = audit_isa_allowance(
            [
                flow("ISA-A", "deposit", "2026-04-05", "1000"),
                flow("ISA-A", "deposit", "2026-04-06", "2000"),
            ],
            [isa("ISA-A")],
        )
        self.assertEqual(
            [(y.tax_year, y.subscribed_gbp) for y in audit.years],
            [("2025/26", D("1000")), ("2026/27", D("2000"))],
        )

    def test_flexible_vs_non_flexible(self):
        events = [
            flow("ISA-N", "deposit", "2026-05-01", "5000"),
            flow("ISA-N", "withdrawal", "2026-06-01", "2000"),
            flow("ISA-F", "deposit", "2026-05-01", "5000"),
            flow("ISA-F", "withdrawal", "2026-06-01", "2000"),
            flow("ISA-F", "deposit", "2026-07-01", "2000"),
        ]
        audit = audit_isa_allowance(events, [isa("ISA-N"), isa("ISA-F", flexible=True)])
        year = audit.years[0]
        by_account = {a.account_id: a for a in year.by_account}
        self.assertEqual(by_account["ISA-N"].subscribed_gbp, D("5000"))
        self.assertEqual(by_account["ISA-F"].subscribed_gbp, D("5000"))
        self.assertEqual(year.subscribed_gbp, D("10000"))

    def test_flexible_floor_at_zero_for_prior_year_funds(self):
        events = [
            flow("ISA-F", "withdrawal", "2026-05-01", "3000"),
            flow("ISA-F", "deposit", "2026-06-01", "1000"),
        ]
        audit = audit_isa_allowance(events, [isa("ISA-F", flexible=True)])
        self.assertEqual(audit.years[0].subscribed_gbp, D("0"))
        replaced = audit_isa_allowance(
            events + [flow("ISA-F", "deposit", "2026-07-01", "3000")],
            [isa("ISA-F", flexible=True)],
        )
        self.assertEqual(replaced.years[0].subscribed_gbp, D("1000"))

    def test_flexible_withdrawal_does_not_cross_tax_year(self):
        events = [
            flow("ISA-F", "deposit", "2026-03-01", "4000"),
            flow("ISA-F", "withdrawal", "2026-04-06", "4000"),
        ]
        audit = audit_isa_allowance(events, [isa("ISA-F", flexible=True)])
        years = {y.tax_year: y for y in audit.years}
        self.assertEqual(years["2025/26"].subscribed_gbp, D("4000"))
        self.assertEqual(years["2026/27"].subscribed_gbp, D("0"))

    def test_isa_transfers_excluded(self):
        events = [
            flow("ISA-A", "deposit", "2026-05-01", "15000"),
            flow("ISA-A", "transfer_in", "2026-05-02", "30000", is_isa_transfer=True),
            flow("ISA-A", "deposit", "2026-05-03", "1000", is_isa_transfer=True),
        ]
        audit = audit_isa_allowance(events, [isa("ISA-A")])
        year = audit.years[0]
        self.assertEqual(year.subscribed_gbp, D("15000"))
        self.assertEqual(year.by_account[0].transfers_in_gbp, D("31000"))
        self.assertTrue(audit.ok)

    def test_over_subscription_and_low_remaining(self):
        over = audit_isa_allowance(
            [
                flow("ISA-A", "deposit", "2026-05-01", "12000"),
                flow("ISA-B", "deposit", "2026-06-01", "8500.50"),
            ],
            [isa("ISA-A"), isa("ISA-B", isa_type="cash")],
        )
        year = over.years[0]
        self.assertEqual(year.subscribed_gbp, D("20500.50"))
        self.assertEqual(year.over_subscribed_gbp, D("500.50"))
        self.assertEqual(year.remaining_gbp, D("0"))
        self.assertIn("isa_over_subscribed", codes(over.findings))
        self.assertFalse(over.ok)

        low = audit_isa_allowance(
            [flow("ISA-A", "deposit", "2026-05-01", "19600")], [isa("ISA-A")]
        )
        self.assertEqual(low.years[0].remaining_gbp, D("400"))
        self.assertEqual(codes(low.findings), ["isa_allowance_low"])
        self.assertTrue(low.ok)

        exact = audit_isa_allowance(
            [flow("ISA-A", "deposit", "2026-05-01", "19500")], [isa("ISA-A")]
        )
        self.assertEqual(exact.findings, ())

    def test_lisa_sub_limit(self):
        audit = audit_isa_allowance(
            [
                flow("LISA-1", "deposit", "2026-05-01", "4500"),
                flow("ISA-A", "deposit", "2026-05-01", "1000"),
            ],
            [isa("LISA-1", isa_type="lifetime"), isa("ISA-A")],
        )
        year = audit.years[0]
        self.assertEqual(year.subscribed_gbp, D("5500"))
        self.assertEqual(year.lisa_subscribed_gbp, D("4500"))
        self.assertEqual(codes(audit.findings), ["lisa_over_subscribed"])
        within = audit_isa_allowance(
            [flow("LISA-1", "deposit", "2026-05-01", "4000")],
            [isa("LISA-1", isa_type="LISA")],
        )
        self.assertTrue(within.ok)

    def test_non_gbp_subscription_uses_fx_rate(self):
        audit = audit_isa_allowance(
            [
                flow(
                    "ISA-A",
                    "deposit",
                    "2026-05-01",
                    "100",
                    currency="USD",
                    fx_rate="0.8",
                )
            ],
            [isa("ISA-A")],
        )
        self.assertEqual(audit.years[0].subscribed_gbp, D("80.0"))
        missing = audit_isa_allowance(
            [flow("ISA-A", "deposit", "2026-05-01", "100", currency="USD")],
            [isa("ISA-A")],
        )
        self.assertIn("isa_missing_fx_rate", codes(missing.findings))

    def test_non_isa_accounts_ignored(self):
        audit = audit_isa_allowance(
            [flow("GIA-1", "deposit", "2026-05-01", "50000")], [isa("ISA-A")]
        )
        self.assertEqual(audit.years, ())


class ReportTests(unittest.TestCase):
    def test_end_to_end_report_to_dict_is_json_serialisable(self):
        events = [
            flow("ISA-A", "deposit", "2026-05-01", "10000"),
            ev(
                "buy",
                "2026-05-02",
                account_id="ISA-A",
                symbol="SYN1",
                quantity="10.5",
                price="100",
                currency="GBP",
                event_id="b1",
            ),
            ev("split", "2026-06-01", account_id="ISA-A", symbol="SYN1", ratio="2"),
        ]
        report = build_report(
            events,
            custodian_positions=[
                {
                    "account_id": "ISA-A",
                    "symbol": "SYN1",
                    "quantity": "21",
                    "as_of": "2026-06-30",
                }
            ],
            custodian_cash=[
                {
                    "account_id": "ISA-A",
                    "currency": "GBP",
                    "amount": "8950",
                    "as_of": "2026-06-30",
                }
            ],
            isa_accounts=[isa("ISA-A")],
            as_of="2026-06-30",
        )
        data = report.to_dict()
        encoded = json.dumps(data)
        self.assertTrue(report.ok, encoded)
        self.assertTrue(data["ok"])
        self.assertEqual(data["summary"]["error"], 0)
        self.assertEqual(data["positions"]["positions"][0]["ledger_qty"], "21.0")
        self.assertEqual(data["cash"]["balances"][0]["ledger_amount"], "8950.0")
        self.assertEqual(data["isa"]["years"][0]["remaining_gbp"], "10000")
        self.assertEqual(data["as_of"], "2026-06-30T00:00:00")

    def test_report_collects_errors_and_is_deterministic(self):
        events = [
            ev(
                "buy",
                "2026-05-02",
                symbol="SYN1",
                quantity="10",
                price="100",
                currency="GBP",
                event_id="b1",
            ),
            ev(
                "buy",
                "2026-05-02",
                symbol="SYN1",
                quantity="10",
                price="100",
                currency="GBP",
                event_id="b1",
            ),
        ]
        positions = [{"account_id": ACC, "symbol": "SYN1", "quantity": "10"}]
        cash = [{"account_id": ACC, "currency": "GBP", "amount": "0"}]
        first = build_report(
            events,
            custodian_positions=positions,
            custodian_cash=cash,
            as_of="2026-05-31",
        ).to_dict()
        second = build_report(
            list(reversed(events)),
            custodian_positions=positions,
            custodian_cash=cash,
            as_of="2026-05-31",
        ).to_dict()
        self.assertEqual(first, second)
        self.assertFalse(first["ok"])
        found = [f["code"] for f in first["findings"]]
        self.assertIn("duplicate_event_id", found)
        self.assertIn("position_mismatch", found)
        self.assertEqual(first["summary"]["total"], len(first["findings"]))
        self.assertTrue(all(isinstance(f, dict) for f in first["findings"]))
        self.assertIsInstance(Finding("info", "x", "y").to_dict(), dict)


class LedgerAdapterTests(unittest.TestCase):
    def test_sale_is_a_positive_magnitude_with_signed_net_cash(self):
        from alpholio.reconcile import events_from_ledger
        from alpholio.database import connect
        from alpholio.core.models import Batch, Event
        from alpholio.ledger import cash_flows
        from alpholio.portfolio.management import sync
        from types import SimpleNamespace

        db = connect(":memory:")
        self.addCleanup(db.close)
        events = tuple(
            Event(external_id=str(i), kind=kind, occurred_at=f"2026-01-0{i}T10:00Z",
                  currency="GBP", amount=amount, quantity=qty, instrument="A" if qty else None)
            for i, (kind, amount, qty) in enumerate([
                ("deposit", 100, None), ("buy", -100, 10), ("sell", 65, -5),
                ("cash:Broker Interest Paid", -2, None),
            ], 1)
        )
        batch = Batch(account="a", raw={"test":"{}"}, events=events)
        sync(db, SimpleNamespace(provider="ibkr", label="invest", sync=lambda _: batch))
        adapted = events_from_ledger(cash_flows(db))
        self.assertEqual(replay_cash(adapted), {("ibkr:invest", "GBP"): D(63)})
        self.assertEqual(replay_positions(adapted)[0], {("ibkr:invest", "A"): D(5)})
        self.assertNotIn("negative_trade_quantity", codes(check_ledger_hygiene(adapted)))

    def test_one_sided_fx_is_not_reconcilable(self):
        from alpholio.reconcile import events_from_ledger
        with self.assertRaisesRegex(ReconcileInputError, "both currency"):
            events_from_ledger([dict(status="posted",flow_type="fx")])


if __name__ == "__main__":
    unittest.main()
