"""Build a provider and ingest one account. Shared by the CLI and the server."""

import os
import shutil
from contextlib import closing

from alpholio.connections import loop_accounts, with_saved_credentials
from alpholio.custodians.ibkr import FlexError, InteractiveBrokers
from alpholio.custodians.monzo import Monzo, MonzoError
from alpholio.custodians.monzo_auth import Tokens
from alpholio.custodians.trading212 import Trading212
from alpholio.database import connect
from alpholio.portfolio.management import differences, sync


def prepare_storage(settings):
    os.umask(0o077)
    settings.db.parent.mkdir(parents=True, exist_ok=True)
    token = settings.monzo_token_file.expanduser()
    token.parent.mkdir(parents=True, exist_ok=True)
    seed = settings.monzo_token_seed
    if seed and not token.is_file():
        source = seed.expanduser()
        if source.is_file():
            shutil.copyfile(source, token)
            token.chmod(0o600)


def provider_for(account, settings, *, label="default", login=False, file=None,
                 history_deadline=None, tokens=None):
    if account == "monzo":
        if login:
            raise MonzoError("Authorise Monzo with the local CLI, then copy the token file")
        if not settings.monzo_client_id or not settings.monzo_client_secret:
            raise MonzoError("Set MONZO_CLIENT_ID and MONZO_CLIENT_SECRET")
        tokens = tokens or Tokens(settings.monzo_token_file.expanduser(), settings.monzo_client_id,
                                  settings.monzo_client_secret.get_secret_value())
        return Monzo(label, tokens, account_id=settings.monzo_account_id,
                     backfill=False, history_deadline=history_deadline)
    if account == "ibkr":
        token = settings.ibkr_flex_token
        return InteractiveBrokers(label, account_id=settings.ibkr_account_id,
                                  timezone=settings.ibkr_timezone, file=file,
                                  token=token.get_secret_value() if token and not file else None,
                                  query_id=settings.ibkr_flex_query_id)
    if account in ("isa", "invest"):
        return Trading212(account, *settings.credentials(account), history=True)
    raise ValueError("Unknown account")


def label_for(account, settings, override=None):
    if override:
        return override
    if account == "monzo":
        return settings.monzo_label
    if account == "ibkr":
        return settings.ibkr_label
    return account


def _monzo_needs_backfill(settings, label):
    with closing(connect(settings.db)) as db:
        row = db.execute("SELECT cursor FROM accounts WHERE provider=? AND label=?",
                         ("monzo", label)).fetchone()
    return not row or not row[0]


def ingest(settings, account, *, label=None, file=None, provider=None, allow_backfill=False):
    settings = with_saved_credentials(settings)
    prepare_storage(settings)
    resolved_label = label_for(account, settings, label)
    provider = provider or provider_for(account, settings, label=resolved_label, file=file)
    if (allow_backfill and account == "monzo" and not getattr(provider, "backfill", False)
            and _monzo_needs_backfill(settings, provider.label)):
        provider.backfill = True
    with closing(connect(settings.db)) as db:
        batch = sync(db, provider)
        missing = db.execute("SELECT missing_from,missing_to FROM statement_gaps "
                             "WHERE provider=? AND label=? ORDER BY missing_from",
                             (provider.provider, provider.label)).fetchall()
    return batch, missing, differences(batch.snapshot) if batch.snapshot else {}


def ingest_configured(settings):
    settings = with_saved_credentials(settings)
    results = []
    for account in loop_accounts(settings):
        try:
            batch, missing, gaps = ingest(settings, account, allow_backfill=True)
            results.append(dict(account=account, ok=True, gaps=tuple(gaps), missing=tuple(missing),
                                events=len(batch.events)))
        except (FlexError, MonzoError, ValueError) as exc:
            results.append(dict(account=account, ok=False, error=type(exc).__name__))
        except Exception as exc:
            results.append(dict(account=account, ok=False, error=type(exc).__name__))
    return results
