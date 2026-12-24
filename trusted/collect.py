"""Standalone observer. Run with python3 -I -S. Never import application code."""

import base64
import json
import os
import sys
from decimal import Decimal
from http.client import HTTPSConnection

HOST = "live.trading212.com"
PREFIX = "/api/v0/equity/"
LIMIT = 8 * 1024 * 1024


class Rejected(Exception):
    pass


def read(connection, endpoint, authorization):
    connection.request("GET", PREFIX + endpoint, headers={"Authorization": authorization})
    response = connection.getresponse()
    if response.status in (401, 403):
        raise Rejected("AUTH")
    if response.status == 429:
        raise Rejected("RATE_LIMIT")
    if response.status != 200:
        raise Rejected("HTTP")
    body = response.read(LIMIT + 1)
    if len(body) > LIMIT:
        raise Rejected("SIZE")
    return body


def fetch(key, secret):
    token = base64.b64encode(f"{key}:{secret}".encode()).decode("ascii")
    connection = HTTPSConnection(HOST, timeout=15)
    try:
        return tuple(read(connection, path, "Basic " + token)
                     for path in ("account/summary", "positions"))
    finally:
        connection.close()


def number(value):
    if type(value) not in (int, Decimal) or not Decimal(value).is_finite():
        raise ValueError
    return Decimal(value)


def bucket(delta, terms, currency):
    if delta == 0:
        return "EXACT"
    if currency in ("GBP", "USD", "EUR") and abs(delta) <= terms * Decimal("0.005"):
        return "SMALL"
    return "GAP"


def classify(summary_body, positions_body):
    summary = json.loads(summary_body, parse_float=Decimal)
    positions = json.loads(positions_body, parse_float=Decimal)
    if not isinstance(positions, list) or type(summary["id"]) is not int:
        raise ValueError
    currency = summary["currency"]
    if not isinstance(currency, str) or len(currency) != 3:
        raise ValueError
    cash = sum(number(summary["cash"][field])
               for field in ("availableToTrade", "reservedForOrders", "inPies"))
    investments = number(summary["investments"]["currentValue"])
    total = number(summary["totalValue"])
    seen = set()
    value = Decimal(0)
    for item in positions:
        symbol = item["instrument"]["ticker"]
        if not isinstance(symbol, str) or not symbol or symbol in seen:
            raise ValueError
        seen.add(symbol)
        number(item["quantity"])
        wallet = item["walletImpact"]
        if wallet["currency"] != currency:
            return "CURRENCY"
        value += number(wallet["currentValue"])
        if wallet.get("totalCost") is not None:
            number(wallet["totalCost"])
    account = bucket(total - cash - investments, 5, currency)
    holdings = bucket(investments - value, len(positions) + 1, currency)
    return f"{account}_{holdings}"


def observe():
    key = os.environ.pop("KEY", "")
    secret = os.environ.pop("SECRET", "")
    if not key or not secret:
        return "MISSING"
    try:
        data = fetch(key, secret)
    except Rejected as error:
        return error.args[0] if error.args in (("AUTH",), ("RATE_LIMIT",), ("HTTP",), ("SIZE",)) else "HTTP"
    except Exception:
        return "NETWORK"
    try:
        return classify(*data)
    except Exception:
        return "SCHEMA"


if __name__ == "__main__":
    code = observe()
    print("ALPHOLIO_V1", code)
    sys.exit(0 if code == "EXACT_EXACT" else 1)
