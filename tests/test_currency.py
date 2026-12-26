import json
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock

from alpholio.concentration import concentration_metrics
from alpholio.config import Settings
from alpholio.core.models import Batch, Position, Snapshot
from alpholio.currency import classify_holding, economic_currency_exposure
from alpholio.database import connect
from alpholio.ledger import current_positions
from alpholio.mcp import TOOL_NAMES, call_tool
from alpholio.portfolio.management import sync
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage

NOW = datetime(2026, 1, 2, 16, 30, tzinfo=UTC)


class EconomicCurrencyClassifierTests(unittest.TestCase):
    def test_us_equities_and_us_equity_etfs_are_usd(self):
        for ticker in ("TSLA_US_EQ", "MSTR_US_EQ", "TSLA", "MSTR", "SPY", "QQQ",
                       "VUSA", "VUAG", "VUSA.L", "VUAG.L"):
            classified = classify_holding(ticker, "GBP")
            self.assertEqual(classified["currency"], "USD", ticker)
            self.assertEqual(classified["basis"], "economic", ticker)
            self.assertEqual(classified["label"], "USD", ticker)

    def test_uk_cash_gilts_and_overnight_cash_are_gbp(self):
        cash = classify_holding("CASH", "GBP", kind="cash")
        self.assertEqual(cash["currency"], "GBP")
        self.assertEqual(cash["basis"], "economic")
        for ticker in ("IGLT", "IGLT.L", "CSH2", "CSH2.L"):
            classified = classify_holding(ticker, "GBP")
            self.assertEqual(classified["currency"], "GBP", ticker)
            self.assertEqual(classified["basis"], "economic", ticker)

    def test_global_equity_etfs_are_multi_currency(self):
        for ticker in ("VWRL", "VWRP", "VWRP.L", "VHVG", "VAGP"):
            classified = classify_holding(ticker, "GBP")
            self.assertEqual(classified["currency"], "GLOBAL", ticker)
            self.assertEqual(classified["label"], "Global (Multi-currency)", ticker)
            self.assertEqual(classified["basis"], "economic", ticker)

    def test_physical_gold_is_usd_priced(self):
        for ticker in ("SGLN", "SGLN.L"):
            classified = classify_holding(ticker, "GBP")
            self.assertEqual(classified["currency"], "GOLD", ticker)
            self.assertEqual(classified["label"], "Gold (USD-priced)", ticker)
            self.assertEqual(classified["basis"], "economic", ticker)

    def test_unknown_tickers_fall_back_to_recorded_currency(self):
        classified = classify_holding("MYSTERY", "GBP")
        self.assertEqual(classified["currency"], "GBP")
        self.assertEqual(classified["basis"], "recorded")
        self.assertEqual(classified["reason"], "unrecognized")
        usd = classify_holding("UNKNOWN", "USD")
        self.assertEqual(usd["currency"], "USD")
        self.assertEqual(usd["basis"], "recorded")


