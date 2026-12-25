"""Pure offline analysis. Hypotheses never adjust a holding or relax reconciliation."""

from collections import defaultdict
from decimal import Decimal as D
from itertools import groupby


def signed(row):
    return {"BUY": 1, "SELL": -1}[row["side"]] * abs(D(row["quantity"]))


def split_candidate(rows, gap):
    """Can one common split between observed days explain the entire residual?"""
    balance = D(0)
    for _, group in groupby(rows, key=lambda r: r["day"]):
        balance += sum(signed(row) for row in group)
        if balance > 0 and balance + gap > 0:
            for factor in (2, 3, 4, 5, 10, 15, 20, 25, 50, 100):
                if balance * factor == balance + gap or (balance + gap) * factor == balance:
                    return True
    return False


def analyse(bundle):
    if bundle["version"] != 1:
        raise ValueError("Unsupported format")
    positions = {p["listing"]: p for p in bundle["positions"]}
    if len(positions) != len(bundle["positions"]):
        raise ValueError("Duplicate listing")
    rows = defaultdict(list)
    groups = defaultdict(list)
    seen = set()
    for row in bundle["fills"]:
        if row["fill"] in seen or row["listing"] not in positions:
            raise ValueError("Invalid fill link")
        seen.add(row["fill"])
        rows[row["listing"]].append(row)
        groups[row["order"]].append(row)

    flags = set()
    for parts in groups.values():
        totals = {abs(D(p["order_filled"])) for p in parts if p["order_filled"] is not None}
        if totals and totals != {sum(abs(signed(p)) for p in parts)}:
            flags.add("ORDER_TOTAL")

    residuals = {}
    by_security = defaultdict(list)
    for symbol, position in positions.items():
        events = rows[symbol]
        actual = D(position["quantity"] or "0")
        balance = D(0)
        for row in events:
            balance += signed(row)
            if balance < 0:
                flags.add("NEGATIVE_PREFIX")
        gap = actual - balance
        if not gap:
            continue
        residuals[symbol] = gap
        if not events:
            flags.add("NO_FILLS")
        if position["quantity"] is None:
            flags.add("NO_OPEN_POSITION")
        if abs(gap) <= D("0.000001"):
            flags.add("MICRO_RESIDUAL")
        if any(r["kind"] != "TRADE" for r in events):
            flags.add("NON_TRADE")
            if actual == sum(signed(r) for r in events if r["kind"] == "TRADE"):
                flags.add("TRADES_ALONE")
        if split_candidate(events, gap):
            flags.add("SPLIT_PATTERN")
        ids = {r["security"] for r in events} | {position["security"]}
        ids.discard(None)
        if len(ids) > 1:
            flags.add("IDENTITY_CHANGE")
        elif ids:
            by_security[next(iter(ids))].append(gap)
    if any(len(gaps) > 1 and sum(gaps) == 0 for gaps in by_security.values()):
        flags.add("OFFSET_SAME_SECURITY")
    return residuals, sorted(flags)


def classify(bundle):
    residuals, flags = analyse(bundle)
    if not residuals:
        return "EXACT"
    return "GAP " + (" ".join(flags) or "UNCLASSIFIED")
