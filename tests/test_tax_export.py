import json
import tempfile
import threading
import unittest
from datetime import date, datetime
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from alpholio.config import Settings
from alpholio.core.models import Batch, Event
from alpholio.database import connect
from alpholio.planning import uk_tax_year
from alpholio.portfolio.management import sync
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage
from alpholio.tax_export import ledger_csv, positions_csv, tax_summary

LONDON = ZoneInfo("Europe/London")


class TaxYearBoundaryExportTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def ingest(self, provider, label, events):
        mock = Mock(provider=provider, label=label)
        mock.sync.return_value = Batch(account=f"{provider}-{label}", raw={"data": "{}"}, events=events)
        sync(self.db, mock)

    def test_fifth_and_sixth_of_april_split_tax_years(self):
        self.assertEqual(uk_tax_year(date(2026, 4, 5))[2], "2025/26")
        self.assertEqual(uk_tax_year(date(2026, 4, 6))[2], "2026/27")
        self.ingest("trading212", "isa", (
            Event(external_id="d1", kind="deposit",
                  occurred_at=datetime(2026, 4, 5, 18, 0, tzinfo=LONDON),
                  amount="1500", currency="GBP", description="ISA subscription"),
            Event(external_id="d2", kind="deposit",
                  occurred_at=datetime(2026, 4, 6, 9, 0, tzinfo=LONDON),
                  amount="2500", currency="GBP", description="ISA subscription"),
        ))
        self.ingest("ibkr", "default", (
            Event(external_id="g1", kind="cash:Deposits/Withdrawals",
                  occurred_at=datetime(2026, 4, 5, 12, 0, tzinfo=LONDON),
                  amount="800", currency="GBP", description="IBKR funding"),
            Event(external_id="g2", kind="cash:Dividends",
                  occurred_at=datetime(2026, 4, 6, 12, 0, tzinfo=LONDON),
                  amount="12.50", currency="GBP", description="Dividend"),
            Event(external_id="g3", kind="sell",
                  occurred_at=datetime(2026, 4, 6, 15, 0, tzinfo=LONDON),
                  amount="400", currency="GBP", instrument="VWRL", quantity="-2",
                  description="VWRL sale"),
            Event(external_id="g4", kind="fee",
                  occurred_at=datetime(2026, 4, 6, 16, 0, tzinfo=LONDON),
                  amount="-3.20", currency="GBP", description="FX fee"),
        ))
        summary = tax_summary(self.db, as_of=date(2026, 4, 6))
        years = {item["tax_year"]: item for item in summary["years"]}
        self.assertEqual(summary["current_tax_year"], "2026/27")
        self.assertEqual(Decimal(years["2025/26"]["isa"]["contributions"]), Decimal("1500"))
        self.assertEqual(Decimal(years["2025/26"]["isa"]["remaining"]), Decimal("18500"))
        self.assertEqual(Decimal(years["2026/27"]["isa"]["contributions"]), Decimal("2500"))
        self.assertEqual(Decimal(years["2026/27"]["isa"]["remaining"]), Decimal("17500"))
        self.assertEqual(Decimal(years["2025/26"]["gia"]["inflows"]), Decimal("800"))
        self.assertEqual(Decimal(years["2026/27"]["gia"]["dividends"]), Decimal("12.50"))
        self.assertEqual(Decimal(years["2026/27"]["gia"]["disposals"]), Decimal("400"))
        self.assertEqual(years["2026/27"]["gia"]["disposal_count"], 1)
        self.assertEqual(Decimal(years["2026/27"]["gia"]["fx_fees"]), Decimal("3.20"))
        self.assertEqual(Decimal(years["2025/26"]["gia"]["contributions"]), Decimal("800"))

    def test_sample_csv_exports_include_tax_year_and_positions(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        ledger = ledger_csv(db).decode()
        self.assertIn("tax_year", ledger.splitlines()[0])
        self.assertIn("account_type", ledger.splitlines()[0])
        self.assertIn("2024/25", ledger)
        positions = positions_csv(db).decode()
        self.assertIn("ticker", positions.splitlines()[0])
        self.assertIn("VWRL", positions)
        summary = tax_summary(db, as_of=date(2026, 1, 2))
        self.assertTrue(summary["years"])
        isa_years = [item for item in summary["years"] if Decimal(item["isa"]["contributions"]) > 0]
        self.assertTrue(isa_years)


class TaxExportHttpTests(unittest.TestCase):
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

    def request(self, path):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        conn.request("GET", path)
        response = conn.getresponse()
        raw = response.read()
        headers = {key.lower(): value for key, value in response.getheaders()}
        conn.close()
        return response.status, raw, headers

    def test_export_endpoints_and_dashboard_controls(self):
        status, raw, headers = self.request("/api/export/tax-summary?sample=1")
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertTrue(payload["sample"])
        self.assertEqual(payload["allowance"], "20000")
        self.assertTrue(payload["years"])
        self.assertIn("tax_schedules", payload)
        self.assertEqual(payload["tax_schedules"]["2026/27"]["cgt_rates"]["higher"], "0.24")
        self.assertEqual(payload["tax_schedules"]["2025/26"]["dividend_rates"]["basic"], "0.0875")
        status, raw, headers = self.request("/api/export/ledger.csv?sample=1")
        self.assertEqual(status, 200)
        self.assertIn("attachment; filename=\"alpholio-ledger.csv\"",
                      headers.get("content-disposition", ""))
        self.assertIn(b"tax_year", raw)
        status, raw, headers = self.request("/api/export/positions.csv?sample=1")
        self.assertEqual(status, 200)
        self.assertIn(b"VWRL", raw)
        status, raw, _headers = self.request("/")
        page = raw.decode()
        overview = page.split('id="page-overview"', 1)[1].split('id="page-positions"', 1)[0]
        self.assertNotIn("Tax-Year Summary", overview)
        self.assertNotIn("Export CSV", overview)
        positions = page.split('id="page-positions"', 1)[1].split('id="page-ledger"', 1)[0]
        ledger = page.split('id="page-ledger"', 1)[1].split('id="page-planning"', 1)[0]
        self.assertIn("Export CSV", positions)
        self.assertIn("Tax-Year Summary", positions)
        self.assertIn("Export CSV", ledger)
        self.assertIn("Tax-Year Summary", ledger)
        js_href = page.split('<script src="', 1)[1].split('"', 1)[0]
        status, raw, _headers = self.request(js_href)
        self.assertEqual(status, 200)
        self.assertIn("Updating comparison", raw.decode())
        self.assertNotIn(
            'status.textContent = "Preview the sample portfolio or import funding, then compare strategies.";\n  loadPresets',
            page,
        )
