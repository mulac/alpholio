from datetime import date, datetime, timezone
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from trusted import actions, history, refresh_actions as feed
from trusted.export_flows import export


A, B, C = "US0000000001", "US0000000002", "US0000000003"


def when(day):
    return datetime.fromisoformat(day + "T16:00:00+00:00")


def event(day, new, old=1, security=A, target=None, kind="split", event_id=None):
    return dict(id=event_id or day, source="fixture", kind=kind, isin=security,
                target=target or security, effective=day, zone="America/New_York",
                new=new, old=old)


def move(qty, day="2019-01-02", symbol="S", security=A, kind="TRADE"):
    return actions.Movement(symbol, security, when(day), Fraction(qty), kind)


def check(events, moves, holdings, cutoff="2025-01-01"):
    return actions.resolve(actions.Catalog(events), moves, holdings, when(cutoff))


class InventoryTests(unittest.TestCase):
    def test_interleaved_splits_sales_reverse_and_future(self):
        rows = [event("2020-06-02", 2), event("2021-06-02", 1, 3),
                event("2022-06-02", 7), event("2027-01-01", 20)]
        fills = [move(-1, "2020-06-02"), move(2), move(1, "2021-06-02")]
        result = check(rows[::-1], fills, {"S": (A, 14)})
        self.assertFalse(result.gaps)
        self.assertEqual([x.ratio for x in result.applied], [2, Fraction(1, 3), 7])
        self.assertTrue(check(rows, fills, {"S": (A, 280)}).gaps)

    def test_reverse_exact_no_fabricated_cash_in_lieu(self):
        rows = [event("2020-01-02", 1, 3)]
        self.assertFalse(check(rows, [move(3)], {"S": (A, 1)}).gaps)
        self.assertTrue(check(rows, [move(4)], {"S": (A, 1)}).gaps)
        self.assertTrue(check(rows, [move(1)], {"S": (A, Decimal("0.33333333"))}).gaps)

    def test_broker_covers_one_event_only(self):
        rows = [event("2020-01-02", 3), event("2021-01-04", 5)]
        fills = [move(1), move(2, "2020-01-02", kind="STOCK_SPLIT")]
        result = check(rows, fills, {"S": (A, 15)})
        self.assertFalse(result.gaps)
        self.assertEqual([a.id for a in result.applied], ["2021-01-04"])
        self.assertTrue(check(rows, fills, {"S": (A, 25)}).gaps)
        self.assertEqual(check(rows, fills, {"S": (A, 3)}).applied, ())

    def test_duplicate_and_conflicting_revisions(self):
        first = event("2020-01-02", 3)
        same = dict(first, id="vendor", new=6, old=2)
        self.assertEqual(len(check([first, first, same], [move(1)], {"S": (A, 3)}).applied), 1)
        self.assertTrue(check([first, dict(same, new=8)], [move(1)], {"S": (A, 12)}).gaps)
        with self.assertRaises(ValueError):
            actions.Catalog([first, dict(first, new=4)])
        with self.assertRaises(ValueError):
            actions.Catalog([dict(first, old=0)])

    def test_rename_requires_timing_and_identity(self):
        holdings = {"NEW": (A, 2)}
        self.assertTrue(check([], [move(2)], holdings).gaps)
        rows = [event("2021-01-04", 1, kind="rename")]
        self.assertFalse(check(rows, [move(2)], holdings).gaps)
        self.assertTrue(check(rows, [move(2, "2022-01-01")], holdings).gaps)
        self.assertTrue(check(rows, [move(2)], {"NEW": (B, 2)}).gaps)

    def test_changed_identifier_same_listing(self):
        rows = [event("2020-01-02", 1, 2, target=B)]
        self.assertFalse(check(rows, [move(8)], {"S": (B, 4)}).gaps)
        self.assertTrue(check(rows, [move(8)], {"S": (C, 4)}).gaps)

    def test_merger_then_spin_off_and_stock_dividend(self):
        rows = [event("2020-01-02", 2, 1, A, B, "merger"),
                event("2021-01-04", 1, 2, B, C, "spin_off"),
                event("2022-01-03", 105, 100, C, C, "stock_dividend")]
        actual = {"B": (B, 40), "C": (C, 21)}
        self.assertFalse(check(rows, [move(20)], actual).gaps)
        self.assertTrue(check(rows, [move(20)], {"B": (B, 40)}).gaps)
        self.assertTrue(check(rows, [move(20)], {"B": (B, 40), "C": (C, 20)}).gaps)

    def test_augmented_catalog_and_nvidia(self):
        result = actions.resolve(actions.Catalog.load(),
            [move(1, "2020-04-02", security="US67066G1040")],
            {"S": ("US67066G1040", 40)}, when("2025-02-01"))
        self.assertFalse(result.gaps)
        self.assertEqual([a.ratio for a in result.applied], [4, 10])

    def test_no_single_ticker_export_for_converted_security(self):
        book = history.Ledger("GBP", catalog=actions.Catalog([event("2020-01-02", 2, target=B, kind="merger")]))
        book.add("orders", {"order": {"instrument": {"ticker": "S", "isin": A}, "id": 1, "side": "BUY"},
                            "fill": {"type": "TRADE", "id": 1, "quantity": 1,
                                     "filledAt": "2019-11-18T12:00:00Z",
                                     "walletImpact": {"currency": "GBP", "netValue": 10}}})
        book.add("transactions", dict(reference="1", currency="GBP", type="DEPOSIT", amount=10,
                                      dateTime="2019-11-18T11:00:00Z"))
        actual = [{"instrument": {"ticker": "NEW", "isin": B}, "quantity": 2}]
        summary = {"totalValue": 14, "currency": "GBP",
                   "cash": {"availableToTrade": 0, "inPies": 0, "reservedForOrders": 0}}
        self.assertEqual(book.reconcile(summary, actual), ("EXACT_WITH_EVENTS", "EXACT"))
        with self.assertRaisesRegex(ValueError, "Linked securities"):
            export(book, summary, actual, "EXACT_EXACT", "S", date.today())


