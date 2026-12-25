import argparse
import os
import time
from contextlib import closing
from pathlib import Path

from alpholio.config import Settings
from alpholio.custodians.ibkr import FlexError, InteractiveBrokers
from alpholio.custodians.monzo import Monzo, MonzoError
from alpholio.custodians.monzo_auth import Tokens, browser_login
from alpholio.custodians.trading212 import Trading212
from alpholio.database import connect
from alpholio.portfolio.management import differences, sync


def provider_for(args, settings):
    if args.account == "monzo":
        if not settings.monzo_client_id or not settings.monzo_client_secret:
            raise MonzoError("Set MONZO_CLIENT_ID and MONZO_CLIENT_SECRET")
        tokens = Tokens(settings.monzo_token_file.expanduser(), settings.monzo_client_id,
                        settings.monzo_client_secret.get_secret_value())
        deadline = None
        if args.login:
            code = browser_login(settings.monzo_client_id)
            deadline = time.monotonic() + 290
            tokens.access(code=code)
            input("Approve access in the Monzo app, then press Enter immediately. ")
        return Monzo(args.label, tokens, account_id=settings.monzo_account_id,
                     backfill=args.login, history_deadline=deadline)
    if args.account == "ibkr":
        token = settings.ibkr_flex_token
        return InteractiveBrokers(args.label, account_id=settings.ibkr_account_id,
                                  timezone=settings.ibkr_timezone, file=args.file,
                                  token=token.get_secret_value() if token and not args.file else None,
                                  query_id=settings.ibkr_flex_query_id)
    return Trading212(args.account, *settings.credentials(args.account))


def main():
    parser = argparse.ArgumentParser(description="Sync a read-only account into Alpholio")
    commands = parser.add_subparsers(dest="account", required=True)
    for name in ("isa", "invest"):
        commands.add_parser(name, help="Trading 212 " + name)
    bank = commands.add_parser("monzo", help="Monzo UK current account")
    bank.add_argument("--login", action="store_true", help="Authorise locally and fetch full history")
    broker = commands.add_parser("ibkr", help="Interactive Brokers Activity Flex")
    broker.add_argument("--file", type=Path, help="Read a local XML statement offline")
    for command in (bank, broker):
        command.add_argument("--label", default="default", help="Stable local account alias")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        settings = Settings()
        provider = provider_for(args, settings)
        settings.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(connect(settings.db)) as db:
            batch = sync(db, provider)
            missing = db.execute("SELECT missing_from,missing_to FROM statement_gaps "
                                 "WHERE provider=? AND label=? ORDER BY missing_from",
                                 (provider.provider, provider.label)).fetchall()
    except (FlexError, MonzoError) as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        # HTTP exceptions, validation errors and XML may contain private data.
        raise SystemExit(f"Sync failed ({type(exc).__name__}). Check setup and permissions.") from None
    snapshot = batch.snapshot
    if args.account in ("isa", "invest"):
        print(f"{args.account} {snapshot.observed_at}: {snapshot.currency} {snapshot.total}, "
              f"cash {snapshot.cash}, investments {snapshot.investments}, "
              f"{len(snapshot.positions)} positions")
    else:
        print(f"{args.account} saved {snapshot.observed_at.isoformat()} "
              f"({len(batch.events)} events in source)")
    for start, end in missing:
        print(f"No statement coverage from {start} through {end}. Check the report periods.")
    if gaps := differences(snapshot):
        raise SystemExit("Saved with reconciliation differences in " + ", ".join(gaps))


if __name__ == "__main__":
    main()
