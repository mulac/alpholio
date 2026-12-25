"""Run with python3 -I -S trusted/history.py from an audited revision."""

import base64
import json
import os
import sys
import time
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import collect
else:
    from trusted import collect

D = Decimal
number = collect.number
FEEDS = ("orders", "transactions", "dividends")


def pages(feed, auth):
    if feed not in FEEDS:
        raise ValueError
    base = "history/" + feed
    path = base + "?limit=50"
    visited = set()
    while path:
        if path in visited or len(visited) >= 2000:
            raise ValueError
        visited.add(path)
        for attempt in range(3):
            connection = collect.HTTPSConnection(collect.HOST, timeout=20)
            try:
                body = collect.read(connection, path, auth)
                break
            except collect.Rejected as exc:
                if exc.args != ("RATE_LIMIT",) or attempt == 2:
                    raise
                time.sleep(62)
            finally:
                connection.close()
        page = json.loads(body, parse_float=D)
        if not isinstance(page["items"], list):
            raise ValueError
        yield from page["items"]
        link = page.get("nextPagePath")
        if link is None:
            return
        parsed = urlsplit(link)
        if (parsed.scheme or parsed.netloc or parsed.fragment or not parsed.query
                or parsed.path != collect.PREFIX + base):
            raise ValueError
        path = base + "?" + parsed.query
        if len(visited) % 20 == 0:
            time.sleep(61)


def day(timestamp):
    stamp = datetime.fromisoformat(timestamp)
    if stamp.tzinfo is None:
        raise ValueError
    return stamp.astimezone(ZoneInfo("Europe/London")).date()


def ticker(order):
    symbol = order.get("ticker") or order["instrument"]["ticker"]
    if not isinstance(symbol, str) or not symbol:
        raise ValueError
    return symbol


# First session trading on the new basis, in the listing's exchange timezone.
# https://ir.tesla.com/press-release/tesla-announces-five-one-stock-split
# https://www.sec.gov/Archives/edgar/data/1318605/000156459022028207/tsla-ex991_6.htm
SPLITS = {
    "US88160R1014": ("America/New_York", (
        (date(2020, 8, 31), 5),
        (date(2022, 8, 25), 3),
    )),
}


def isin(row):
    return (row.get("instrument") or {}).get("isin")


def split_quantity(security, timestamp, signed_units):
    """Express a historical execution in current units. Never adjust cash."""
    timezone, events = SPLITS[security]
    stamp = datetime.fromisoformat(timestamp)
    if stamp.tzinfo is None:
        raise ValueError("Missing execution offset")
    session = stamp.astimezone(ZoneInfo(timezone)).date()
    for effective, factor in events:
        if session < effective:
            signed_units *= factor
    return signed_units


