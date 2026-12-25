"""Pure share inventory replay. No cash, price, or network access."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

UTC = timezone.utc


@dataclass(frozen=True)
class Action:
    id: str
    source: str
    kind: str
    security: str
    target: str
    at: datetime
    zone: str
    ratio: Fraction

    @classmethod
    def parse(cls, row):
        security = row["isin"]
        target = row.get("target", security)
        kind = row["kind"]
        zone = row["zone"]
        if not all(isinstance(row[k], str) and row[k].strip() for k in ("id", "source")):
            raise ValueError("Missing action provenance")
        for code in (security, target):
            if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", code):
                raise ValueError("Invalid security identifier")
        if kind not in {"split", "stock_dividend", "rename", "merger", "spin_off"}:
            raise ValueError("Unsupported action")
        old, new = (Fraction(str(row[k])) for k in ("old", "new"))
        if min(old, new) <= 0 or (kind == "rename" and new != old):
            raise ValueError("Invalid ratio")
        if kind in {"merger", "spin_off"} and security == target:
            raise ValueError("Missing successor")
        if kind == "stock_dividend" and (new <= old or security != target):
            raise ValueError("Expected total shares after stock dividend")
        date = datetime.strptime(row["effective"], "%Y-%m-%d").date()
        at = datetime.combine(date, time.min, ZoneInfo(zone)).astimezone(UTC)
        return cls(row["id"], row["source"], kind, security, target, at, zone, new / old)


class Catalog:
    def __init__(self, rows):
        self.by_security = defaultdict(list)
        self.by_id = {}
        for row in rows:
            action = Action.parse(row)
            if action.id in self.by_id:
                if self.by_id[action.id] != action:
                    raise ValueError("Conflicting action ID")
                continue
            self.by_id[action.id] = action
            for key in {action.security, action.target}:
                self.by_security[key].append(action)

    @classmethod
    def load(cls, extra=None):
        rows = []
        for path in (Path(__file__).with_name("actions.json"), extra):
            if path:
                data = json.loads(Path(path).read_text(), parse_float=Decimal)
                if data["version"] != 1 or not isinstance(data["events"], list):
                    raise ValueError("Unsupported action catalog")
                rows.extend(data["events"])
        return cls(rows)

    def connected(self, security, start, end):
        """Close over changes of identity. Collapse duplicate economic events."""
        pending, ids, events = [security], set(), {}
        while pending:
            issuer = pending.pop()
            if issuer in ids:
                continue
            ids.add(issuer)
            for event in self.by_security.get(issuer, ()):
                if not start < event.at <= end:
                    continue
                pending.extend([event.security, event.target])
                key = event.at, event.security, event.target, event.ratio, event.kind
                events.setdefault(key, event)
        return ids, sorted(events.values(), key=lambda event: event.at)


@dataclass(frozen=True)
class Movement:
    symbol: str
    security: str | None
    at: datetime
    quantity: Fraction
    kind: str


@dataclass(frozen=True)
class Resolution:
    gaps: frozenset
    applied: tuple
    linked: frozenset


def _replay(movements, actions, expected):
    """Apply effective events before same-session fills. Require an exact final inventory."""
    balances = defaultdict(Fraction)
    applied = []
    explicit = defaultdict(list)
    for move in movements:
        if move.kind != "TRADE":
            explicit[move.security].append(move)
    covered = set()
    occupied = set()
    timeline = [(m.at, 1, m) for m in movements] + [(a.at, 0, a) for a in actions]
    for _, is_fill, item in sorted(timeline, key=lambda x: x[:2]):
        key = item.security
        if is_fill:
            balances[key] += item.quantity
            if balances[key] < 0:
                return None  # Long-only broker account. Do not repair a negative inventory.
            continue
        target = item.target
        keys = {(item.at, key), (item.at, target)}
        if occupied & keys:
            return None  # conflicting or order-dependent same-day events
        occupied.update(keys)
        # Broker deltas replace the reference on their own ex-date only.
        if item.kind in ("split", "stock_dividend") and key == target:
            zone = ZoneInfo(item.zone)
            day = item.at.astimezone(zone).date()
            types = {"STOCK_SPLIT"} if item.kind == "split" else {"STOCK_DIVIDENDS", "SCRIP_STOCK_DIVIDENDS"}
            booked = [m for m in explicit[key] if m.kind in types and m.at.astimezone(zone).date() == day]
            if booked:
                covered.update(booked)
                continue
        if not balances[key]:
            continue
        issued = balances[key] * item.ratio
        if item.kind != "spin_off":
            balances[key] = Fraction()
        balances[target] += issued
        applied.append(item)
    # Never layer inferred changes over an unpaired broker corporate action.
    if any(m not in covered for group in explicit.values() for m in group):
        return None
    if any(balances[k] != expected.get(k, 0) for k in set(balances) | set(expected)):
        return None
    return applied


def resolve(catalog, movements, positions, as_of):
    """positions maps listing to (ISIN, units). Reconcile each related set atomically."""
    if as_of.tzinfo is None:
        raise ValueError("Snapshot requires timezone")
    units = defaultdict(Fraction)
    identities = defaultdict(set)
    by_security = defaultdict(list)
    by_symbol = defaultdict(set)
    for m in movements:
        if m.at.tzinfo is None or m.at > as_of:
            raise ValueError("Execution outside snapshot")
        units[m.symbol] += m.quantity
        identities[m.symbol].add(m.security)
        by_security[m.security].append(m)
        by_symbol[m.security].add(m.symbol)
    for symbol, (security, _) in positions.items():
        identities[symbol].add(security)
        by_symbol[security].add(symbol)

    gaps = {s for s in identities if units[s] != positions.get(s, (None, 0))[1]}
    gaps.update(s for s, ids in identities.items() if len(ids - {None}) > 1)
    if not gaps or not movements:
        return Resolution(frozenset(gaps), (), frozenset())
    start = min(m.at for m in movements)
    used, linked, visited = [], set(), set()
    for symbol in sorted(gaps):
        if symbol in visited or not all(identities[symbol]):
            continue
        security = min(identities[symbol])
        ids, actions = catalog.connected(security, start, as_of)
        symbols = {s for i in ids for s in by_symbol[i]}
        visited.update(symbols)
        if any(not identities[s] <= ids for s in symbols):
            continue
        expected = {}
        for s in symbols & positions.keys():
            key, amount = positions[s]
            if key in expected:
                break  # Multiple current listings for the same security.
            expected[key] = Fraction(amount)
        else:
            group = [m for i in ids for m in by_security[i]]
            if not group:
                continue
            # Only consolidate old and new tickers when their activity does not overlap.
            if any(len(by_symbol[i]) > 1 and not _renames(by_security[i], positions, i, actions, as_of)
                   for i in ids):
                continue
            if any(len(identities[s]) > 1 and not _transitions(group, positions, s, actions, as_of)
                   for s in symbols):
                continue
            applied = _replay(group, actions, expected)
            if applied is not None:
                gaps.difference_update(symbols)
                used.extend(applied)
                if len(symbols) > 1 or any(a.security != a.target for a in applied):
                    linked.update(symbols)
    return Resolution(frozenset(gaps), tuple(used), frozenset(linked))


def _renames(movements, positions, security, actions, as_of):
    points = [(m.at, m.symbol) for m in movements]
    points.extend((as_of, symbol) for symbol, (key, _) in positions.items() if key == security)
    points.sort()
    changes = {a.at for a in actions if a.kind == "rename" and a.security == security == a.target}
    return all(old == new or any(left < at <= right for at in changes)
               for (left, old), (right, new) in zip(points, points[1:]))


def _transitions(group, positions, symbol, actions, as_of):
    points = [(m.at, m.security) for m in group if m.symbol == symbol]
    if symbol in positions:
        points.append((as_of, positions[symbol][0]))
    points.sort()
    return all(old == new or any(left < a.at <= right and a.security == old
                                 and a.target == new and a.kind != "spin_off" for a in actions)
               for (left, old), (right, new) in zip(points, points[1:]))
