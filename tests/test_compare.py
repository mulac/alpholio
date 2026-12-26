import json
import tempfile
import threading
import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from alpholio.backtest.engine import compare_strategies, parse_strategy_list
from alpholio.backtest.prices import load_fixture
from alpholio.config import Settings
from alpholio.core.models import Batch, Event
from alpholio.database import connect
from alpholio.portfolio.management import sync
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage

NOW = datetime(2024, 1, 2, 12, tzinfo=UTC)


class CompareEngineTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=(
            Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="1000", currency="GBP"),
            Event(external_id="tx:2", kind="deposit", occurred_at=datetime(2024, 6, 3, tzinfo=UTC),
                  amount="500", currency="GBP"),
        ))
        sync(self.db, mock)
        self.prices = load_fixture()

    def test_default_four_strategies_share_the_same_ledger(self):
        result = compare_strategies(self.db, self.prices, as_of=date(2026, 1, 2))
        self.assertEqual(len(result["strategies"]), 5)
        names = [item["name"] for item in result["strategies"]]
        self.assertEqual(names, ["100% VWRP Global Acc", "100% VUAG S&P 500 Acc",
                                 "100% VWRL", "60/40 Global/Gilts", "BoE Cash"])
        contributions = {item["metrics"]["net_contributions"] for item in result["strategies"]}
        self.assertEqual(len(contributions), 1)
        for item in result["strategies"]:
            metrics = item["metrics"]
            self.assertIn("net_profit", metrics)
            self.assertIsNotNone(metrics["xirr"])
            self.assertIsNotNone(metrics["twr"])
            self.assertLessEqual(Decimal(metrics["max_drawdown"]), Decimal("0"))
            self.assertTrue(item["series"])
            self.assertEqual(
                Decimal(metrics["net_profit"]),
                Decimal(metrics["terminal_value"]) - Decimal(metrics["net_contributions"]),
            )
        self.assertIn(result["ranking"]["best_xirr"], names)
        self.assertIn(result["ranking"]["lowest_max_drawdown"], names)
        self.assertEqual(len(result["overlay"]), len(result["strategies"][0]["series"]))
        self.assertEqual(set(result["overlay"][0]["values"]), set(names))

    def test_rejects_too_few_or_too_many_strategies(self):
        with self.assertRaises(ValueError):
            parse_strategy_list([{"name": "only", "weights": "VWRL:1"}])
        with self.assertRaises(ValueError):
            parse_strategy_list([
                {"name": "a", "weights": "VWRL:1"},
                {"name": "b", "weights": "VUSA:1"},
                {"name": "c", "weights": "CASH:1"},
                {"name": "d", "weights": "VWRL:0.5,VUSA:0.5"},
                {"name": "e", "weights": "VWRL:0.8,CASH:0.2"},
                {"name": "f", "weights": "VWRP:1"},
                {"name": "g", "weights": "VUAG:1"},
                {"name": "h", "weights": "IGLT:1"},
                {"name": "i", "weights": "SGLN:1"},
                {"name": "j", "weights": "CSH2:1"},
                {"name": "k", "weights": "VHVG:1"},
            ])

    def test_sample_compare_runs_offline(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        result = compare_strategies(db, self.prices)
        self.assertEqual(len(result["strategies"]), 5)
        self.assertTrue(all(item["series"] for item in result["strategies"]))


class CompareHttpTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")
        prepare_storage(self.settings)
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

    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    def request(self, method, path, body=None, origin=False):
        from http.client import HTTPConnection
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        headers = {}
        if origin:
            headers["Origin"] = self.origin()
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, raw

    def test_get_and_post_compare_with_sample(self):
        status, raw = self.request("GET", "/api/backtest/compare?sample=1")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertTrue(body["sample"])
        self.assertEqual(len(body["strategies"]), 5)
        self.assertTrue(body["overlay"])
        status, raw = self.request("POST", "/api/backtest/compare?sample=1", {
            "strategies": [
                {"name": "Global", "weights": "VWRL:1"},
                {"name": "US", "weights": {"VUSA": 1}},
            ]
        }, origin=True)
        self.assertEqual(status, 200)
        posted = json.loads(raw)
        self.assertEqual([item["name"] for item in posted["strategies"]], ["Global", "US"])
        self.assertIn("net_profit", posted["strategies"][0]["metrics"])

    def test_post_compare_requires_origin(self):
        status, raw = self.request("POST", "/api/backtest/compare?sample=1", {"sample": True})
        self.assertEqual(status, 403)
