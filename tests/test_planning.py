import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from alpholio.core.models import Batch, Event, Snapshot
from alpholio.database import connect
from alpholio.planning import (
    contribution_pace,
    isa_allowance,
    planning_snapshot,
    project_wealth,
    uk_tax_year,
)
from alpholio.portfolio.management import sync
from alpholio.sample import build_sample_db

LONDON = ZoneInfo("Europe/London")


class TaxYearTests(unittest.TestCase):
    def test_fifth_of_april_stays_in_closing_year(self):
        start, end, label = uk_tax_year(date(2026, 4, 5))
        self.assertEqual(start, date(2025, 4, 6))
        self.assertEqual(end, date(2026, 4, 5))
        self.assertEqual(label, "2025/26")

    def test_sixth_of_april_opens_new_year(self):
        start, end, label = uk_tax_year(date(2026, 4, 6))
        self.assertEqual(start, date(2026, 4, 6))
        self.assertEqual(end, date(2027, 4, 5))
        self.assertEqual(label, "2026/27")


class IsaAllowanceTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)

    def ingest(self, events):
        mock = Mock(provider="trading212", label="isa")
        mock.sync.return_value = Batch(account="isa-1", raw={"data": "{}"}, events=events)
        sync(self.db, mock)

    def test_future_deposit_and_snapshot_cannot_change_plan(self):
        broker = Mock(provider="trading212", label="isa")

        def post(stamp, amount):
            broker.sync.return_value = Batch(
                account="isa-1", raw={"data": "{}"},
                events=(Event(external_id=stamp, kind="deposit", occurred_at=stamp,
                              amount=amount, currency="GBP"),),
                snapshot=Snapshot(observed_at=stamp, currency="GBP", total=amount,
                                  cash=amount, investments=0),
            )
            sync(self.db, broker)

        cutoff = date(2026, 6, 2)
        post("2026-06-02T22:59:00Z", 120)
        before = planning_snapshot(self.db, as_of=cutoff)
        self.assertEqual(before["portfolio"]["value"], "120")
        self.assertEqual(before["pace"]["avg_12m"], "10")
        post("2026-06-02T23:00:00Z", 1200)
        self.assertEqual(planning_snapshot(self.db, as_of=cutoff), before)
        later = planning_snapshot(self.db, as_of=date(2026, 6, 3))
        self.assertEqual(later["portfolio"]["value"], "1200")
        self.assertEqual(later["pace"]["deposits_gbp"], "1320")

    def test_boundary_inflows_split_across_tax_years(self):
        self.ingest((
            Event(external_id="d1", kind="deposit",
                  occurred_at=datetime(2026, 4, 5, 18, 0, tzinfo=LONDON),
                  amount="1500", currency="GBP", description="ISA subscription"),
            Event(external_id="d2", kind="deposit",
                  occurred_at=datetime(2026, 4, 6, 9, 0, tzinfo=LONDON),
                  amount="2500", currency="GBP", description="ISA subscription"),
            Event(external_id="d3", kind="deposit",
                  occurred_at=datetime(2025, 4, 5, 12, 0, tzinfo=LONDON),
                  amount="800", currency="GBP", description="ISA subscription"),
        ))
        closing = isa_allowance(self.db, as_of=date(2026, 4, 5))
        self.assertEqual(closing["tax_year"], "2025/26")
        self.assertEqual(Decimal(closing["contributed"]), Decimal("1500"))
        self.assertEqual(closing["days_left"], 1)
        opening = isa_allowance(self.db, as_of=date(2026, 4, 6))
        self.assertEqual(opening["tax_year"], "2026/27")
        self.assertEqual(Decimal(opening["contributed"]), Decimal("2500"))
        self.assertEqual(Decimal(opening["remaining"]), Decimal("17500"))
        previous = isa_allowance(self.db, as_of=date(2025, 4, 5))
        self.assertEqual(previous["tax_year"], "2024/25")
        self.assertEqual(Decimal(previous["contributed"]), Decimal("800"))

    def test_invest_deposits_do_not_count(self):
        mock = Mock(provider="trading212", label="invest")
        mock.sync.return_value = Batch(account="inv-1", raw={"data": "{}"}, events=(
            Event(external_id="i1", kind="deposit",
                  occurred_at=datetime(2026, 1, 2, tzinfo=UTC),
                  amount="900", currency="GBP"),
        ))
        sync(self.db, mock)
        isa = isa_allowance(self.db, as_of=date(2026, 1, 2))
        self.assertEqual(Decimal(isa["contributed"]), Decimal("0"))

    def test_sample_ledger_reports_isa_progress_and_pace(self):
        db = build_sample_db()
        self.addCleanup(db.close)
        isa = isa_allowance(db, as_of=date(2025, 12, 15))
        self.assertEqual(isa["tax_year"], "2025/26")
        self.assertEqual(Decimal(isa["contributed"]), Decimal("4000"))
        self.assertEqual(Decimal(isa["remaining"]), Decimal("16000"))
        self.assertGreater(isa["days_left"], 0)
        pace = contribution_pace(db, as_of=date(2025, 12, 15))
        self.assertGreater(Decimal(pace["avg_3m"]), Decimal("0"))
        self.assertGreater(Decimal(pace["avg_12m"]), Decimal("0"))


class ProjectionTests(unittest.TestCase):
    def test_reaches_target_with_contributions_and_growth(self):
        result = project_wealth(start=10000, monthly=500, annual_rate="0.06", target=20000)
        self.assertIsNotNone(result["years"])
        self.assertGreater(Decimal(result["years"]), Decimal("0"))
        self.assertGreaterEqual(Decimal(result["terminal"]), Decimal("20000"))
        self.assertTrue(result["curve"])
        self.assertEqual(result["curve"][0]["value"], "10000")

    def test_already_at_target(self):
        result = project_wealth(start=500000, monthly=0, annual_rate="0.05", target=500000)
        self.assertEqual(result["months"], 0)
        self.assertEqual(result["years"], "0")
