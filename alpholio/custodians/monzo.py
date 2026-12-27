"""Monzo UK current accounts. No payment, pot mutation or webhook privileges used."""

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, cast
from urllib.parse import urlencode as _urlencode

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

# ---------------------------------------------------------------------------
# Standalone, strictly typed Monzo Open Banking custodian adapter.
#
# Additive: the Provider implementation above (``Monzo``) and its ledger
# identity (``tx:<id>``) are unchanged. ``MonzoCustodian`` exposes explicit
# OAuth, account, balance, pot and transaction operations plus normalised
# cash/transfer records (``monzo:<id>``) that carry ``scheme``,
# ``counterparty`` and ``reference`` evidence for cross-provider transfer
# matching. Read-only: only GET endpoints and the OAuth token endpoint are used.
# ---------------------------------------------------------------------------

AUTH_URL = "https://auth.monzo.com/"
TOKEN_PATH = "/oauth2/token"
API_BASE = "https://api.monzo.com"
REFRESH_WINDOW = timedelta(days=89)
MAX_PAGE = 100
_RETRYABLE = frozenset({429, 502, 503, 504})
_ZERO_DECIMAL = frozenset({"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG",
                           "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF"})
_THREE_DECIMAL = frozenset({"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"})

SCA_HISTORY_MESSAGE = (
    "Monzo only allows transaction history older than 90 days in the first 5 minutes "
    "after you approve access in the Monzo app. Reconnect Monzo and sync straight away "
    "to backfill older history, import a Monzo CSV export, or restrict this sync to the "
    "last 89 days (clamp_since_for_refresh)."
)
SCA_APPROVAL_MESSAGE = (
    "Monzo refused access. Approve access in your Monzo app, or reconnect Monzo if "
    "approval has expired, then retry."
)

TxStatus = Literal["posted", "pending", "declined", "reversed"]


class MonzoAPIError(MonzoError):
    """A Monzo API request failed. Messages never include tokens or response bodies."""

    def __init__(self, message: str, *, status_code: int | None = None,
                 code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class MonzoAuthError(MonzoAPIError):
    """OAuth exchange/refresh failed, or the access token is invalid or expired (401)."""


class MonzoSCARequiredError(MonzoAPIError):
    """Access needs (re-)approval in the Monzo app, e.g. the 90-day history restriction."""


class MonzoRateLimitError(MonzoAPIError):
    """Monzo kept returning 429 after the retry budget was exhausted."""

    def __init__(self, message: str, *, status_code: int | None = 429,
                 code: str | None = None, retry_after: float | None = None) -> None:
        super().__init__(message, status_code=status_code, code=code)
        self.retry_after = retry_after


def minor_to_decimal(value: object, currency: str = "GBP") -> Decimal:
    """Convert integer minor units to an exact major-unit ``Decimal``."""
    if type(value) is not int:
        raise MonzoAPIError("Expected integer minor units from Monzo")
    exponent = 0 if currency in _ZERO_DECIMAL else 3 if currency in _THREE_DECIMAL else 2
    return Decimal(value).scaleb(-exponent)


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str) or not value:
        raise MonzoAPIError("Expected an RFC 3339 timestamp from Monzo")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise MonzoAPIError("Invalid timestamp from Monzo") from None
    if stamp.tzinfo is None:
        raise MonzoAPIError("Monzo timestamp requires an offset")
    return stamp.astimezone(UTC)


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def clamp_since_for_refresh(since: datetime | None, now: datetime, *,
                            days: int = 89) -> datetime:
    """Clamp ``since`` to the rolling window readable after the 5-minute SCA window.

    Returns ``now - days`` when ``since`` is missing or older than that.
    """
    floor = _aware(now, "now") - timedelta(days=days)
    if since is None:
        return floor
    return max(_aware(since, "since"), floor)


def build_authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    """Build the Monzo consent URL. ``state`` is the caller's CSRF nonce and is required."""
    if not client_id or not redirect_uri:
        raise ValueError("client_id and redirect_uri are required")
    if not state:
        raise ValueError("state is required for CSRF protection")
    return AUTH_URL + "?" + _urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri,
        "response_type": "code", "state": state,
    })


@dataclass(frozen=True)
class MonzoTokenSet:
    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_in: int = 0
    token_type: str = "Bearer"
    user_id: str | None = None
    client_id: str | None = None

    def expires_at(self, now: datetime) -> datetime:
        return _aware(now, "now") + timedelta(seconds=self.expires_in)


