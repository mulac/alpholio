import argparse
import os
from contextlib import closing

from alpholio.config import Settings
from alpholio.custodians.trading212 import Trading212
from alpholio.database import connect
from alpholio.portfolio.management import differences, sync


def main():
    parser = argparse.ArgumentParser(description="Sync a read-only Trading 212 snapshot")
    parser.add_argument("account", choices=["isa", "invest"])
    args = parser.parse_args()
    os.umask(0o077)
    settings = Settings()
    provider = Trading212(args.account, *settings.credentials(args.account))
    settings.db.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(settings.db)) as db:
        snapshot = sync(db, provider).snapshot
    print(f"{args.account} {snapshot.observed_at}: {snapshot.currency} {snapshot.total}, "
          f"cash {snapshot.cash}, investments {snapshot.investments}, "
          f"{len(snapshot.positions)} positions")
    if gaps := differences(snapshot):
        raise SystemExit(f"Saved with reconciliation differences: {gaps}")


if __name__ == "__main__":
    main()
