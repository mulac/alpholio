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
from alpholio.backtest.risk import compute_risk_metrics, strategy_risk
from alpholio.backtest.yearly import yearly_analytics
from alpholio.config import Settings
from alpholio.gilts import (
    FALLBACK_GILT_SNAPSHOT,
    gilt_comparison,
    load_gilt_yields,
    parse_boe_gilt_csv,
)
from alpholio.macro import load_macro
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage


class RiskMetricsTests(unittest.TestCase):
    def setUp(self):
        self.db = build_sample_db()
        self.addCleanup(self.db.close)
        self.prices = load_fixture()
        self.compared = compare_strategies(
            self.db, self.prices, as_of=date(2026, 1, 2), price_source="fixture")
        self.snapshot = load_macro()

    def test_yearly_analytics_attaches_risk_metrics(self):
        payload = yearly_analytics(self.compared, snapshot=self.snapshot)
        self.assertEqual(payload["bank_rate_as_of"], self.snapshot["bank_rate_as_of"])
        by_name = {item["name"]: item for item in payload["strategies"]}
        vwrp = by_name["100% VWRP Global Acc"]
        self.assertTrue(vwrp["risk"]["available"])
        self.assertGreater(Decimal(vwrp["annualized_volatility"]), Decimal("0"))
        self.assertIsNotNone(vwrp["sharpe"])
        self.assertIsNotNone(vwrp["sortino"])
        self.assertIsNotNone(vwrp["calmar"])

        cash = by_name["BoE Cash"]
        self.assertTrue(cash["risk"]["is_risk_free"])
        self.assertIsNone(cash["sharpe"])
        self.assertIsNone(cash["sortino"])

    def test_empty_or_short_series_returns_unavailable(self):
        r = compute_risk_metrics([], snapshot=self.snapshot)
        self.assertFalse(r["available"])
        self.assertIsNone(r["annualized_volatility"])
        self.assertIsNone(r["sharpe"])
        self.assertIsNone(r["sortino"])

        r2 = strategy_risk({"name": "Actual portfolio", "weights": {}, "series": []}, snapshot=self.snapshot)
        self.assertFalse(r2["available"])


class GiltCalculatorTests(unittest.TestCase):
    def setUp(self):
        self.macro = load_macro()

    def test_matches_portfolio_risk_report_numbers(self):
        # Verified against /workspace/open-data/alpholio/portfolio_risk_report.md Section 3
        # Higher band, £50,000, 4.00% Bank Rate, 2026-12-17 BoE GLC curve (5y 4.6506%, 10y 5.0402%)
        res = gilt_comparison(
            principal="50000",
            tax_band="higher",
            macro=self.macro,
            gilt_yields=dict(FALLBACK_GILT_SNAPSHOT),
            live_gilts=False,
        )
        self.assertEqual(res["tax_band"], "higher")
        self.assertEqual(res["psa_gbp"], "500")
        h5, h10 = res["horizons"]
        self.assertEqual(h5["horizon_years"], 5)
        self.assertEqual(h5["gilt_effective_yield_pct"], "4.7604")
        self.assertAlmostEqual(float(h5["advantage_gbp"]), 5745.25, places=1)
        self.assertAlmostEqual(float(h5["advantage_psa_used_gbp"]), 6794.42, places=1)
        self.assertAlmostEqual(float(h10["advantage_gbp"]), 17155.17, places=1)
        self.assertAlmostEqual(float(h10["advantage_psa_used_gbp"]), 19385.59, places=1)

    def test_additional_and_basic_bands(self):
        add = gilt_comparison(
            principal="100000",
            tax_band="additional",
            macro=self.macro,
            gilt_yields=dict(FALLBACK_GILT_SNAPSHOT),
            live_gilts=False,
        )
        self.assertEqual(add["psa_gbp"], "0")
        h5, h10 = add["horizons"]
        self.assertAlmostEqual(float(h5["advantage_gbp"]), 14684.06, places=1)
        self.assertAlmostEqual(float(h10["advantage_gbp"]), 41225.42, places=1)
        self.assertGreater(float(h5["tax_equivalent_savings_rate_pct"]), 8.6)

        basic = gilt_comparison(
            principal="10000",
            tax_band="basic",
            macro=self.macro,
            gilt_yields=dict(FALLBACK_GILT_SNAPSHOT),
            live_gilts=False,
        )
        self.assertEqual(basic["psa_gbp"], "1000")
        self.assertEqual(basic["horizons"][0]["savings_tax_paid_gbp"], "0")

    def test_parse_boe_gilt_csv_and_cache(self):
        csv_text = (
            "DATE,IUDSNZC,IUDMNZC,IUDSRZC,IUDMRZC,IUDMIZC\n"
            "16 Dec 2026,4.5783,4.9714,1.3692,1.8919,3.0794\n"
            "17 Dec 2026,4.6506,5.0402,1.3808,1.928,3.1122\n"
        )
        parsed = parse_boe_gilt_csv(csv_text)
        self.assertEqual(parsed["date"], "2026-12-17")
        self.assertEqual(parsed["nominal_zc_5y_pct"], "4.6506")
        self.assertEqual(parsed["nominal_zc_10y_pct"], "5.0402")

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "gilts.json"
            live = load_gilt_yields(cache_path=cache_path, live=True, getter=lambda _u: csv_text)
            self.assertEqual(live["source"], "boe")
            self.assertTrue(cache_path.is_file())
            cached = load_gilt_yields(cache_path=cache_path, live=False)
            self.assertEqual(cached["source"], "cache")

    def test_invalid_inputs_raise_value_error(self):
        with self.assertRaises(ValueError):
            gilt_comparison(principal="-5", tax_band="higher", live_gilts=False)
        with self.assertRaises(ValueError):
            gilt_comparison(principal="50000", tax_band="bogus", live_gilts=False)


class RiskAndGiltsHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db_path = Path(self.tmp.name) / "alpholio.db"
        self.settings = Settings(db=db_path)
        prepare_storage(self.settings)
        self.status = Status(settings=self.settings)
        from http.server import ThreadingHTTPServer
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.status))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def _get_json(self, path):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read().decode()
        conn.close()
        return resp.status, json.loads(body)

    def test_gilts_endpoint(self):
        code, body = self._get_json("/api/planning/gilts?principal=50000&tax_band=higher&live=0")
        self.assertEqual(code, 200)
        self.assertEqual(body["tax_band"], "higher")
        self.assertEqual(len(body["horizons"]), 2)
        self.assertAlmostEqual(float(body["horizons"][0]["advantage_gbp"]), 5745.25, places=1)

        code_bad, err = self._get_json("/api/planning/gilts?principal=abc&live=0")
        self.assertEqual(code_bad, 400)
        self.assertIn("error", err)

    def test_yearly_endpoint_includes_risk_fields(self):
        code, body = self._get_json("/api/backtest/yearly?sample=1")
        self.assertEqual(code, 200)
        vwrp = next(s for s in body["strategies"] if s["name"] == "100% VWRP Global Acc")
        self.assertIn("risk", vwrp)
        self.assertTrue(vwrp["risk"]["available"])
        self.assertIn("annualized_volatility", vwrp)
        self.assertIn("sharpe", vwrp)
        self.assertIn("sortino", vwrp)
