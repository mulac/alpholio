"""Named allocation presets stored in the local SQLite ledger."""

from alpholio.backtest.engine import parse_weights
from alpholio.database import now

MAX_PRESETS = 40
MAX_NAME = 80
REBALANCE = {"on_flow", "monthly", "never"}


class PresetError(ValueError):
    pass


def _clean_name(value):
    name = " ".join(str(value or "").split())
    if not name or len(name) > MAX_NAME:
        raise PresetError("Preset name must be 1 to 80 characters")
    return name


def _weights_text(value):
    if isinstance(value, dict):
        value = ",".join(f"{key}:{weight}" for key, weight in value.items())
    text = str(value or "").strip()
    parse_weights(text)
    return text


def _row(item):
    return dict(
        id=item[0], name=item[1], weights=item[2], benchmark=item[3],
        rebalance=item[4], cost_bps=item[5], created_at=item[6],
    )


def list_presets(db):
    rows = db.execute(
        "SELECT id, name, weights, benchmark, rebalance, cost_bps, created_at "
        "FROM strategy_presets ORDER BY name COLLATE NOCASE, id"
    ).fetchall()
    return [_row(row) for row in rows]


def save_preset(db, payload):
    name = _clean_name(payload.get("name"))
    weights = _weights_text(payload.get("weights"))
    benchmark = str(payload.get("benchmark") or "VWRL").strip().upper() or "VWRL"
    rebalance = str(payload.get("rebalance") or "on_flow").strip() or "on_flow"
    if rebalance not in REBALANCE:
        raise PresetError("Unknown rebalance rule")
    try:
        cost_bps = int(payload.get("cost_bps") or 0)
    except (TypeError, ValueError):
        raise PresetError("Invalid costs") from None
    if not 0 <= cost_bps < 10000:
        raise PresetError("Invalid costs")
    count = db.execute("SELECT count(*) FROM strategy_presets").fetchone()[0]
    existing = db.execute(
        "SELECT id FROM strategy_presets WHERE name=? COLLATE NOCASE", (name,)
    ).fetchone()
    if existing is None and count >= MAX_PRESETS:
        raise PresetError("Too many saved presets")
    stamp = now()
    if existing:
        db.execute(
            "UPDATE strategy_presets SET name=?, weights=?, benchmark=?, rebalance=?, "
            "cost_bps=? WHERE id=?",
            (name, weights, benchmark, rebalance, cost_bps, existing[0]),
        )
        preset_id = existing[0]
    else:
        preset_id = db.execute(
            "INSERT INTO strategy_presets(name, weights, benchmark, rebalance, cost_bps, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (name, weights, benchmark, rebalance, cost_bps, stamp),
        ).lastrowid
    db.commit()
    row = db.execute(
        "SELECT id, name, weights, benchmark, rebalance, cost_bps, created_at "
        "FROM strategy_presets WHERE id=?",
        (preset_id,),
    ).fetchone()
    return _row(row)


def delete_preset(db, preset_id):
    try:
        identity = int(preset_id)
    except (TypeError, ValueError):
        raise PresetError("Unknown preset") from None
    cursor = db.execute("DELETE FROM strategy_presets WHERE id=?", (identity,))
    db.commit()
    if cursor.rowcount != 1:
        raise PresetError("Unknown preset")
    return dict(ok=True, id=identity)
