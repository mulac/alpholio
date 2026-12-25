import json
import unittest
from decimal import Decimal

import httpx

from alpholio.custodians.trading212 import Trading212, parse
from alpholio.database import connect
from alpholio.portfolio.management import sync
from tests.test_sync import NOW, RAW


HISTORY = {
    "orders": {"items": [{
        "order": {"id": 1, "side": "BUY", "ticker": "TSLA_US_EQ", "status": "FILLED",
                  "instrument": {"ticker": "TSLA_US_EQ"}},
        "fill": {"id": 11, "type": "TRADE", "filledAt": "2025-01-01T12:00:00Z",
                 "quantity": "0.1", "walletImpact": {"currency": "GBP", "netValue": "10"}},
    }], "nextPagePath": None},
    "transactions": {"items": [
        {"reference": "d1", "type": "DEPOSIT", "amount": 100, "currency": "GBP",
         "dateTime": "2024-12-01T10:00:00Z"},
        {"reference": "w1", "type": "WITHDRAW", "amount": 20, "currency": "GBP",
         "dateTime": "2024-12-15T10:00:00Z"},
        {"reference": "f1", "type": "FEE", "amount": 1, "currency": "GBP",
         "dateTime": "2024-12-16T10:00:00Z"},
    ], "nextPagePath": None},
    "dividends": {"items": [
        {"reference": "div1", "amount": "1.25", "currency": "GBP", "ticker": "TSLA_US_EQ",
         "paidOn": "2024-12-20T10:00:00Z", "quantity": "0.1", "type": "DIVIDEND"},
    ], "nextPagePath": None},
}


class HistoryIngestTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def test_history_events_are_typed_and_idempotent(self):
        def respond(request):
            path = request.url.path
            if path.endswith("/account/summary"):
                return httpx.Response(200, text=RAW["summary"])
            if path.endswith("/positions"):
                return httpx.Response(200, text=RAW["positions"])
            feed = path.rstrip("/").split("/")[-1]
            if feed in HISTORY:
                return httpx.Response(200, text=json.dumps(HISTORY[feed]))
            return httpx.Response(404, text="missing")

        provider = Trading212("isa", "test", "secret", transport=httpx.MockTransport(respond),
                              history=True)
        batch = sync(self.db, provider)
        sync(self.db, provider)
        kinds = {event.kind for event in batch.events}
        self.assertEqual(kinds, {"buy", "deposit", "withdrawal", "fee", "dividend"})
        deposit = next(event for event in batch.events if event.kind == "deposit")
        withdrawal = next(event for event in batch.events if event.kind == "withdrawal")
        self.assertEqual(deposit.amount, Decimal("100"))
        self.assertEqual(withdrawal.amount, Decimal("-20"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone(), (5,))
        self.assertEqual(self.db.execute("SELECT flow_type FROM event_details WHERE external_id='tx:d1'")
                         .fetchone(), ("deposit",))

    def test_missing_history_scope_keeps_snapshot(self):
        def respond(request):
            path = request.url.path
            if path.endswith("/account/summary"):
                return httpx.Response(200, text=RAW["summary"])
            if path.endswith("/positions"):
                return httpx.Response(200, text=RAW["positions"])
            return httpx.Response(403, text="scope missing")

        provider = Trading212("isa", "test", "secret", transport=httpx.MockTransport(respond),
                              history=True)
        snapshot = sync(self.db, provider).snapshot
        self.assertEqual(snapshot.cash, Decimal("6.11"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone(), (0,))

    def test_snapshot_parse_without_history_unchanged(self):
        batch = parse(RAW, NOW)
        self.assertEqual(batch.events, ())
        self.assertEqual(batch.snapshot.currency, "GBP")