def _error_fields(response: httpx.Response) -> tuple[str | None, str]:
    try:
        body = response.json()
    except ValueError:
        return None, ""
    if not isinstance(body, dict):
        return None, ""
    code = body.get("code") or body.get("error")
    message = body.get("message") or body.get("error_description") or ""
    return (str(code) if code else None), (message if isinstance(message, str) else "")


def _token_request(fields: Mapping[str, str], *, transport: httpx.BaseTransport | None,
                   action: str) -> MonzoTokenSet:
    with httpx.Client(base_url=API_BASE, timeout=20, transport=transport,
                      follow_redirects=False, trust_env=False) as client:
        try:
            response = client.post(TOKEN_PATH, data=dict(fields))
        except httpx.HTTPError:
            raise MonzoAPIError(f"Monzo token {action} request failed") from None
    if response.status_code != 200:
        code, _ = _error_fields(response)
        if response.status_code == 429:
            raise MonzoRateLimitError(f"Monzo rate limited the token {action}", code=code)
        raise MonzoAuthError(f"Monzo token {action} failed", status_code=response.status_code,
                             code=code)
    try:
        body = response.json()
    except ValueError:
        raise MonzoAuthError(f"Monzo token {action} returned invalid JSON") from None
    if not isinstance(body, dict) or not isinstance(body.get("access_token"), str) \
            or not body["access_token"]:
        raise MonzoAuthError(f"Monzo token {action} returned no access token")
    refresh = body.get("refresh_token")
    expires = body.get("expires_in", 0)
    return MonzoTokenSet(
        access_token=body["access_token"],
        refresh_token=refresh if isinstance(refresh, str) and refresh else None,
        expires_in=expires if type(expires) is int else 0,
        token_type=str(body.get("token_type") or "Bearer"),
        user_id=body.get("user_id") if isinstance(body.get("user_id"), str) else None,
        client_id=body.get("client_id") if isinstance(body.get("client_id"), str) else None,
    )


def exchange_authorization_code(client_id: str, client_secret: str, redirect_uri: str,
                                code: str, *,
                                transport: httpx.BaseTransport | None = None) -> MonzoTokenSet:
    """Exchange an authorisation code for tokens (confidential client)."""
    if not all((client_id, client_secret, redirect_uri, code)):
        raise ValueError("client_id, client_secret, redirect_uri and code are required")
    return _token_request({
        "grant_type": "authorization_code", "client_id": client_id,
        "client_secret": client_secret, "redirect_uri": redirect_uri, "code": code,
    }, transport=transport, action="exchange")


def refresh_access_token(client_id: str, client_secret: str, refresh_token: str, *,
                         transport: httpx.BaseTransport | None = None) -> MonzoTokenSet:
    """Refresh tokens. Monzo rotates refresh tokens: persist the returned pair atomically."""
    if not all((client_id, client_secret, refresh_token)):
        raise ValueError("client_id, client_secret and refresh_token are required")
    return _token_request({
        "grant_type": "refresh_token", "client_id": client_id,
        "client_secret": client_secret, "refresh_token": refresh_token,
    }, transport=transport, action="refresh")


@dataclass(frozen=True)
class MonzoAccount:
    id: str
    description: str | None
    type: str | None
    closed: bool
    created: datetime | None
    currency: str | None
    owners: tuple[str, ...] = ()

    @property
    def is_uk_current(self) -> bool:
        return not self.closed and (self.type or "uk_retail") in {"uk_retail", "uk_retail_joint"}


@dataclass(frozen=True)
class MonzoBalance:
    account_id: str
    balance: Decimal
    total_balance: Decimal
    currency: str
    spend_today: Decimal | None = None

    @property
    def pots_balance(self) -> Decimal:
        return self.total_balance - self.balance


@dataclass(frozen=True)
class MonzoPot:
    id: str
    name: str
    balance: Decimal
    currency: str
    deleted: bool = False
    style: str | None = None
    pot_type: str | None = None
    isa_wrapper: str | None = None
    current_account_id: str | None = None


@dataclass(frozen=True)
class MonzoCounterparty:
    name: str | None = None
    sort_code: str | None = None
    account_number: str | None = None
    user_id: str | None = None
    merchant_id: str | None = None


