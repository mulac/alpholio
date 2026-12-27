import json
import os
import tempfile
import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from alpholio.backtest.engine import extract_flows, parse_weights, run
from alpholio.backtest.metrics import max_drawdown, twr, xirr
from alpholio.backtest.prices import PriceError, load_csv, load_fixture, load_prices
from alpholio.core.models import Batch, Event
from alpholio.database import connect
from alpholio.portfolio.management import sync

NOW = datetime(2024, 1, 2, 12, tzinfo=UTC)


class MetricTests(unittest.TestCase):
    def test_xirr_one_year_ten_percent(self):
        rate = xirr([(date(2024, 1, 1), Decimal("-100")), (date(2025, 1, 1), Decimal("110"))])
        self.assertIsNotNone(rate)
        self.assertAlmostEqual(float(rate), 0.10, places=3)

    def test_twr_and_drawdown(self):
        self.assertEqual(twr([(Decimal("100"), Decimal("110")), (Decimal("110"), Decimal("99"))]),
                         Decimal("99") / Decimal("100") - 1)
        self.assertEqual(max_drawdown([Decimal("100"), Decimal("120"), Decimal("90")]),
                         Decimal("90") / Decimal("120") - 1)


class PriceTests(unittest.TestCase):
    def test_fixture_and_csv(self):
        series = load_fixture(("VWRL", "CASH"))
        self.assertEqual(series["VWRL"]["closes"][date(2024, 1, 2)], Decimal("100"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "prices.csv"
            path.write_text("date,symbol,currency,close,kind\n2024-01-02,VWRL,GBP,100,total_return\n2024-02-01,VWRL,GBP,110,total_return\n")
            loaded = load_csv(path)
            self.assertEqual(loaded["VWRL"]["closes"][date(2024, 2, 1)], Decimal("110"))
            with self.assertRaises(PriceError):
                load_csv(path, currency="USD")

    def test_live_fetch_disabled_offline(self):
        with patch.dict(os.environ, {"ALPHOLIO_OFFLINE": "1"}):
            with self.assertRaises(PriceError):
                load_prices(symbols=("VWRL",), live=True)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=(
            Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="1000", currency="GBP"),
            Event(external_id="tx:2", kind="fee", occurred_at=datetime(2024, 6, 3, tzinfo=UTC),
                  amount="-5", currency="GBP"),
            Event(external_id="tx:3", kind="withdrawal", occurred_at=datetime(2025, 1, 2, tzinfo=UTC),
                  amount="-100", currency="GBP"),
        ))
        sync(self.db, mock)
        self.prices = load_fixture(("VWRL", "VUSA", "CASH"))

    def test_replays_contributions_and_reports_metrics(self):
        result = run(self.db, self.prices, weights={"VWRL": Decimal("0.6"), "VUSA": Decimal("0.4")},
                     benchmark="VWRL", as_of=date(2026, 1, 2))
        metrics = result.strategy["metrics"]
        self.assertGreater(Decimal(metrics["terminal_value"]), Decimal("0"))
        self.assertIsNotNone(metrics["xirr"])
        self.assertGreater(Decimal(metrics["twr"]), Decimal("0"))
        self.assertLessEqual(Decimal(metrics["max_drawdown"]), Decimal("0"))
        self.assertGreater(Decimal(metrics["terminal_value"]), Decimal(metrics["net_contributions"]))
        self.assertIn("difference", result.comparison)
        self.assertTrue(result.series)
        self.assertEqual(result.currency, "GBP")
        self.assertIn("2024-01", result.cash_flows["monthly"])

    def test_parse_weights(self):
        self.assertEqual(parse_weights("VWRL:0.7,VUSA:0.3")["VWRL"], Decimal("0.7"))
        self.assertEqual(parse_weights("VWRL=1")["VWRL"], Decimal("1"))

    def test_missing_funding_fails_closed(self):
        empty = connect(":memory:")
        self.addCleanup(empty.close)
        with self.assertRaises(ValueError):
            run(empty, self.prices, weights={"VWRL": 1})

    def test_extract_skips_internal_trades(self):
        rows = [dict(amount_base="10", flow_type="buy", occurred_at=NOW.isoformat(),
                     provider="ibkr", label="broker"),
                dict(amount_base="100", flow_type="deposit", occurred_at=NOW.isoformat(),
                     provider="trading212", label="isa")]
        flows = extract_flows(rows)
        self.assertEqual([item["flow_type"] for item in flows], ["deposit"])
