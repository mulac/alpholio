import json
import tempfile
import threading
import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from alpholio.backtest.engine import run
from alpholio.backtest.prices import load_fixture, price_status, refresh_prices
from alpholio.config import Settings
from alpholio.core.models import Batch, Event
from alpholio.database import connect
from alpholio.ledger import cash_flows, monthly_savings, overview
from alpholio.manual import ManualError, add_cashflow, delete_cashflow, patch_cashflow
from alpholio.mcp import TOOL_NAMES, call_tool
from alpholio.portfolio.management import sync
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage
from alpholio.transfers import detect_transfers, match_pairs

LONDON = ZoneInfo("Europe/London")
NOW = datetime(2024, 1, 2, 12, tzinfo=UTC)


def _flow(**kwargs):
    row = dict(
        id=kwargs.get("id"), provider=kwargs.get("provider", "monzo"),
        label=kwargs.get("label", "default"), external_id=kwargs.get("external_id", "x"),
        occurred_at=kwargs.get("occurred_at", NOW.isoformat()),
        amount_base=kwargs.get("amount_base"), flow_type=kwargs.get("flow_type", "transfer"),
        transfer_pair_id=kwargs.get("transfer_pair_id"),
    )
    return row


class TransferMatchTests(unittest.TestCase):
    def test_matches_opposite_amounts_across_accounts_within_two_days(self):
        pairs = match_pairs([
            _flow(id=1, provider="monzo", amount_base="-1000",
                  occurred_at=datetime(2024, 1, 2, 18, tzinfo=LONDON).isoformat()),
            _flow(id=2, provider="trading212", label="invest", flow_type="deposit",
                  amount_base="1000",
                  occurred_at=datetime(2024, 1, 4, 10, tzinfo=LONDON).isoformat()),
        ])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["amount"], "1000")
        self.assertEqual(pairs[0]["days"], 2)

    def test_rejects_same_account_and_gaps_over_two_days(self):
        same = match_pairs([
            _flow(id=1, amount_base="-50", occurred_at=NOW.isoformat()),
            _flow(id=2, amount_base="50", flow_type="deposit",
                  occurred_at=(NOW + timedelta(days=1)).isoformat()),
        ])
        self.assertEqual(same, [])
        late = match_pairs([
            _flow(id=1, provider="monzo", amount_base="-50", occurred_at=NOW.isoformat()),
            _flow(id=2, provider="trading212", label="isa", flow_type="deposit",
                  amount_base="50", occurred_at=(NOW + timedelta(days=3)).isoformat()),
        ])
        self.assertEqual(late, [])

    def test_requires_exact_gbp_amount(self):
        pairs = match_pairs([
            _flow(id=1, provider="monzo", amount_base="-50.00"),
            _flow(id=2, provider="ibkr", label="default", flow_type="deposit",
                  amount_base="50.01"),
        ])
        self.assertEqual(pairs, [])

    def test_sample_ledger_badges_monzo_to_trading212_pair(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        flows = cash_flows(db)
        pair = [row for row in flows if row["external_id"] in {
            "sample:monzo:xfer:1000", "sample:invest:xfer:1000"}]
        self.assertEqual(len(pair), 2)
        self.assertTrue(all(row["internal_transfer"] for row in pair))
        self.assertEqual(pair[0]["transfer_pair_id"], pair[1]["transfer_pair_id"])
        self.assertTrue(any(row["badge"] == "Internal transfer" for row in pair))
        bank = next(row for row in pair if row["provider"] == "monzo")
        broker = next(row for row in pair if row["provider"] == "trading212")
        self.assertTrue(bank["excluded"])
        self.assertFalse(broker["excluded"])


class ManualCashFlowTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def test_add_patch_delete_manual_row(self):
        created = add_cashflow(self.db, dict(
            date="2024-06-03", account="Manual Pension", kind="deposit",
            amount="250.00", note="Workplace top-up",
        ))
        flow = created["cash_flow"]
        self.assertEqual(flow["provider"], "manual")
        self.assertEqual(flow["label"], "Manual Pension")
        self.assertEqual(flow["flow_type"], "deposit")
        self.assertEqual(Decimal(flow["amount_base"]), Decimal("250"))
        patched = patch_cashflow(self.db, flow["id"], dict(excluded=True, note="Held out"))
        self.assertTrue(patched["cash_flow"]["excluded"])
        self.assertEqual(patched["cash_flow"]["note"], "Held out")
        deleted = delete_cashflow(self.db, flow["id"])
        self.assertEqual(deleted["deleted"], flow["id"])
        self.assertEqual(cash_flows(self.db), [])

    def test_cannot_delete_imported_rows(self):
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=(
            Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="100",
                  currency="GBP"),
        ))
        sync(self.db, mock)
        row = cash_flows(self.db)[0]
        with self.assertRaises(ManualError):
            delete_cashflow(self.db, row["id"])


