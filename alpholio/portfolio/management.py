from decimal import Decimal

from alpholio.custodians.base import Provider
from alpholio.database import now, save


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
        return batch
    except Exception as exc:
        with db:
            db.execute("UPDATE sync_runs SET error_type=?,finished_at=? WHERE id=?",
                       (type(exc).__name__, now(), run))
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
