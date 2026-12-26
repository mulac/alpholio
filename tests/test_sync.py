import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import httpx

from alpholio.core.models import Batch, Event
from alpholio.custodians.trading212 import Trading212, parse
from alpholio.database import connect
from alpholio.portfolio.management import differences, sync

NOW = datetime(2025, 1, 1, tzinfo=UTC)
RAW = {
    "summary": """{"id":1,"currency":"GBP","cash":{"availableToTrade":3.11,
        "reservedForOrders":2,"inPies":1},"investments":{"currentValue":10.01},
        "totalValue":16.12}""",
    "positions": """[{"instrument":{"ticker":"TSLA_US_EQ","currency":"USD"},
        "quantity":0.12345678901234567891,
        "walletImpact":{"currency":"GBP","currentValue":10.01,"totalCost":9}}]""",
}
EVENT = Event(external_id="payment:1", kind="deposit", occurred_at=NOW,
              amount="500", currency="GBP")


class SyncTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name + "/test.db"
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        self.provider = Mock(provider="example", label="isa")
        self.batch = parse(RAW, NOW).model_copy(update={"events": (EVENT,), "cursor": "a"})

    def ingest(self, **changes):
        self.provider.sync.return_value = self.batch.model_copy(update=changes)
        sync(self.db, self.provider)

    def scalar(self, sql):
        return self.db.execute(sql).fetchone()[0]

    def test_replay_and_persistence(self):
        self.ingest()
        self.ingest()
        self.provider.sync.assert_called_with("a")
        db = connect(self.path)
        self.addCleanup(db.close)
        for table, count in {"events": 1, "snapshots": 1, "positions": 1,
                             "sync_runs": 2, "source_records": 2, "run_sources": 4}.items():
            self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count)

    def test_conflict_rolls_back_everything(self):
        self.ingest()
        with self.assertRaises(ValueError):
            self.ingest(cursor="b", raw={"new": "private"}, snapshot=parse(RAW, NOW + timedelta(days=1)).snapshot,
                        events=(EVENT.model_copy(update={"amount": Decimal(3)}),))
        self.assertEqual(self.scalar("SELECT cursor FROM accounts"), "a")
        self.assertEqual(self.scalar("SELECT count(*) FROM source_records"), 2)
        self.assertEqual(self.scalar("SELECT count(*) FROM snapshots"), 1)
        self.assertTrue(self.scalar("SELECT error_type FROM sync_runs WHERE id=2").startswith("ValueError"))

    def test_account_identity(self):
        self.ingest()
        with self.assertRaises(ValueError):
            self.ingest(account="2")
        self.provider.label = "invest"
        with self.assertRaises(sqlite3.IntegrityError):
            self.ingest()
        self.ingest(account="2")
        self.assertEqual(self.scalar("SELECT count(*) FROM events"), 2)

    def test_empty_snapshot_supersedes_previous(self):
        self.ingest()
        empty = parse(dict(RAW, positions="[]"), NOW + timedelta(days=1)).snapshot
        self.ingest(snapshot=empty)
        self.ingest()
        self.assertEqual(self.scalar("SELECT count(*) FROM current_positions"), 0)
        self.assertEqual(differences(empty), {"investments": Decimal("10.01")})

    def test_events_only(self):
        self.provider.sync.return_value = Batch(account="1", raw={"data": "{}"}, events=(EVENT,))
        sync(self.db, self.provider)
        self.assertEqual(self.scalar("SELECT count(*) FROM current_balances"), 0)

    def test_read_only_http(self):
        paths = []

        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertTrue(request.headers["authorization"].startswith("Basic "))
            paths.append(request.url.path)
            return httpx.Response(200, text=RAW[request.url.path.split("/")[-1]])

        provider = Trading212("isa", "test", "secret", transport=httpx.MockTransport(respond))
        snapshot = sync(self.db, provider).snapshot
        self.assertEqual(paths, ["/api/v0/equity/account/summary", "/api/v0/equity/positions"])
        self.assertEqual(differences(snapshot), {})
        self.assertEqual(snapshot.cash, Decimal("6.11"))
        self.assertEqual(snapshot.positions[0].quantity, Decimal("0.12345678901234567891"))

    def test_remote_failure(self):
        def respond(request):
            return httpx.Response(403, text="private")

        provider = Trading212("isa", "test", "secret", transport=httpx.MockTransport(respond))
        with self.assertRaises(httpx.HTTPStatusError):
            sync(self.db, provider)
        self.assertEqual(self.scalar("SELECT count(*) FROM accounts"), 0)
        error = self.scalar("SELECT error_type FROM sync_runs")
        self.assertTrue(error.startswith("HTTPStatusError"))
        self.assertNotIn("secret", error)

    def test_currency_mismatch(self):
        with self.assertRaises(ValueError):
            parse(dict(RAW, positions=RAW["positions"].replace("GBP", "USD")), NOW)
