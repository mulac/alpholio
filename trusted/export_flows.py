"""Private host only. Never run in CI. Output contains private financial data."""

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trusted import history


def export(ledger, summary, positions, snapshot, symbol, today):
    shares, cash = ledger.reconcile(summary, positions)
    if (shares not in ("EXACT", "EXACT_WITH_EVENTS") or cash != "EXACT"
            or snapshot != "EXACT_EXACT"):
        raise ValueError("Unreconciled history")
    # In-kind movements need an independently valued external flow.
    for (feed, _), record in ledger.seen.items():
        if feed == "orders" and record[3]["type"] not in ("TRADE", "STOCK_SPLIT"):
            raise ValueError("Review non-cash movements before comparing")
    replaced = None
    flows = ledger.external
    if symbol:
        if symbol in ledger.resolution.linked:
            raise ValueError("Linked securities require a combined cash-flow history")
        if symbol not in ledger.sleeves:
            raise ValueError("Unknown holding")
        flows = ledger.sleeves[symbol]
        replaced = next((history.number(p["walletImpact"]["currentValue"])
                         for p in positions if history.ticker(p) == symbol), 0)
    return {
        "as_of": today.isoformat(), "currency": ledger.currency,
        "actual": str(summary["totalValue"]),
        "replaced": str(replaced) if replaced is not None else None,
        "flows": {day.isoformat(): str(amount) for day, amount in flows.items()},
    }


def main():
    if os.environ.get("CI") or len(sys.argv) not in (2, 3):
        raise SystemExit("Private use only: export_flows.py NEW_PATH [TICKER]")
    os.umask(0o077)
    data = history.download(os.environ.pop("KEY"), os.environ.pop("SECRET"))
    result = export(*data, sys.argv[2] if len(sys.argv) == 3 else None,
                    datetime.now(ZoneInfo("Europe/London")).date())
    with open(sys.argv[1], "x", encoding="utf8") as output:
        json.dump(result, output)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("Export unavailable. Check permissions, reconciliation and non-cash movements.") from None
