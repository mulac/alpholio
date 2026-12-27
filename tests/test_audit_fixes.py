import json
import tempfile
import threading
import unittest
from datetime import date, timedelta
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path

from alpholio.backtest.engine import parse_weights
from alpholio.backtest.metrics import parse_cpi
from alpholio.backtest.series import present_compare, select_chart_indices
from alpholio.config import Settings
from alpholio.dashboard import CSS_BYTES, JS_BYTES
from alpholio.inputs import parse_bool, parse_finite_decimal, parse_iso_date, parse_limit
from alpholio.mcp import call_tool
from alpholio.projection import projection_summary
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage


def _series(length, *, start, peak_index, trough_index, peak="2500", trough="400"):
    points = []
    day = start
    for index in range(length):
        nav = "1000"
        if index == peak_index:
            nav = peak
        elif index == trough_index:
            nav = trough
        points.append(dict(date=day.isoformat(), nav=nav, real_nav=nav))
        day += timedelta(days=1)
    return points


class ParserTests(unittest.TestCase):
    def test_finite_decimal_rejects_nan_infinity_and_overflow(self):
        self.assertEqual(parse_finite_decimal("12.5"), Decimal("12.5"))
        for raw in ("NaN", "nan", "Infinity", "-Infinity", "inf", "-inf", "1e309",
                    float("nan"), float("inf"), float("-inf"), Decimal("NaN"),
                    Decimal("Infinity"), "abc", "", None, True):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    parse_finite_decimal(raw, name="target")

    def test_bool_accepts_listed_tokens_and_rejects_maybe(self):
        for raw in (True, "true", "TRUE", "1", "yes", "YES", 1):
            self.assertTrue(parse_bool(raw, name="real"))
        for raw in (False, "false", "FALSE", "0", "no", "NO", 0):
            self.assertFalse(parse_bool(raw, name="real"))
        self.assertFalse(parse_bool(None, name="real"))
        with self.assertRaises(ValueError):
            parse_bool("maybe", name="real")

    def test_limit_and_iso_date(self):
        self.assertEqual(parse_limit("5"), 5)
        self.assertIsNone(parse_limit(None))
        for raw in (0, -1, "0", "-1", "abc", 1.5):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    parse_limit(raw)
        self.assertEqual(parse_iso_date("2026-12-24", name="start"), "2026-12-24")
        with self.assertRaises(ValueError):
            parse_iso_date("bad", name="start")

    def test_projection_and_backtest_parsers_reject_bad_numbers(self):
        with self.assertRaises(ValueError):
            projection_summary(start=1000, monthly=100, target="NaN")
        with self.assertRaises(ValueError):
            projection_summary(start=1000, monthly="NaN")
        with self.assertRaises(ValueError):
            projection_summary(start="Infinity", monthly=100)
        with self.assertRaises(ValueError):
            projection_summary(start=1000, monthly=100, target="Infinity")
        with self.assertRaises(ValueError):
            projection_summary(start=1000, monthly=100, target="1e309")
        with self.assertRaises(ValueError):
            projection_summary(start=1000, monthly=100, base="abc")
        with self.assertRaises(ValueError):
            parse_weights("VWRL:abc")
        with self.assertRaises(ValueError):
            parse_weights("VWRL:NaN")
        with self.assertRaises(ValueError):
            parse_cpi("abc")
        with self.assertRaises(ValueError):
            parse_cpi("NaN")
        with self.assertRaises(ValueError):
            parse_cpi("Infinity")