class Ledger:
    def __init__(self, currency):
        self.currency = currency
        self.units = defaultdict(Decimal)
        self.trades = defaultdict(Decimal)
        self.split_units = defaultdict(Decimal)
        self.identifiers = defaultdict(set)
        self.cash = D(0)
        self.external = defaultdict(Decimal)
        self.sleeves = defaultdict(lambda: defaultdict(Decimal))
        self.seen = {}
        self.unsupported = set()
        self.cash_ready = True

    def add(self, feed, item):
        if feed == "orders":
            order, fill = item["order"], item.get("fill")
            if not fill:
                if (order["status"] in ("CANCELLED", "REJECTED", "REPLACED")
                        and not order.get("filledQuantity") and not order.get("filledValue")):
                    return
                raise ValueError
            identity = fill["id"]
            record = (order["id"], ticker(order), order["side"], fill)
        else:
            identity = item["reference"]
            record = item
        if identity is None or identity == "":
            raise ValueError
        key = feed, identity
        if key in self.seen:
            if record != self.seen[key]:
                raise ValueError
            return
        self.seen[key] = record
        if feed == "orders":
            symbol = ticker(order)
            sign = {"BUY": 1, "SELL": -1}[order["side"]]
            qty = sign * abs(number(fill["quantity"]))
            self.units[symbol] += qty
            security = isin(order)
            self.identifiers[symbol].add(security)
            if fill["type"] == "TRADE":
                self.trades[symbol] += qty
                if security in SPLITS:
                    self.split_units[symbol] += split_quantity(security, fill["filledAt"], qty)
            else:
                self.unsupported.add(symbol)
            wallet = fill.get("walletImpact") or {}
            if wallet.get("currency") != self.currency or wallet.get("netValue") is None:
                self.cash_ready = False
                return
            # Net wallet amounts already include charges. Do not deduct them twice.
            amount = -sign * abs(number(wallet["netValue"]))
            self.sleeves[symbol][day(fill["filledAt"])] -= amount
        else:
            if item["currency"] != self.currency:
                self.cash_ready = False
                return
            amount = number(item["amount"])
            if feed == "transactions":
                kind = item["type"]
                if kind in ("DEPOSIT", "WITHDRAW", "FEE"):
                    amount = abs(amount) * (1 if kind == "DEPOSIT" else -1)
                if kind in ("DEPOSIT", "WITHDRAW", "TRANSFER"):
                    self.external[day(item["dateTime"])] += amount
                elif kind not in ("FEE", "INTEREST_ON_FREE_CASH", "LENDING_INTEREST"):
                    self.cash_ready = False
            elif feed == "dividends":
                self.sleeves[ticker(item)][day(item["paidOn"])] -= amount
            else:
                raise ValueError
        self.cash += amount

    def unmatched(self, positions):
        """Prefer explicit events. Apply the full published calendar only on exact agreement."""
        actual = {ticker(p): number(p["quantity"]) for p in positions}
        if len(actual) != len(positions):
            raise ValueError("Duplicate position")
        ids = {ticker(p): isin(p) for p in positions}
        gaps = set()
        for symbol in set(self.units) | set(actual):
            expected = actual.get(symbol, 0)
            if self.units.get(symbol, 0) == expected:
                continue
            # A reported corporate action may already encode the change.
            # Require a single verified identity across all fills and any open position.
            securities = self.identifiers.get(symbol, set())
            if (symbol not in self.unsupported and symbol in self.split_units
                    and len(securities) == 1 and securities <= SPLITS.keys()
                    and (symbol not in ids or ids[symbol] in securities)
                    and self.split_units[symbol] == expected):
                continue
            gaps.add(symbol)
        return gaps

    def reconcile(self, summary, positions):
        actual = {ticker(p): number(p["quantity"]) for p in positions}
        if len(actual) != len(positions) or summary["currency"] != self.currency:
            raise ValueError

        def matches(book):
            return all(book.get(k, 0) == actual.get(k, 0) for k in set(book) | set(actual))

        if not self.seen and not actual:
            shares = "EMPTY"
        elif not self.unmatched(positions):
            shares = ("EXACT" if matches(self.units) and matches(self.trades)
                      else "EXACT_WITH_EVENTS")
        else:
            shares = "TRADES_ONLY_MATCH" if matches(self.trades) else "GAP"
        cash = sum(number(summary["cash"][k]) for k in
                   ("availableToTrade", "reservedForOrders", "inPies"))
        cash_status = "UNKNOWN"
        if self.cash_ready:
            cash_status = "EXACT" if cash == self.cash else "GAP"
        return shares, cash_status


def download(key, secret):
    auth = "Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode()
    orders = list(pages("orders", auth))
    extras = {}
    for feed in FEEDS[1:]:
        try:
            extras[feed] = list(pages(feed, auth))
        except collect.Rejected as exc:
            if exc.args != ("AUTH",):
                raise
    raw = collect.fetch(key, secret)
    snapshot = collect.classify(*raw)
    summary, positions = (json.loads(body, parse_float=D) for body in raw)
    ledger = Ledger(summary["currency"])
    for item in orders:
        ledger.add("orders", item)
    for feed, items in extras.items():
        for item in items:
            ledger.add(feed, item)
    if len(extras) != 2:
        ledger.cash_ready = False
    return ledger, summary, positions, snapshot


def audit():
    key, secret = os.environ.pop("KEY", ""), os.environ.pop("SECRET", "")
    if not key or not secret:
        return "MISSING"
    try:
        ledger, summary, positions, snapshot = download(key, secret)
        shares, cash = ledger.reconcile(summary, positions)
        return f"SHARES_{shares} CASH_{cash} SNAPSHOT_{snapshot}"
    except collect.Rejected as exc:
        return "ACCESS" if exc.args == ("AUTH",) else "HTTP"
    except OSError:
        return "NETWORK"
    except Exception:
        return "INCOMPLETE"


if __name__ == "__main__":
    code = audit()
    print("ALPHOLIO_HISTORY_V1", code)
    sys.exit(0 if code in ("SHARES_EXACT CASH_EXACT SNAPSHOT_EXACT_EXACT",
                            "SHARES_EXACT_WITH_EVENTS CASH_EXACT SNAPSHOT_EXACT_EXACT") else 1)
