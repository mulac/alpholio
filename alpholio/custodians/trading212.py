import json
import time
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from alpholio.core.models import Batch, Position, Snapshot

BASE = "https://live.trading212.com/api/v0/equity/"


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
    return Batch(account=str(summary["id"]), raw=raw, snapshot=snapshot)


class Trading212:
    provider = "trading212"

    def __init__(self, label, key, secret, *, transport=None):
        self.label = label
        self.auth = httpx.BasicAuth(key, secret)
        self.transport = transport

    def sync(self, cursor):
        with httpx.Client(base_url=BASE, auth=self.auth, timeout=20,
                          transport=self.transport, follow_redirects=False) as client:
            raw = {"summary": fetch(client, "account/summary"),
                   "positions": fetch(client, "positions")}
        return parse(raw, datetime.now(UTC))