class UnevenSeriesTests(unittest.TestCase):
    def test_auto_samples_each_strategy_over_its_own_length(self):
        short = _series(1611, start=date(2022, 7, 27), peak_index=200, trough_index=800)
        gilts = _series(1612, start=date(2022, 7, 27), peak_index=210, trough_index=810)
        cash = _series(1612, start=date(2022, 7, 27), peak_index=50, trough_index=900)
        self.assertEqual(short[-1]["date"], "2026-12-23")
        self.assertEqual(gilts[-1]["date"], "2026-12-24")
        overlay = []
        for index, point in enumerate(short):
            overlay.append(dict(
                date=point["date"],
                values={
                    "100% VWRL": point["nav"],
                    "60/40 Global/Gilts": gilts[index]["nav"],
                    "BoE Cash": cash[index]["nav"],
                },
            ))
        payload = dict(
            strategies=[
                dict(name="100% VWRL", series=short, metrics={"terminal_value": "1"}),
                dict(name="60/40 Global/Gilts", series=gilts, metrics={"terminal_value": "1"}),
                dict(name="BoE Cash", series=cash, metrics={"terminal_value": "1"}),
            ],
            overlay=overlay,
        )
        auto = present_compare(payload, "auto")
        self.assertEqual(auto["series_resolution"], "auto")
        self.assertLessEqual(len(auto["overlay"]), 300)
        self.assertEqual(auto["overlay"][0]["date"], overlay[0]["date"])
        self.assertEqual(auto["overlay"][-1]["date"], overlay[-1]["date"])
        by_name = {book["name"]: book for book in auto["strategies"]}
        originals = {book["name"]: book for book in payload["strategies"]}
        for name, sampled in by_name.items():
            original = originals[name]["series"]
            self.assertLessEqual(len(sampled["series"]), 300)
            self.assertEqual(sampled["series"][0]["date"], original[0]["date"])
            self.assertEqual(sampled["series"][-1]["date"], original[-1]["date"])
            peak = max(original, key=lambda point: Decimal(point["nav"]))
            trough = min(original, key=lambda point: Decimal(point["nav"]))
            sampled_dates = {point["date"] for point in sampled["series"]}
            self.assertIn(peak["date"], sampled_dates)
            self.assertIn(trough["date"], sampled_dates)
        self.assertEqual(by_name["60/40 Global/Gilts"]["series"][-1]["date"], "2026-12-24")
        self.assertEqual(by_name["BoE Cash"]["series"][-1]["date"], "2026-12-24")
        self.assertEqual(by_name["100% VWRL"]["series"][-1]["date"], "2026-12-23")
        self.assertEqual(auto["series_points_full"], 1612)

    def test_select_chart_indices_still_keeps_single_series_extrema(self):
        series = _series(800, start=date(2020, 1, 1), peak_index=640, trough_index=120)
        indices = select_chart_indices([series], max_points=300)
        self.assertLessEqual(len(indices), 300)
        self.assertEqual(indices[0], 0)
        self.assertEqual(indices[-1], 799)
        self.assertIn(120, indices)
        self.assertIn(640, indices)


class YearLabelCssTests(unittest.TestCase):
    def test_partial_year_labels_do_not_wrap(self):
        css = CSS_BYTES.decode()
        js = JS_BYTES.decode()
        self.assertIn("white-space:nowrap", css)
        self.assertIn(".year-label", css)
        self.assertIn("#yearly-table .kv", css)
        self.assertIn("max-content minmax(0,1fr)", css)
        self.assertIn("class=year-label", js)
        self.assertIn("year-label", js)


