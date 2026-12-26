import gzip
import json
import tempfile
import threading
import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock

from alpholio.backtest.engine import DEFAULT_COMPARE, OPTIONAL_COMPARE, compare_strategies
from alpholio.backtest.prices import resolve_prices
from alpholio.backtest.series import present_compare, select_chart_indices
from alpholio.config import Settings
from alpholio.core.models import Batch, Event
from alpholio.database import connect
from alpholio.macro import load_macro
from alpholio.market.cache import save_sqlite_prices
from alpholio.portfolio.management import sync
from alpholio.runtime_cache import reset_runtime_cache
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage

SYMBOLS = ("VWRL", "VUSA", "VWRP", "VUAG", "IGLT", "SGLN", "CSH2")
METRIC_KEYS = (
    "terminal_value", "xirr", "net_profit", "net_contributions", "max_drawdown",
    "real_terminal_value", "real_xirr", "real_profit",
)


def _daily_series(symbols, start, end):
    series = {}
    for index, symbol in enumerate(symbols):
        closes = {}
        day = start
        price = Decimal("100") + index
        while day <= end:
            if day.weekday() < 5:
                closes[day] = price
                price += Decimal("0.03") if (day.toordinal() % 17) else Decimal("-0.4")
            day += timedelta(days=1)
        series[symbol] = dict(symbol=symbol, currency="GBP", kind="total_return", closes=closes)
    return series


def _seed_long_ledger(db):
    mock = Mock(provider="trading212", label="isa")
    events = []
    day = date(2018, 1, 2)
    index = 0
    while day <= date(2026, 12, 1):
        events.append(Event(
            external_id=f"tx:{index}", kind="deposit",
            occurred_at=datetime(day.year, day.month, day.day, 12, tzinfo=UTC),
            amount="250", currency="GBP",
        ))
        index += 1
        month = day.month + 1
        year = day.year + (month - 1) // 12
        month = (month - 1) % 12 + 1
        day = date(year, month, 2)
    mock.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=tuple(events))
    sync(db, mock)
    save_sqlite_prices(
        db,
        _daily_series(SYMBOLS, date(2018, 1, 2), date(2026, 12, 24)),
        source="yahoo",
    )


def _peak_trough(series):
    values = [Decimal(str(point["nav"])) for point in series]
    peak = max(range(len(series)), key=lambda i: values[i])
    trough = min(range(len(series)), key=lambda i: values[i])
    return series[peak], series[trough]


