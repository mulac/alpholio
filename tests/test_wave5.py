import csv
import hashlib
import io
import json
import tempfile
import threading
import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock

from alpholio.backtest.engine import compare_strategies, run
from alpholio.backtest.metrics import deflate_amount, parse_cpi, real_xirr, xirr
from alpholio.backtest.prices import load_fixture
from alpholio.config import Settings
from alpholio.core.models import Batch, Event
from alpholio.csv_import import import_csv, preview_csv
from alpholio.database import connect
from alpholio.export import cashflows_csv, formula_safe
from alpholio.ledger import monthly_savings, overview
from alpholio.portfolio.management import sync
from alpholio.presets import delete_preset, list_presets, save_preset
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage
from test_csv_import import MONZO, T212

NOW = datetime(2024, 1, 2, 12, tzinfo=UTC)


class PreviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "alpholio.sqlite"

    def test_preview_counts_new_and_duplicate_rows_without_writing(self):
        first = preview_csv(self.db, None, T212)
        self.assertEqual(first["detected_provider"], "trading212")
        self.assertEqual(first["total_parsed_rows"], 5)
        self.assertEqual(first["new_rows"], 5)
        self.assertEqual(first["duplicate_rows"], 0)
        self.assertEqual(first["min_date"], "2024-01-10")
        self.assertEqual(first["max_date"], "2024-06-01")
        self.assertEqual(len(first["preview"]), 5)
        self.assertFalse(self.db.exists())
        import_csv(self.db, "trading212", T212)
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        again = preview_csv(self.db, "trading212", T212)
        after = hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(again["new_rows"], 0)
        self.assertEqual(again["duplicate_rows"], 5)
        self.assertTrue(all(row["duplicate"] for row in again["preview"]))
        db = connect(self.db)
        self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 5)
        db.close()

    def test_preview_detects_monzo_and_summarises_gbp_net(self):
        summary = preview_csv(self.db, None, MONZO)
        self.assertEqual(summary["provider"], "monzo")
        self.assertEqual(summary["new_rows"], 4)
        self.assertEqual(summary["net"]["currency"], "GBP")
        self.assertEqual(Decimal(summary["net"]["inflow"]), Decimal("2850"))
        self.assertEqual(Decimal(summary["net"]["outflow"]), Decimal("653.40"))
        self.assertEqual(Decimal(summary["net"]["net"]), Decimal("2196.60"))
        self.assertFalse(self.db.exists())


class PresetStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def test_crud_round_trip(self):
        saved = save_preset(self.db, dict(name="All-World 100%", weights="VWRL:1",
                                          benchmark="VWRL", rebalance="on_flow", cost_bps=0))
        self.assertEqual(saved["name"], "All-World 100%")
        listed = list_presets(self.db)
        self.assertEqual(len(listed), 1)
        updated = save_preset(self.db, dict(name="All-World 100%", weights="VWRL:0.7,VUSA:0.3"))
        self.assertEqual(updated["id"], saved["id"])
        self.assertEqual(updated["weights"], "VWRL:0.7,VUSA:0.3")
        delete_preset(self.db, saved["id"])
        self.assertEqual(list_presets(self.db), [])


class ExportTests(unittest.TestCase):
    def test_formula_injection_is_escaped_but_numbers_stay_numeric(self):
        self.assertEqual(formula_safe("=CMD()"), "'=CMD()")
        self.assertEqual(formula_safe("+SUM(A1)"), "'+SUM(A1)")
        self.assertEqual(formula_safe("@IMPORT"), "'@IMPORT")
        self.assertEqual(formula_safe("-12.50"), "-12.50")
        self.assertEqual(formula_safe("VWRL"), "VWRL")

    def test_cashflow_csv_is_rfc4180_and_formula_safe(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=(
            Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="100",
                  currency="GBP", description='=HYPERLINK("http://example")'),
        ))
        sync(db, mock)
        payload = cashflows_csv(db).decode()
        self.assertIn("\r\n", payload)
        rows = list(csv.reader(io.StringIO(payload)))
        self.assertEqual(rows[0][0], "occurred_at")
        description = rows[1][rows[0].index("description")]
        self.assertTrue(description.startswith("'="))
        self.assertEqual(rows[1][rows[0].index("amount")], "100")


