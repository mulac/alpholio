"""Test and sync saved provider connections without returning secrets."""

import time
from contextlib import closing
from datetime import UTC, datetime

import httpx

from alpholio.connections import (
    ConnectionError,
    configured_accounts,
    credentials_ready,
    load_oauth_meta,
    load_saved,
    monzo_authorized,
    provider_source,
    resolved_value,
    save_oauth_meta,
    save_provider,
    with_saved_credentials,
)
from alpholio.custodians.ibkr import FlexError, download, inspect_statement
from alpholio.custodians.monzo import MonzoError
from alpholio.custodians.monzo_auth import BASE, Tokens
from alpholio.custodians.trading212 import BASE as T212_BASE
from alpholio.custodians.trading212 import fetch
from alpholio.database import connect
from alpholio.ledger import provider_health
from alpholio.sync import ingest, label_for, prepare_storage, provider_for

APPROVE_MONZO = "Approve access in your Monzo app and retry"
HISTORY_EXPIRED = "Full-history access expired. Connect Monzo again."


def _health_for(settings, provider):
    labels = {"isa": ("trading212", "isa"), "invest": ("trading212", "invest"),
              "ibkr": ("ibkr", label_for("ibkr", settings)),
              "monzo": ("monzo", label_for("monzo", settings))}
    want_provider, want_label = labels[provider]
    prepare_storage(settings)
    with closing(connect(settings.db)) as db:
        rows = provider_health(db, configured_accounts(settings))
    for row in rows:
        if row["provider"] == want_provider and row["label"] == want_label:
            return row
    return dict(last_success_at=None, last_error=None, last_finished_at=None, events=0)


def public_connections(settings, *, origin):
    saved = load_saved(settings)
    effective = with_saved_credentials(settings)
    providers = {}
    for name in ("isa", "invest", "ibkr", "monzo"):
        health = _health_for(settings, name)
        item = dict(
            provider=name,
            configured=credentials_ready(effective, name),
            source=provider_source(settings, saved, name),
            last_sync_at=health.get("last_success_at") or health.get("last_finished_at"),
            last_error=health.get("last_error"),
            env_locked=provider_source(settings, saved, name) == "env",
        )
        if name in ("isa", "invest"):
            prefix = "trading212_" + name
            item["api_key"] = _field(settings, saved, name, prefix + "_api_key", secret=True)
            item["secret_key"] = _field(settings, saved, name, prefix + "_secret_key", secret=True)
        elif name == "ibkr":
            item["flex_token"] = _field(settings, saved, name, "ibkr_flex_token", secret=True)
            item["flex_query_id"] = _field(settings, saved, name, "ibkr_flex_query_id", secret=False)
            item["account_id"] = _field(settings, saved, name, "ibkr_account_id", secret=False)
        else:
            item["client_id"] = _field(settings, saved, name, "monzo_client_id", secret=False)
            item["client_secret"] = _field(settings, saved, name, "monzo_client_secret", secret=True)
            item["account_id"] = _field(settings, saved, name, "monzo_account_id", secret=False)
            item["authorized"] = monzo_authorized(effective)
            item["callback_url"] = origin.rstrip("/") + "/auth/monzo/callback"
            item["needs_approval"] = False
            meta = load_oauth_meta(effective)
            item["authorized_at"] = meta.get("authorized_at")
        providers[name] = item
    return dict(providers=providers, callback_url=origin.rstrip("/") + "/auth/monzo/callback")


def _field(settings, saved, provider, field, *, secret):
    value, source = resolved_value(settings, saved, provider, field)
    data = dict(configured=bool(value), source=source)
    if secret:
        data["hint"] = None if not value else ("••••" if len(value) <= 4 else value[-4:])
    else:
        data["value"] = value
        data["hint"] = None if not value else ("••••" if len(value) <= 4 else value[-4:])
    return data


def _require(settings, provider):
    effective = with_saved_credentials(settings)
    if not credentials_ready(effective, provider):
        raise ConnectionError("Save credentials for this provider first")
    return effective