class AuditHttpTests(unittest.TestCase):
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

    def get(self, path):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        conn.request("GET", path)
        response = conn.getresponse()
        raw = response.read()
        status = response.status
        content_type = response.getheader("Content-Type")
        conn.close()
        return status, raw, content_type

    def assert_json_400(self, path):
        status, raw, content_type = self.get(path)
        self.assertEqual(status, 400, path)
        self.assertIn("application/json", content_type)
        body = json.loads(raw)
        self.assertIn("error", body)
        self.assertTrue(body["error"])
        self.assertNotEqual(body["error"].lower(), "unavailable")
        return body

    def test_projection_rejects_non_finite_and_unparseable_numbers(self):
        for path in (
            "/api/projection?start=1000&monthly=100&target=NaN",
            "/api/projection?start=1000&monthly=NaN&target=100000",
            "/api/projection?start=Infinity&monthly=100&target=100000",
            "/api/projection?start=1000&monthly=100&base=abc",
            "/api/projection?start=1000&monthly=100&target=Infinity",
            "/api/projection?start=1000&monthly=100&target=1e309",
            "/api/projection?start=-Infinity&monthly=100",
        ):
            with self.subTest(path=path):
                self.assert_json_400(path)
        status, raw, _ = self.get("/api/projection?start=1000&monthly=100&target=500000&horizon=10")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["target"], "500000")
        self.assertNotIn(body["target"], {"Infinity", "NaN"})

    def test_backtest_rejects_bad_weights_and_cpi(self):
        for path in (
            "/api/backtest?sample=1&weights=VWRL:abc",
            "/api/backtest?sample=1&weights=VWRL:1&cpi=abc",
            "/api/backtest?sample=1&weights=VWRL:1&cpi=NaN",
            "/api/backtest?sample=1&weights=VWRL:Infinity",
        ):
            with self.subTest(path=path):
                self.assert_json_400(path)

    def test_cashflows_reject_non_positive_limit_and_bad_start(self):
        status, raw, _ = self.get("/api/cashflows?sample=1")
        self.assertEqual(status, 200)
        all_rows = json.loads(raw)["cash_flows"]
        self.assertGreater(len(all_rows), 10)
        for path in (
            "/api/cashflows?sample=1&limit=-1",
            "/api/cashflows?sample=1&limit=0",
            "/api/cashflows?sample=1&start=bad",
            "/api/cashflows?sample=1&end=not-a-date",
        ):
            with self.subTest(path=path):
                self.assert_json_400(path)
        status, raw, _ = self.get("/api/cashflows?sample=1&limit=3")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(raw)["cash_flows"]), 3)
        status, raw, _ = self.get("/api/cashflows?sample=1&start=2024-01-01")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["cash_flows"])

    def test_compare_real_flag_accepts_booleans_and_rejects_maybe(self):
        for raw in ("true", "TRUE", "1", "yes", "false", "FALSE", "0", "no"):
            with self.subTest(raw=raw):
                status, body, _ = self.get(f"/api/backtest/compare?sample=1&real={raw}")
                self.assertEqual(status, 200, raw)
                payload = json.loads(body)
                expected = raw.lower() in {"true", "1", "yes"}
                self.assertEqual(payload["real"], expected)
        self.assert_json_400("/api/backtest/compare?sample=1&real=maybe")


class AuditMcpTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = Settings(db=Path(folder.name) / "alpholio.sqlite",
                                 monzo_token_file=Path(folder.name) / "monzo.json")
        prepare_storage(self.settings)

    def test_project_wealth_rejects_non_positive_horizon_and_non_finite_inputs(self):
        with self.assertRaises(ValueError) as horizon_zero:
            call_tool(self.settings, "project_wealth",
                      {"sample": True, "start": 1000, "monthly": 100, "horizon": 0},
                      lambda symbols: None)
        self.assertIn("Horizon", str(horizon_zero.exception))
        with self.assertRaises(ValueError):
            call_tool(self.settings, "project_wealth",
                      {"sample": True, "start": 1000, "monthly": 100, "horizon": -1},
                      lambda symbols: None)
        for args in (
            {"sample": True, "start": "NaN", "monthly": 100, "horizon": 10},
            {"sample": True, "start": 1000, "monthly": "Infinity", "horizon": 10},
            {"sample": True, "start": 1000, "monthly": 100, "horizon": 10, "target": "Infinity"},
            {"sample": True, "start": 1000, "monthly": 100, "horizon": 10, "target": "1e309"},
            {"sample": True, "start": 1000, "monthly": 100, "horizon": 10, "target": "NaN"},
        ):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    call_tool(self.settings, "project_wealth", args, lambda symbols: None)
        payload = call_tool(self.settings, "project_wealth",
                            {"sample": True, "start": 1000, "monthly": 100, "horizon": 10},
                            lambda symbols: None)
        self.assertEqual(payload["horizon"], 10)

    def test_list_cashflows_rejects_non_positive_limit(self):
        with self.assertRaises(ValueError):
            call_tool(self.settings, "list_cashflows", {"sample": True, "limit": 0},
                      lambda symbols: None)
        with self.assertRaises(ValueError):
            call_tool(self.settings, "list_cashflows", {"sample": True, "limit": -1},
                      lambda symbols: None)
        payload = call_tool(self.settings, "list_cashflows", {"sample": True, "limit": 5},
                            lambda symbols: None)
        self.assertEqual(payload["count"], 5)
        defaulted = call_tool(self.settings, "list_cashflows", {"sample": True},
                              lambda symbols: None)
        self.assertLessEqual(defaulted["count"], 100)