class SavingsAndRealTests(unittest.TestCase):
    def test_monthly_savings_summary_from_sample_ledger(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        summary = overview(db)
        monthly = summary["monthly_savings"]
        self.assertEqual(monthly["currency"], "GBP")
        self.assertGreaterEqual(len(monthly["months"]), 24)
        first = next(iter(monthly["months"].values()))
        self.assertIn("savings_rate", first)
        self.assertIn("isa", first["accounts"])
        self.assertIn("gia", first["accounts"])
        self.assertIn("cash", first["accounts"])
        self.assertIsNotNone(monthly["totals"]["savings_rate"])
        self.assertGreater(Decimal(monthly["totals"]["inflows"]), Decimal(0))
        rebuilt = monthly_savings([])
        self.assertEqual(rebuilt["months"], {})
        self.assertIsNone(rebuilt["totals"]["savings_rate"])

    def test_real_xirr_is_below_nominal_when_cpi_is_positive(self):
        flows = [(date(2024, 1, 1), Decimal("-100")), (date(2025, 1, 1), Decimal("110"))]
        nominal = xirr(flows)
        real = real_xirr(flows, Decimal("0.025"))
        self.assertIsNotNone(nominal)
        self.assertIsNotNone(real)
        self.assertLess(real, nominal)
        deflated = deflate_amount(Decimal("110"), date(2024, 1, 1), date(2025, 1, 1), Decimal("0.025"))
        years = Decimal(366) / Decimal(365)
        expected = Decimal("110") / (Decimal("1.025") ** years)
        self.assertEqual(deflated, expected)
        self.assertEqual(parse_cpi("2.5"), Decimal("0.025"))

    def test_backtest_and_compare_include_real_metrics(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=(
            Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="1000", currency="GBP"),
        ))
        sync(db, mock)
        prices = load_fixture()
        result = run(db, prices, weights={"VWRL": Decimal(1)}, as_of=date(2026, 1, 2),
                     real=True, cpi="0.025").as_dict()
        self.assertTrue(result["real"])
        self.assertEqual(result["cpi"], "0.025")
        self.assertIsNotNone(result["strategy"]["metrics"]["real_xirr"])
        self.assertLess(Decimal(result["strategy"]["metrics"]["real_xirr"]),
                        Decimal(result["strategy"]["metrics"]["xirr"]))
        self.assertIn("real_nav", result["series"][0])
        compared = compare_strategies(db, prices, as_of=date(2026, 1, 2), real=True, cpi="2.5")
        self.assertEqual(compared["cpi"], "0.025")
        self.assertIsNotNone(compared["strategies"][0]["metrics"]["real_xirr"])
        self.assertIn("real_values", compared["overlay"][0])


