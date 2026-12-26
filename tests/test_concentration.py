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
from alpholio.database import connect
from alpholio.ledger import current_positions
from alpholio.portfolio.management import sync
from alpholio.sample import build_sample_db
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage

NOW = datetime(2026, 1, 2, 16, 30, tzinfo=UTC)


class ConcentrationTests(unittest.TestCase):
    def test_sample_portfolio_reports_top_weights_and_gbp_exposure(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        held = current_positions(db)
        conc = held["concentration"]
        self.assertEqual(conc["top_holding"], "VWRL")
        self.assertGreater(Decimal(conc["top_holding_weight_pct"]), Decimal("50"))
        self.assertGreater(Decimal(conc["top3_weight_pct"]), Decimal(conc["top_holding_weight_pct"]))
        self.assertGreater(Decimal(conc["cash_weight_pct"]), Decimal("0"))
        currencies = {row["currency"] for row in conc["currency_exposure"]}
        self.assertEqual(currencies, {"GBP"})
        gbp = conc["currency_exposure"][0]
        self.assertEqual(gbp["weight_pct"], "100")
        self.assertTrue(gbp["converted"])

    def test_usd_account_appears_in_currency_exposure(self):
        db = connect(":memory:")
        self.addCleanup(db.close)
        gbp = Mock(provider="trading212", label="isa")
        gbp.sync.return_value = Batch(
            account="isa-1", raw={"data": "{}"},
            snapshot=Snapshot(
                observed_at=NOW, currency="GBP", total=Decimal("1000"),
                cash=Decimal("200"), investments=Decimal("800"),
                positions=(
                    Position(instrument="VWRL", quantity=Decimal("5"),
                             value=Decimal("800"), cost=Decimal("700"), currency="GBP"),
                ),
            ),
        )
        usd = Mock(provider="ibkr", label="usd")
        usd.sync.return_value = Batch(
            account="ibkr-usd", raw={"data": "{}"},
            snapshot=Snapshot(
                observed_at=NOW, currency="USD", total=Decimal("1100"),
                cash=Decimal("100"), investments=Decimal("1000"),
                positions=(
                    Position(instrument="AAPL", quantity=Decimal("4"),
                             value=Decimal("1000"), cost=Decimal("900"), currency="USD"),
                ),
            ),
        )
        sync(db, gbp)
        sync(db, usd)
        held = current_positions(db)
        conc = concentration_metrics(held)
        self.assertEqual(conc["top_holding"], "VWRL")
        exposure = {row["currency"]: row for row in conc["currency_exposure"]}
        self.assertIn("USD", exposure)
        self.assertIn("GBP", exposure)
        self.assertEqual(Decimal(exposure["USD"]["native"]), Decimal("1100"))
        self.assertFalse(exposure["USD"]["converted"])
        self.assertIsNone(exposure["USD"]["gbp"])
        self.assertGreater(Decimal(conc["cash_weight_pct"]), Decimal("0"))

    def test_http_positions_include_concentration(self):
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
        conn.request("GET", "/api/positions?sample=1")
        response = conn.getresponse()
        body = json.loads(response.read())
        conn.close()
        self.assertEqual(response.status, 200)
        self.assertIn("concentration", body)
        self.assertEqual(body["concentration"]["top_holding"], "VWRL")
        self.assertTrue(body["concentration"]["currency_exposure"])
        self.assertTrue(body["economic_currency_exposure"])
        self.assertTrue(body["settlement_currency_exposure"])