class EconomicCurrencyExposureTests(unittest.TestCase):
    def test_trading212_us_shares_are_usd_despite_gbp_wallet(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        broker = Mock(provider="trading212", label="invest")
        broker.sync.return_value = Batch(
            account="invest-1", raw={"data": "{}"},
            snapshot=Snapshot(
                observed_at=NOW, currency="GBP", total=Decimal("10000"),
                cash=Decimal("160"), investments=Decimal("9840"),
                positions=(
                    Position(instrument="TSLA_US_EQ", quantity=Decimal("10"),
                             value=Decimal("6000"), cost=Decimal("5000"), currency="GBP"),
                    Position(instrument="MSTR_US_EQ", quantity=Decimal("4"),
                             value=Decimal("3840"), cost=Decimal("3000"), currency="GBP"),
                ),
            ),
        )
        sync(db, broker)
        held = current_positions(db)
        settlement = {row["currency"]: row for row in held["settlement_currency_exposure"]}
        economic = {row["currency"]: row for row in held["economic_currency_exposure"]}
        self.assertEqual(set(settlement), {"GBP"})
        self.assertEqual(settlement["GBP"]["weight_pct"], "100")
        self.assertEqual(held["currency_exposure"], held["settlement_currency_exposure"])
        self.assertIn("USD", economic)
        self.assertIn("GBP", economic)
        self.assertGreater(Decimal(economic["USD"]["weight_pct"]), Decimal("98"))
        self.assertLess(Decimal(economic["GBP"]["weight_pct"]), Decimal("2"))
        self.assertEqual(economic["USD"]["basis"], "economic")
        tsla = next(item for item in held["positions"] if item["ticker"] == "TSLA_US_EQ")
        self.assertEqual(tsla["economic_currency"], "USD")
        self.assertEqual(tsla["currency"], "GBP")

    def test_mixed_uk_book_classifies_global_gold_gilts_and_cash(self):
        held = dict(
            total_value_gbp="1000",
            cash_gbp="100",
            accounts=[dict(currency="GBP", cash="100", cash_gbp="100")],
            positions=[
                dict(ticker="VWRP.L", currency="GBP", value="400", value_gbp="400"),
                dict(ticker="IGLT.L", currency="GBP", value="200", value_gbp="200"),
                dict(ticker="SGLN.L", currency="GBP", value="150", value_gbp="150"),
                dict(ticker="VUAG.L", currency="GBP", value="150", value_gbp="150"),
            ],
        )
        economic = {row["currency"]: row for row in economic_currency_exposure(held)}
        self.assertEqual(Decimal(economic["GLOBAL"]["gbp"]), Decimal("400"))
        self.assertEqual(Decimal(economic["GBP"]["gbp"]), Decimal("300"))
        self.assertEqual(Decimal(economic["GOLD"]["gbp"]), Decimal("150"))
        self.assertEqual(Decimal(economic["USD"]["gbp"]), Decimal("150"))
        self.assertEqual(economic["GLOBAL"]["label"], "Global (Multi-currency)")
        self.assertEqual(economic["GOLD"]["label"], "Gold (USD-priced)")

    def test_sample_settlement_stays_gbp_while_economic_looks_through(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        held = current_positions(db)
        conc = concentration_metrics(held)
        settlement = {row["currency"] for row in conc["currency_exposure"]}
        self.assertEqual(settlement, {"GBP"})
        economic = {row["currency"]: row for row in held["economic_currency_exposure"]}
        self.assertIn("GLOBAL", economic)
        self.assertIn("USD", economic)
        self.assertIn("GBP", economic)
        self.assertEqual(economic["USD"]["label"], "USD")
        self.assertGreater(Decimal(economic["GLOBAL"]["weight_pct"]), Decimal("50"))


class EconomicCurrencyHttpTests(unittest.TestCase):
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

    def test_positions_endpoint_exposes_both_currency_views(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        conn.request("GET", "/api/positions?sample=1")
        response = conn.getresponse()
        body = json.loads(response.read())
        conn.close()
        self.assertEqual(response.status, 200)
        self.assertTrue(body["economic_currency_exposure"])
        self.assertTrue(body["settlement_currency_exposure"])
        self.assertEqual(body["currency_exposure"], body["settlement_currency_exposure"])
        labels = {row["label"] for row in body["economic_currency_exposure"]}
        self.assertIn("Global (Multi-currency)", labels)
        self.assertIn("USD", labels)

    def test_mcp_get_positions_returns_economic_exposure(self):
        self.assertIn("get_positions", TOOL_NAMES)
        payload = call_tool(self.settings, "get_positions", {"sample": True},
                            lambda symbols: None)
        self.assertTrue(payload["sample"])
        self.assertTrue(payload["economic_currency_exposure"])
        self.assertTrue(payload["settlement_currency_exposure"])
