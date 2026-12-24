import hashlib
import sqlite3
from datetime import UTC, datetime

from alpholio.core.models import Batch

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
    id INTEGER PRIMARY KEY, provider TEXT NOT NULL, label TEXT NOT NULL,
    external_id TEXT NOT NULL, cursor TEXT, last_run INTEGER,
    UNIQUE(provider, label), UNIQUE(provider, external_id)
);
CREATE TABLE IF NOT EXISTS sync_runs(
    id INTEGER PRIMARY KEY, provider TEXT NOT NULL, label TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, error_type TEXT,
    account INTEGER REFERENCES accounts
);
CREATE TABLE IF NOT EXISTS source_records(
    digest TEXT PRIMARY KEY, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_sources(
    run INTEGER REFERENCES sync_runs, name TEXT, digest TEXT REFERENCES source_records,
    PRIMARY KEY(run, name)
);
CREATE TABLE IF NOT EXISTS snapshots(
    run INTEGER PRIMARY KEY REFERENCES sync_runs, account INTEGER NOT NULL REFERENCES accounts,
    observed_at TEXT NOT NULL, currency TEXT NOT NULL, total TEXT NOT NULL,
    cash TEXT NOT NULL, investments TEXT NOT NULL, has_positions INTEGER NOT NULL,
    UNIQUE(account, observed_at)
);
CREATE TABLE IF NOT EXISTS positions(
    run INTEGER REFERENCES snapshots, instrument TEXT, isin TEXT,
    quantity TEXT NOT NULL, value TEXT NOT NULL, cost TEXT, currency TEXT NOT NULL,
    PRIMARY KEY(run, instrument)
);
CREATE TABLE IF NOT EXISTS events(
    account INTEGER REFERENCES accounts, external_id TEXT, run INTEGER REFERENCES sync_runs,
    kind TEXT NOT NULL, occurred_at TEXT NOT NULL, amount TEXT NOT NULL,
    currency TEXT NOT NULL, instrument TEXT, quantity TEXT,
    PRIMARY KEY(account, external_id)
);
CREATE VIEW IF NOT EXISTS current_balances AS
    SELECT a.provider, a.label, s.* FROM snapshots s JOIN accounts a ON a.id=s.account
    WHERE s.observed_at=(SELECT MAX(observed_at) FROM snapshots WHERE account=s.account);
CREATE VIEW IF NOT EXISTS current_positions AS
    SELECT b.provider, b.label, b.observed_at, p.*
    FROM current_balances b JOIN positions p USING(run);
"""


def number(value):
    """Canonical fixed-point text, without Decimal context rounding."""
    if value is None:
        return None
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def utc(value):
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def now():
    return utc(datetime.now(UTC))


def connect(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    return db


def save(db: sqlite3.Connection, run: int, key: tuple, batch: Batch, previous):
    """Caller owns the transaction. Never rebind a label or overwrite a newer sync."""
    db.execute("INSERT INTO accounts(provider,label,external_id) VALUES(?,?,?) "
               "ON CONFLICT(provider,label) DO NOTHING", (*key, batch.account))
    account, identity, last = db.execute(
        "SELECT id,external_id,last_run FROM accounts WHERE provider=? AND label=?", key
    ).fetchone()
    if identity != batch.account or last != previous:
        raise ValueError("Account changed or concurrent sync completed")

    for name, payload in batch.raw.items():
        digest = hashlib.sha256(payload.encode()).hexdigest()
        db.execute("INSERT OR IGNORE INTO source_records VALUES(?,?)", (digest, payload))
        db.execute("INSERT INTO run_sources VALUES(?,?,?)", (run, name, digest))

    if s := batch.snapshot:
        stamp = utc(s.observed_at)
        # A timestamp identifies a single observation. Reject conflicting replays.
        values = (s.currency, number(s.total), number(s.cash), number(s.investments),
                  int(s.positions is not None))
        rows = sorted((p.instrument, p.isin, number(p.quantity), number(p.value),
                       number(p.cost), p.currency)
                      for p in s.positions or ())
        old = db.execute("SELECT run,currency,total,cash,investments,has_positions "
                         "FROM snapshots WHERE account=? AND observed_at=?", (account, stamp)).fetchone()
        if old:
            stored = db.execute("SELECT instrument,isin,quantity,value,cost,currency "
                                "FROM positions WHERE run=? ORDER BY instrument", (old[0],)).fetchall()
            if old[1:] != values or stored != rows:
                raise ValueError("Conflicting snapshot")
        else:
            db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?)", (run, account, stamp, *values))
            db.executemany("INSERT INTO positions VALUES(?,?,?,?,?,?,?)",
                           [(run, *row) for row in rows])

    for event in batch.events:
        identity = (account, event.external_id)
        values = (event.kind, utc(event.occurred_at), number(event.amount), event.currency,
                  event.instrument, number(event.quantity))
        old = db.execute("SELECT kind,occurred_at,amount,currency,instrument,quantity "
                         "FROM events WHERE account=? AND external_id=?", identity).fetchone()
        if old is None:
            db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)", (*identity, run, *values))
        elif old != values:
            raise ValueError("Conflicting event ID")

    db.execute("UPDATE accounts SET cursor=?,last_run=? WHERE id=?", (batch.cursor, run, account))
    db.execute("UPDATE sync_runs SET account=?,finished_at=? WHERE id=?", (account, now(), run))
