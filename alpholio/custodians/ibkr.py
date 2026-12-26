"""Read-only IBKR Activity Flex v3. Only completed single-account XML is persisted."""

import time
import xml.etree.ElementTree as ET
from datetime import datetime, time as wall_time
from decimal import Decimal
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from alpholio.core.models import BalancePart, Batch, Event, Position, Snapshot

HOST = "ndcdyn.interactivebrokers.com"
PREFIX = "/AccountManagement/FlexWebService/"
LIMIT = 64 * 1024 * 1024


class FlexError(Exception):
    pass


def xml(body):
    if len(body) > LIMIT or b"\0" in body or b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise FlexError("Invalid or oversized Flex XML")
    return ET.fromstring(body.decode("utf-8-sig"))


def request(endpoint, token, query):
    # Flex embeds the token in the query string. Avoid URL logging and redirects.
    conn = HTTPSConnection(HOST, timeout=40)
    try:
        path = PREFIX + endpoint + "?" + urlencode({"t": token, "q": query, "v": 3})
        conn.request("GET", path, headers={"User-Agent": "Alpholio/1.0"})
        response = conn.getresponse()
        if response.status != 200:
            raise FlexError("Flex HTTP request failed")
        body = response.read(LIMIT + 1)
        if endpoint == "GetStatement" and len(token) >= 12 and token.encode() in body:
            raise FlexError("Unexpected token in Flex response")
        return body
    except (OSError, HTTPException, ValueError):
        raise FlexError("Flex connection failed") from None
    finally:
        conn.close()


def _redact(text, token):
    value = "" if text is None else str(text)
    if token and token in value:
        value = value.replace(token, "[redacted]")
    return value


def failure(root, token=None):
    code = _redact(root.findtext("ErrorCode", "") or "", token).strip()
    message = _redact(root.findtext("ErrorMessage", "") or "", token).strip()
    parts = []
    if code:
        parts.append("ErrorCode " + code)
    if message:
        parts.append(message)
    detail = ": ".join(parts) if parts else "Flex service rejected the report"
    if code in {"1012", "1015", "1016", "1017"}:
        detail += ". Check Flex token, query ID and allowed IP"
    raise FlexError(detail)


def _flex_call(endpoint, token, query, transport=None):
    if transport is None:
        return request(endpoint, token, query)
    return transport(token, query)


def download(token, query, *, transport=None):
    root = xml(_flex_call("SendRequest", token, query, transport))
    ref = root.findtext("ReferenceCode")
    if (root.tag not in {"FlexStatementResponse", "FlexWebServiceResponse"}
            or root.findtext("Status") != "Success" or not ref):
        failure(root, token)
    # The URL in the response must never select the destination for credentials.
    for delay in (0, 2, 4, 8, 15, 20, 30, 30):
        if delay:
            time.sleep(delay)
        body = _flex_call("GetStatement", token, ref, transport)
        root = xml(body)
        if root.tag == "FlexQueryResponse":
            return body
        if root.findtext("ErrorCode") not in {"1019", "1018"}:
            failure(root, token)
    raise FlexError("Flex report is still being generated")


REQUIRED_FLEX_SECTIONS = (
    ("AccountInformation", "Account Information"),
    ("EquitySummaryInBase", "Net Asset Value (NAV) in Base"),
    ("OpenPositions", "Open Positions"),
    ("Trades", "Trades"),
    ("CashTransactions", "Cash Transactions"),
)