def test_trading212(settings, label, *, transport=None):
    effective = _require(settings, label)
    key, secret = effective.credentials(label)
    try:
        with httpx.Client(base_url=T212_BASE, auth=httpx.BasicAuth(key, secret), timeout=20,
                          transport=transport, follow_redirects=False) as client:
            fetch(client, "account/summary")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise ConnectionError("Trading 212 rejected the API key or secret") from None
        raise ConnectionError("Trading 212 request failed") from None
    except httpx.HTTPError:
        raise ConnectionError("Trading 212 connection failed") from None
    return dict(ok=True, message="Connected to Trading 212 " + label.upper())


def test_ibkr(settings, *, transport=None):
    effective = _require(settings, "ibkr")
    token = effective.ibkr_flex_token.get_secret_value()
    query = effective.ibkr_flex_query_id
    if not str(query or "").isdigit():
        raise ConnectionError("IBKR Flex Query ID must be numeric digits only")
    try:
        body = download(token, query, transport=transport)
        report = inspect_statement(
            body, account_id=effective.ibkr_account_id, timezone=effective.ibkr_timezone,
        )
    except FlexError as exc:
        raise ConnectionError(str(exc)) from None
    if not report["ok"]:
        raise ConnectionError(report["error"])
    result = dict(ok=True, message="Connected to IBKR Flex",
                  sections=report["sections"], warnings=report["warnings"],
                  from_date=report.get("from_date"), to_date=report.get("to_date"))
    if report["warnings"]:
        result["message"] = "Connected to IBKR Flex. " + " ".join(report["warnings"])
    return result


def _monzo_tokens(settings, *, transport=None):
    effective = _require(settings, "monzo")
    if not monzo_authorized(effective):
        raise ConnectionError("Connect Monzo to authorise this app")
    return effective, Tokens(effective.monzo_token_file.expanduser(), effective.monzo_client_id,
                             effective.monzo_client_secret.get_secret_value(), transport=transport)


def list_monzo_accounts(settings, *, transport=None, token_transport=None):
    effective, tokens = _monzo_tokens(settings, transport=token_transport)
    try:
        access = tokens.access()
        with httpx.Client(base_url=BASE, timeout=20, transport=transport,
                          follow_redirects=False, trust_env=False) as client:
            response = client.get("/accounts", headers={"Authorization": "Bearer " + access})
            if response.status_code in (401, 403):
                raise ConnectionError(APPROVE_MONZO)
            if response.status_code != 200:
                raise ConnectionError("Monzo request failed")
            accounts = response.json().get("accounts") or []
    except MonzoError as exc:
        message = str(exc)
        if "authoris" in message.lower() or "token" in message.lower():
            raise ConnectionError("Connect Monzo to authorise this app") from None
        raise ConnectionError(message) from None
    except httpx.HTTPError:
        raise ConnectionError("Monzo connection failed") from None
    eligible = [dict(id=item.get("id"), description=item.get("description") or item.get("id"),
                     type=item.get("type") or "uk_retail")
                for item in accounts
                if item.get("id") and not item.get("closed")
                and (item.get("type") or "uk_retail") in {"uk_retail", "uk_retail_joint"}]
    selected = effective.monzo_account_id
    if not selected and len(eligible) == 1:
        selected = eligible[0]["id"]
        save_provider(settings, "monzo", {"account_id": selected})
    return dict(ok=True, accounts=eligible, account_id=selected,
                message="Connected to Monzo" if eligible else "No open UK current account found")


def test_monzo(settings, *, transport=None, token_transport=None):
    result = list_monzo_accounts(settings, transport=transport, token_transport=token_transport)
    if not result["accounts"]:
        raise ConnectionError("No open UK current account found")
    if not result["account_id"] and len(result["accounts"]) > 1:
        result["message"] = "Connected — choose a Monzo account"
        result["needs_account"] = True
        return result
    result["message"] = "Connected to Monzo"
    return result


def _cursor_missing(settings, provider, label):
    prepare_storage(settings)
    with closing(connect(settings.db)) as db:
        row = db.execute("SELECT cursor FROM accounts WHERE provider=? AND label=?",
                         (provider, label)).fetchone()
    return not row or not row[0]