class DownsampleUnitTests(unittest.TestCase):
    def test_auto_keeps_first_last_peak_and_trough(self):
        series = []
        day = date(2020, 1, 1)
        for index in range(800):
            nav = Decimal("1000")
            if index == 120:
                nav = Decimal("400")
            if index == 640:
                nav = Decimal("2500")
            series.append(dict(date=(day + timedelta(days=index)).isoformat(), nav=str(nav)))
        indices = select_chart_indices([series], max_points=300)
        self.assertLessEqual(len(indices), 300)
        self.assertEqual(indices[0], 0)
        self.assertEqual(indices[-1], 799)
        self.assertIn(120, indices)
        self.assertIn(640, indices)
        self.assertEqual(indices, sorted(indices))

    def test_present_compare_keeps_metrics_identical(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        _seed_long_ledger(db)
        prices, source = resolve_prices(symbols=SYMBOLS + ("CASH",), db=db)
        specs = [dict(item) for item in DEFAULT_COMPARE] + [dict(item) for item in OPTIONAL_COMPARE]
        full = compare_strategies(
            db, prices, specs, as_of=date(2026, 12, 24), real=True,
            price_source=source, macro=load_macro(),
        )
        auto = present_compare(full, "auto")
        daily = present_compare(full, "daily")
        self.assertEqual(auto["series_resolution"], "auto")
        self.assertEqual(daily["series_resolution"], "daily")
        self.assertGreater(len(full["strategies"][0]["series"]), 2000)
        self.assertLessEqual(len(auto["strategies"][0]["series"]), 300)
        self.assertEqual(len(daily["strategies"][0]["series"]), len(full["strategies"][0]["series"]))
        for original, sampled in zip(full["strategies"], auto["strategies"]):
            self.assertEqual(original["metrics"], sampled["metrics"])
            self.assertEqual(sampled["series"][0]["date"], original["series"][0]["date"])
            self.assertEqual(sampled["series"][-1]["date"], original["series"][-1]["date"])
            peak, trough = _peak_trough(original["series"])
            sampled_by_date = {point["date"]: point for point in sampled["series"]}
            self.assertIn(peak["date"], sampled_by_date)
            self.assertIn(trough["date"], sampled_by_date)
            self.assertEqual(sampled_by_date[peak["date"]]["nav"], round(float(peak["nav"]), 2))
            self.assertEqual(sampled_by_date[trough["date"]]["nav"], round(float(trough["nav"]), 2))
            for key in METRIC_KEYS:
                self.assertEqual(original["metrics"].get(key), sampled["metrics"].get(key))
        self.assertEqual(
            [book["metrics"] for book in auto["strategies"]],
            [book["metrics"] for book in daily["strategies"]],
        )


class ComparePayloadHttpTests(unittest.TestCase):
    def setUp(self):
        reset_runtime_cache()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")
        prepare_storage(self.settings)
        db = connect(self.settings.db)
        try:
            _seed_long_ledger(db)
        finally:
            db.close()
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
        reset_runtime_cache()

    def request(self, method, path, body=None, extra=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=20)
        headers = dict(extra or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        headers_out = {key.lower(): value for key, value in response.getheaders()}
        status = response.status
        conn.close()
        return status, raw, headers_out

    def _strategies(self):
        return [dict(item) for item in DEFAULT_COMPARE] + [dict(item) for item in OPTIONAL_COMPARE]

    def test_gzip_auto_compare_payload_is_under_80kb(self):
        status, raw, headers = self.request(
            "POST", "/api/backtest/compare",
            {"strategies": self._strategies(), "real": True},
            extra={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-encoding"), "gzip")
        self.assertLess(len(raw), 80 * 1024)
        body = json.loads(gzip.decompress(raw))
        self.assertEqual(body["series_resolution"], "auto")
        self.assertEqual(len(body["strategies"]), 9)
        self.assertGreater(body["series_points_full"], 2000)
        self.assertLessEqual(len(body["overlay"]), 300)
        self.assertLessEqual(len(body["strategies"][0]["series"]), 300)

    def test_auto_matches_daily_metrics_and_extrema(self):
        status, raw, _ = self.request(
            "POST", "/api/backtest/compare?series_resolution=daily",
            {"strategies": self._strategies(), "real": True, "series_resolution": "daily"},
        )
        self.assertEqual(status, 200)
        daily = json.loads(raw)
        status, raw, _ = self.request(
            "POST", "/api/backtest/compare?series_resolution=auto",
            {"strategies": self._strategies(), "real": True, "series_resolution": "auto"},
        )
        self.assertEqual(status, 200)
        auto = json.loads(raw)
        self.assertEqual(daily["series_resolution"], "daily")
        self.assertEqual(auto["series_resolution"], "auto")
        self.assertGreater(len(daily["strategies"][0]["series"]), 2000)
        self.assertLessEqual(len(auto["strategies"][0]["series"]), 300)
        for left, right in zip(daily["strategies"], auto["strategies"]):
            self.assertEqual(left["metrics"], right["metrics"])
            for key in METRIC_KEYS:
                self.assertEqual(left["metrics"].get(key), right["metrics"].get(key))
            self.assertEqual(right["series"][0]["date"], left["series"][0]["date"])
            self.assertEqual(right["series"][-1]["date"], left["series"][-1]["date"])
            peak, trough = _peak_trough(left["series"])
            sampled = {point["date"]: point for point in right["series"]}
            self.assertEqual(sampled[peak["date"]]["nav"], round(float(peak["nav"]), 2))
            self.assertEqual(sampled[trough["date"]]["nav"], round(float(trough["nav"]), 2))
        self.assertEqual(daily["ranking"], auto["ranking"])

    def test_invalid_series_resolution_is_rejected(self):
        status, raw, _ = self.request("GET", "/api/backtest/compare?series_resolution=hourly")
        self.assertEqual(status, 400)
        self.assertIn("series_resolution", json.loads(raw)["error"])
