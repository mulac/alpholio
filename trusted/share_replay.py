"""Export only mismatching tickers. The bundle is pseudonymous and sensitive."""

import base64
import json
import os
import secrets
import sys
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trusted import history, replay_analysis, replay_io

KINDS = frozenset({
    "TRADE", "STOCK_SPLIT", "STOCK_DISTRIBUTION", "FOP", "FOP_CORRECTION",
    "CUSTOM_STOCK_DISTRIBUTION", "EQUITY_RIGHTS", "SCRIP_STOCK_DIVIDENDS",
    "STOCK_DIVIDENDS", "STOCK_ACQUISITION", "CASH_AND_STOCK_ACQUISITION", "SPIN_OFF",
})


def token_map():
    return defaultdict(lambda: secrets.token_hex(12))


def identifier(value):
    if type(value) is not int:
        raise ValueError
    return value


def instrument_id(item, aliases):
    isin = (item.get("instrument") or {}).get("isin")
    return aliases[isin] if isinstance(isin, str) and isin else None


def capture(orders, positions):
    """Reproduce the audit's exact per-ticker calculation. No source objects escape."""
    if not isinstance(positions, list):
        raise ValueError
    listings, securities, parents, fills = (token_map() for _ in range(4))
    observed = {}
    identities = {}
    for item in positions:
        symbol = history.ticker(item)
        if symbol in observed:
            raise ValueError
        observed[symbol] = history.number(item["quantity"])
        identities[symbol] = instrument_id(item, securities)

    # Reuse the pinned ledger for deduplication and direction. No cash feeds are read.
    ledger = history.Ledger("unused")
    records = {}
    for item in orders:
        ledger.add("orders", item)
        fill = item.get("fill")
        if not fill:
            continue
        order = item["order"]
        symbol = history.ticker(order)
        fid = identifier(fill["id"])
        stamp = datetime.fromisoformat(fill["filledAt"])
        kind = fill["type"]
        total = order.get("filledQuantity")
        row = {
            "listing": listings[symbol], "security": instrument_id(order, securities),
            "order": parents[identifier(order["id"])], "fill": fills[fid],
            "day": history.day(fill["filledAt"]).isoformat(),
            "side": order["side"],  # BUY or SELL, checked by Ledger.add
            "kind": kind if kind in KINDS else "OTHER",
            "quantity": str(history.number(fill["quantity"])),
            "order_filled": str(history.number(total)) if total is not None else None,
        }
        if fid in records and records[fid] != (stamp, symbol, row):
            raise ValueError
        records[fid] = stamp, symbol, row

    affected = sorted(s for s in set(ledger.units) | set(observed)
                      if ledger.units.get(s, 0) != observed.get(s, 0))
    wanted = set(affected)
    instruments = [
        {"listing": listings[s], "security": identities.get(s),
         "quantity": str(observed[s]) if s in observed else None}
        for s in affected
    ]
    # Stable per-export order without exposing ticker sort order or intraday timestamps.
    instruments.sort(key=lambda p: p["listing"])
    rows = [row for _, symbol, row in sorted(records.values(), key=lambda r: r[0])
            if symbol in wanted]
    return {"version": 1, "positions": instruments, "fills": rows}


def download(key, secret):
    auth = "Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode()
    orders = list(history.pages("orders", auth))
    conn = history.collect.HTTPSConnection(history.collect.HOST, timeout=20)
    try:
        positions = json.loads(history.collect.read(conn, "positions", auth), parse_float=Decimal)
    finally:
        conn.close()
    return capture(orders, positions)


def main():
    key = os.environ.pop("KEY", "")
    secret = os.environ.pop("SECRET", "")
    if not key or not secret:
        return "MISSING"
    try:
        bundle = download(key, secret)
        flags = replay_analysis.classify(bundle)
    except history.collect.Rejected as exc:
        return "ACCESS" if exc.args == ("AUTH",) else "HTTP"
    except OSError:
        return "NETWORK"
    except Exception:
        return "INCOMPLETE"
    if os.environ.get("EXPORT_REPLAY") == "true" and bundle["positions"]:
        try:
            replay_io.seal(bundle, Path("share-replay.p7m"))
        except Exception:
            return "EXPORT_FAILED"
    return flags


if __name__ == "__main__":
    result = main()
    print("ALPHOLIO_REPLAY_V1", result)
    sys.exit(0 if result == "EXACT" or result.startswith("GAP ") else 1)