def sync_provider(settings, provider, *, transports=None):
    transports = transports or {}
    effective = _require(settings, provider)
    first = False
    try:
        if provider in ("isa", "invest"):
            batch, missing, gaps = ingest(effective, provider)
            count = len(batch.events)
            message = f"Connected — {count} transactions synced"
            if batch.snapshot:
                message = (f"Connected — {count} transactions synced, "
                           f"{len(batch.snapshot.positions or ())} positions")
        elif provider == "ibkr":
            batch, missing, gaps = ingest(effective, "ibkr")
            message = f"Connected — {len(batch.events)} transactions synced"
        elif provider == "monzo":
            label = label_for("monzo", effective)
            first = _cursor_missing(effective, "monzo", label)
            tokens = Tokens(effective.monzo_token_file.expanduser(), effective.monzo_client_id,
                            effective.monzo_client_secret.get_secret_value(),
                            transport=transports.get("token"))
            deadline = None
            if first:
                meta = load_oauth_meta(effective)
                authorized_at = meta.get("authorized_at")
                if authorized_at:
                    deadline = float(authorized_at) + 290
                    if time.time() > deadline:
                        raise ConnectionError(HISTORY_EXPIRED)
                else:
                    deadline = time.monotonic() + 290
            monzo = provider_for("monzo", effective, tokens=tokens, history_deadline=deadline)
            if first:
                monzo.backfill = True
            if transports.get("api"):
                monzo.transport = transports["api"]
            batch, missing, gaps = ingest(effective, "monzo", provider=monzo)
            message = f"Connected — {len(batch.events)} transactions synced"
        else:
            raise ConnectionError("Unknown provider")
    except ConnectionError:
        raise
    except MonzoError as exc:
        text = str(exc)
        if "Approve access" in text or "reauthorise" in text:
            raise ConnectionError(APPROVE_MONZO) from None
        if "Full-history" in text or "History gap" in text or "login" in text.lower():
            raise ConnectionError(HISTORY_EXPIRED if first else text) from None
        raise ConnectionError(text) from None
    except FlexError as exc:
        raise ConnectionError(str(exc)) from None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise ConnectionError("The provider rejected these credentials") from None
        raise ConnectionError("Provider request failed") from None
    except ValueError as exc:
        raise ConnectionError(str(exc) or "Sync failed") from None
    except Exception:
        raise ConnectionError("Sync failed. Check credentials and permissions.") from None
    result = dict(ok=True, message=message, events=len(batch.events),
                  missing=[list(item) for item in missing], gaps=gaps)
    if provider == "monzo" and first:
        save_oauth_meta(effective, dict(load_oauth_meta(effective), first_sync_at=datetime.now(UTC).isoformat()))
    return result


def sync_all(settings, *, transports=None):
    """Sync every configured provider and return a secret-free summary."""
    names = configured_accounts(settings)
    results = []
    for name in names:
        try:
            item = sync_provider(settings, name, transports=transports)
            results.append(dict(provider=name, ok=True, message=item.get("message"),
                                events=item.get("events", 0)))
        except ConnectionError as exc:
            results.append(dict(provider=name, ok=False, error=str(exc), events=0))
        except Exception:
            results.append(dict(provider=name, ok=False, error="Sync failed", events=0))
    succeeded = sum(1 for item in results if item["ok"])
    events = sum(int(item.get("events") or 0) for item in results)
    failed = [item for item in results if not item["ok"]]
    if not results:
        summary = "No configured providers to sync"
    elif succeeded == len(results):
        summary = f"Synced {succeeded} provider{'s' if succeeded != 1 else ''} · {events} transactions"
    else:
        details = "; ".join(f"{item['provider']}: {item.get('error') or 'Sync failed'}"
                            for item in failed)
        summary = (f"Synced {succeeded}/{len(results)} providers · {events} transactions"
                   + (f" · {details}" if details else ""))
    return dict(ok=succeeded == len(results), summary=summary,
                synced=succeeded, failed=len(results) - succeeded, events=events,
                results=results)


def test_provider(settings, provider, *, transports=None):
    transports = transports or {}
    if provider in ("isa", "invest"):
        return test_trading212(settings, provider, transport=transports.get("api"))
    if provider == "ibkr":
        return test_ibkr(settings, transport=transports.get("flex"))
    if provider == "monzo":
        return test_monzo(settings, transport=transports.get("api"),
                          token_transport=transports.get("token"))
    raise ConnectionError("Unknown provider")