@dataclass(frozen=True)
class MonzoEvent:
    """A normalised Monzo cash movement.

    ``amount`` is signed GBP (negative = money leaving the account).
    ``local_amount``/``local_currency`` are set only when the spend was in another currency.
    """

    external_id: str
    transaction_id: str
    account_id: str
    kind: str
    occurred_at: datetime
    amount: Decimal
    currency: str
    status: TxStatus
    scheme: str | None = None
    counterparty: str | None = None
    counterparty_details: MonzoCounterparty | None = None
    reference: str | None = None
    description: str | None = None
    category: str | None = None
    settled_at: datetime | None = None
    local_amount: Decimal | None = None
    local_currency: str | None = None
    is_load: bool = False
    pot_id: str | None = None

    @property
    def pending(self) -> bool:
        return self.status == "pending"

    @property
    def internal_pot_transfer(self) -> bool:
        return self.kind == "pot_transfer"

    @property
    def direction(self) -> Literal["in", "out", "zero"]:
        return "in" if self.amount > 0 else "out" if self.amount < 0 else "zero"


@dataclass(frozen=True)
class MonzoAccountSync:
    account: MonzoAccount
    balance: MonzoBalance
    pots: tuple[MonzoPot, ...]
    events: tuple[MonzoEvent, ...]
    since: datetime
    before: datetime
    skipped_declined: int = 0
    skipped_pending: int = 0
    history_clamped: bool = False

    def snapshot(self) -> Snapshot:
        """Snapshot compatible with Alpholio's ledger: total is ``total_balance`` (pots included)."""
        parts = [BalancePart(component="current", kind="cash", name="Available",
                             amount=self.balance.balance)]
        parts += [BalancePart(component=pot.id, kind="cash", name=pot.name, amount=pot.balance)
                  for pot in self.pots]
        total = self.balance.total_balance
        return Snapshot(observed_at=self.before, currency="GBP", total=total, cash=total,
                        investments=Decimal(0), parts=tuple(parts))

    def posted_events(self) -> tuple[MonzoEvent, ...]:
        return tuple(event for event in self.events if event.status == "posted")


