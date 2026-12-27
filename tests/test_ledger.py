import unittest
from datetime import UTC, datetime
from decimal import Decimal

from alpholio.core.models import Batch, Event
from alpholio.database import connect
from alpholio.flows import classify, to_base
from alpholio.ledger import cash_flows, overview, provider_health
from alpholio.portfolio.management import sync
from unittest.mock import Mock

NOW = datetime(2025, 1, 2, 12, tzinfo=UTC)


class FlowTypingTests(unittest.TestCase):
    def test_provider_kinds(self):
        self.assertEqual(classify("ibkr", "cash:Deposits/Withdrawals", "22"), "deposit")
        self.assertEqual(classify("ibkr", "cash:Deposits/Withdrawals", "-20"), "withdrawal")
        self.assertEqual(classify("ibkr", "cash:Dividends", "3"), "dividend")
        self.assertEqual(classify("ibkr", "cash:Broker Interest Received", "1"), "interest")
        self.assertEqual(classify("ibkr", "cash:Other Fees", "-1"), "fee")
        self.assertEqual(classify("ibkr", "buy", "-10"), "buy")
        self.assertEqual(classify("monzo", "bank_transaction", "-1.22", "eating_out"), "spending")
        self.assertEqual(classify("monzo", "pot_transfer", "-10"), "transfer")
        self.assertEqual(classify("trading212", "deposit", "100"), "deposit")
        self.assertEqual(classify("trading212", "WITHDRAW", "-50"), "withdrawal")

    def test_gbp_conversion(self):
        self.assertEqual(to_base("10", "GBP", None), Decimal("10"))
        self.assertEqual(to_base("10", "USD", "0.8"), Decimal("8.0"))
        self.assertIsNone(to_base("10", "USD", None))


class LedgerQueryTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def ingest(self, provider, label, events, account="1"):
        mock = Mock(provider=provider, label=label)
        mock.sync.return_value = Batch(account=account, raw={"data": "{}"}, events=events)
        sync(self.db, mock)

    def test_unified_flows_and_health(self):
        self.ingest("trading212", "isa", (
            Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="1000", currency="GBP"),
            Event(external_id="div:1", kind="dividend", occurred_at=NOW, amount="12.5", currency="GBP"),
        ), account="isa")
        self.ingest("ibkr", "broker", (
            Event(external_id="CashTransaction:1", kind="cash:Dividends", occurred_at=NOW,
                  amount="10", currency="USD", fx_to_base="0.8", fx_target="GBP"),
        ), account="U1")
        self.ingest("monzo", "default", (
            Event(external_id="tx:coffee", kind="bank_transaction", occurred_at=NOW,
                  amount="-3.40", currency="GBP", description="Coffee", category="eating_out"),
        ), account="acc")
        flows = cash_flows(self.db)
        types = {(row["provider"], row["flow_type"], row["amount_base"]) for row in flows}
        self.assertIn(("trading212", "deposit", "1000"), types)
        self.assertIn(("ibkr", "dividend", "8"), types)
        self.assertIn(("monzo", "spending", "-3.4"), types)
        health = provider_health(self.db, ("isa", "monzo", "ibkr"))
        self.assertEqual({item["provider"] for item in health}, {"trading212", "ibkr", "monzo"})
        self.assertTrue(all(item["status"] == "ok" for item in health if item["events"]))
        summary = overview(self.db, ("isa",))
        self.assertEqual(summary["base_currency"], "GBP")
        self.assertEqual(summary["cash_flows"], 4)
        self.assertEqual(self.db.execute("SELECT last_error FROM provider_status "
                                         "WHERE provider='trading212'").fetchone(), (None,))

    def test_replay_fills_flow_type_without_conflict(self):
        event = Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="50", currency="GBP")
        self.ingest("example", "isa", (event,))
        self.db.execute("UPDATE event_details SET flow_type=NULL")
        self.ingest("example", "isa", (event,))
        self.assertEqual(self.db.execute("SELECT flow_type FROM event_details").fetchone(), ("deposit",))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone(), (1,))

    def test_duplicate_ids_in_one_batch_are_idempotent(self):
        event = Event(external_id="tx:1", kind="deposit", occurred_at=NOW, amount="50", currency="GBP")
        self.ingest("example", "isa", (event, event))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone(), (1,))
        conflict = event.model_copy(update={"amount": Decimal("51")})
        with self.assertRaises(ValueError):
            self.ingest("example", "isa", (event, conflict))
