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

## Fast feedback

Push a branch. Offline verification uses mocked HTTP, an in-memory database and
no broker credentials. Run the same suite locally with the offline checks above.
To reproduce a diagnostic category, run:

```sh
uv run --locked --no-dev python -m alpholio.replay EXACT_SMALL
```

The first word tests total versus three cash buckets plus investments. The
second tests investments versus the sum of wallet values. EXACT means zero
difference. SMALL means a nonzero difference inside a hypothetical nearest-cent
rounding bound for GBP, USD or EUR. GAP means anything else. A SMALL result
does not prove rounding. Sequential requests may see different prices.
All nine pairs are exercised with both signs. No real instruments, identifiers,
amounts or counts are copied. Each fixture is invented from the category.
Replay reproduces the mismatch class only. It cannot prove live compatibility.

## Live observer

Dispatch Verify Trading 212 on main once per configured account. The first run
of this version must print ALPHOLIO_V1. Rerun that job to sample again on the
same revision. Earlier runs execute older code. Only EXACT_EXACT passes. Other
codes include MISSING, AUTH, RATE_LIMIT, HTTP, SIZE, NETWORK, SCHEMA and CURRENCY.
The code and outcome are public. Raw responses stay in memory and are discarded.
The job checks out a fixed observer commit, runs isolated standard-library Python
and never runs application code. Keep that commit reachable when merging.
Review any observer and workflow changes independently.

Repository secrets remain accessible to anyone who can write workflows. Pinning
this job protects against ordinary application edits only. For stronger separation
remove both repository secrets after moving to a dedicated trusted host. Revoke
the old broker key and issue a read-only replacement there. Never give candidate
code access to the host, its secrets or the ability to deploy workloads there.

## Optional private K3s run

From a separately reviewed copy of trusted/ outside any automatically updated
checkout, provision the alpholio-observer namespace on a trusted cluster. Use
a dedicated cluster if other agents can deploy arbitrary workloads or read
secrets there. Restrict namespace access and egress independently. Create a
Secret named trading212-isa or trading212-invest with KEY and SECRET fields
out of band. Use an audited official Python 3.12 slim image digest for IMAGE
in the form docker.io/library/python@sha256:... including the full digest.

```sh
python3 -I -S trusted/job.py isa "$IMAGE" | kubectl create -f -
kubectl -n alpholio-observer logs -f job/NAME_FROM_CREATE
```

The generator validates the collector checksum and emits a one-shot Job.
It includes only secret references. There is no service, scheduled refresh,
remote command listener or raw data store. Only the category should leave the
trusted host. Kubernetes admins and anyone allowed to create arbitrary pods
in this namespace must be trusted. No cluster permissions are required for replay.

## Reconcile executions and compare an alternative

Run **Audit Trading 212 history** manually on main, using the account whose
read-only key allows order history, transactions, dividends, summary and positions.
The pinned job does not persist a ledger. In the public log only fixed statuses
are emitted. SHARES compares signed quantities per ticker including closed
positions, CASH compares reconstructed cash with cash buckets, SNAPSHOT checks
the total and sum of current wallet values. EXACT_WITH_EVENTS means trades alone
did not match. TRADES_ONLY_MATCH means applying all other fills caused a mismatch.
UNKNOWN cash may indicate missing permissions or another currency. Never infer
that the broker is wrong from a gap.

This is a consistency check of returned records starting at zero. It uses individual
fill IDs, applies BUY/SELL direction to absolute quantities and net wallet values,
and assumes these values include costs. Non-trade quantities are treated as deltas.
Deposits are positive, withdrawals and fees negative, transfers and income retain
their supplied signs. No FX conversion or opening balance is inferred.

If reported quantities disagree, the audit can check a published split calendar
in trusted/history.py. It requires a single recognised ISIN on every fill and
any current position, no non-trade fills for that listing, and exact agreement
after applying the entire calendar. It uses exchange-local execution dates.
It leaves source quantities, cash, fees and trade amounts unchanged. Already
reconciled holdings take precedence. The original calendar is for Tesla ordinary
shares. Other instruments require their own verified references. The offline
diagnostic bundle intentionally omits real ISINs and cannot establish identity.
A successful reference adjustment is reported as EXACT_WITH_EVENTS.

Endpoints are read sequentially. Activity during capture,
omitted events and offsetting errors can affect results. Exact quantity agreement
uses broker marks for present value, not an independent historical price feed.

### Private comparison

Only on a trusted local host, review and copy trusted/{collect,history,export_flows}.py
at a single fixed revision. Distribute no keys or real flows to CI. In an isolated
shell with read-only KEY and SECRET supplied by your local secret manager:

```sh
python3 -I -S trusted/export_flows.py ~/private-flows.json
```

Append a broker ticker to replace just that ticker. The private file contains
sensitive dated amounts and totals. Keep it outside the repository. In a separate
credential-free shell on a trusted machine with a reviewed copy of the calculator:

```sh
python3 -I -S alpholio/counterfactual.py ~/private-flows.json ~/benchmark.csv --cost-bps 0
```

Provide a complete daily total-return series with columns date,currency,close,
ISO dates and positive decimal values. Use the account currency, including
historical FX, splits and reinvested income. For example, use an accumulating
fund's adjusted GBP closes. Verify data coverage independently. The calculator
assumes the first supplied close on or after each London calendar date is tradable,
rejects gaps over five days at execution or valuation, and ignores future quotes.
For an intraday snapshot, the last close can be stale. Compare after markets close.
No taxes, ongoing platform fees or cash interest are simulated in the benchmark.

Whole account mode invests net daily external funding and sells for withdrawals.
It excludes actual internal trades, dividends and interest from benchmark funding.
Single ticker mode redirects the same net spend on buys and requires the same
cash payments on sale and dividend dates. It retains the rest of the portfolio
at actual terminal value. Costs are basis points of benchmark notional on each
net buy or sale. Fractional units are allowed. A withdrawal the alternative cannot
fund stops the run. The comparison reports terminal wealth, not tax basis or IRR.
Only use the export for a reconciled single-currency history with known coverage.
In-kind transfers and unsupported corporate actions require additional valuation.

## Diagnose share gaps without publishing the ledger

Run **Diagnose Trading 212 share gaps** on main as the repository owner.
This optional observer requests only orders and open positions. It neither
changes account data nor relaxes the strict audit. A successful diagnostic
job means the analysis completed. Look for ALPHOLIO_REPLAY_V1 EXACT or GAP
in its output. The public flags summarise all affected instruments.

| Flag | What to investigate |
| --- | --- |
| ORDER_TOTAL | Absolute fill quantities disagree with a reported order total |
| OFFSET_SAME_SECURITY | Opposite residuals cancel across listings linked by an ISIN |
| IDENTITY_CHANGE | More than one ISIN appears for the same listing |
| SPLIT_PATTERN | One common forward or reverse split at a day boundary could explain the residual |
| MICRO_RESIDUAL | A nonzero discrepancy is at most one millionth of a share |
| NEGATIVE_PREFIX | At some point the reconstructed quantity went below zero |
| NON_TRADE or TRADES_ALONE | Review corporate actions, especially where dropping them gives a match |
| NO_FILLS or NO_OPEN_POSITION | An open position lacks fills, or history leaves units in a closed listing |
| UNCLASSIFIED | None of the above patterns matched |

Flags are leads. A numerical pattern cannot verify an event, and fills tied on
execution time can arrive out of order. Compare to broker statements before
making adjustments. No hypothesis is applied automatically.

### Optional encrypted export

Leave the checkbox off for flags only. Enabling it explicitly shares the
mismatching histories with the temporary workspace holding the recipient key.
Only mismatched listings are included. The bundle retains trade dates (London),
chronological order, sides, event types, exact fill and order quantities, current
share counts, and random within-export labels linking fills, orders, listings and
securities. It excludes real ticker names, ISINs, broker IDs, prices, cash and
credentials. These records are pseudonymous and remain sensitive.

Only if requested and gaps exist, the collector pads the replay to 4 MiB and
uses OpenSSL CMS (AES-256-GCM, RSA-OAEP) to seal it in memory. The public
GitHub artifact contains ciphertext only. Anyone with read access can copy it.
Retention is one day and does not revoke downloaded copies. The public certificate
is temporary and specific to this workspace. The private key is never in GitHub.
Export stops one day before the certificate expires (7 January 2027 UTC).
If the workspace key is lost, the bundle cannot be recovered. Future recipients
need a new reviewed certificate and pin. Keep the pinned commit reachable.

After verifying the repo, workflow, actor, commit and run, extract only
share-replay.p7m from that run's ZIP in a private directory. Never process
unsolicited archives. The recipient can inspect aggregate flags offline:

```sh
python3 -I -S trusted/inspect_replay.py /private/share-replay.p7m --key /private/replay.key
```

For further local investigation, replay_io.unseal returns the bundle in memory.
replay_analysis.analyse computes exact observed-minus-reconstructed residuals
by random listing label. Run only reviewed analysis locally. Do not put the
private key, decrypted records or actual residuals in CI, issues or PRs.