class FeedTests(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(feed.us_isin("037833100"), "US0378331005")
        base = dict(id="sample", ex_date="2020-01-02", isin=A, old_rate=1, new_rate=3)
        for kind, fields, ratio in [
            ("forward_split", {}, 3),
            ("reverse_split", dict(old_isin=A, new_isin=B, old_rate=5, new_rate=1), Fraction(1, 5)),
            ("stock_dividend", dict(additional_rate=Decimal(".05")), Fraction(21, 20)),
            ("name_change", dict(old_isin=A, new_isin=B, process_date="2020-01-02"), 1),
            ("spin_off", dict(source_isin=A, new_isin=B, source_rate=4), Fraction(3, 4)),
            ("stock_merger", dict(acquiree_isin=A, acquirer_isin=B, acquiree_rate=2,
                                   acquirer_rate=1, effective_date="2020-01-02"), Fraction(1, 2)),
        ]:
            with self.subTest(kind=kind):
                act = actions.Action.parse(feed.normalize(kind, dict(base, **fields)))
                self.assertEqual(act.ratio, ratio)

    @patch("trusted.refresh_actions.HTTPSConnection")
    def test_paginated_universe_no_holdings_and_atomic_install(self, client):
        row = dict(id="sample", ex_date="2020-01-02", isin=A, old_rate=1, new_rate=2)
        resp = client.return_value.getresponse.return_value
        resp.status = 200
        resp.read.side_effect = [
            json.dumps(dict(corporate_actions={"forward_splits": [row]}, next_page_token=token)).encode()
            for token in ("cursor", None)]
        snapshot = feed.snapshot({}, date(2019, 1, 1), date(2025, 1, 1))
        self.assertEqual(len(snapshot["events"]), 1)
        path = client.return_value.request.call_args.args[1]
        self.assertIn("page_token=cursor", path)
        self.assertNotIn("symbols=", path)
        self.assertNotIn("cusips=", path)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "actions.json"
            feed.install(snapshot, path)
            previous = path.read_bytes()
            new = dict(snapshot, events=[dict(snapshot["events"][0], old="0")])
            with self.assertRaises(ValueError):
                feed.install(new, path)
            self.assertEqual(path.read_bytes(), previous)
            self.assertFalse(actions.resolve(actions.Catalog.load(path),
                [move(2)], {"S": (A, 4)}, when("2024-01-01")).gaps)

    @patch("trusted.refresh_actions.request")
    def test_broken_pagination_rejected(self, request):
        request.return_value = {"corporate_actions": {}, "next_page_token": "same"}
        with self.assertRaisesRegex(ValueError, "pagination"):
            feed.snapshot({}, date(2019, 1, 1), date(2025, 1, 1))

    def test_bad_direction_and_security_conflict(self):
        for row in (dict(old_rate=5, new_rate=1, isin=A),
                    dict(old_rate=1, new_rate=5, isin=A, cusip="88160R101")):
            with self.assertRaises(ValueError):
                feed.normalize("forward_split", dict(id="bad", ex_date="2020-01-01", **row))

    def test_new_action_revision_does_not_change_previous_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "actions.json"
            first = {"version": 1, "events": [event("2020-01-02", 2)]}
            feed.install(first, path)
            previous, = path.parent.glob("actions.json.*")
            feed.install({"version": 1, "events": [event("2020-01-02", 3)]}, path)
            for snapshot, units in [(previous, 2), (path, 3)]:
                result = actions.resolve(actions.Catalog.load(snapshot),
                                         [move(2)], {"S": (A, 2 * units)}, when("2021-01-02"))
                self.assertFalse(result.gaps)

    def test_standalone_commands(self):
        import subprocess
        import sys
        for cli, message in [(("refresh_actions.py", "ignored", "--optional"), "bundled"),
                             (("export_flows.py",), "Private use only"),
                             (("history.py",), "MISSING")]:
            result = subprocess.run([sys.executable, "-I", "-S", "trusted/" + cli[0], *cli[1:]],
                                    env={}, capture_output=True, timeout=10, text=True)
            self.assertIn(message, result.stdout + result.stderr)
