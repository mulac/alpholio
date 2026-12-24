# Alpholio

Read-only personal finance ingestion. One sync reads one account. The Trading 212
adapter fetches the live account summary and open positions using HTTP Basic auth.
It does not place orders or import transaction history. The original prototype's
trade replay, hardcoded splits and average-cost display have been retired.
Historical returns and tax calculations are out of scope for this version.

## First run

Use Python 3.12+ and uv. Start with a new database. The old trades and cashflows
lack reliable identifiers and are not migrated. Keep any old database as a backup.

1. Generate a read-only Trading 212 key for account summary and positions.
   Do not grant trading access. Keep the key and secret out of chat and git.
2. Set TRADING212_ISA_API_KEY and TRADING212_ISA_SECRET_KEY in the environment
   or a local .env file with mode 600. For Invest replace ISA with INVEST.
3. Run `uv run --locked python main.py isa` or `uv run --locked python main.py invest`.
4. Compare total, cash, investments and position count to the app. Check quantities
   per ticker using current_positions. Repeat and check the latest view stays
   account-scoped. Each fresh observation intentionally adds a dated snapshot.

A nonzero exit with a reconciliation warning means the observation was saved.
Review available cash, reserved cash, cash in pies and the sum of wallet values.
Two sequential requests can see different prices. The summary total is authoritative.
Never add positions to that total. Keep currencies separate until FX is implemented.
An API or validation failure leaves the prior snapshot in place. Inspect sync_runs
for failures and check observed_at before using a view.

## Storage and adapters

DB defaults to data/alpholio.sqlite. Raw payloads are sensitive plaintext inside
the database. Restrict access to the directory and backups. No HTTP cache or JSON
response dumps are written. Do not expose this file directly to an agent.

Implement Provider.sync(cursor) for one stable provider/label pair. Supply raw
payloads without credentials, a stable external account ID, and either a complete
snapshot or events or both. Event IDs must be stable and namespaced by feed within
the account. Amounts and quantities are signed decimals. Timestamps require an offset.
Store monetary values as exact decimal text and use Decimal for calculations.
Do not use SQLite floating-point SUM for financial reconciliation.

Snapshots replace the entire current position set. Null positions mean unavailable,
an empty list means confirmed empty. Missing snapshots leave prior observations intact.
Identical replays reuse existing records. Conflicting identities, observations or
events abort the batch. An explicit corrections workflow is still needed.
Each run links to content-addressed source payloads. The cursor moves only after
successful ingestion. A failed run stores the error class without response details.

## Offline checks

```sh
uv lock --check
uv run --locked python -m unittest discover -s tests -v
```