class TotalsTests(unittest.TestCase):
    def test_excluded_rows_leave_overview_savings_and_backtest(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=(
            Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="1000",
                  currency="GBP"),
            Event(external_id="tx:2", kind="deposit",
                  occurred_at=datetime(2024, 6, 3, tzinfo=UTC), amount="500",
                  currency="GBP"),
        ))
        sync(db, mock)
        rows = cash_flows(db)
        second = next(row for row in rows if row["external_id"] == "tx:2")
        patch_cashflow(db, second["id"], dict(excluded=True))
        summary = overview(db)
        self.assertEqual(Decimal(summary["savings"]["deposits"]), Decimal("1000"))
        savings = monthly_savings(cash_flows(db))
        self.assertEqual(Decimal(savings["totals"]["inflows"]), Decimal("1000"))
        prices = load_fixture(("VWRL", "CASH"))
        result = run(db, prices, weights={"VWRL": Decimal(1)}, as_of=date(2026, 1, 2))
        self.assertEqual(Decimal(result.strategy["metrics"]["net_contributions"]), Decimal("1000"))


class PriceStatusTests(unittest.TestCase):
    def test_status_reports_fixture_coverage(self):
        status = price_status()
        tickers = {row["ticker"]: row for row in status["tickers"]}
        self.assertIn("VWRL.L", tickers)
        self.assertIn("VUSA.L", tickers)
        self.assertEqual(tickers["VWRL.L"]["first_date"], "2024-01-02")
        self.assertGreater(tickers["VWRL.L"]["row_count"], 0)
        self.assertEqual(status["source"], "fixture")

    def test_refresh_reports_offline_without_raising(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "prices.json"
            with patch.dict("os.environ", {"ALPHOLIO_OFFLINE": "1"}):
                result = refresh_prices(cache_path=cache)
            self.assertFalse(result["ok"])
            self.assertIn("disabled", result["error"].lower())
            self.assertFalse(cache.exists())


class PlanningSummaryTests(unittest.TestCase):
    def test_mcp_planning_summary_supports_sample(self):
        self.assertIn("planning_summary", TOOL_NAMES)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = Settings(db=Path(folder.name) / "alpholio.sqlite",
                            monzo_token_file=Path(folder.name) / "monzo.json")
        prepare_storage(settings)
        payload = call_tool(settings, "planning_summary", {"sample": True},
                            lambda symbols: load_fixture(symbols))
        self.assertTrue(payload["sample"])
        self.assertIn("isa", payload)
        self.assertIn("avg_3m", payload["pace"])
        self.assertIn("avg_6m", payload["pace"])
        self.assertIn("avg_12m", payload["pace"])
        self.assertIn("monthly_savings", payload)
        self.assertGreaterEqual(len(payload["monthly_savings"]["months"]), 24)
        self.assertEqual(payload["isa"]["allowance"], "20000")


class Wave6HttpTests(unittest.TestCase):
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

    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    def request(self, method, path, body=None, origin=False):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        headers = {}
        if origin:
            headers["Origin"] = self.origin()
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        status = response.status
        conn.close()
        return status, raw

    def test_manual_mutations_require_csrf_and_round_trip(self):
        body = dict(date="2024-06-03", account="NS&I", kind="deposit", amount="80")
        status, raw = self.request("POST", "/api/cashflows", body, origin=False)
        self.assertEqual(status, 403)
        status, raw = self.request("POST", "/api/cashflows", body, origin=True)
        self.assertEqual(status, 200)
        created = json.loads(raw)["cash_flow"]
        status, raw = self.request("PATCH", f"/api/cashflows/{created['id']}",
                                   dict(excluded=True), origin=False)
        self.assertEqual(status, 403)
        status, raw = self.request("PATCH", f"/api/cashflows/{created['id']}",
                                   dict(excluded=True), origin=True)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["cash_flow"]["excluded"])
        status, raw = self.request("DELETE", f"/api/cashflows/{created['id']}", origin=True)
        self.assertEqual(status, 200)
        status, raw = self.request("GET", "/api/cashflows")
        self.assertEqual(json.loads(raw)["cash_flows"], [])

    def test_sample_mutations_do_not_touch_real_ledger(self):
        status, raw = self.request("POST", "/api/cashflows?sample=1",
                                   dict(date="2024-06-03", account="House Fund",
                                        kind="deposit", amount="10", sample=True),
                                   origin=True)
        self.assertEqual(status, 400)
        db = connect(self.settings.db)
        self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        db.close()

    def test_detect_transfers_and_price_status_endpoints(self):
        db = connect(self.settings.db)
        monzo = Mock(provider="monzo", label="default")
        monzo.sync.return_value = Batch(account="m1", raw={"data": "{}"}, events=(
            Event(external_id="m-out", kind="bank_transaction", occurred_at=NOW,
                  amount="-1000", currency="GBP", description="Transfer to Trading 212",
                  category="transfers"),
        ))
        invest = Mock(provider="trading212", label="invest")
        invest.sync.return_value = Batch(account="i1", raw={"data": "{}"}, events=(
            Event(external_id="t-in", kind="deposit",
                  occurred_at=NOW + timedelta(days=1), amount="1000", currency="GBP",
                  description="Deposit"),
        ))
        sync(db, monzo)
        sync(db, invest)
        db.close()
        status, raw = self.request("POST", "/api/cashflows/detect-transfers", {}, origin=False)
        self.assertEqual(status, 403)
        status, raw = self.request("POST", "/api/cashflows/detect-transfers", {}, origin=True)
        self.assertEqual(status, 200)
        self.assertGreaterEqual(json.loads(raw)["pairs"], 1)
        status, raw = self.request("GET", "/api/cashflows")
        rows = json.loads(raw)["cash_flows"]
        self.assertTrue(all(row["internal_transfer"] for row in rows))
        status, raw = self.request("GET", "/api/prices/status")
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertTrue(any(item["ticker"] == "VWRL.L" for item in payload["tickers"]))
        status, raw = self.request("POST", "/api/prices/refresh", {}, origin=False)
        self.assertEqual(status, 403)
        status, raw = self.request("GET", "/api/cashflows?sample=1")
        sample_rows = json.loads(raw)["cash_flows"]
        self.assertTrue(any(row.get("internal_transfer") for row in sample_rows))
        status, raw = self.request("GET", "/")
        page = raw.decode()
        self.assertIn("+ Add cash flow", page)
        self.assertIn("Internal transfer", page)
        self.assertIn("Market data", page)
        self.assertIn("Refresh", page)

    def test_detect_transfers_helper_on_real_db(self):
        db = connect(self.settings.db)
        self.addCleanup(db.close)
        result = detect_transfers(db)
        self.assertTrue(result["ok"])