def inspect_statement(body, *, account_id=None, timezone="Europe/London"):
    """Check a generated Flex statement for the sections Alpholio needs to sync."""
    missing = []
    warnings = []
    present = []
    try:
        root = xml(body)
    except (FlexError, ET.ParseError):
        return dict(ok=False, error="Invalid Flex XML", missing=["Activity Flex statement"],
                    warnings=warnings, sections=present)
    statements = root.findall("./FlexStatements/FlexStatement")
    if root.tag != "FlexQueryResponse" or len(statements) != 1:
        return dict(ok=False, error="Expected exactly one Activity Flex statement",
                    missing=["Activity Flex statement"], warnings=warnings, sections=present)
    statement = statements[0]
    for tag, label in REQUIRED_FLEX_SECTIONS:
        if statement.find(tag) is None:
            missing.append(label)
        else:
            present.append(label)
    info = statement.find("AccountInformation")
    if info is not None and not (info.attrib.get("currency") or "").strip():
        missing.append("Account Information base currency")
        if "Account Information" in present:
            present.remove("Account Information")
    navs = statement.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase")
    if statement.find("EquitySummaryInBase") is not None and not navs:
        missing.append("Net Asset Value (NAV) in Base")
        if "Net Asset Value (NAV) in Base" in present:
            present.remove("Net Asset Value (NAV) in Base")
    start = end = None
    try:
        start = date_of(statement.attrib["fromDate"])
        end = date_of(statement.attrib["toDate"])
    except (KeyError, ValueError):
        warnings.append("Statement period dates are missing or invalid.")
    if start and end:
        span = (end - start).days
        if span <= 1:
            warnings.append(
                "Flex Query period is only 1 day (LastBusinessDay). "
                "Set Period to Last 365 Calendar Days so history can be imported."
            )
    if missing:
        listed = ", ".join(missing)
        return dict(ok=False, error="Flex Query is missing required sections: " + listed,
                    missing=missing, warnings=warnings, sections=present,
                    from_date=None if start is None else start.isoformat(),
                    to_date=None if end is None else end.isoformat())
    try:
        parse(body, account_id=account_id, timezone=timezone)
    except FlexError as exc:
        return dict(ok=False, error=str(exc), missing=missing, warnings=warnings,
                    sections=present,
                    from_date=None if start is None else start.isoformat(),
                    to_date=None if end is None else end.isoformat())
    except (ValueError, KeyError, ArithmeticError, ET.ParseError):
        return dict(ok=False, error="Invalid Flex data. Check query fields and date formats",
                    missing=missing, warnings=warnings, sections=present,
                    from_date=None if start is None else start.isoformat(),
                    to_date=None if end is None else end.isoformat())
    return dict(ok=True, error=None, missing=[], warnings=warnings, sections=present,
                from_date=start.isoformat(), to_date=end.isoformat())


def date_of(value):
    return datetime.strptime(value.replace("-", ""), "%Y%m%d").date()


def timestamp(value, zone):
    # Activity Flex query format yyyyMMdd;HHmmss, also accept ISO date and time.
    text = value.replace(";", "T")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo:
        return dt
    local = dt.replace(tzinfo=zone)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise FlexError("Ambiguous or nonexistent statement time")
    return local


def money(row, field):
    value = Decimal(row.attrib[field])
    if not value.is_finite():
        raise FlexError("Non-finite monetary value")
    return value


def rate(row, base):
    if row.attrib["currency"] == base:
        return Decimal(1)
    value = money(row, "fxRateToBase")
    if value <= 0:
        raise FlexError("Missing or invalid conversion rate")
    return value


def instrument(row):
    conid = row.get("conid")
    if not conid or not conid.isdigit() or int(conid) <= 0:
        raise FlexError("Missing IBKR contract ID")
    return "IBKR:" + conid


def position(row, base):
    if row.attrib["levelOfDetail"].upper() != "SUMMARY":
        raise FlexError("Select summary positions only")
    fx = rate(row, base)
    return Position(
        instrument=instrument(row), isin=row.get("isin") or None,
        quantity=money(row, "position"), value=money(row, "positionValue") * fx,
        cost=money(row, "costBasisMoney") * fx if row.get("costBasisMoney") else None,
        currency=base,
    )


def event(row, base, zone):
    trade = row.tag == "Trade"
    action = row.tag == "CorporateAction"
    transfer = row.tag == "Transfer"
    if trade and row.attrib["levelOfDetail"].upper() != "EXECUTION":
        raise FlexError("Select execution-level trades only")
    if row.tag == "CashTransaction" and row.get("levelOfDetail", "DETAIL").upper() != "DETAIL":
        raise FlexError("Select detailed cash transactions only")
    identity = row.get("transactionID") or (row.get("tradeID") if trade else None)
    if not identity:
        raise FlexError("Missing unique transaction identifier")
    qty = None
    if trade:
        direction = {"BUY": 1, "SELL": -1}[row.attrib["buySell"]]
        qty = direction * abs(money(row, "quantity"))
        kind = "buy" if direction == 1 else "sell"
        if row.get("assetCategory") == "CASH":
            kind = "fx"
        amount = money(row, "netCash")
    elif action:
        # Only record unit changes here. Posted cash belongs to CashTransactions.
        kind = "corporate_action:" + row.attrib["type"]
        qty = money(row, "quantity")
        amount = Decimal(0)
    elif transfer:
        # Keep the direction as well as the signed units supplied by the broker.
        # A short position can also be transferred.
        direction = row.attrib["direction"].upper()
        if direction not in ("IN", "OUT"):
            raise FlexError("Unrecognised transfer direction")
        kind = "transfer:" + direction.lower()
        qty = money(row, "quantity") if row.get("quantity") else None
        amount = money(row, "cashTransfer") if row.get("cashTransfer") else Decimal(0)
        if not qty and not amount:
            raise FlexError("Missing transfer units and cash")
    else:
        kind = "cash:" + row.attrib["type"]
        amount = money(row, "amount")
    return Event(
        external_id=row.tag + ":" + identity, kind=kind,
        occurred_at=timestamp(row.get("dateTime") or row.attrib["date"], zone),
        amount=amount,
        currency=row.attrib["currency"], fx_to_base=rate(row, base),
        instrument=(instrument(row) if trade or action or qty
                    or row.get("conid") not in (None, "", "0") else None),
        quantity=qty, description=row.get("symbol") or row.get("description"),
        category=row.get("assetCategory"),
    )


