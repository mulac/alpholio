"""In-memory UK GBP sample ledger. Never writes to the real SQLite file."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from alpholio.core.models import Batch, Event, Position, Snapshot
from alpholio.database import connect
from alpholio.portfolio.management import sync
from alpholio.transfers import annotate_ledger

LONDON = ZoneInfo("Europe/London")
# Align with the bundled offline fixture calendar so sample backtests price every contribution.
FIXTURE_DAYS = (
    "2024-01-02", "2024-02-01", "2024-03-01", "2024-04-02", "2024-05-01", "2024-06-03",
    "2024-07-01", "2024-08-01", "2024-09-02", "2024-10-01", "2024-11-01", "2024-12-02",
    "2025-01-02", "2025-02-03", "2025-03-03", "2025-04-01", "2025-05-01", "2025-06-02",
    "2025-07-01", "2025-08-01", "2025-09-01", "2025-10-01", "2025-11-03", "2025-12-01",
)
MONTHS = 24


def _month(index):
    day = FIXTURE_DAYS[index]
    year, month, date = (int(part) for part in day.split("-"))
    return datetime(year, month, date, 9, 15, tzinfo=LONDON)


def _events_isa():
    events = []
    for i in range(MONTHS):
        stamp = _month(i)
        events.append(Event(
            external_id=f"sample:isa:dep:{i:02d}", kind="deposit", occurred_at=stamp,
            amount="500", currency="GBP", description="ISA monthly contribution",
        ))
        if i % 3 == 2:
            events.append(Event(
                external_id=f"sample:isa:div:{i:02d}", kind="dividend",
                occurred_at=stamp + timedelta(days=12), amount="18.40", currency="GBP",
                instrument="VWRL", description="VWRL distribution",
            ))
        if i == 11:
            events.append(Event(
                external_id="sample:isa:fee:00", kind="fee",
                occurred_at=stamp + timedelta(days=20), amount="-4.50", currency="GBP",
                description="ISA platform fee",
            ))
    events.append(Event(
        external_id="sample:isa:wd:00", kind="withdrawal",
        occurred_at=datetime(2025, 6, 2, 11, 0, tzinfo=LONDON),
        amount="-250", currency="GBP", description="ISA partial withdrawal",
    ))
    return tuple(events)


def _events_invest():
    events = []
    for i in range(MONTHS):
        stamp = _month(i) + timedelta(hours=1)
        events.append(Event(
            external_id=f"sample:invest:dep:{i:02d}", kind="deposit", occurred_at=stamp,
            amount="200", currency="GBP", description="Invest monthly contribution",
        ))
        if i % 3 == 2:
            events.append(Event(
                external_id=f"sample:invest:div:{i:02d}", kind="dividend",
                occurred_at=stamp + timedelta(days=14), amount="7.15", currency="GBP",
                instrument="VUSA", description="VUSA distribution",
            ))
        if i == 5:
            events.append(Event(
                external_id="sample:invest:int:00", kind="interest",
                occurred_at=stamp + timedelta(days=25), amount="1.82", currency="GBP",
                description="Interest on cash",
            ))
    events.append(Event(
        external_id="sample:invest:xfer:1000", kind="deposit",
        occurred_at=datetime(2025, 12, 2, 10, 5, tzinfo=LONDON),
        amount="1000", currency="GBP", description="Trading 212 deposit from Monzo",
    ))
    return tuple(events)


def _events_ibkr():
    events = []
    for i in range(MONTHS):
        stamp = _month(i) + timedelta(hours=2)
        events.append(Event(
            external_id=f"sample:ibkr:dep:{i:02d}", kind="cash:Deposits/Withdrawals",
            occurred_at=stamp, amount="300", currency="GBP",
            description="IBKR monthly funding",
        ))
        if i % 4 == 3:
            events.append(Event(
                external_id=f"sample:ibkr:div:{i:02d}", kind="cash:Dividends",
                occurred_at=stamp + timedelta(days=10), amount="12.50", currency="USD",
                fx_to_base="0.79", fx_target="GBP", instrument="VUSA", description="USD dividend",
            ))
        if i == 8:
            events.append(Event(
                external_id="sample:ibkr:buy:00", kind="buy",
                occurred_at=stamp + timedelta(days=1), amount="-300", currency="GBP",
                instrument="VWRL", quantity="2.4", description="VWRL",
            ))
    return tuple(events)


def _events_monzo():
    events = []
    for i in range(MONTHS):
        stamp = _month(i)
        events.append(Event(
            external_id=f"sample:monzo:pay:{i:02d}", kind="bank_transaction",
            occurred_at=stamp - timedelta(days=1), amount="2850", currency="GBP",
            description="Salary", category="income",
        ))
        events.append(Event(
            external_id=f"sample:monzo:isa:{i:02d}", kind="bank_transaction",
            occurred_at=stamp + timedelta(minutes=20), amount="-500", currency="GBP",
            description="Transfer to Trading 212 ISA", category="transfers",
        ))
        events.append(Event(
            external_id=f"sample:monzo:invest:{i:02d}", kind="bank_transaction",
            occurred_at=stamp + timedelta(minutes=25), amount="-200", currency="GBP",
            description="Transfer to Trading 212 Invest", category="transfers",
        ))
        events.append(Event(
            external_id=f"sample:monzo:ibkr:{i:02d}", kind="bank_transaction",
            occurred_at=stamp + timedelta(minutes=30), amount="-300", currency="GBP",
            description="Transfer to IBKR", category="transfers",
        ))
        events.append(Event(
            external_id=f"sample:monzo:spend:{i:02d}", kind="bank_transaction",
            occurred_at=stamp + timedelta(days=8), amount="-64.20", currency="GBP",
            description="Groceries", category="groceries",
        ))
        if i % 2 == 0:
            events.append(Event(
                external_id=f"sample:monzo:pot:{i:02d}", kind="pot_transfer",
                occurred_at=stamp + timedelta(days=3), amount="-150", currency="GBP",
                description="Rainy day pot", category="savings",
            ))
    events.append(Event(
        external_id="sample:monzo:xfer:1000", kind="bank_transaction",
        occurred_at=datetime(2025, 12, 1, 18, 40, tzinfo=LONDON),
        amount="-1000", currency="GBP",
        description="Transfer to Trading 212", category="transfers",
    ))
    return tuple(events)


def _snapshot(total, cash, investments, positions, observed):
    return Snapshot(
        observed_at=observed, currency="GBP", total=Decimal(total),
        cash=Decimal(cash), investments=Decimal(investments), positions=positions,
    )


def _ingest(db, provider, label, account, events, snapshot):
    mock = Mock(provider=provider, label=label)
    mock.sync.return_value = Batch(
        account=account, raw={"sample": "in-memory"}, events=events, snapshot=snapshot,
        cursor="sample",
    )
    sync(db, mock)


def build_sample_db():
    """Return a fresh in-memory SQLite ledger with 24 months of sample history."""
    db = connect(":memory:")
    observed = datetime(2026, 1, 2, 16, 30, tzinfo=UTC)
    _ingest(db, "trading212", "isa", "sample-isa", _events_isa(), _snapshot(
        "13840.22", "42.10", "13798.12",
        (Position(instrument="VWRL", isin="IE00B3RBWM25", quantity="92.4",
                  value="13798.12", cost="11750", currency="GBP"),),
        observed,
    ))
    _ingest(db, "trading212", "invest", "sample-invest", _events_invest(), _snapshot(
        "5412.80", "18.40", "5394.40",
        (Position(instrument="VUSA", isin="IE00B3XXRP09", quantity="57.3",
                  value="5394.40", cost="4800", currency="GBP"),),
        observed,
    ))
    _ingest(db, "ibkr", "default", "sample-ibkr", _events_ibkr(), _snapshot(
        "7920.55", "110.00", "7810.55",
        (Position(instrument="VWRL", isin="IE00B3RBWM25", quantity="52.1",
                  value="7810.55", cost="7200", currency="GBP"),),
        observed,
    ))
    _ingest(db, "monzo", "default", "sample-monzo", _events_monzo(), _snapshot(
        "2144.18", "2144.18", "0", (), observed,
    ))
    annotate_ledger(db)
    return db


def is_sample(query):
    value = (query.get("sample") or ["0"])[0]
    return str(value).lower() in {"1", "true", "yes"}
