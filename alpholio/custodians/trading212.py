import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlsplit

import httpx

from alpholio.core.models import Batch, Event, Position, Snapshot

BASE = "https://live.trading212.com/api/v0/equity/"
PREFIX = "/api/v0/equity/"
FEEDS = ("orders", "transactions", "dividends")
HISTORY_DENIED = {401, 403, 404}


def fetch(client, path):
    for delay in (1, 2, None):
        response = client.get(path)
        if response.status_code not in (429, 502, 503, 504) or delay is None:
            response.raise_for_status()
            return response.text
        reset = float(response.headers.get("x-ratelimit-reset", 0))
        if reset - time.time() > 60:
            response.raise_for_status()
        time.sleep(max(delay, reset - time.time()))


def parse(raw, observed_at):
    summary = json.loads(raw["summary"], parse_float=Decimal)
    positions = json.loads(raw["positions"], parse_float=Decimal)
    cash = summary["cash"]
    snapshot = Snapshot(
        observed_at=observed_at,
        currency=summary["currency"],
        total=summary["totalValue"],
        cash=cash["availableToTrade"] + cash["reservedForOrders"] + cash["inPies"],
        investments=summary["investments"]["currentValue"],
        positions=tuple(
            Position(
                instrument=item["instrument"]["ticker"],
                isin=item["instrument"].get("isin"),
                quantity=item["quantity"],
                currency=item["walletImpact"]["currency"],
                value=item["walletImpact"]["currentValue"],
                cost=item["walletImpact"].get("totalCost"),
            )
            for item in positions
        ),
    )
    if not isinstance(positions, list) or type(summary["id"]) is not int:
        raise ValueError("Unexpected account or positions response")
    events = history_events(raw, summary["currency"]) if any(
        name.startswith("history/") for name in raw
    ) else ()
    return Batch(account=str(summary["id"]), raw=raw, snapshot=snapshot, events=events)


def _stamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Trading 212 timestamp requires an offset")
    return stamp


def _next_path(link, feed):
    parsed = urlsplit(link)
    if (parsed.scheme or parsed.netloc or parsed.fragment or not parsed.query
            or parsed.path != PREFIX + "history/" + feed):
        raise ValueError("Unexpected Trading 212 pagination path")
    return "history/" + feed + "?" + parsed.query


def history_pages(client, feed):
    if feed not in FEEDS:
        raise ValueError("Unknown Trading 212 history feed")
    path = f"history/{feed}?limit=50"
    visited = set()
    pages = {}
    items = []
    while path:
        if path in visited or len(visited) >= 2000:
            raise ValueError("Trading 212 history pagination failed")
        visited.add(path)
        body = fetch(client, path)
        pages["history/" + feed + "/" + str(len(visited))] = body
        page = json.loads(body, parse_float=Decimal)
        if not isinstance(page.get("items"), list):
            raise ValueError("Unexpected Trading 212 history page")
        items.extend(page["items"])
        link = page.get("nextPagePath")
        path = _next_path(link, feed) if link else None
    return pages, items


def _order_event(item, currency):
    order, fill = item["order"], item.get("fill")
    if not fill:
        if (order.get("status") in ("CANCELLED", "REJECTED", "REPLACED")
                and not order.get("filledQuantity") and not order.get("filledValue")):
            return None
        raise ValueError("Incomplete Trading 212 fill")
    identity = fill["id"]
    if identity is None or identity == "":
        raise ValueError("Missing Trading 212 fill ID")
    side = order["side"]
    sign = {"BUY": 1, "SELL": -1}[side]
    wallet = fill.get("walletImpact") or {}
    wallet_currency = wallet.get("currency") or currency
    net = wallet.get("netValue")
    amount = Decimal(0) if net is None else -sign * abs(Decimal(net))
    ticker = order.get("ticker") or (order.get("instrument") or {}).get("ticker")
    quantity = sign * abs(Decimal(fill["quantity"]))
    kind = "buy" if side == "BUY" else "sell"
    if fill.get("type") and fill["type"] != "TRADE":
        kind = "corporate_action:" + fill["type"]
        amount = Decimal(0)
    fx = Decimal(1) if wallet_currency == currency else wallet.get("fxRate")
    return Event(
        external_id="order:" + str(identity), kind=kind, occurred_at=_stamp(fill["filledAt"]),
        amount=amount, currency=wallet_currency, instrument=ticker, quantity=quantity,
        description=ticker, category=fill.get("type"),
        fx_target=currency, fx_to_base=Decimal(fx) if fx not in (None, "") else None,
    )


