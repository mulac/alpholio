import json
import tempfile
import threading
import unittest
from datetime import date
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path

from alpholio.backtest.engine import compare_strategies
from alpholio.backtest.prices import load_fixture
from alpholio.backtest.yearly import (
    CALENDAR_YEARS,
    calendar_year_return,
    drawdown_stats,
    yearly_analytics,
)
from alpholio.config import Settings
from alpholio.macro import load_macro
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage


class YearlyMathTests(unittest.TestCase):
    def setUp(self):
        self.db = build_sample_db()
        self.addCleanup(self.db.close)
        self.prices = load_fixture()
        self.compared = compare_strategies(
            self.db, self.prices, as_of=date(2026, 1, 2), price_source="fixture")
        self.snapshot = load_macro()

    def test_calendar_years_cover_requested_labels(self):
        payload = yearly_analytics(self.compared, snapshot=self.snapshot)
        self.assertEqual(payload["calendar_years"], list(CALENDAR_YEARS))
        self.assertIn("2026 YTD", payload["years"])
        self.assertEqual(len(payload["strategies"]), 5)
        vwrl = next(item for item in payload["strategies"] if item["name"] == "100% VWRL")
        by_year = {row["year"]: row for row in vwrl["calendar_returns"]}
        self.assertFalse(by_year[2020]["available"])
        self.assertFalse(by_year[2023]["available"])
        self.assertTrue(by_year[2024]["available"])
        self.assertTrue(by_year[2025]["available"])
        self.assertTrue(by_year[2026]["available"])
        self.assertEqual(by_year[2024]["label"], "2024")
        self.assertEqual(by_year[2025]["label"], "2025")
        self.assertEqual(by_year[2026]["label"], "2026 YTD")
        self.assertEqual(payload["years"][4:], ["2024", "2025", "2026 YTD"])
        self.assertIsNotNone(by_year[2024]["nominal"])
        self.assertIsNotNone(by_year[2024]["real"])
        self.assertGreater(Decimal(by_year[2024]["nominal"]), Decimal("0"))
        self.assertLessEqual(Decimal(vwrl["max_drawdown"]), Decimal("0"))
        self.assertTrue(vwrl["underwater"])
        self.assertIn("drawdown", vwrl["underwater"][0])
        self.assertIn("real_drawdown", vwrl["underwater"][0])

    def test_drawdown_recovery_days_are_non_negative_when_recovered(self):
        series = self.compared["strategies"][2]["series"]
        stats = drawdown_stats(series)
        self.assertLessEqual(Decimal(stats["max_drawdown"]), Decimal("0"))
        if stats["recovered"] and stats["recovery_days"] is not None:
            self.assertGreaterEqual(stats["recovery_days"], 0)
            self.assertIsNotNone(stats["recovery_date"])
        year = calendar_year_return(series, 2025)
        self.assertTrue(year["available"])
        self.assertEqual(year["start"][:4], "2024")


class YearlyHttpTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = Settings(db=Path(folder.name) / "alpholio.sqlite",
                                 monzo_token_file=Path(folder.name) / "monzo.json")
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

    def test_yearly_endpoint_supports_sample_without_network(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        conn.request("GET", "/api/backtest/yearly?sample=1&as_of=2026-01-02")
        response = conn.getresponse()
        body = json.loads(response.read())
        conn.close()
        self.assertEqual(response.status, 200)
        self.assertTrue(body["sample"])
        self.assertEqual(body["price_source"], "fixture")
        self.assertEqual(body["inflation_index"], "CPIH")
        names = [item["name"] for item in body["strategies"]]
        self.assertIn("100% VWRL", names)
        self.assertIn("BoE Cash", names)
        first = body["strategies"][0]
        self.assertEqual(len(first["calendar_returns"]), 7)
        self.assertTrue(first["underwater"])
