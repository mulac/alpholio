"""RFC-4180 cash-flow CSV and backtest JSON downloads."""

import csv
import io
import json
from decimal import Decimal, InvalidOperation

from alpholio.ledger import cash_flows

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
CASHFLOW_COLUMNS = (
    "occurred_at", "provider", "label", "flow_type", "kind", "amount", "currency",
    "amount_base", "fx_to_base", "instrument", "quantity", "description", "category",
    "external_id",
)


def _is_number(text):
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        return False
    return value.is_finite()


def formula_safe(value):
    """Neutralise spreadsheet formulas while leaving signed numbers intact."""
    text = "" if value is None else str(value)
    if not text:
        return text
    if _is_number(text):
        return text
    stripped = text.lstrip()
    if text[0] in FORMULA_PREFIXES or (stripped and stripped[0] in FORMULA_PREFIXES):
        return "'" + text
    return text


def csv_bytes(rows, columns=CASHFLOW_COLUMNS):
    buffer = io.StringIO()
    writer = csv.writer(buffer, dialect=csv.excel, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([formula_safe(row.get(column)) for column in columns])
    return buffer.getvalue().encode("utf-8")


def cashflows_csv(db):
    return csv_bytes(cash_flows(db))


def backtest_json(payload):
    return json.dumps(payload, default=str, indent=2).encode("utf-8")