def _text(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _counterparty(tx: Mapping[str, Any]) -> MonzoCounterparty | None:
    raw = tx.get("counterparty")
    name = sort_code = account_number = user_id = None
    if isinstance(raw, dict):
        name = _text(raw.get("name")) or _text(raw.get("preferred_name"))
        sort_code = _text(raw.get("sort_code"))
        account_number = _text(raw.get("account_number"))
        user_id = _text(raw.get("user_id"))
    elif isinstance(raw, str):
        name = _text(raw)
    merchant = tx.get("merchant")
    merchant_id = None
    if isinstance(merchant, dict):
        merchant_id = _text(merchant.get("id"))
        name = name or _text(merchant.get("name"))
    elif isinstance(merchant, str):
        merchant_id = _text(merchant)
    if not any((name, sort_code, account_number, user_id, merchant_id)):
        return None
    return MonzoCounterparty(name=name, sort_code=sort_code, account_number=account_number,
                             user_id=user_id, merchant_id=merchant_id)


def normalize_transaction(tx: Mapping[str, Any], account_id: str) -> MonzoEvent | None:
    """Convert one Monzo transaction to a ``MonzoEvent``; ``None`` for declined transactions."""
    tx_id = tx.get("id")
    if not isinstance(tx_id, str) or not tx_id:
        raise MonzoAPIError("Monzo transaction without an id")
    if tx.get("account_id", account_id) != account_id:
        raise MonzoAPIError("Monzo transaction belongs to another account")
    if tx.get("currency") != "GBP":
        raise MonzoAPIError("Only GBP Monzo accounts are supported")
    if tx.get("decline_reason"):
        return None
    settled = _text(tx.get("settled"))
    status: TxStatus
    if tx.get("reversed"):
        status = "reversed"
    else:
        status = "posted" if settled else "pending"
    raw_metadata = tx.get("metadata")
    metadata: Mapping[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
    scheme = _text(tx.get("scheme"))
    pot_id = _text(metadata.get("pot_id"))
    internal = scheme == "uk_pot" or pot_id is not None
    counterparty = _counterparty(tx)
    reference = _text(tx.get("notes")) or _text(metadata.get("notes")) \
        or _text(metadata.get("reference"))
    local_currency = _text(tx.get("local_currency"))
    local_amount: Decimal | None = None
    if local_currency and local_currency != "GBP" and tx.get("local_amount") is not None:
        local_amount = minor_to_decimal(tx["local_amount"], local_currency)
    else:
        local_currency = None
    return MonzoEvent(
        external_id="monzo:" + tx_id, transaction_id=tx_id, account_id=account_id,
        kind="pot_transfer" if internal else "bank_transaction",
        occurred_at=_parse_time(tx.get("created")),
        amount=minor_to_decimal(tx.get("amount")), currency="GBP", status=status,
        scheme=scheme, counterparty=counterparty.name if counterparty else None,
        counterparty_details=counterparty, reference=reference,
        description=_text(tx.get("description")), category=_text(tx.get("category")),
        settled_at=_parse_time(settled) if settled else None,
        local_amount=local_amount, local_currency=local_currency,
        is_load=bool(tx.get("is_load")), pot_id=pot_id,
    )


def normalize_transactions(rows: Iterable[Mapping[str, Any]], account_id: str, *,
                           include_pending: bool = True) -> tuple[MonzoEvent, ...]:
    """Normalise, drop declined rows, dedupe by id and sort deterministically."""
    events: dict[str, MonzoEvent] = {}
    for row in rows:
        event = normalize_transaction(row, account_id)
        if event is None or (event.pending and not include_pending):
            continue
        events.setdefault(event.external_id, event)
    return tuple(sorted(events.values(), key=lambda e: (e.occurred_at, e.external_id)))


TokenSource = str | Callable[[], str]


class MonzoCustodian:
    """Read-only Monzo API client producing typed accounts, balances, pots and events."""

    provider = "monzo"

    def __init__(self, access_token: TokenSource, *, label: str = "default",
                 transport: httpx.BaseTransport | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 sleep: Callable[[float], None] = time.sleep,
                 max_attempts: int = 5,
                 refresh: Callable[[], str] | None = None) -> None:
        if isinstance(access_token, str) and not access_token:
            raise ValueError("access_token is required")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self._token = access_token
        self.label = label
        self.transport = transport
        self.clock = clock
        self.sleep = sleep
        self.max_attempts = max_attempts
        self.refresh = refresh

    def _access(self) -> str:
        return self._token if isinstance(self._token, str) else self._token()

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=API_BASE, timeout=20, transport=self.transport,
                            follow_redirects=False, trust_env=False)

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        raw = response.headers.get("Retry-After")
        try:
            return float(raw) if raw is not None else None
        except ValueError:
            return None

    @classmethod
    def _delay(cls, response: httpx.Response, attempt: int) -> float:
        retry = cls._retry_after(response)
        if retry is not None and 0 <= retry <= 60:
            return retry
        return float(min(2 ** (attempt - 1), 30))

    def _get(self, client: httpx.Client, path: str,
             params: Mapping[str, str | int] | None = None, *,
             history_query: bool = False) -> dict[str, Any]:
        refreshed = False
        attempt = 0
        while True:
            attempt += 1
            try:
                response = client.get(path, params=dict(params or {}),
                                      headers={"Authorization": "Bearer " + self._access()})
            except httpx.HTTPError:
                raise MonzoAPIError("Monzo request failed") from None
            status = response.status_code
            if status == 200:
                try:
                    body = response.json()
                except ValueError:
                    raise MonzoAPIError("Monzo returned invalid JSON", status_code=200) from None
                if not isinstance(body, dict):
                    raise MonzoAPIError("Monzo returned an unexpected payload", status_code=200)
                return cast(dict[str, Any], body)
            code, message = _error_fields(response)
            if status == 401:
                if self.refresh is not None and not refreshed:
                    refreshed = True
                    self._token = self.refresh()
                    attempt -= 1
                    continue
                raise MonzoAuthError("Monzo access token is invalid or expired",
                                     status_code=401, code=code)
            if status == 403:
                insufficient = "insufficient_permissions" in (code or "") \
                    or "insufficient" in message.lower()
                if history_query and (insufficient or code is None):
                    raise MonzoSCARequiredError(SCA_HISTORY_MESSAGE, status_code=403, code=code)
                raise MonzoSCARequiredError(SCA_APPROVAL_MESSAGE, status_code=403, code=code)
            if status in _RETRYABLE:
                if attempt < self.max_attempts:
                    self.sleep(self._delay(response, attempt))
                    continue
                if status == 429:
                    raise MonzoRateLimitError("Monzo rate limit exceeded",
                                              retry_after=self._retry_after(response), code=code)
            raise MonzoAPIError("Monzo request failed", status_code=status, code=code)

    @staticmethod
    def _rows(body: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
        rows = body.get(key)
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise MonzoAPIError(f"Monzo response lacks a {key} list")
        return cast(list[dict[str, Any]], rows)

    def list_accounts(self, *, include_closed: bool = False) -> tuple[MonzoAccount, ...]:
        with self._client() as client:
            rows = self._rows(self._get(client, "/accounts"), "accounts")
        accounts: list[MonzoAccount] = []
        for row in rows:
            account_id = row.get("id")
            if not isinstance(account_id, str) or not account_id:
                raise MonzoAPIError("Monzo account without an id")
            closed = bool(row.get("closed"))
            if closed and not include_closed:
                continue
            owners = row.get("owners")
            accounts.append(MonzoAccount(
                id=account_id, description=_text(row.get("description")),
                type=_text(row.get("type")), closed=closed,
                created=_parse_time(row["created"]) if _text(row.get("created")) else None,
                currency=_text(row.get("currency")),
                owners=tuple(o["user_id"] for o in owners if isinstance(o, dict)
                             and isinstance(o.get("user_id"), str))
                if isinstance(owners, list) else (),
            ))
        return tuple(accounts)

    def get_balance(self, account_id: str) -> MonzoBalance:
        with self._client() as client:
            body = self._get(client, "/balance", {"account_id": account_id})
        if body.get("currency") != "GBP":
            raise MonzoAPIError("Only GBP Monzo accounts are supported")
        spend = body.get("spend_today")
        return MonzoBalance(
            account_id=account_id, balance=minor_to_decimal(body.get("balance")),
            total_balance=minor_to_decimal(body.get("total_balance")), currency="GBP",
            spend_today=minor_to_decimal(spend) if spend is not None else None,
        )

    def list_pots(self, account_id: str, *, include_deleted: bool = False) -> tuple[MonzoPot, ...]:
        with self._client() as client:
            rows = self._rows(self._get(client, "/pots", {"current_account_id": account_id}),
                              "pots")
        pots: list[MonzoPot] = []
        for row in rows:
            deleted = bool(row.get("deleted"))
            if deleted and not include_deleted:
                continue
            pot_id = row.get("id")
            if not isinstance(pot_id, str) or not pot_id:
                raise MonzoAPIError("Monzo pot without an id")
            if row.get("currency", "GBP") != "GBP":
                raise MonzoAPIError("Only GBP Monzo pots are supported")
            pots.append(MonzoPot(
                id=pot_id, name=_text(row.get("name")) or pot_id,
                balance=minor_to_decimal(row.get("balance")), currency="GBP", deleted=deleted,
                style=_text(row.get("style")), pot_type=_text(row.get("type")),
                isa_wrapper=_text(row.get("isa_wrapper")),
                current_account_id=_text(row.get("current_account_id")),
            ))
        return tuple(pots)

    @staticmethod
    def _remember(row: Mapping[str, Any], found: dict[str, dict[str, Any]]) -> None:
        tx_id = row.get("id")
        if not isinstance(tx_id, str) or not tx_id:
            raise MonzoAPIError("Monzo transaction without an id")
        prior = found.get(tx_id)
        if prior is not None and prior != dict(row):
            raise MonzoAPIError("Monzo transaction changed during pagination")
        found[tx_id] = dict(row)

    def _fetch_page(self, client: httpx.Client, account_id: str, *,
                    since: str | None, before: datetime | None,
                    limit: int) -> list[dict[str, Any]]:
        params: dict[str, str | int] = {"account_id": account_id, "limit": limit,
                                        "expand[]": "merchant"}
        if since:
            params["since"] = since
        if before is not None:
            params["before"] = iso(before)
        return self._rows(self._get(client, "/transactions", params, history_query=True),
                          "transactions")

    def _window(self, client: httpx.Client, account_id: str, left: datetime, right: datetime,
                limit: int, found: dict[str, dict[str, Any]]) -> None:
        # Split saturated pages by time, overlap the halves by 1 ms and dedupe by id,
        # independent of server ordering and tied timestamps.
        rows = self._fetch_page(client, account_id, since=iso(left - TICK), before=right,
                                limit=limit)
        if len(rows) >= limit:
            if right - left <= 2 * TICK:
                raise MonzoAPIError("Too many Monzo transactions share one timestamp to page")
            middle = left + (right - left) / 2
            self._window(client, account_id, left, middle + TICK, limit, found)
            self._window(client, account_id, middle, right, limit, found)
            return
        for row in rows:
            self._remember(row, found)

    def _cursor(self, client: httpx.Client, account_id: str, cursor: str | None,
                end: datetime, limit: int, found: dict[str, dict[str, Any]]) -> None:
        """Page forward with transaction-id cursors (``since`` = last id of the page)."""
        since = cursor
        used: set[str] = set()
        while True:
            rows = self._fetch_page(client, account_id, since=since, before=end, limit=limit)
            fresh = 0
            for row in rows:
                if row.get("id") not in found:
                    fresh += 1
                self._remember(row, found)
            if len(rows) < limit:
                return
            stamps = [_parse_time(r.get("created")) for r in rows]
            ascending = stamps[-1] >= stamps[0]
            edge = rows[-1] if ascending else rows[0]
            nxt = edge.get("id")
            if not isinstance(nxt, str) or nxt == since or nxt in used or fresh == 0:
                raise MonzoAPIError("Monzo pagination cursor did not advance")
            used.add(nxt)
            since = nxt

    def list_raw_transactions(self, account_id: str, *, since: datetime | str | None = None,
                              before: datetime | None = None, limit: int = MAX_PAGE,
                              clamp_history: bool = False) -> tuple[dict[str, Any], ...]:
        """Fetch raw transactions with automatic time-window chunking and page splitting.

        ``since`` may be a datetime or a transaction-id cursor. Datetime ranges are split
        into windows of at most 89 days; a saturated page (``limit`` rows) is bisected by
        time with a 1 ms overlap and deduplicated by id.
        """
        if not 1 <= limit <= MAX_PAGE:
            raise ValueError("limit must be between 1 and 100")
        now = _aware(self.clock(), "clock")
        end = _aware(before, "before") if before is not None else now
        cursor: str | None = None
        start: datetime | None
        if isinstance(since, str):
            if not since:
                raise ValueError("since cursor must be a non-empty transaction id")
            cursor, start = since, None
        else:
            start = _aware(since, "since") if since is not None else None
        if clamp_history and cursor is None:
            start = clamp_since_for_refresh(start, now)
        if start is not None and start >= end:
            return ()
        found: dict[str, dict[str, Any]] = {}
        with self._client() as client:
            if cursor is not None or start is None:
                self._cursor(client, account_id, cursor, end, limit, found)
            else:
                left = start
                while left < end:
                    right = min(end, left + REFRESH_WINDOW)
                    self._window(client, account_id, left, right, limit, found)
                    left = right
        rows = list(found.values())
        rows.sort(key=lambda r: (_parse_time(r.get("created")), str(r.get("id"))))
        return tuple(rows)

    def list_transactions(self, account_id: str, *, since: datetime | str | None = None,
                          before: datetime | None = None, limit: int = MAX_PAGE,
                          include_pending: bool = True,
                          clamp_history: bool = False) -> tuple[MonzoEvent, ...]:
        """Normalised transactions (declined skipped), deduplicated and sorted by time."""
        rows = self.list_raw_transactions(account_id, since=since, before=before, limit=limit,
                                          clamp_history=clamp_history)
        return normalize_transactions(rows, account_id, include_pending=include_pending)

    def sync_account(self, account_id: str | None = None, *, since: datetime | None = None,
                     before: datetime | None = None, include_pending: bool = True,
                     clamp_history: bool = True) -> MonzoAccountSync:
        """Fetch one account's details, balance, active pots and normalised transactions.

        By default ``since`` is clamped to the last 89 days, which stays readable after
        the 5-minute post-approval window. Pass ``clamp_history=False`` during a fresh
        approval to backfill full history.
        """
        now = _aware(self.clock(), "clock")
        end = _aware(before, "before") if before is not None else now
        eligible = [a for a in self.list_accounts() if a.is_uk_current
                    and (account_id is None or a.id == account_id)]
        if len(eligible) != 1:
            raise MonzoAPIError("Select exactly one open UK Monzo current account")
        account = eligible[0]
        if clamp_history:
            start = clamp_since_for_refresh(since, now)
            clamped = since is None or start > _aware(since, "since")
        else:
            start = _aware(since, "since") if since is not None else (
                account.created or clamp_since_for_refresh(None, now))
            clamped = False
        balance = self.get_balance(account.id)
        pots = self.list_pots(account.id)
        rows = self.list_raw_transactions(account.id, since=start, before=end)
        declined = sum(1 for r in rows if r.get("decline_reason"))
        everything = normalize_transactions(rows, account.id)
        events = everything if include_pending else tuple(e for e in everything if not e.pending)
        pending_skipped = len(everything) - len(events)
        return MonzoAccountSync(account=account, balance=balance, pots=pots, events=events,
                                since=start, before=end, skipped_declined=declined,
                                skipped_pending=pending_skipped, history_clamped=clamped)
