import argparse
import os
import time
from pathlib import Path

from alpholio.backtest.cli import add_parser, run_cli
from alpholio.config import Settings
from alpholio.connections import with_saved_credentials
from alpholio.custodians.ibkr import FlexError
from alpholio.custodians.monzo import MonzoError
from alpholio.custodians.monzo_auth import Tokens, browser_login
from alpholio.server import serve
from alpholio.sync import ingest, label_for, prepare_storage, provider_for


def cli_provider(args, settings):
    if args.account == "monzo" and args.login:
        if not settings.monzo_client_id or not settings.monzo_client_secret:
            raise MonzoError("Set MONZO_CLIENT_ID and MONZO_CLIENT_SECRET")
        tokens = Tokens(settings.monzo_token_file.expanduser(), settings.monzo_client_id,
                        settings.monzo_client_secret.get_secret_value())
        code = browser_login(settings.monzo_client_id)
        deadline = time.monotonic() + 290
        tokens.access(code=code)
        input("Approve access in the Monzo app, then press Enter immediately. ")
        return provider_for("monzo", settings, label=args.label, tokens=tokens,
                            history_deadline=deadline), True
    label = getattr(args, "label", None) or label_for(args.account, settings)
    return provider_for(args.account, settings, label=label, file=getattr(args, "file", None)), False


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
    commands.add_parser("serve", help="Serve health probes and the read-only ledger")
    add_parser(commands)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        settings = Settings()
        if args.account == "serve":
            # Keep process-environment credentials distinct from /data/connections.json
            # so saved values can be updated or cleared without a restart.
            serve(settings)
            return
        if args.account == "backtest":
            try:
                run_cli(settings, args)
            except ValueError as exc:
                raise SystemExit(f"Backtest unavailable. {exc}") from None
            return
        settings = with_saved_credentials(settings)
        prepare_storage(settings)
        provider, backfill = cli_provider(args, settings)
        if backfill:
            provider.backfill = True
        batch, missing, gaps = ingest(settings, args.account, provider=provider)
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
    if gaps:
        raise SystemExit("Saved with reconciliation differences in " + ", ".join(gaps))


if __name__ == "__main__":
    main()
