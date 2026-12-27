import unittest
from datetime import date
from types import SimpleNamespace
from alpholio.core.models import Batch, Event
from alpholio.database import connect
from alpholio.ledger import cash_flows
from alpholio.portfolio.management import sync
from alpholio.transfers import detect_transfers, Boundary, Overrides, PairOverride


def day(i):
    return date(2026, 1, i)


def save(db, provider="ibkr", events=(), snapshot=None):
    batch = Batch(account="a", raw={"test": "{}"}, events=events, snapshot=snapshot)
    sync(db, SimpleNamespace(provider=provider, label="test", sync=lambda _: batch))


def event(i, amount, kind, description=None):
    return Event(
        external_id=str(i),
        occurred_at=f"{day(i)}T12:00:00Z",
        amount=amount,
        currency="GBP",
        kind=kind,
        description=description,
    )


class LedgerReadTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def transfers(self):
        save(self.db, "monzo", [event(1, -100, "bank_transaction", "IBKR transfer")])
        save(self.db, "ibkr", [event(1, 100, "deposit")])

    def test_read_only_query(self):
        self.transfers()
        self.db.execute("PRAGMA query_only=ON")
        self.assertEqual(len(cash_flows(self.db)), 2)

    def test_consolidation_does_not_depend_on_prior_read(self):
        self.transfers()
        cash_flows(self.db)
        detect_transfers(self.db, boundary=Boundary.CONSOLIDATED)
        self.assertEqual(
            [r["excluded"] for r in cash_flows(self.db, annotate=False)], [True, True]
        )

    def test_replay_and_order_independence(self):
        self.transfers()
        self.transfers()
        self.db.execute("PRAGMA query_only=ON")
        before = self.db.serialize()
        broker, household = Boundary.BROKERS_ONLY, Boundary.CONSOLIDATED
        for boundary in (broker, household, household, broker):
            rows = cash_flows(self.db, boundary=boundary)
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["transfer_pair_id"] for r in rows}, {"1-2"})
            self.assertEqual(
                sum(int(r["external_base"]) for r in rows if not r["excluded"]),
                100 if boundary == broker else 0,
            )
        self.assertEqual(before, self.db.serialize())

    def test_decision_uses_stable_ids_and_survives_sync(self):
        self.transfers()
        detect_transfers(
            self.db, overrides=Overrides(forbidden=(PairOverride("1", "2"),))
        )
        self.transfers()
        self.assertFalse(any(r["internal_transfer"] for r in cash_flows(self.db)))

    def test_reversal_removes_pair_but_preserves_locked_exclusion(self):
        self.transfers()
        self.db.execute(
            "UPDATE event_details SET excluded=1, exclude_locked=1 WHERE account=2"
        )
        reversal = event(1, -100, "bank_transaction", "IBKR transfer").model_copy(
            update={"status": "reversed"}
        )
        save(self.db, "monzo", [reversal])
        (row,) = cash_flows(self.db)
        self.assertTrue(row["excluded"])
        self.assertIsNone(row["transfer_pair_id"])
