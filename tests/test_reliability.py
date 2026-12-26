import json
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch

from alpholio.backtest.engine import compare_strategies, run
from alpholio.backtest.prices import load_fixture
from alpholio.config import Settings
from alpholio.connection_actions import public_connections, test_ibkr
from alpholio.connections import (
    ConnectionError,
    load_saved,
    save_provider,
    with_saved_credentials,
)
from alpholio.core.models import Batch, Event, Position, Snapshot
from alpholio.custodians.ibkr import FlexError, download, inspect_statement
from alpholio.database import connect
from alpholio.ledger import account_bucket, current_positions, overview
from alpholio.mcp import call_tool
from alpholio.planning import isa_allowance
from alpholio.portfolio.management import sync, sync_error_text
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage
from test_ibkr import REPORT

NOW = datetime(2025, 6, 2, 12, tzinfo=UTC)
FLEX_TOKEN = "flex-token-secret-9999"
FLEX_QUERY = "123456"
FLEX_OK = (
    b"<FlexStatementResponse><Status>Success</Status>"
    b"<ReferenceCode>REF1</ReferenceCode></FlexStatementResponse>"
)
ISA_KEY = "isa-key-ABCD"
ISA_SECRET = "isa-secret-WXYZ"


class ConnectionsFileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")

    def test_kubernetes_group_mode_is_tightened(self):
        save_provider(self.settings, "isa", dict(api_key=ISA_KEY, secret_key=ISA_SECRET))
        path = self.root / "connections.json"
        path.chmod(0o660)
        saved = load_saved(self.settings)
        self.assertEqual(saved["isa"]["trading212_isa_api_key"], ISA_KEY)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_chmod_failure_still_refuses(self):
        path = self.root / "connections.json"
        path.write_text("{}")
        path.chmod(0o660)
        with patch("alpholio.connections.os.chmod", side_effect=OSError("denied")):
            with self.assertRaises(ConnectionError):
                load_saved(self.settings)

    def test_numeric_query_id_is_required(self):
        with self.assertRaises(ConnectionError) as ctx:
            save_provider(self.settings, "ibkr",
                          dict(flex_token=FLEX_TOKEN, flex_query_id="abc-12"))
        self.assertIn("numeric", str(ctx.exception).lower())
        save_provider(self.settings, "ibkr",
                      dict(flex_token=FLEX_TOKEN, flex_query_id=FLEX_QUERY))
        self.assertEqual(load_saved(self.settings)["ibkr"]["ibkr_flex_query_id"], FLEX_QUERY)


class EnvLockedTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json",
                                 alpholio_host="127.0.0.1", alpholio_port=8080)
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

    def request(self, method, path, body=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Origin": f"http://127.0.0.1:{self.port}"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, json.loads(raw)

    def test_saved_credentials_are_not_reported_as_environment(self):
        status, body = self.request("POST", "/api/connections/isa",
                                    dict(api_key=ISA_KEY, secret_key=ISA_SECRET))
        self.assertEqual(status, 200)
        self.assertEqual(body["providers"]["isa"]["source"], "saved")
        self.assertFalse(body["providers"]["isa"]["env_locked"])
        status, body = self.request("DELETE", "/api/connections/isa")
        self.assertEqual(status, 200)
        self.assertFalse(body["providers"]["isa"]["configured"])
        self.assertIsNone(body["providers"]["isa"]["source"])

    def test_merged_settings_would_have_looked_like_env(self):
        save_provider(self.settings, "isa", dict(api_key=ISA_KEY, secret_key=ISA_SECRET))
        merged = with_saved_credentials(self.settings)
        public = public_connections(merged, origin="http://127.0.0.1")
        # Serve keeps the original Settings object so this merge is not applied
        # to the long-lived process configuration.
        live = public_connections(self.settings, origin="http://127.0.0.1")
        self.assertEqual(live["providers"]["isa"]["source"], "saved")
        self.assertFalse(live["providers"]["isa"]["env_locked"])
        self.assertEqual(public["providers"]["isa"]["source"], "env")

    def test_non_numeric_query_id_is_http_400(self):
        status, body = self.request("POST", "/api/connections/ibkr",
                                    dict(flex_token=FLEX_TOKEN, flex_query_id="Q-99"))
        self.assertEqual(status, 400)
        self.assertIn("numeric", body["error"].lower())
        self.assertNotIn(FLEX_TOKEN, json.dumps(body))


class IbkrValidationTests(unittest.TestCase):
    def test_inspect_lists_missing_sections(self):
        broken = REPORT.replace(b"<AccountInformation currency=\"GBP\"/>", b"")
        report = inspect_statement(broken)
        self.assertFalse(report["ok"])
        self.assertIn("Account Information", report["missing"])
        self.assertIn("Account Information", report["error"])

    def test_one_day_period_warns(self):
        short = REPORT.replace(b'fromDate="20250101"', b'fromDate="20250131"')
        report = inspect_statement(short)
        self.assertTrue(report["ok"])
        self.assertTrue(any("Last 365 Calendar Days" in item for item in report["warnings"]))

    def test_flex_error_keeps_code_and_message_without_token(self):
        with patch("alpholio.custodians.ibkr.request") as request:
            request.return_value = (
                b"<FlexStatementResponse><ErrorCode>1015</ErrorCode>"
                b"<ErrorMessage>Token is invalid.</ErrorMessage></FlexStatementResponse>"
            )
            with self.assertRaises(FlexError) as ctx:
                download(FLEX_TOKEN, FLEX_QUERY)
        message = str(ctx.exception)
        self.assertIn("1015", message)
        self.assertIn("Token is invalid.", message)
        self.assertIn("Check Flex token", message)
        self.assertNotIn(FLEX_TOKEN, message)

    def test_connection_test_validates_statement(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = Settings(db=Path(folder.name) / "alpholio.sqlite",
                            monzo_token_file=Path(folder.name) / "monzo.json")
        save_provider(settings, "ibkr", dict(flex_token=FLEX_TOKEN, flex_query_id=FLEX_QUERY))
        missing = REPORT.replace(b"AccountInformation", b"MissingInfo")

        def flex(token, query):
            return FLEX_OK if query == FLEX_QUERY else missing

        with self.assertRaises(ConnectionError) as ctx:
            test_ibkr(settings, transport=flex)
        self.assertIn("Account Information", str(ctx.exception))
        self.assertNotIn(FLEX_TOKEN, str(ctx.exception))


class LedgerMathTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def ingest(self, provider, label, events, snapshot=None, account="1"):
        mock = Mock(provider=provider, label=label)
        mock.sync.return_value = Batch(account=account, raw={"data": "{}"}, events=events,
                                       snapshot=snapshot)
        sync(self.db, mock)

    def test_isa_label_buckets_regardless_of_provider(self):
        self.assertEqual(account_bucket("ibkr", "isa"), "isa")
        self.assertEqual(account_bucket("manual", "isa"), "isa")
        self.assertEqual(account_bucket("trading212", "isa"), "isa")
        self.ingest("ibkr", "isa", (
            Event(external_id="d1", kind="cash:Deposits/Withdrawals", occurred_at=NOW,
                  amount="1200", currency="GBP"),
        ), account="U-ISA")
        isa = isa_allowance(self.db, as_of=NOW.date())
        self.assertEqual(Decimal(isa["contributed"]), Decimal("1200"))
        summary = overview(self.db)
        self.assertEqual(Decimal(summary["monthly_savings"]["totals"]["accounts"]["isa"]["net"]),
                         Decimal("1200"))

    def test_foreign_positions_are_not_labelled_gbp(self):
        snapshot = Snapshot(
            observed_at=NOW, currency="USD", total=Decimal("100"), cash=Decimal("10"),
            investments=Decimal("90"),
            positions=(Position(instrument="AAPL", quantity=Decimal("1"),
                                value=Decimal("90"), cost=Decimal("80"), currency="USD"),),
        )
        self.ingest("ibkr", "usd", (), snapshot=snapshot, account="U-USD")
        held = current_positions(self.db)
        self.assertEqual(held["positions"][0]["currency"], "USD")
        self.assertIsNone(held["positions"][0]["value_gbp"])
        self.assertTrue(held["positions"][0]["unconverted"])
        self.assertEqual(held["total_value_gbp"], "0")
        self.assertGreaterEqual(held["unconverted_count"], 1)

    def test_interest_is_separated_from_net_contributions(self):
        self.ingest("trading212", "isa", (
            Event(external_id="d1", kind="deposit", occurred_at=NOW, amount="100", currency="GBP"),
            Event(external_id="i1", kind="interest", occurred_at=NOW, amount="9.48", currency="GBP"),
        ))
        summary = overview(self.db)
        self.assertEqual(Decimal(summary["savings"]["net_contributions_gbp"]), Decimal("100"))
        self.assertEqual(Decimal(summary["savings"]["interest_gbp"]), Decimal("9.48"))
        monthly = summary["monthly_savings"]["totals"]
        self.assertEqual(Decimal(monthly["net_contributions"]), Decimal("100"))
        self.assertEqual(Decimal(monthly["interest"]), Decimal("9.48"))
        self.assertEqual(summary["savings"]["savings_rate_kind"], "retention")
        self.assertIn("no income feed", summary["savings"]["savings_rate_label"].lower())

    def test_sync_error_keeps_message(self):
        mock = Mock(provider="ibkr", label="default")
        mock.sync.side_effect = FlexError("Include Account Information with base currency")
        with self.assertRaises(FlexError):
            sync(self.db, mock)
        stored = self.db.execute("SELECT error_type FROM sync_runs").fetchone()[0]
        self.assertIn("FlexError", stored)
        self.assertIn("Account Information", stored)
        self.assertNotIn(FLEX_TOKEN, stored)
        redacted = sync_error_text(FlexError("Flex failed for ?t=secret-token-value&q=1"))
        self.assertNotIn("secret-token-value", redacted)
        self.assertIn("[redacted]", redacted)


class BacktestFilterTests(unittest.TestCase):
    def test_provider_filter_changes_contributions(self):
        from alpholio.sample import build_sample_db
        db = build_sample_db()
        self.addCleanup(db.close)
        prices = load_fixture()
        combined = run(db, prices, weights={"VWRL": 1}, as_of=NOW.date(), price_source="fixture")
        isa = run(db, prices, weights={"VWRL": 1}, as_of=NOW.date(), price_source="fixture",
                  provider="trading212", account="isa")
        self.assertGreater(Decimal(combined.strategy["metrics"]["net_contributions"]),
                           Decimal(isa.strategy["metrics"]["net_contributions"]))
        compared = compare_strategies(db, prices, as_of=NOW.date(), price_source="fixture",
                                      provider="ibkr")
        self.assertEqual(compared["provider"], "ibkr")
        self.assertIn("requested_as_of", compared)
        self.assertIn("effective_as_of", compared)
        self.assertIn("price_source", compared)

    def test_http_and_mcp_compare_include_price_metadata(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = Settings(db=Path(folder.name) / "alpholio.sqlite",
                            monzo_token_file=Path(folder.name) / "monzo.json")
        prepare_storage(settings)
        status = Status(settings)
        from http.server import ThreadingHTTPServer
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(status))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(2)))
        conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=8)
        conn.request("GET", "/api/backtest?sample=1&weights=VWRL:1&provider=trading212&account=isa")
        response = conn.getresponse()
        body = json.loads(response.read())
        self.assertEqual(response.status, 200)
        self.assertEqual(body["provider"], "trading212")
        self.assertEqual(body["account"], "isa")
        conn.close()
        payload = call_tool(settings, "compare_strategies",
                            {"sample": True, "as_of": "2026-12-26"},
                            lambda symbols: (load_fixture(symbols), "fixture"))
        self.assertEqual(payload["price_source"], "fixture")
        self.assertEqual(payload["requested_as_of"], "2026-12-26")
        self.assertEqual(payload["effective_as_of"], "2026-01-02")
        self.assertTrue(payload["warnings"])
        self.assertTrue(any("fixture" in item.lower() or "2026-01-02" in item
                            for item in payload["warnings"]))


class DashboardMarkupTests(unittest.TestCase):
    def test_dashboard_has_calm_pages_and_ibkr_checklist(self):
        from alpholio.dashboard import PAGE
        for token in ("#overview", "#positions", "#ledger", "#planning", "#connections",
                      "Last 365 Calendar Days", "Account Information",
                      "Net Asset Value (NAV) in Base", "inputmode='numeric'",
                      "Compare Strategies", "Import CSV", "Year-by-year",
                      "Real-GBP goal simulator", "Economic Currency Exposure",
                      "UK Tax Band"):
            self.assertIn(token, PAGE)
        self.assertNotIn(FLEX_TOKEN, PAGE)
