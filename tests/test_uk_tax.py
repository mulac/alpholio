import json
import tempfile
import threading
import unittest
from datetime import date
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path

from alpholio.config import Settings
from alpholio.mcp import call_tool
from alpholio.projection import isa_vs_gia, projection_summary
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage
from alpholio.uk_tax import (
    CGT_ANNUAL_EXEMPT,
    DIVIDEND_ALLOWANCE,
    ISA_ALLOWANCE,
    cgt_rate,
    dividend_rate,
    parse_tax_band,
    serialise_schedule,
    serialise_schedules,
)


class HmrcScheduleTests(unittest.TestCase):
    def test_2026_27_allowances_and_rates(self):
        self.assertEqual(ISA_ALLOWANCE, Decimal("20000"))
        self.assertEqual(CGT_ANNUAL_EXEMPT, Decimal("3000"))
        self.assertEqual(DIVIDEND_ALLOWANCE, Decimal("500"))
        self.assertEqual(cgt_rate("basic", tax_year="2026/27"), Decimal("0.18"))
        self.assertEqual(cgt_rate("higher", tax_year="2026/27"), Decimal("0.24"))
        self.assertEqual(cgt_rate("additional", tax_year="2026/27"), Decimal("0.24"))
        self.assertEqual(dividend_rate("basic", tax_year="2026/27"), Decimal("0.1075"))
        self.assertEqual(dividend_rate("higher", tax_year="2026/27"), Decimal("0.3575"))
        self.assertEqual(dividend_rate("additional", tax_year="2026/27"), Decimal("0.3935"))

    def test_2024_25_cgt_changes_on_30_october(self):
        self.assertEqual(
            cgt_rate("basic", tax_year="2024/25", on=date(2024, 10, 29)),
            Decimal("0.10"),
        )
        self.assertEqual(
            cgt_rate("higher", tax_year="2024/25", on=date(2024, 10, 29)),
            Decimal("0.20"),
        )
        self.assertEqual(
            cgt_rate("basic", tax_year="2024/25", on=date(2024, 10, 30)),
            Decimal("0.18"),
        )
        self.assertEqual(
            cgt_rate("higher", tax_year="2024/25", on=date(2024, 10, 30)),
            Decimal("0.24"),
        )
        schedule = serialise_schedule("2024/25")
        self.assertEqual(len(schedule["cgt_rate_periods"]), 2)
        self.assertEqual(schedule["cgt_rate_periods"][0]["basic"], "0.1")
        self.assertEqual(schedule["cgt_rate_periods"][1]["higher"], "0.24")
        self.assertEqual(schedule["dividend_rates"]["basic"], "0.0875")

    def test_2025_26_keeps_prior_dividend_rates(self):
        self.assertEqual(cgt_rate("basic", tax_year="2025/26"), Decimal("0.18"))
        self.assertEqual(cgt_rate("higher", tax_year="2025/26"), Decimal("0.24"))
        self.assertEqual(dividend_rate("basic", tax_year="2025/26"), Decimal("0.0875"))
        self.assertEqual(dividend_rate("higher", tax_year="2025/26"), Decimal("0.3375"))
        self.assertEqual(dividend_rate("additional", tax_year="2025/26"), Decimal("0.3935"))

    def test_tax_band_parser_defaults_to_higher(self):
        self.assertEqual(parse_tax_band(None), "higher")
        self.assertEqual(parse_tax_band("Basic"), "basic")
        with self.assertRaises(ValueError):
            parse_tax_band("starter")

    def test_serialised_schedules_cover_three_tax_years(self):
        payload = serialise_schedules()
        self.assertEqual(set(payload), {"2024/25", "2025/26", "2026/27"})
        self.assertEqual(payload["2026/27"]["isa_allowance"], "20000")
        self.assertEqual(payload["2026/27"]["dividend_rates"]["basic"], "0.1075")
        self.assertTrue(payload["2026/27"]["verified"])