def parse(body, *, account_id=None, timezone="Europe/London", cursor=None):
    zone = ZoneInfo(timezone)
    root = xml(body)
    statements = root.findall("./FlexStatements/FlexStatement")
    if (root.tag != "FlexQueryResponse" or len(statements) != 1
            or root.get("type", "AF") != "AF"):
        raise FlexError("Expected exactly one Activity Flex statement")
    statement = statements[0]
    account = statement.attrib["accountId"]
    if not account or (account_id and account != account_id) or any(
        item.get("accountId") not in (None, "", account) for item in statement.iter()
    ):
        raise FlexError("Unexpected account in statement")
    start = date_of(statement.attrib["fromDate"])
    end = date_of(statement.attrib["toDate"])
    if end < start:
        raise FlexError("Invalid statement period")
    for section in ("AccountInformation", "OpenPositions", "Trades", "CashTransactions"):
        if len(statement.findall(section)) > 1:
            raise FlexError("Duplicate statement section")
    info = statement.find("AccountInformation")
    if info is None:
        raise FlexError("Include Account Information with base currency")
    base = info.attrib["currency"]
    navs = [n for n in statement.findall("./EquitySummaryInBase/EquitySummaryByReportDateInBase")
            if date_of(n.attrib["reportDate"]) == end]
    if len(navs) != 1 or navs[0].get("currency", base) not in (base, "BASE_SUMMARY"):
        raise FlexError("Select one closing NAV in base currency")
    nav = navs[0]
    cash, total = money(nav, "cash"), money(nav, "total")
    parts = tuple(BalancePart(component=name, kind="accrual", name=name, amount=money(nav, name))
                  for name in ("interestAccruals", "dividendAccruals") if nav.get(name))
    holdings = statement.find("OpenPositions")
    if holdings is None:
        raise FlexError("Include Open Positions")
    if any(row.tag != "OpenPosition" or date_of(row.attrib["reportDate"]) != end for row in holdings):
        raise FlexError("Expected only closing positions")
    positions = tuple(position(row, base) for row in holdings)
    events = []
    for section, tag in [("Trades", "Trade"), ("CashTransactions", "CashTransaction")]:
        rows = statement.find(section)
        if rows is None or any(row.tag != tag for row in rows):
            raise FlexError("Include both execution and cash history sections")
        events.extend(event(row, base, zone) for row in rows)

    for section, tag in [("CorporateActions", "CorporateAction"), ("Transfers", "Transfer")]:
        for row in statement.findall("./" + section + "/*"):
            if row.tag != tag:
                raise FlexError("Unexpected movement row")
            events.append(event(row, base, zone))

    snapshot = Snapshot(
        observed_at=datetime.combine(end, wall_time.max, zone), currency=base, total=total,
        cash=cash, investments=total - cash - sum(p.amount for p in parts),
        parts=parts, positions=positions,
    )
    return Batch(
        account=account, snapshot=snapshot, raw={"activity.xml": body.decode("utf-8-sig")},
        events=tuple(events), cursor=max(cursor or "", end.isoformat()),
        statement_period=(start, end),
    )


class InteractiveBrokers:
    provider = "ibkr"

    def __init__(self, label, *, account_id=None, timezone="Europe/London",
                 token=None, query_id=None, file=None):
        self.label = label
        self.account_id = account_id
        self.timezone = timezone
        self.token = token
        self.query_id = query_id
        self.file = Path(file) if file else None

    def sync(self, cursor):
        if self.file:
            with self.file.open("rb") as source:
                body = source.read(LIMIT + 1)
        elif self.token and self.query_id:
            body = download(self.token, self.query_id)
        else:
            raise FlexError("Provide a Flex token and query ID or an XML file")
        try:
            return parse(body, account_id=self.account_id, timezone=self.timezone, cursor=cursor)
        except (ValueError, KeyError, ArithmeticError, ET.ParseError):
            raise FlexError("Invalid Flex data. Check query fields and date formats") from None
