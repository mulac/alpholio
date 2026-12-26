import hashlib
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from alpholio.config import Settings
from alpholio.database import connect
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage


class SampleLedgerTests(unittest.TestCase):
    def test_sample_ledger_has_two_years_of_funding(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        events = db.execute("SELECT count(*) FROM events").fetchone()[0]
        deposits = db.execute(
            "SELECT count(*) FROM event_details WHERE flow_type='deposit'"
        ).fetchone()[0]
        self.assertGreaterEqual(events, 24 * 4)
        self.assertGreaterEqual(deposits, 24)
        months = db.execute(
            "SELECT count(DISTINCT substr(occurred_at,1,7)) FROM events"
        ).fetchone()[0]
        self.assertGreaterEqual(months, 24)


class SampleHttpTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json",
                                 alpholio_host="127.0.0.1", alpholio_port=8080)
        prepare_storage(self.settings)
        db = connect(self.settings.db)
        db.execute("INSERT INTO accounts(provider,label,external_id) VALUES('trading212','marker','real')")
        db.commit()
        db.close()
        self.before = hashlib.sha256(self.settings.db.read_bytes()).hexdigest()
        self.status = Status(self.settings)
        from http.server import ThreadingHTTPServer
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.status))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def get(self, path):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, raw

    def test_sample_endpoints_do_not_touch_real_db(self):
        status, raw = self.get("/api/overview?sample=1")
        self.assertEqual(status, 200)
        overview = json.loads(raw)
        self.assertTrue(overview["sample"])
        self.assertTrue(overview["has_funding"])
        self.assertGreater(overview["cash_flows"], 50)
        self.assertEqual(overview["base_currency"], "GBP")
        status, raw = self.get("/api/cashflows?sample=1")
        self.assertEqual(status, 200)
        flows = json.loads(raw)
        self.assertTrue(flows["sample"])
        self.assertGreater(len(flows["cash_flows"]), 50)
        status, raw = self.get("/api/backtest?sample=1&weights=VWRL:0.6,VUSA:0.4&benchmark=VWRL")
        self.assertEqual(status, 200)
        backtest = json.loads(raw)
        self.assertTrue(backtest["sample"])
        self.assertTrue(backtest["series"])
        self.assertIn("benchmark_nav", backtest["series"][0])
        self.assertIn("drawdown", backtest["series"][0])
        after = hashlib.sha256(self.settings.db.read_bytes()).hexdigest()
        self.assertEqual(self.before, after)
        db = connect(self.settings.db)
        labels = [row[0] for row in db.execute("SELECT label FROM accounts")]
        events = db.execute("SELECT count(*) FROM events").fetchone()[0]
        db.close()
        self.assertEqual(labels, ["marker"])
        self.assertEqual(events, 0)

    def test_real_overview_stays_empty_without_sample_flag(self):
        status, raw = self.get("/api/overview")
        self.assertEqual(status, 200)
        overview = json.loads(raw)
        self.assertFalse(overview["sample"])
        self.assertEqual(overview["cash_flows"], 0)
        self.assertFalse(overview["has_funding"])