class TaxBandProjectionTests(unittest.TestCase):
    def test_basic_rate_cgt_is_lower_than_higher_rate(self):
        higher = isa_vs_gia(start=20000, monthly=1000, annual_rate="0.05", years=20,
                            tax_band="higher")
        basic = isa_vs_gia(start=20000, monthly=1000, annual_rate="0.05", years=20,
                           tax_band="basic")
        additional = isa_vs_gia(start=20000, monthly=1000, annual_rate="0.05", years=20,
                                tax_band="additional")
        self.assertEqual(higher["cgt_rate"], "0.24")
        self.assertEqual(basic["cgt_rate"], "0.18")
        self.assertEqual(additional["cgt_rate"], "0.24")
        self.assertEqual(basic["tax_band"], "basic")
        self.assertGreater(Decimal(basic["all_gia_terminal"]), Decimal(higher["all_gia_terminal"]))
        self.assertLess(Decimal(basic["gia_path_tax"]), Decimal(higher["gia_path_tax"]))
        self.assertEqual(Decimal(additional["gia_path_tax"]), Decimal(higher["gia_path_tax"]))
        self.assertIn("18%", basic["assumption"])
        self.assertIn("24%", higher["assumption"])

    def test_projection_summary_defaults_to_higher_band(self):
        payload = projection_summary(start=10000, monthly=500, horizon=10, target=100000)
        self.assertEqual(payload["tax_band"], "higher")
        self.assertEqual(payload["tax_drag"]["cgt_rate"], "0.24")
        self.assertEqual(payload["tax_drag"]["tax_year"], "2026/27")
        basic = projection_summary(start=10000, monthly=500, horizon=10, target=100000,
                                   tax_band="basic")
        self.assertEqual(basic["tax_band"], "basic")
        self.assertEqual(basic["tax_drag"]["cgt_rate"], "0.18")
        self.assertGreater(Decimal(basic["tax_drag"]["isa_advantage"]), Decimal("0"))


class TaxBandHttpTests(unittest.TestCase):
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

    def get(self, path):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        conn.request("GET", path)
        response = conn.getresponse()
        body = json.loads(response.read())
        status = response.status
        conn.close()
        return status, body

    def test_projection_and_tax_summary_expose_band_and_schedules(self):
        status, body = self.get("/api/projection?start=10000&monthly=400&horizon=10&tax_band=basic")
        self.assertEqual(status, 200)
        self.assertEqual(body["tax_band"], "basic")
        self.assertEqual(body["tax_drag"]["cgt_rate"], "0.18")
        status, higher = self.get("/api/projection?start=10000&monthly=400&horizon=10")
        self.assertEqual(status, 200)
        self.assertEqual(higher["tax_band"], "higher")
        self.assertEqual(higher["tax_drag"]["cgt_rate"], "0.24")
        status, summary = self.get("/api/export/tax-summary?sample=1")
        self.assertEqual(status, 200)
        self.assertIn("2024/25", summary["tax_schedules"])
        self.assertIn("2025/26", summary["tax_schedules"])
        self.assertIn("2026/27", summary["tax_schedules"])
        self.assertEqual(summary["tax_schedules"]["2026/27"]["cgt_rates"]["basic"], "0.18")
        self.assertEqual(summary["tax_schedules"]["2026/27"]["dividend_rates"]["higher"], "0.3575")
        self.assertEqual(summary["tax_schedules"]["2024/25"]["cgt_rate_periods"][0]["basic"], "0.1")
        years = {item["tax_year"]: item for item in summary["years"]}
        if "2024/25" in years:
            self.assertEqual(years["2024/25"]["tax_schedule"]["cgt_rate_periods"][0]["higher"], "0.2")

    def test_invalid_tax_band_is_rejected(self):
        status, body = self.get("/api/projection?start=1000&monthly=100&horizon=10&tax_band=starter")
        self.assertEqual(status, 400)
        self.assertIn("tax band", body["error"].lower())

    def test_mcp_project_wealth_honours_tax_band(self):
        payload = call_tool(self.settings, "project_wealth",
                            {"sample": True, "horizon": 10, "tax_band": "basic"},
                            lambda symbols: None)
        self.assertEqual(payload["tax_band"], "basic")
        self.assertEqual(payload["tax_drag"]["cgt_rate"], "0.18")
        self.assertEqual(payload["summary"]["tax_band"], "basic")