class Wave5HttpTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")
        prepare_storage(self.settings)
        db = connect(self.settings.db)
        db.execute("INSERT INTO accounts(provider,label,external_id) VALUES('trading212','marker','real')")
        db.commit()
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

    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    def request(self, method, path, body=None, origin=False, extra=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        headers = dict(extra or {})
        if origin:
            headers["Origin"] = self.origin()
        payload = None
        if body is not None:
            payload = json.dumps(body).encode() if not isinstance(body, (bytes, bytearray)) else body
            headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        headers_out = {key.lower(): value for key, value in response.getheaders()}
        status = response.status
        conn.close()
        return status, raw, headers_out

    def test_preview_is_csrf_checked_and_does_not_write(self):
        before = hashlib.sha256(self.settings.db.read_bytes()).hexdigest()
        status, raw, _ = self.request("POST", "/api/import/csv/preview",
                                      dict(csv=T212), origin=False)
        self.assertEqual(status, 403)
        status, raw, _ = self.request("POST", "/api/import/csv/preview",
                                      dict(csv=T212), origin=True)
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["detected_provider"], "trading212")
        self.assertEqual(body["new_rows"], 5)
        self.assertEqual(body["duplicate_rows"], 0)
        self.assertEqual(len(body["preview"]), 5)
        after = hashlib.sha256(self.settings.db.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        db = connect(self.settings.db)
        self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        db.close()

    def test_presets_crud_and_sample_isolation(self):
        status, raw, _ = self.request("POST", "/api/presets",
                                      dict(name="US Tilt 70/30", weights="VUSA:0.7,VWRL:0.3"))
        self.assertEqual(status, 403)
        status, raw, _ = self.request("POST", "/api/presets",
                                      dict(name="US Tilt 70/30", weights="VUSA:0.7,VWRL:0.3"),
                                      origin=True)
        self.assertEqual(status, 200)
        saved = json.loads(raw)["preset"]
        status, raw, _ = self.request("GET", "/api/presets")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["presets"][0]["name"], "US Tilt 70/30")
        before = hashlib.sha256(self.settings.db.read_bytes()).hexdigest()
        status, raw, _ = self.request("GET", "/api/presets?sample=1")
        self.assertEqual(status, 200)
        sample = json.loads(raw)
        self.assertTrue(sample["sample"])
        self.assertEqual(sample["presets"], [])
        status, raw, _ = self.request("POST", "/api/presets?sample=1",
                                      dict(name="Nope", weights="VWRL:1", sample=True),
                                      origin=True)
        self.assertEqual(status, 400)
        after = hashlib.sha256(self.settings.db.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        status, raw, _ = self.request("DELETE", f"/api/presets/{saved['id']}", origin=True)
        self.assertEqual(status, 200)
        status, raw, _ = self.request("GET", "/api/presets")
        self.assertEqual(json.loads(raw)["presets"], [])

    def test_exports_and_overview_sample_fields(self):
        status, raw, headers = self.request("GET", "/api/export/cashflows.csv?sample=1")
        self.assertEqual(status, 200)
        self.assertIn("attachment; filename=\"alpholio-cashflows.csv\"",
                      headers.get("content-disposition", ""))
        self.assertIn("text/csv", headers.get("content-type", ""))
        self.assertIn(b"occurred_at", raw)
        status, raw, headers = self.request(
            "GET", "/api/export/backtest.json?sample=1&weights=VWRL:1&real=1&cpi=0.025")
        self.assertEqual(status, 200)
        self.assertIn("attachment; filename=\"alpholio-backtest.json\"",
                      headers.get("content-disposition", ""))
        exported = json.loads(raw)
        self.assertTrue(exported["sample"])
        self.assertIn("real_xirr", exported["strategy"]["metrics"])
        status, raw, _ = self.request("GET", "/api/overview?sample=1")
        overview_body = json.loads(raw)
        self.assertIn("monthly_savings", overview_body)
        self.assertGreaterEqual(len(overview_body["monthly_savings"]["months"]), 24)
        status, raw, _ = self.request("GET", "/")
        page = raw.decode()
        self.assertIn("Confirm Import", page)
        self.assertIn("Export CSV", page)
        self.assertIn("Export JSON", page)
        self.assertIn("Real terms (inflation-adjusted)", page)
        self.assertIn("theme-toggle", page)
        js_href = page.split('<script src="', 1)[1].split('"', 1)[0]
        self.assertTrue(js_href.startswith("/static/dashboard.") and js_href.endswith(".js"))
        status, raw, _ = self.request("GET", js_href)
        self.assertEqual(status, 200)
        self.assertIn("alpholio-theme", raw.decode())
