import hashlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from alpholio.core.models import Batch
from alpholio.flows import classify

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
CREATE TABLE IF NOT EXISTS statement_periods(
    run INTEGER PRIMARY KEY REFERENCES sync_runs, account INTEGER NOT NULL REFERENCES accounts,
    start_date TEXT NOT NULL, end_date TEXT NOT NULL, CHECK(start_date<=end_date)
);
CREATE VIEW IF NOT EXISTS statement_gaps AS
    WITH periods AS (
        SELECT account,start_date,
            max(end_date) OVER (PARTITION BY account ORDER BY start_date,end_date,run
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prior_end
        FROM statement_periods
    )
    SELECT a.provider,a.label,date(prior_end,'+1 day') AS missing_from,
           date(start_date,'-1 day') AS missing_to
    FROM periods p JOIN accounts a ON p.account=a.id
    WHERE start_date>date(prior_end,'+1 day');
CREATE TABLE IF NOT EXISTS balance_parts(
    run INTEGER REFERENCES snapshots, component TEXT, kind TEXT NOT NULL,
    name TEXT NOT NULL, amount TEXT NOT NULL, PRIMARY KEY(run,component)
);
CREATE TABLE IF NOT EXISTS event_details(
    account INTEGER, external_id TEXT, status TEXT NOT NULL, description TEXT,
    category TEXT, fx_to_base TEXT, fx_target TEXT, flow_type TEXT,
    excluded INTEGER NOT NULL DEFAULT 0,
    transfer_pair_id TEXT,
    internal_transfer INTEGER NOT NULL DEFAULT 0,
    manual INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    exclude_locked INTEGER NOT NULL DEFAULT 0,
    scheme TEXT,
    counterparty TEXT,
    reference TEXT,
    PRIMARY KEY(account,external_id),
    FOREIGN KEY(account,external_id) REFERENCES events(account,external_id)
);
CREATE TABLE IF NOT EXISTS cashflow_ids(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account INTEGER NOT NULL,
    external_id TEXT NOT NULL,
    UNIQUE(account, external_id),
    FOREIGN KEY(account, external_id) REFERENCES events(account, external_id)
);
CREATE TABLE IF NOT EXISTS transfer_decisions(
    decision TEXT NOT NULL CHECK(decision IN ('forced','forbidden','external')),
    first_id INTEGER NOT NULL REFERENCES cashflow_ids(id) ON DELETE CASCADE,
    second_id INTEGER NOT NULL REFERENCES cashflow_ids(id) ON DELETE CASCADE,
    note TEXT,
    PRIMARY KEY(first_id,second_id)
);
CREATE VIEW IF NOT EXISTS current_balances AS
    SELECT a.provider, a.label, s.* FROM snapshots s JOIN accounts a ON a.id=s.account
    WHERE s.observed_at=(SELECT MAX(observed_at) FROM snapshots WHERE account=s.account);
CREATE VIEW IF NOT EXISTS current_balance_parts AS
    SELECT b.provider, b.label, b.observed_at, b.currency, p.*
    FROM current_balances b JOIN balance_parts p USING(run);
CREATE VIEW IF NOT EXISTS current_positions AS
    SELECT b.provider, b.label, b.observed_at, p.*
    FROM current_balances b JOIN positions p USING(run);
CREATE VIEW IF NOT EXISTS provider_status AS
    SELECT a.provider, a.label, a.external_id, a.cursor, a.last_run,
        (SELECT finished_at FROM sync_runs r
         WHERE r.provider=a.provider AND r.label=a.label
           AND r.error_type IS NULL AND r.finished_at IS NOT NULL
         ORDER BY r.id DESC LIMIT 1) AS last_success_at,
        (SELECT started_at FROM sync_runs r
         WHERE r.provider=a.provider AND r.label=a.label
         ORDER BY r.id DESC LIMIT 1) AS last_started_at,
        (SELECT finished_at FROM sync_runs r
         WHERE r.provider=a.provider AND r.label=a.label
         ORDER BY r.id DESC LIMIT 1) AS last_finished_at,
        (SELECT error_type FROM sync_runs r
         WHERE r.provider=a.provider AND r.label=a.label
         ORDER BY r.id DESC LIMIT 1) AS last_error,
        (SELECT count(*) FROM events e WHERE e.account=a.id) AS events
    FROM accounts a;
CREATE TABLE IF NOT EXISTS strategy_presets(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    weights TEXT NOT NULL,
    benchmark TEXT NOT NULL DEFAULT 'VWRL',
    rebalance TEXT NOT NULL DEFAULT 'on_flow',
    cost_bps INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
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


def migrate(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(event_details)")}
    if "flow_type" not in columns:
        db.execute("ALTER TABLE event_details ADD COLUMN flow_type TEXT")
    if "fx_target" not in columns:
        # Only the observation from the original import can identify this rate.
        db.execute("ALTER TABLE event_details ADD COLUMN fx_target TEXT")
        db.execute("""
            UPDATE event_details SET fx_target=(
                SELECT s.currency FROM events e JOIN snapshots s ON s.run=e.run
                WHERE e.account=event_details.account AND e.external_id=event_details.external_id
            ) WHERE fx_to_base IS NOT NULL
        """)
        db.execute("DROP VIEW IF EXISTS posted_events")
    extras = (
        ("excluded", "INTEGER NOT NULL DEFAULT 0"),
        ("transfer_pair_id", "TEXT"),
        ("internal_transfer", "INTEGER NOT NULL DEFAULT 0"),
        ("manual", "INTEGER NOT NULL DEFAULT 0"),
        ("note", "TEXT"),
        ("exclude_locked", "INTEGER NOT NULL DEFAULT 0"),
        ("scheme", "TEXT"),
        ("counterparty", "TEXT"),
        ("reference", "TEXT"),
    )
    for name, decl in extras:
        if name not in columns:
            db.execute(f"ALTER TABLE event_details ADD COLUMN {name} {decl}")
    db.execute("""
        CREATE TABLE IF NOT EXISTS cashflow_ids(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account INTEGER NOT NULL,
            external_id TEXT NOT NULL,
            UNIQUE(account, external_id),
            FOREIGN KEY(account, external_id) REFERENCES events(account, external_id)
        )
    """)
    db.execute("""
        INSERT OR IGNORE INTO cashflow_ids(account, external_id)
        SELECT account, external_id FROM events
    """)
    db.executescript("""
CREATE VIEW IF NOT EXISTS posted_events AS
    SELECT a.provider, a.label, e.*, d.description, d.category, d.fx_to_base, d.fx_target
    FROM events e JOIN accounts a ON a.id=e.account
    LEFT JOIN event_details d ON d.account=e.account AND d.external_id=e.external_id
    WHERE coalesce(d.status,'posted')='posted';
""")
    from alpholio.market.cache import ensure_price_tables
    ensure_price_tables(db)
    db.execute("DROP VIEW IF EXISTS provider_status")
    db.executescript("""
CREATE VIEW IF NOT EXISTS provider_status AS
    SELECT a.provider, a.label, a.external_id, a.cursor, a.last_run,
        (SELECT finished_at FROM sync_runs r
         WHERE r.provider=a.provider AND r.label=a.label
           AND r.error_type IS NULL AND r.finished_at IS NOT NULL
         ORDER BY r.id DESC LIMIT 1) AS last_success_at,
        (SELECT started_at FROM sync_runs r
         WHERE r.provider=a.provider AND r.label=a.label
         ORDER BY r.id DESC LIMIT 1) AS last_started_at,
        (SELECT finished_at FROM sync_runs r
         WHERE r.provider=a.provider AND r.label=a.label
         ORDER BY r.id DESC LIMIT 1) AS last_finished_at,
        (SELECT error_type FROM sync_runs r
         WHERE r.provider=a.provider AND r.label=a.label
         ORDER BY r.id DESC LIMIT 1) AS last_error,
        (SELECT count(*) FROM events e WHERE e.account=a.id) AS events
    FROM accounts a;
CREATE TABLE IF NOT EXISTS strategy_presets(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    weights TEXT NOT NULL,
    benchmark TEXT NOT NULL DEFAULT 'VWRL',
    rebalance TEXT NOT NULL DEFAULT 'on_flow',
    cost_bps INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
""")


SCHEMA_VERSION = 1


def connect(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys=ON")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        db.close()
        raise ValueError("Ledger schema is newer than this Alpholio version")
    if version < SCHEMA_VERSION:
        try:
            db.executescript(SCHEMA)
            migrate(db)
            from alpholio.transfers import reconcile_transfers
            with db:
                reconcile_transfers(db)
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        except Exception:
            db.close()
            raise
    return db


def readonly_connect(path):
    """Open an existing ledger without creating files or running migrations."""
    target = Path(path)
    if not target.is_file():
        return None
    db = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("PRAGMA query_only=ON")
    return db


def report_connection(path):
    """Hold a consistent snapshot across all queries in one report."""
    db = readonly_connect(path)
    if db is None:
        db = connect(":memory:")
        db.execute("PRAGMA query_only=ON")
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        db.close()
        raise ValueError("Ledger schema mismatch. Start the current server to migrate before reporting.")
    db.execute("BEGIN")
    return db


def _check_unidentified_rows(db, account, batch):
    """A restated anonymous movement must not silently become an extra event."""
    start, end = batch.statement_period
    zone = batch.snapshot.observed_at.tzinfo
    incoming = {event.external_id for event in batch.events}
    for identity, stamp in db.execute(
        "SELECT external_id,occurred_at FROM events WHERE account=? AND external_id LIKE '%:derived:%'",
        (account,),
    ):
        day = datetime.fromisoformat(stamp).astimezone(zone).date()
        if start <= day <= end and identity not in incoming:
            raise ValueError("Unidentified IBKR history changed. Reconcile the overlapping statement")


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

    if batch.statement_period:
        start, end = batch.statement_period
        if key[0] == "ibkr":
            _check_unidentified_rows(db, account, batch)
        db.execute("INSERT INTO statement_periods VALUES(?,?,?,?)",
                   (run, account, start.isoformat(), end.isoformat()))

    if s := batch.snapshot:
        stamp = utc(s.observed_at)
        # A timestamp identifies a single observation. Reject conflicting replays.
        values = (s.currency, number(s.total), number(s.cash), number(s.investments),
                  int(s.positions is not None))
        rows = sorted((p.instrument, p.isin, number(p.quantity), number(p.value),
                       number(p.cost), p.currency)
                      for p in s.positions or ())
        parts = sorted((p.component, p.kind, p.name, number(p.amount)) for p in s.parts)
        old = db.execute("SELECT run,currency,total,cash,investments,has_positions "
                         "FROM snapshots WHERE account=? AND observed_at=?", (account, stamp)).fetchone()
        if old:
            stored = db.execute("SELECT instrument,isin,quantity,value,cost,currency "
                                "FROM positions WHERE run=? ORDER BY instrument", (old[0],)).fetchall()
            previous_parts = db.execute("SELECT component,kind,name,amount FROM balance_parts "
                                        "WHERE run=? ORDER BY component", (old[0],)).fetchall()
            if old[1:] != values or stored != rows or parts != previous_parts:
                raise ValueError("Conflicting snapshot")
        else:
            db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?)", (run, account, stamp, *values))
            db.executemany("INSERT INTO positions VALUES(?,?,?,?,?,?,?)",
                           [(run, *row) for row in rows])

            db.executemany("INSERT INTO balance_parts VALUES(?,?,?,?,?)",
                           [(run, *row) for row in parts])

    seen = {}
    for event in batch.events:
        prior = seen.get(event.external_id)
        if prior is None:
            seen[event.external_id] = event
        elif prior != event:
            raise ValueError("Conflicting event ID")
    for event in seen.values():
        identity = (account, event.external_id)
        values = (event.kind, utc(event.occurred_at), number(event.amount), event.currency,
                  event.instrument, number(event.quantity))
        old = db.execute("SELECT kind,occurred_at,amount,currency,instrument,quantity "
                         "FROM events WHERE account=? AND external_id=?", identity).fetchone()
        details = (event.status, event.description, event.category, number(event.fx_to_base),
                   event.scheme, event.counterparty, event.reference,
                   event.fx_target if event.fx_to_base is not None else None)
        flow_type = classify(key[0], event.kind, event.amount, event.category, event.description)
        previous_details = db.execute(
            "SELECT status,description,category,fx_to_base,scheme,counterparty,reference,fx_target "
            "FROM event_details WHERE account=? AND external_id=?", identity
        ).fetchone()
        if (previous_details and previous_details[-1] is None and details[-1]
                and previous_details[:-1] == details[:-1] and old == values):
            # Exact re-import can establish an unverified historical pair.
            db.execute("UPDATE event_details SET fx_target=? WHERE account=? AND external_id=?",
                       (details[-1], *identity))
            previous_details = details
        if old is None:
            db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)", (*identity, run, *values))
        elif old == values and (previous_details or ("posted",) + (None,) * 7) == details:
            db.execute("UPDATE event_details SET flow_type=? WHERE account=? AND external_id=?",
                       (flow_type, *identity))
            db.execute("INSERT OR IGNORE INTO cashflow_ids(account, external_id) VALUES(?,?)", identity)
            continue
        elif (key[0] == "monzo" and old[1] == values[1] and old[3] == values[3]
              and previous_details and (previous_details[0] == "pending"
                  or (previous_details[0] == "posted" and event.status == "reversed")
                  or (old == values and previous_details[0] == event.status))):
            # Monzo updates authorisations in place. Earlier provider responses stay immutable.
            db.execute("UPDATE events SET run=?,kind=?,occurred_at=?,amount=?,currency=?,"
                       "instrument=?,quantity=? WHERE account=? AND external_id=?",
                       (run, *values, *identity))
        else:
            raise ValueError("Conflicting event ID")
        prior_flags = db.execute(
            "SELECT excluded, transfer_pair_id, internal_transfer, manual, note, exclude_locked "
            "FROM event_details WHERE account=? AND external_id=?", identity
        ).fetchone()
        db.execute("INSERT OR REPLACE INTO event_details(account,external_id,status,description,"
                   "category,fx_to_base,scheme,counterparty,reference,fx_target,flow_type,excluded,"
                   "transfer_pair_id,internal_transfer,manual,note,exclude_locked) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (*identity, *details, flow_type, *(prior_flags or (0, None, 0, 0, None, 0))))
        db.execute("INSERT OR IGNORE INTO cashflow_ids(account, external_id) VALUES(?,?)", identity)

    db.execute("UPDATE accounts SET cursor=?,last_run=? WHERE id=?", (batch.cursor, run, account))
    db.execute("UPDATE sync_runs SET account=?,finished_at=? WHERE id=?", (account, now(), run))
