import json
import os
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from trusted import replay_analysis, replay_io, share_replay


def item(fid, symbol, qty, *, oid=912345678, total=None, kind="TRADE", isin="ORIGINAL_ISIN"):
    return {
        "order": {
            "id": oid, "ticker": symbol,
            "instrument": {"isin": isin, "name": "Sensitive name"},
            "side": "BUY" if D(qty) >= 0 else "SELL",
            "filledQuantity": None if total is None else D(total),
        },
        "fill": {
            "id": fid, "quantity": D(qty), "price": 87329174,
            "type": kind, "filledAt": "2025-05-04T23:30:01Z",
            "walletImpact": {"currency": "GBP", "netValue": 82734255},
        },
    }


def position(symbol, qty, isin="ORIGINAL_ISIN"):
    return {"instrument": {"ticker": symbol, "isin": isin},
            "quantity": D(qty), "walletImpact": {"currentValue": 213342}}


class ShareReplay(unittest.TestCase):
    def test_data_minimisation_and_links(self):
        a = item(111333777, "PRIVATE", ".100000000000001", total="0.3")
        orders = [a, a, item(111333778, "PRIVATE", ".2", total="0.3"),
                  item(111333779, "MATCHED", 45, oid=543210)]
        positions = [position("PRIVATE", ".3"), position("MATCHED", 45)]
        bundle = share_replay.capture(orders, positions)
        encoded = json.dumps(bundle)
        for forbidden in ["PRIVATE", "MATCHED", "912345678", "11133377", "Sensitive",
                          "ORIGINAL_ISIN", "87329174", "82734255", "213342", "23:30", "GBP"]:
            self.assertNotIn(forbidden, encoded)
        first, second = bundle["fills"]
        self.assertEqual(first["order"], second["order"])
        self.assertNotEqual(first["fill"], second["fill"])
        self.assertEqual(first["day"], "2025-05-05")
        self.assertEqual(first["listing"], bundle["positions"][0]["listing"])
        fresh = share_replay.capture(orders, positions)
        self.assertNotEqual(first["listing"], fresh["fills"][0]["listing"])
        residuals, flags = replay_analysis.analyse(json.loads(encoded))
        self.assertEqual(list(residuals.values()), [D("-0.000000000000001")])
        self.assertEqual(flags, ["MICRO_RESIDUAL", "ORDER_TOTAL"])

    def test_replay_dates_and_split(self):
        before = item(1, "A", 2)
        before["fill"]["filledAt"] = "2021-03-01T00:00:00Z"
        after = item(2, "A", -3, oid=7)
        bundle = share_replay.capture([after, before], [position("A", 7)])
        self.assertEqual(bundle["fills"][0]["quantity"], "2")
        self.assertIn("SPLIT_PATTERN", replay_analysis.classify(bundle))
        self.assertIn("NEGATIVE_PREFIX", replay_analysis.classify(bundle))

    def test_closed_and_renamed(self):
        bundle = share_replay.capture([item(1, "OLD", 4)], [position("NEW", 4)])
        result = replay_analysis.classify(bundle)
        for flag in ["NO_FILLS", "NO_OPEN_POSITION", "OFFSET_SAME_SECURITY"]:
            self.assertIn(flag, result)
        self.assertNotIn("OFFSET_SAME_SECURITY", replay_analysis.classify(
            share_replay.capture([item(1, "OLD", 4)], [position("NEW", 4, "OTHER")])))

    def test_events_and_unknown_types(self):
        orders = [item(1, "A", 1), item(2, "A", 2, kind="private broker string", oid=7)]
        bundle = share_replay.capture(orders, [position("A", 1)])
        self.assertNotIn("private broker string", json.dumps(bundle))
        self.assertIn("TRADES_ALONE", replay_analysis.classify(bundle))
        self.assertEqual(share_replay.capture(orders, [position("A", 3)])["fills"], [])

    def test_no_false_success_on_duplicate_conflict(self):
        with self.assertRaises(ValueError):
            share_replay.capture([item(1, "A", 2), item(1, "A", 3)], [])

    @patch.dict(os.environ, KEY="fake", SECRET="fake", EXPORT_REPLAY="false")
    @patch("trusted.share_replay.replay_io.seal")
    @patch("trusted.share_replay.download")
    def test_manual_opt_in(self, download, seal):
        download.return_value = share_replay.capture([item(1, "SECRET_SYMBOL", 1)], [])
        code = share_replay.main()
        self.assertTrue(code.startswith("GAP "))
        self.assertNotIn("SECRET_SYMBOL", code)
        seal.assert_not_called()
        with patch.dict(os.environ, KEY="fake", SECRET="fake", EXPORT_REPLAY="true"):
            self.assertEqual(share_replay.main(), code)
            seal.assert_called_once()
        with patch.dict(os.environ, KEY="fake", SECRET="fake", EXPORT_REPLAY="true"):
            seal.side_effect = ValueError("sensitive")
            self.assertEqual(share_replay.main(), "EXPORT_FAILED")

    @patch.dict(os.environ, KEY="fake", SECRET="fake", EXPORT_REPLAY="true")
    @patch("trusted.share_replay.download", side_effect=ValueError("sensitive"))
    def test_no_raw_error(self, download):
        self.assertEqual(share_replay.main(), "INCOMPLETE")

    def test_entrypoint(self):
        proc = subprocess.run([sys.executable, "-I", "-S", "trusted/share_replay.py"],
                              env={}, capture_output=True, timeout=10)
        self.assertEqual(proc.stdout, b"ALPHOLIO_REPLAY_V1 MISSING\n")
        self.assertFalse(proc.stderr)

    def test_round_trip_with_disposable_recipient(self):
        with tempfile.TemporaryDirectory() as tmp:
            key, cert, out = (Path(tmp) / x for x in ("test.key", "test.pem", "test.p7m"))
            replay_io.openssl("req", "-newkey", "rsa:2048", "-x509", "-noenc", "-days", "3",
                              "-subj", "/CN=fixture", "-keyout", key, "-out", cert)
            key.chmod(0o600)
            bundle = share_replay.capture([item(1, "TEST", 4)], [position("TEST", 2)])
            replay_io.seal(bundle, out, cert)
            with patch.dict(os.environ, CI=""):
                self.assertEqual(replay_io.unseal(out, key), bundle)
            with self.assertRaises(FileExistsError):
                replay_io.seal(bundle, out, cert)

    @patch("trusted.history.collect.HTTPSConnection")
    def test_http_scope_and_summary(self, client):
        order = item(1, "PRIVATE", 1)
        orders = json.dumps({"items": [order], "nextPagePath": None}, default=int)
        positions = json.dumps([position("PRIVATE", 3)], default=int)
        conn = client.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.side_effect = [orders.encode(), positions.encode()]
        with patch.dict(os.environ, KEY="fake", SECRET="fake", EXPORT_REPLAY="false"):
            self.assertEqual(share_replay.main(), "GAP SPLIT_PATTERN")
        self.assertEqual([call.args for call in conn.request.call_args_list],
                         [("GET", "/api/v0/equity/history/orders?limit=50"),
                          ("GET", "/api/v0/equity/positions")])