def _cash_event(item, currency):
    identity = item["reference"]
    if not identity:
        raise ValueError("Missing Trading 212 transaction ID")
    kind_name = item["type"]
    amount = Decimal(item["amount"])
    if kind_name in ("DEPOSIT", "WITHDRAW", "FEE"):
        amount = abs(amount) * (1 if kind_name == "DEPOSIT" else -1)
    mapping = {"DEPOSIT": "deposit", "WITHDRAW": "withdrawal", "FEE": "fee",
               "TRANSFER": "transfer", "INTEREST_ON_FREE_CASH": "interest",
               "LENDING_INTEREST": "interest"}
    kind = mapping.get(kind_name, "cash:" + kind_name)
    item_currency = item.get("currency") or currency
    return Event(
        external_id="tx:" + str(identity), kind=kind, occurred_at=_stamp(item["dateTime"]),
        amount=amount, currency=item_currency, description=kind_name, category=kind_name,
        fx_target=currency, fx_to_base=Decimal(1) if item_currency == currency else None,
    )


def _dividend_event(item, currency):
    identity = item["reference"]
    if not identity:
        raise ValueError("Missing Trading 212 dividend ID")
    item_currency = item.get("currency") or currency
    ticker = item.get("ticker") or (item.get("instrument") or {}).get("ticker")
    amount = Decimal(item["amount"])
    kind = "interest" if "INTEREST" in str(item.get("type") or "") else "dividend"
    return Event(
        external_id="div:" + str(identity), kind=kind, occurred_at=_stamp(item["paidOn"]),
        amount=amount, currency=item_currency, instrument=ticker,
        quantity=Decimal(item["quantity"]) if item.get("quantity") is not None else None,
        description=ticker, category=item.get("type"),
        fx_target=currency, fx_to_base=Decimal(1) if item_currency == currency else None,
    )


def history_events(raw, currency):
    events = {}
    parsers = {"orders": _order_event, "transactions": _cash_event, "dividends": _dividend_event}
    for name, payload in raw.items():
        if not name.startswith("history/"):
            continue
        feed = name.split("/")[1]
        page = json.loads(payload, parse_float=Decimal)
        for item in page["items"]:
            event = parsers[feed](item, currency)
            if event is None:
                continue
            prior = events.setdefault(event.external_id, event)
            if prior != event:
                raise ValueError("Conflicting Trading 212 history ID")
    return tuple(events.values())


def collect_history(client):
    raw = {}
    for feed in FEEDS:
        try:
            pages, _items = history_pages(client, feed)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in HISTORY_DENIED:
                continue
            raise
        raw.update(pages)
    return raw


class Trading212:
    provider = "trading212"

    def __init__(self, label, key, secret, *, transport=None, history=False):
        self.label = label
        self.auth = httpx.BasicAuth(key, secret)
        self.transport = transport
        self.history = history

    def sync(self, cursor):
        with httpx.Client(base_url=BASE, auth=self.auth, timeout=20,
                          transport=self.transport, follow_redirects=False) as client:
            raw = {"summary": fetch(client, "account/summary"),
                   "positions": fetch(client, "positions")}
            if self.history:
                raw.update(collect_history(client))
        batch = parse(raw, datetime.now(UTC))
        return batch.model_copy(update={"cursor": cursor or "snapshot"})
