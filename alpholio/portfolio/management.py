import re
from decimal import Decimal

from alpholio.custodians.base import Provider
from alpholio.database import now, save
from alpholio.transfers import reconcile_transfers

ERROR_LIMIT = 240
_TOKEN_QUERY = re.compile(r"([?&]t=)[^&\s]+", re.I)


def sync_error_text(exc):
    """Store a redacted class-and-message string. Never persist tokens."""
    text = f"{type(exc).__name__}: {exc}".strip()
    text = _TOKEN_QUERY.sub(r"\1[redacted]", text)
    text = " ".join(text.split())
    if len(text) > ERROR_LIMIT:
        text = text[: ERROR_LIMIT - 1] + "…"
    return text or type(exc).__name__


def sync(db, provider: Provider):
    key = (provider.provider, provider.label)
    with db:
        run = db.execute("INSERT INTO sync_runs(provider,label,started_at) VALUES(?,?,?)",
                         (*key, now())).lastrowid
        cursor, previous = db.execute(
            "SELECT cursor,last_run FROM accounts WHERE provider=? AND label=?", key
        ).fetchone() or (None, None)
    try:
        batch = provider.sync(cursor)
        with db:
            save(db, run, key, batch, previous)
            if batch.events:
                reconcile_transfers(db)
        return batch
    except Exception as exc:
        with db:
            db.execute("UPDATE sync_runs SET error_type=?,finished_at=? WHERE id=?",
                       (sync_error_text(exc), now(), run))
        raise


def differences(snapshot):
    """Report discrepancies in account currency without changing broker figures."""
    accruals = sum(p.amount for p in snapshot.parts if p.kind == "accrual")
    result = {"total": snapshot.total - snapshot.cash - snapshot.investments - accruals}
    cash = [p.amount for p in snapshot.parts if p.kind == "cash"]
    if cash:
        result["cash"] = snapshot.cash - sum(cash)
    if snapshot.positions is not None:
        result["investments"] = snapshot.investments - sum(
            (p.value for p in snapshot.positions), Decimal(0)
        )
    return {name: amount for name, amount in result.items() if amount}
