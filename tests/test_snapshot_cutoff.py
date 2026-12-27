import unittest
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from alpholio.backtest.engine import actual_portfolio_book
from alpholio.core.models import Batch, Snapshot
from alpholio.database import connect
from alpholio.portfolio.management import sync


def day(i):
    return date(2026, 1, i)


def flow(i, amount):
    return dict(
        day=day(i),
        amount=D(amount),
        flow_type="deposit" if amount > 0 else "withdrawal",
    )


def save(db, provider="ibkr", events=(), snapshot=None):
    batch = Batch(account="a", raw={"test": "{}"}, events=events, snapshot=snapshot)
    sync(db, SimpleNamespace(provider=provider, label="test", sync=lambda _: batch))


class SnapshotCutoffTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def test_as_of_cannot_see_future_balance(self):
        for i, total in [(2, 100), (3, 250)]:
            save(
                self.db,
                snapshot=Snapshot(
                    observed_at=f"{day(i)}T12:00:00Z",
                    currency="GBP",
                    total=total,
                    cash=total,
                    investments=0,
                ),
            )
        book = actual_portfolio_book(self.db, [flow(1, 100)], as_of=day(2))
        self.assertEqual(book["metrics"]["terminal_value"], "100")

    def test_no_substitution_for_missing_or_stale_snapshot(self):
        save(
            self.db,
            snapshot=Snapshot(
                observed_at="2026-01-02T12:00:00Z",
                currency="GBP",
                total=100,
                cash=100,
                investments=0,
            ),
        )
        for i in (1, 3):
            book = actual_portfolio_book(
                self.db, [flow(1, 100), flow(3, 50)], as_of=day(i)
            )
            self.assertTrue(book["metrics"]["incomplete"])
            for key in ("terminal_value", "net_profit", "xirr"):
                self.assertIsNone(book["metrics"][key])

    def test_summer_midnight_uses_london_dates(self):
        for stamp, total in [
            ("2026-07-01T22:59:59Z", 100),
            ("2026-07-01T23:00:00Z", 250),
        ]:
            save(
                self.db,
                snapshot=Snapshot(
                    observed_at=stamp,
                    currency="GBP",
                    total=total,
                    cash=total,
                    investments=0,
                ),
            )
        book = actual_portfolio_book(self.db, [flow(1, 100)], as_of=date(2026, 7, 1))
        self.assertEqual(book["metrics"]["terminal_value"], "100")
