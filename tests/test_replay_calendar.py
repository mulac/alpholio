import unittest
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from alpholio.backtest.engine import Strategy, simulate, compare_strategies, run
from alpholio.core.models import Batch, Event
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


def prices(*levels):
    return dict(
        currency="GBP",
        kind="total_return",
        closes={day(i): D(v) for i, v in enumerate(levels, 1)},
    )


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


class ReplayCalendarTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def test_future_price_cannot_affect_present_value(self):
        def nav(future):
            quotes = {"A": prices(100, 100), "B": prices(100, 100, future)}
            del quotes["B"]["closes"][day(2)]
            result = simulate(
                [flow(2, 100)], quotes, Strategy({"A": 1, "B": 1}), as_of=day(2)
            )
            return result["metrics"]["terminal_value"]

        self.assertEqual(nav(100), nav(200))

    def test_comparisons_share_funding(self):
        save(self.db, events=[event(1, 100, "deposit"), event(3, 50, "deposit")])
        result = compare_strategies(
            self.db,
            {"A": prices(100, 100, 100), "B": prices(100, 100)},
            ["A", "B"],
            as_of=day(3),
            cpi="0",
        )
        books = result["strategies"]
        self.assertEqual(
            books[0]["metrics"]["net_contributions"],
            books[1]["metrics"]["net_contributions"],
        )
        self.assertEqual(result["effective_as_of"], day(2).isoformat())
        self.assertEqual(result["unapplied_flow_count"], 1)
        reverse = compare_strategies(
            self.db,
            {"B": prices(100, 100), "A": prices(100, 100, 100)},
            ["B", "A"],
            as_of=day(3),
            cpi="0",
        )
        self.assertEqual(result["effective_as_of"], reverse["effective_as_of"])
        self.assertEqual(result["warnings"], reverse["warnings"])

    def test_wait_for_joint_execution_but_date_funding_at_deposit(self):
        quotes = {"A": prices(100, 100, 100), "B": prices(100, 100, 200)}
        del quotes["B"]["closes"][day(2)]
        book = simulate([flow(2, 100)], quotes, Strategy({"A": 1, "B": 1}))
        self.assertEqual(book["series"][0]["date"], day(3).isoformat())
        self.assertEqual(book["holdings"]["B"], "0.25")
        self.assertEqual(book["investor"][0], (day(2), D(-100)))

    def test_future_unconverted_funding_does_not_change_today(self):
        save(self.db, events=[event(1, 100, "deposit")])
        quotes = {"A": prices(100, 110, 120), "B": prices(100, 100, 99)}

        def report():
            return run(
                self.db, quotes, weights={"A": 1}, benchmark="B", as_of=day(2), cpi="0"
            ).as_dict()

        before = report()
        save(
            self.db,
            events=[event(3, 20, "deposit").model_copy(update={"currency": "USD"})],
        )
        self.assertEqual(report(), before)
        compared = compare_strategies(
            self.db, quotes, ["A", "B"], as_of=day(2), cpi="0"
        )
        self.assertEqual(before["valuation"], compared["valuation"])
        self.assertEqual(before["cash_flows"], compared["cash_flows"])
        self.assertEqual(before["valuation"]["prices"]["A"]["last_close"], "2026-01-02")
        with self.assertRaisesRegex(ValueError, "USD"):
            compare_strategies(self.db, quotes, ["A", "B"], as_of=day(3))

    def test_missing_calendar_identifies_instruments_and_range(self):
        save(self.db, events=[event(1, 100, "deposit")])
        with self.assertRaisesRegex(ValueError, "B.*2026-01-01.*2026-01-02"):
            compare_strategies(self.db, {"A": prices(100)}, ["A", "B"], as_of=day(2))
