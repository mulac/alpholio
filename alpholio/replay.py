"""Generate fictitious HTTP responses from an allowlisted diagnostic pair."""

import argparse
import json
from contextlib import closing
from decimal import Decimal
from itertools import product

import httpx

from alpholio.custodians.trading212 import Trading212
from alpholio.database import connect
from alpholio.portfolio.management import differences
from alpholio.portfolio.management import sync

DELTAS = {"EXACT": 0, "SMALL": 1, "GAP": 500}
CASES = tuple("_".join(pair) for pair in product(DELTAS, repeat=2))


def money(cents):
    return str(Decimal(cents).scaleb(-2))


def fixture(case, sign=1):
    if case not in CASES or sign not in (-1, 1):
        raise ValueError("Unsupported scenario")
    total, positions = case.split("_")
    invested = 3000 + sign * DELTAS[positions]
    balance = invested + 600 + sign * DELTAS[total]
    summary = {
        "id": 42, "currency": "GBP",
        "cash": {"availableToTrade": 3, "reservedForOrders": 2, "inPies": 1},
        "investments": {"currentValue": "INVESTED"},
        "totalValue": "BALANCE",
    }
    # Emit actual JSON numbers without a round trip through binary floats.
    body = json.dumps(summary).replace('"INVESTED"', money(invested)).replace('"BALANCE"', money(balance))
    rows = [
        {"instrument": {"ticker": ticker, "currency": "USD"}, "quantity": 0.125,
         "walletImpact": {"currency": "GBP", "currentValue": value, "totalCost": 8}}
        for ticker, value in (("SYNTH_A", 10), ("SYNTH_B", 20))
    ]
    return body, json.dumps(rows)


def replay(case, sign=1):
    summary, positions = fixture(case, sign)
    routes = {"/api/v0/equity/account/summary": summary, "/api/v0/equity/positions": positions}

    def respond(request):
        if request.method != "GET":
            raise ValueError("Unexpected method")
        return httpx.Response(200, text=routes[request.url.path])

    provider = Trading212("fixture", "dummy", "dummy", transport=httpx.MockTransport(respond))
    with closing(connect(":memory:")) as db:
        batch = sync(db, provider)
        count = db.execute("SELECT count(*) FROM current_positions").fetchone()[0]
        if count != 2:
            raise ValueError("Snapshot failed to persist")
        return differences(batch.snapshot)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASES)
    args = parser.parse_args()
    for direction in (-1, 1):
        print("Synthetic differences", replay(args.case, direction))
