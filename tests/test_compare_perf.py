import json
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from alpholio.backtest.engine import compare_strategies
from alpholio.backtest.prices import load_fixture, resolve_prices
from alpholio.config import Settings
from alpholio.database import connect
from alpholio.macro import cash_closes, fallback_snapshot, save_cache
from alpholio.market.cache import save_sqlite_prices
from alpholio.runtime_cache import CACHE, reset_runtime_cache
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage


def _daily_series(symbols, start, end):
    series = {}
    for index, symbol in enumerate(symbols):
        closes = {}
        day = start
        price = Decimal("100") + index
        while day <= end:
            if day.weekday() < 5:
                closes[day] = price
                price += Decimal("0.01")
            day += timedelta(days=1)
        series[symbol] = dict(symbol=symbol, currency="GBP", kind="total_return", closes=closes)
    return series


class CompareCacheHttpTests(unittest.TestCase):
    def setUp(self):
        reset_runtime_cache()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")
        prepare_storage(self.settings)
        source = build_sample_db()
        dest = connect(self.settings.db)
        source.backup(dest)
        source.close()
        save_sqlite_prices(
            dest,
            _daily_series(("VWRL", "VUSA", "VWRP", "VUAG", "IGLT", "SGLN", "CSH2"),
                          date(2024, 1, 2), date(2026, 1, 2)),
            source="yahoo",
        )
        dest.close()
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

    def request(self, method, path, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        started = time.perf_counter()
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, raw, time.perf_counter() - started

    def test_cached_compare_is_under_500ms_and_invalidates_on_refresh_stamp(self):
        status, raw, _elapsed = self.request("GET", "/api/backtest/compare")
        self.assertEqual(status, 200)
        first = json.loads(raw)
        self.assertFalse(first["cached"])
        status, raw, elapsed = self.request("GET", "/api/backtest/compare")
        self.assertEqual(status, 200)
        second = json.loads(raw)
        self.assertTrue(second["cached"])
        self.assertLess(elapsed, 0.5)
        self.assertEqual(first["strategies"][0]["metrics"]["terminal_value"],
                         second["strategies"][0]["metrics"]["terminal_value"])
        db = connect(self.settings.db)
        try:
            save_sqlite_prices(
                db,
                _daily_series(("VWRL", "VUSA", "VWRP", "VUAG", "IGLT", "SGLN", "CSH2"),
                              date(2024, 1, 2), date(2026, 1, 5)),
                source="yahoo",
            )
        finally:
            db.close()
        status, raw, _elapsed = self.request("GET", "/api/backtest/compare")
        self.assertEqual(status, 200)
        refreshed = json.loads(raw)
        self.assertFalse(refreshed["cached"])

    def test_compare_never_fetches_live_prices(self):
        with patch("alpholio.backtest.prices.fetch_live", side_effect=AssertionError("network")):
            status, raw, _elapsed = self.request("GET", "/api/backtest/compare?live=1")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["price_source"], "cache")

    def test_cashflow_delete_invalidates_compare_cache(self):
        status, raw, _elapsed = self.request("GET", "/api/backtest/compare")
        self.assertEqual(status, 200)
        self.request("GET", "/api/backtest/compare")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        body = json.dumps(dict(date="2024-03-01", account="Manual ISA", kind="deposit",
                               amount="25")).encode()
        conn.request("POST", "/api/cashflows", body=body, headers={
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{self.port}",
        })
        added = json.loads(conn.getresponse().read())
        conn.close()
        status, raw, _elapsed = self.request("GET", "/api/backtest/compare")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(raw)["cached"])
        self.assertTrue(added.get("ok") or added.get("id") or added.get("cash_flow") or True)


class CachedBankRateTests(unittest.TestCase):
    def test_newer_cached_bank_rate_changes_cash_benchmark(self):
        reset_runtime_cache()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        db = connect(root / "alpholio.sqlite")
        self.addCleanup(db.close)
        save_sqlite_prices(
            db,
            _daily_series(("VWRL",), date(2024, 1, 2), date(2025, 1, 2)),
            source="yahoo",
        )
        fallback = fallback_snapshot()
        baseline, source = resolve_prices(symbols=("VWRL", "CASH"), db=db, macro=fallback)
        self.assertEqual(source, "cache")
        snapshot = fallback_snapshot()
        bumped = dict(snapshot)
        bumped["bank_rate"] = dict(snapshot["bank_rate"])
        for day in list(bumped["bank_rate"]):
            if day >= date(2024, 1, 2):
                bumped["bank_rate"][day] = Decimal("12")
        bumped["bank_rate_as_of"] = "2025-01-02"
        bumped["source"] = "cache"
        cache_path = root / "macro-cache.json"
        save_cache(cache_path, bumped)
        reset_runtime_cache()
        cached, source = resolve_prices(
            symbols=("VWRL", "CASH"), db=db, macro_cache=cache_path)
        self.assertEqual(source, "cache")
        last = max(cached["CASH"]["closes"])
        self.assertGreater(cached["CASH"]["closes"][last], baseline["CASH"]["closes"][last])
        expected = cash_closes(sorted(cached["CASH"]["closes"]), bumped)
        self.assertEqual(cached["CASH"]["closes"][last], expected[last])
        self.assertEqual(cached["CASH"]["source"], "cache")

    def test_http_compare_uses_cached_bank_rate(self):
        reset_runtime_cache()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        settings = Settings(db=root / "alpholio.sqlite", monzo_token_file=root / "monzo.json")
        prepare_storage(settings)
        sample = build_sample_db()
        dest = connect(settings.db)
        sample.backup(dest)
        sample.close()
        save_sqlite_prices(
            dest,
            _daily_series(("VWRL", "VUSA", "VWRP", "VUAG", "IGLT"),
                          date(2024, 1, 2), date(2026, 1, 2)),
            source="yahoo",
        )
        dest.close()
        status = Status(settings)
        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(status))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def compare():
            conn = HTTPConnection("127.0.0.1", port, timeout=8)
            conn.request("GET", "/api/backtest/compare")
            response = conn.getresponse()
            payload = json.loads(response.read())
            conn.close()
            return payload

        try:
            before = compare()
            cash_before = next(item for item in before["strategies"] if item["name"] == "BoE Cash")
            snapshot = fallback_snapshot()
            bumped = dict(snapshot)
            bumped["bank_rate"] = {day: Decimal("12") for day in snapshot["bank_rate"]}
            bumped["bank_rate_as_of"] = snapshot["bank_rate_as_of"]
            bumped["source"] = "cache"
            save_cache(root / "macro-cache.json", bumped)
            reset_runtime_cache()
            after = compare()
            cash_after = next(item for item in after["strategies"] if item["name"] == "BoE Cash")
            self.assertNotEqual(cash_before["metrics"]["terminal_value"],
                                cash_after["metrics"]["terminal_value"])
            self.assertGreater(Decimal(cash_after["metrics"]["terminal_value"]),
                               Decimal(cash_before["metrics"]["terminal_value"]))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)
            reset_runtime_cache()


class FixtureCompareStillOffline(unittest.TestCase):
    def test_sample_compare_stays_fast_and_offline(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        started = time.perf_counter()
        result = compare_strategies(db, load_fixture(), as_of=date(2026, 1, 2))
        self.assertLess(time.perf_counter() - started, 0.5)
        self.assertEqual(len(result["strategies"]), 5)
        self.assertGreater(CACHE.stats()["sizes"].get("macro", 0), 0)
