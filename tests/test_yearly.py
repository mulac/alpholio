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
    calendar_year_return,
    drawdown_stats,
    year_label,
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
        self.assertEqual(payload["calendar_years"], [2024, 2025, 2026])
        self.assertIn("2026 (partial)", payload["years"])
        self.assertEqual(len(payload["strategies"]), 5)
        vwrl = next(item for item in payload["strategies"] if item["name"] == "100% VWRL")
        by_year = {row["year"]: row for row in vwrl["calendar_returns"]}
        self.assertNotIn(2020, by_year)
        self.assertNotIn(2023, by_year)
        self.assertTrue(by_year[2024]["available"])
        self.assertTrue(by_year[2025]["available"])
        self.assertFalse(by_year[2026]["available"])
        self.assertEqual(by_year[2024]["label"], "2024 (partial)")
        self.assertEqual(by_year[2025]["label"], "2025 (partial)")
        self.assertEqual(by_year[2026]["label"], "2026 (partial)")
        self.assertTrue(by_year[2024]["partial"])
        self.assertTrue(by_year[2025]["partial"])
        self.assertTrue(by_year[2026]["partial"])
        self.assertEqual(by_year[2024]["start_date"][:4], "2024")
        self.assertEqual(by_year[2026]["end_date"][:4], "2026")
        self.assertEqual(payload["years"], ["2024 (partial)", "2025 (partial)", "2026 (partial)"])
        self.assertIsNotNone(by_year[2024]["nominal"])
        self.assertIsNotNone(by_year[2024]["real"])
        self.assertGreater(Decimal(by_year[2024]["nominal"]), Decimal("0"))
        self.assertLessEqual(Decimal(vwrl["max_drawdown"]), Decimal("0"))
        self.assertTrue(vwrl["underwater"])
        self.assertIn("drawdown", vwrl["underwater"][0])
        self.assertIn("real_drawdown", vwrl["underwater"][0])

    def test_partial_year_starting_in_august_is_labelled(self):
        self.assertEqual(
            year_label(2020, as_of=date(2026, 1, 2), start=date(2020, 8, 5)),
            "2020 (from Aug)",
        )
        self.assertEqual(year_label(2021, as_of=date(2026, 1, 2), start=date(2021, 1, 4)), "2021")
        self.assertEqual(year_label(2026, as_of=date(2026, 1, 2), start=date(2026, 1, 2)), "2026 YTD")
        series = [
            dict(date="2020-08-05", index="100"),
            dict(date="2020-12-31", index="110"),
            dict(date="2021-01-04", index="111"),
            dict(date="2021-12-31", index="120"),
            dict(date="2026-01-02", index="150"),
        ]
        year_2020 = calendar_year_return(series, 2020, as_of=date(2026, 1, 2))
        self.assertTrue(year_2020["available"])
        self.assertTrue(year_2020["partial"])
        self.assertEqual(year_2020["label"], "2020 (from Aug)")
        self.assertEqual(year_2020["start_date"], "2020-08-05")
        self.assertEqual(year_2020["end_date"], "2020-12-31")
        year_2021 = calendar_year_return(series, 2021, as_of=date(2026, 1, 2))
        self.assertEqual(year_2021["label"], "2021")
        self.assertFalse(year_2021["partial"])
        year_2026 = calendar_year_return(series, 2026, as_of=date(2026, 1, 2))
        self.assertEqual(year_2026["label"], "2026 (partial)")
        self.assertTrue(year_2026["partial"])

    def test_year_range_follows_history_and_cutoff(self):
        series = [
            dict(date="2019-12-31", index="100"),
            dict(date="2026-12-31", index="150"),
            dict(date="2027-01-04", index="165"),
            dict(date="2027-01-05", index="50"),
        ]
        payload = yearly_analytics(dict(as_of="2027-01-04", strategies=[dict(series=series)]))
        self.assertEqual(payload["calendar_years"], list(range(2019, 2028)))
        self.assertEqual(payload["years"][-2:], ["2026 (from Dec)", "2027 YTD"])
        book = payload["strategies"][0]
        self.assertFalse(book["calendar_returns"][1]["available"])
        self.assertIsNone(book["calendar_returns"][-2]["nominal"])
        self.assertEqual(book["calendar_returns"][-1]["nominal"], "0.1")
        self.assertEqual(book["max_drawdown"], "0")
        self.assertEqual(book["risk"]["observations"], 2)

    def test_stale_prior_close_cannot_import_last_year_return(self):
        series = [
            dict(date="2024-06-30", index="100"),
            dict(date="2025-01-02", index="150"),
            dict(date="2025-12-31", index="165"),
        ]
        result = calendar_year_return(series, 2025)
        self.assertEqual(result["start"], "2025-01-02")
        self.assertEqual(result["nominal"], "0.1")
        self.assertTrue(result["partial"])
        self.assertEqual(result["label"], "2025 (partial)")

    def test_year_end_tolerance_and_stale_closing_quote(self):
        series = [dict(date="2024-12-26", index="100"),
                  dict(date="2025-12-26", index="110")]
        result = calendar_year_return(series, 2025, as_of=date(2025, 12, 31))
        self.assertEqual(result["nominal"], "0.1")
        self.assertFalse(result["partial"])
        series[-1]["date"] = "2025-12-25"
        self.assertTrue(calendar_year_return(series, 2025, as_of=date(2025, 12, 31))["partial"])
        series[0]["date"] = "2024-12-25"
        self.assertFalse(calendar_year_return(series, 2025)["available"])

    def test_drawdown_recovery_days_are_non_negative_when_recovered(self):
        series = self.compared["strategies"][2]["series"]
        stats = drawdown_stats(series)
        self.assertLessEqual(Decimal(stats["max_drawdown"]), Decimal("0"))
        if stats["recovered"] and stats["recovery_days"] is not None:
            self.assertGreaterEqual(stats["recovery_days"], 0)
            self.assertIsNotNone(stats["recovery_date"])
        year = calendar_year_return(series, 2025)
        self.assertTrue(year["available"])
        self.assertEqual(year["start"], "2025-01-02")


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
        self.assertEqual(len(first["calendar_returns"]), 3)
        self.assertTrue(first["underwater"])
        labels = {row["year"]: row for row in first["calendar_returns"]}
        self.assertIn("label", labels[2024])
        self.assertIn("partial", labels[2024])
        self.assertIn("start_date", labels[2024])
        self.assertIn("end_date", labels[2024])
        self.assertEqual(labels[2026]["label"], "2026 (partial)")
