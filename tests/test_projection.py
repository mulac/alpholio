import json
import tempfile
import threading
import unittest
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path

from alpholio.config import Settings
from alpholio.mcp import TOOL_NAMES, call_tool
from alpholio.projection import (
    isa_vs_gia,
    parse_horizon,
    projection_summary,
    single_path,
)
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage


class ProjectionMathTests(unittest.TestCase):
    def test_horizon_bounds(self):
        self.assertEqual(parse_horizon(None), 20)
        self.assertEqual(parse_horizon(5), 5)
        self.assertEqual(parse_horizon(30), 30)
        with self.assertRaises(ValueError):
            parse_horizon(4)
        with self.assertRaises(ValueError):
            parse_horizon(31)

    def test_bands_contributions_and_growth(self):
        payload = projection_summary(start=10000, monthly=500, horizon=10, target=100000)
        self.assertEqual(payload["horizon"], 10)
        self.assertEqual(payload["currency"], "GBP")
        self.assertTrue(payload["real_terms"])
        self.assertEqual(len(payload["yearly"]), 11)
        base = payload["bands"]["base"]
        conservative = payload["bands"]["conservative"]
        optimistic = payload["bands"]["optimistic"]
        self.assertEqual(base["annual_rate"], "0.05")
        self.assertEqual(conservative["annual_rate"], "0.03")
        self.assertEqual(optimistic["annual_rate"], "0.07")
        self.assertGreater(Decimal(optimistic["terminal"]), Decimal(base["terminal"]))
        self.assertGreater(Decimal(base["terminal"]), Decimal(conservative["terminal"]))
        expected_contributions = Decimal("10000") + Decimal("500") * 12 * 10
        self.assertEqual(Decimal(base["total_contributions"]), expected_contributions)
        self.assertEqual(
            Decimal(base["compounding_growth"]),
            Decimal(base["terminal"]) - expected_contributions,
        )
        self.assertEqual(payload["yearly"][0]["base"], "10000")
        self.assertIsNotNone(base["years_to_target"])
        self.assertLessEqual(
            Decimal(optimistic["years_to_target"]),
            Decimal(base["years_to_target"]),
        )

    def test_legacy_single_path_still_reaches_target(self):
        result = single_path(start=10000, monthly=500, annual_rate="0.06", target=20000)
        self.assertIsNotNone(result["years"])
        self.assertGreaterEqual(Decimal(result["terminal"]), Decimal("20000"))
        already = projection_summary(start=500000, monthly=0, horizon=5, target=500000, rate="0.05")
        self.assertEqual(already["months"], 0)
        self.assertEqual(already["years"], "0")

    def test_isa_fill_beats_gia_when_contributions_use_the_allowance(self):
        illustration = isa_vs_gia(start=20000, monthly=1000, annual_rate="0.05", years=20)
        self.assertEqual(illustration["isa_allowance"], "20000")
        self.assertEqual(illustration["cgt_rate"], "0.24")
        self.assertEqual(illustration["cgt_allowance"], "3000")
        self.assertGreater(Decimal(illustration["isa_fill_terminal"]),
                           Decimal(illustration["all_gia_terminal"]))
        self.assertGreater(Decimal(illustration["isa_advantage"]), Decimal("0"))
        self.assertGreater(Decimal(illustration["gia_path_tax"]), Decimal("0"))
        self.assertGreaterEqual(Decimal(illustration["tax_saved"]), Decimal("0"))
        self.assertEqual(len(illustration["yearly"]), 20)

    def test_zero_contribution_has_no_isa_advantage(self):
        illustration = isa_vs_gia(start=50000, monthly=0, annual_rate="0.05", years=10)
        self.assertEqual(Decimal(illustration["isa_advantage"]), Decimal("0"))
        self.assertEqual(Decimal(illustration["gia_path_tax"]), Decimal("0"))

    def test_negative_inputs_rejected(self):
        with self.assertRaises(ValueError):
            projection_summary(start=-1, monthly=100)
        with self.assertRaises(ValueError):
            projection_summary(start=100, monthly=-5)
        with self.assertRaises(ValueError):
            projection_summary(start=100, monthly=50, target=0)


class ProjectionHttpTests(unittest.TestCase):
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
        conn.close()
        return status, json.loads(raw)

    def test_projection_endpoint_returns_bands_and_legacy_fields(self):
        status, body = self.get(
            "/api/projection?start=10000&monthly=400&rate=0.06&target=500000&horizon=15")
        self.assertEqual(status, 200)
        self.assertIsNotNone(body["years"])
        self.assertTrue(body["curve"])
        self.assertIn("bands", body)
        self.assertIn("tax_drag", body)
        self.assertEqual(body["horizon"], 15)
        self.assertEqual(len(body["yearly"]), 16)
        self.assertIn("conservative", body["bands"])
        self.assertIn("base", body["bands"])
        self.assertIn("optimistic", body["bands"])

    def test_projection_defaults_from_sample_portfolio(self):
        status, body = self.get("/api/projection?sample=1")
        self.assertEqual(status, 200)
        self.assertTrue(body["sample"])
        self.assertGreater(Decimal(body["start"]), Decimal("0"))
        self.assertGreater(Decimal(body["monthly"]), Decimal("0"))
        db = build_sample_db()
        self.addCleanup(db.close)

    def test_invalid_horizon_is_rejected(self):
        status, body = self.get("/api/projection?start=1000&monthly=100&horizon=2")
        self.assertEqual(status, 400)
        self.assertIn("Horizon", body["error"])

    def test_dashboard_keeps_simulator_on_planning(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        conn.request("GET", "/")
        page = conn.getresponse().read().decode()
        conn.close()
        self.assertIn("Real-GBP goal simulator", page)
        self.assertIn("ISA vs GIA tax drag", page)
        self.assertIn("UK Tax Band", page)
        self.assertIn("Year-by-year &amp; drawdowns", page)
        self.assertIn('id="yearly-panel"', page)
        overview = page.split('id="page-overview"', 1)[1].split('id="page-positions"', 1)[0]
        self.assertNotIn("Real-GBP goal simulator", overview)
        self.assertIn("Year-by-year", overview)


class ProjectionMcpTests(unittest.TestCase):
    def test_project_wealth_tool_uses_sample_defaults(self):
        self.assertIn("project_wealth", TOOL_NAMES)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = Settings(db=Path(folder.name) / "alpholio.sqlite",
                            monzo_token_file=Path(folder.name) / "monzo.json")
        prepare_storage(settings)
        payload = call_tool(settings, "project_wealth", {"sample": True, "horizon": 10},
                            lambda symbols: None)
        self.assertTrue(payload["sample"])
        self.assertGreater(Decimal(payload["start"]), Decimal("0"))
        self.assertIn("summary", payload)
        self.assertIsNotNone(payload["summary"]["base_terminal"])
        self.assertIn("isa_advantage", payload["tax_drag"])
