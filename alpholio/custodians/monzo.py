"""Monzo UK current accounts. No payment, pot mutation or webhook privileges used."""

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx

from alpholio.core.models import BalancePart, Batch, Event, Snapshot
from alpholio.custodians.monzo_auth import BASE, MonzoError

WINDOW = timedelta(days=89)
TICK = timedelta(milliseconds=1)


def gbp(value):
    if type(value) is not int:
        raise MonzoError("Expected integer pence")
    return Decimal(value).scaleb(-2)


def iso(value):
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def transaction(tx, account):
    if tx.get("account_id", account) != account or tx["currency"] != "GBP":
        raise MonzoError("Unexpected Monzo account or currency")
    amount = gbp(tx["amount"])
    if tx.get("decline_reason"):
        status = "declined"
    elif tx.get("reversed"):
        status = "reversed"
    else:
        status = "posted" if tx["settled"] else "pending"
    metadata = tx.get("metadata") or {}
    scheme = tx.get("scheme") or None
    internal = scheme == "uk_pot" or metadata.get("pot_id")
    counterparty = None
    raw_counterparty = tx.get("counterparty")
    if isinstance(raw_counterparty, dict):
        counterparty = raw_counterparty.get("name") or raw_counterparty.get("preferred_name") or None
    elif isinstance(raw_counterparty, str) and raw_counterparty:
        counterparty = raw_counterparty
    if not counterparty:
        raw_merchant = tx.get("merchant")
        if isinstance(raw_merchant, dict):
            counterparty = raw_merchant.get("name") or None
    reference = tx.get("notes") or metadata.get("notes") or metadata.get("reference") or None
    return Event(external_id="tx:" + tx["id"], status=status,
                 kind="pot_transfer" if internal else "bank_transaction",
                 amount=amount, currency="GBP", occurred_at=tx["created"],
                 description=tx.get("description"), category=tx.get("category"),
                 scheme=scheme, counterparty=counterparty, reference=reference)


class Monzo:
    provider = "monzo"

    def __init__(self, label, tokens, *, account_id=None, backfill=False,
                 transport=None, clock=lambda: datetime.now(UTC), history_deadline=None):
        self.label = label
        self.tokens = tokens
        self.account_id = account_id
        self.backfill = backfill
        self.transport = transport
        self.clock = clock
        self.history_deadline = history_deadline

    def _get(self, client, path, **params):
        refreshed = False
        for attempt in range(5):
            token = self.tokens.access()
            response = client.get(path, params=params, headers={"Authorization": "Bearer " + token})
            if response.status_code == 200:
                return response
            if response.status_code == 401 and not refreshed:
                self.tokens.access(rejected=token)
                refreshed = True
                continue
            if response.status_code in (401, 403):
                raise MonzoError("Approve access in Monzo or reauthorise")
            if response.status_code not in (429, 502, 503, 504) or attempt == 4:
                raise MonzoError("Monzo request failed")
            delay = int(response.headers.get("Retry-After", 2 ** attempt))
            if not 0 <= delay <= 60:
                raise MonzoError("Monzo rate limit")
            time.sleep(delay)

    def _account(self, client):
        accounts = self._get(client, "/accounts").json()["accounts"]
        eligible = [a for a in accounts if not a.get("closed") and
                    a.get("type", "uk_retail") in {"uk_retail", "uk_retail_joint"}
                    and (not self.account_id or a["id"] == self.account_id)]
        if len(eligible) != 1:
            raise MonzoError("Set MONZO_ACCOUNT_ID to one open UK current account")
        return eligible[0]

    def _history(self, client, account, start, end, raw):
        events = {}
        # Split saturated pages by time. Overlap the boundary by a millisecond
        # and deduplicate by ID, independent of server ordering and tied timestamps.
        def page(left, right):
            response = self._get(client, "/transactions", account_id=account,
                                 since=iso(left - TICK), before=iso(right), limit=100)
            if (self.history_deadline is not None and time.monotonic() >= self.history_deadline
                    and left < self.clock() - WINDOW):
                raise MonzoError("Full-history access expired. Repeat monzo --login")
            rows = response.json()["transactions"]
            if not isinstance(rows, list):
                raise MonzoError("Invalid transactions page")
            if len(rows) >= 100:
                if right - left <= 2 * TICK:
                    raise MonzoError("Unpageable transaction timestamp")
                middle = left + (right - left) / 2
                page(left, middle)
                page(middle, right)
                return
            raw["transactions/" + iso(left)] = response.text
            for row in rows:
                event = transaction(row, account)
                prior = events.setdefault(event.external_id, event)
                if prior != event:
                    raise MonzoError("Transaction changed during sync")
        while start < end:
            right = min(end, start + WINDOW)
            page(start, right)
            start = right
        return tuple(events.values())

    def sync(self, cursor):
        with httpx.Client(base_url=BASE, timeout=20, transport=self.transport,
                          follow_redirects=False, trust_env=False) as client:
            info = self._account(client)
            account = info["id"]
            end = self.clock()
            start = datetime.fromisoformat(info["created"])
            if not self.backfill:
                if not cursor:
                    raise MonzoError("First sync requires monzo --login")
                previous = datetime.fromisoformat(cursor)
                if previous > end or previous < end - WINDOW:
                    raise MonzoError("History gap requires a fresh Monzo login")
                start = max(start, end - WINDOW)
            raw = {}
            events = self._history(client, account, start, end, raw)
            balance = self._get(client, "/balance", account_id=account)
            pots = self._get(client, "/pots", current_account_id=account)
            raw.update(balance=balance.text, pots=pots.text)
            data = balance.json()
            if data["currency"] != "GBP":
                raise MonzoError("UK GBP accounts only")
            parts = [BalancePart(component="current", kind="cash", name="Available",
                                 amount=gbp(data["balance"]))]
            for pot in pots.json()["pots"]:
                if pot.get("deleted"):
                    continue
                if pot["currency"] != "GBP" or pot.get("current_account_id", account) != account:
                    raise MonzoError("Unexpected pot currency or account")
                parts.append(BalancePart(component=pot["id"], name=pot["name"],
                                         kind="cash", amount=gbp(pot["balance"])))
            total = gbp(data["total_balance"])
            snapshot = Snapshot(observed_at=self.clock(), currency="GBP", total=total,
                                cash=total, investments=0, parts=tuple(parts))
            return Batch(account=account, raw=raw, snapshot=snapshot,
                         events=events, cursor=iso(end))
