# Alpholio

Alpholio imports [Monzo UK](#monzo-uk), [Interactive Brokers](#interactive-brokers)
and [Trading 212](#trading-212) accounts into a local SQLite ledger. One command
syncs one account. No connector places orders or initiates payments.

Use Python 3.12+ and uv. Set secrets in the local environment or a private
`.env` file with mode 600. Keep credentials, statements, databases and OAuth
links out of chat, GitHub and CI. The database and OAuth files are plaintext.
Use a private directory on an encrypted device. Use a distinct, stable
`--label` for each Monzo or IBKR account. Set `DB` to change the database path.
Back up the database before upgrading. Start the server or run a writable
sync to migrate an older ledger. Reports use a query-only snapshot and
cannot migrate a database. See the [engineering guide](ENGINEERING.md) for
supported paths, experimental models and worked examples.
The older prototype's trades and cashflows lack stable IDs. Keep a backup of
that database and start a fresh one if migrating from the prototype.

## Monzo UK

1. On Linux or macOS register a confidential client in the
   [Monzo developer portal](https://developers.monzo.com/). Use exactly
   `http://127.0.0.1:8765/callback` for the redirect URI.
2. Set `MONZO_CLIENT_ID` and `MONZO_CLIENT_SECRET`. If you have multiple open UK
   current accounts, set `MONZO_ACCOUNT_ID` using the ID from the portal's
   accounts endpoint. Only one personal or joint GBP account is selected.
3. Run `uv run --locked python main.py monzo --login`. Open the printed link
   and email link on the computer running the command, approve in the Monzo app
   and press Enter promptly. The listener binds only to loopback.
4. Repeat with `uv run --locked python main.py monzo`. Use `--login` again after a
   long gap, expired authorisation or failed initial import.

[Monzo's API](https://docs.monzo.com/) limits full history to the first five
minutes after authentication. Login requests history from account opening.
Routine syncs reread 89 days to catch late changes. Reauthorise to revisit older
corrections. The rotating token file defaults to
`~/.local/state/alpholio/monzo.json` (mode 600). To override it set
`MONZO_TOKEN_FILE` outside the repository. Treat tokens as sensitive even though
Alpholio only calls read endpoints and the OAuth token endpoint.

Check `current_balance_parts` for the current account and each active pot. The
reported total already includes pots. Exclude `pot_transfer` from spending.
`posted_events` excludes pending, reversed and declined transactions. A pending
authorisation can change amount at settlement. Raw versions remain available
through `run_sources`. Available cash may reflect pending authorisations.

## Interactive Brokers

Create a single-account [Activity Flex query](https://ibkrguides.com/brokerportal/performanceandstatements/flex.htm)
in Client Portal. Select XML, dates `yyyyMMdd`, time `HHmmss`, semicolon
between date and time, and no thousands separators. Set `IBKR_TIMEZONE` to
the report's IANA time zone (default `Europe/London`). Choose a rolling
period longer than the interval between imports and a completed reporting day.
Use a consistent query template for backfills. Omit personal contact fields.

| Section | Required output |
| --- | --- |
| Statement | accountId, fromDate, toDate |
| Account Information | currency (base) |
| Net Asset Value in Base | reportDate, cash, total, interestAccruals, dividendAccruals |
| Open Positions | Closing summary only, reportDate, levelOfDetail, conid, position, positionValue, costBasisMoney, isin if available |
| Trades | Executions only, levelOfDetail, transactionID or tradeID, dateTime, buySell, conid, quantity, netCash, assetCategory, symbol |
| Cash Transactions | Detail, transactionID, dateTime, type, amount, description and conid when applicable |
| Corporate Actions (optional) | transactionID, dateTime, conid, type, quantity |
| Transfers (optional) | transactionID, dateTime or date, direction, conid and quantity for instruments, cashTransfer for cash |

Include currency and fxRateToBase on position and transaction rows. Include
the Open Positions, Trades and Cash Transactions sections even when empty.
Set `IBKR_ACCOUNT_ID` to pin the expected account before the first import.

- **Offline** — export the query and run
  `uv run --locked python main.py ibkr --file /private/activity.xml`. This path
  uses no API token. Import older periods in any order.
- **Automatic retrieval** — enable [Flex Web Service](https://www.interactivebrokers.com/docs/web-api/flex-web-service/using-flex-web-service/generate-the-report),
  set `IBKR_FLEX_TOKEN` and `IBKR_FLEX_QUERY_ID`, then run
  `uv run --locked python main.py ibkr`. The client requests and polls for the
  same XML format. No TWS session or order access is required.

Compare closing NAV with the statement for the same date. Snapshots use local
end of report day. Account cash, converted position values and accruals are
checked against NAV. Differences, including rounding or unsupported NAV
components, remain visible. Inspect `statement_gaps` for uncovered calendar
dates between imported periods, which can include non-trading days. This
check cannot establish coverage before the earliest statement or after the last.

Events keep source currency, signed quantities, native amounts and reported
FX rates. Positions use contract IDs and base-currency values. Corporate
action rows record unit movements only. Cash is sourced from cash transactions.
Transfers remain distinct from trades. Cross-account transfer matching,
historical performance and tax calculations are separate concerns. Avoid
summing funding and spending across accounts without matching internal transfers.

## Trading 212

1. Generate a read-only Trading 212 key for account summary and positions.
   Do not grant trading access. Keep the key and secret out of chat and git.
2. Set TRADING212_ISA_API_KEY and TRADING212_ISA_SECRET_KEY in the environment
   or a local .env file with mode 600. For Invest replace ISA with INVEST.
3. Run `uv run --locked python main.py isa` or `uv run --locked python main.py invest`.
   Snapshot sync stays compatible with account-summary and positions keys. When
   the key also allows history, Alpholio pages orders, transactions and dividends
   into the ledger as buys, sells, deposits, withdrawals, fees and dividends.
   A missing history scope leaves the snapshot in place and records no events.
4. Compare total, cash, investments and position count to the app. Check quantities
   per ticker using current_positions. Repeat and check the latest view stays
   account-scoped. Each fresh observation intentionally adds a dated snapshot.

A nonzero exit with a reconciliation warning means the observation was saved.
Review available cash, reserved cash, cash in pies and the sum of wallet values.
Two sequential requests can see different prices. The summary total is authoritative.
Never add positions to that total. Keep currencies separate when combining accounts.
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
events abort the batch, except for supported Monzo status and metadata changes.
An explicit corrections workflow is still needed for restated broker reports.
Each run links to content-addressed source payloads. The cursor moves only after
successful ingestion. A failed run stores a redacted `Class: message` string
without tokens or response payloads.

## Container

The image runs as UID 1000, stores the ledger at `/data/alpholio.sqlite` and
listens on `8080`. `GET /healthz` is liveness. `GET /readyz` opens the database.
`GET /` is the dashboard. `GET /api/status`, `/api/overview`, `/api/providers`,
`/api/cashflows`, `/api/backtest`, `/api/backtest/compare`, `/api/isa`,
`/api/planning`, `/api/projection`, `/api/backtest/yearly`, `/api/presets`, `/api/prices/status`,
`/api/export/cashflows.csv`, `/api/export/ledger.csv`, `/api/export/positions.csv`,
`/api/export/tax-summary`, `/api/export/backtest.json` and `/api/macro/status`
are read-only JSON or downloads. `/api/backtest/compare` reads the local price
and macro cache only and never waits on Yahoo, ONS or the Bank of England. Pass `sample=1` to preview an in-memory sample
ledger without writing to SQLite. `POST /api/import/csv/preview` parses a Trading
212, IBKR or Monzo CSV and reports new versus duplicate rows without writing.
`POST /api/import/csv` commits the same file. `POST /api/presets` and
`DELETE /api/presets/<id>` store named allocations on the ledger.
`POST /api/cashflows` adds a manual cash flow. `PATCH /api/cashflows/<id>`
toggles exclude or updates a note. `DELETE /api/cashflows/<id>` removes a
manual row. `POST /api/cashflows/detect-transfers` persists internal-transfer
pairs. `POST /api/prices/refresh` reloads cached quotes from the earliest cash-flow
date (or 2019-01-01) through today, refreshes official ONS CPIH and Bank of
England Bank Rate into `/data/macro-cache.json`, and reports offline errors
without crashing.
`GET /api/positions` returns current holdings, cash, total value, concentration
(top holding, top 3, cash weight), `economic_currency_exposure` (look-through
asset currency) and `settlement_currency_exposure` (broker wallet currency).
The historical `currency_exposure` key remains the settlement view. Unknown
tickers fall back to the recorded currency with basis `recorded`. Mutations
check Origin and never write sample data.
Optional `provider` and `account` query parameters on `/api/backtest` and
`/api/backtest/compare` replay one account; omit them for the combined portfolio.
`/api/backtest/compare` accepts `series_resolution=auto` (default) or
`series_resolution=daily`. Auto keeps summary metrics at full daily resolution
and returns at most about 300 chart points, preserving the first date, last
date, peak and trough. Daily returns every trading-day chart point.
`POST /api/connections/sync-all` refreshes every configured provider. `POST /mcp` and `POST /mcp/`
serve a read-only Streamable HTTP MCP endpoint with no redirects. Keep the
service on the tailnet. Do not publish the volume, token file or status page.
Responses of 512 bytes or more are gzip-compressed when the client sends
`Accept-Encoding: gzip`. `/healthz`, `/readyz` and `/mcp` stay uncompressed.
The dashboard HTML is served with `Cache-Control: no-cache` and an ETag.
Hashed `/static/dashboard.<hash>.css` and `.js` files use long-lived immutable
caching, so a deploy changes the hash and browsers fetch the new assets.
`GET /manifest.webmanifest`, `/favicon.ico` and `/icon.svg` support installing
the dashboard as a standalone app. The cash-flow timeline can add a manual
row for accounts such as a pension, NS&I or house fund.

Set `DB`, `ALPHOLIO_HOST`, `ALPHOLIO_PORT`, `SYNC_ACCOUNTS` (comma-separated
`isa`, `invest`, `monzo`, `ibkr`) and `SYNC_INTERVAL` (seconds, `0` disables
automatic sync). Mount a writable volume at `/data`. Open **Connections** on
the dashboard to paste Trading 212, IBKR Flex and Monzo credentials. They are
stored in `/data/connections.json` with mode `0600`. If Kubernetes remounts that
file as `0660` and the process owns it, Alpholio tightens the mode back to
`0600` on load. Environment variables and Kubernetes Secrets still take
precedence and appear as Environment. Saved credentials appear as Saved and can
be updated or cleared without restarting the process. `GET /api/connections`
returns only status, masked hints, source and last sync details. IBKR Flex Query
IDs must be numeric. `POST /api/connections/ibkr/test` fetches the generated
statement and checks Account Information, NAV, Trades, Cash Transactions and
Open Positions. For Monzo, save the confidential client, copy the
callback URL shown in the UI, then use **Connect Monzo**. Approve access in
the Monzo app. Alpholio refreshes the saved token during later syncs.
`MONZO_TOKEN_SEED` can still point at a read-only Secret mount used only when
`/data/monzo.json` is absent. The rotating token must remain writable.
If `SYNC_INTERVAL` is set, the background loop rereads saved credentials on
each run, including accounts saved after the process started when
`SYNC_ACCOUNTS` is empty.

```sh
docker build -t alpholio .
docker run --rm -p 8080:8080 -v alpholio-data:/data \
  -e TRADING212_ISA_API_KEY -e TRADING212_ISA_SECRET_KEY \
  -e SYNC_ACCOUNTS=isa -e SYNC_INTERVAL=3600 alpholio
```

GitHub Actions publishes `ghcr.io/mulac/alpholio:sha-<commit>` for `linux/amd64`
and `linux/arm64` on `main`. Pin the digest in the cluster manifests.

## Cash-flow ledger and backtests

Posted events keep their provider-native `kind`. `event_details.flow_type` stores
the canonical type: deposit, withdrawal, dividend, interest, fee, buy, sell,
transfer, spending, fx, corporate_action or other. GBP is the base currency.
Native amounts stay in source currency. A foreign amount needs a known
`fx_to_base` with `fx_target=GBP`. A rate to another account currency cannot
establish a pound value. Revalidate older unverified rates with the original
statement. The ledger CSV includes the reported rate and target.

Use `isa`, `stocks_and_shares_isa` or `cash_isa` for ordinary ISA accounts.
The tax summary treats broker labels `invest`, `gia`, `taxable`, `broker` and
`default` as taxable. Other broker aliases require classification before
relying on tax totals. SIPP, LISA and JISA income is outside this simple summary.
New LISA deposits count towards the shared adult ISA allowance. The separate
LISA cap and flexible replacements are unmodelled. Unclassified inflows,
ambiguous inbound ISA transfers and missing subscription conversions prevent
a headroom estimate. Record only new subscriptions as deposits.
The CGT adapter accepts an explicit `wrappers` mapping keyed by provider and
label. Never change a stored account label just to change a tax assumption.

Inspect `provider_status` for last success and last
error class. The dashboard shows the same health without source payloads.

Replay broker cash flows against an allocation:

```sh
uv run --locked python main.py backtest --weights VWRL:0.6,VUSA:0.4 --benchmark VWRL
```

Sample mode uses bundled demonstration prices. Personal reports require GBP
total-return data for every security. Run `POST /api/prices/refresh` for
adjusted London closes from Yahoo Finance, or use `--prices` with a CSV.

```csv
date,symbol,currency,close,kind
2026-01-02,VWRL,GBP,100,total_return
```

The example is synthetic. CSV values must be in pounds. Yahoo GBp and GBX
are divided by 100. Refresh older caches once to establish units and return
conventions. Missing data stops the comparison. No sample data fills gaps.
Bank spending is excluded unless `--include-bank-spending` is set. Broker
deposits and withdrawals are the default funding source so Monzo transfers are
not double-counted. On import, Alpholio looks for settlement within
three London business days, allowing one business day of posting skew for
review. Only verified or manually confirmed pairs are applied. A £100 payment
from Monzo to IBKR contributes £100 to the broker portfolio and zero to the
consolidated household. Explicit inclusion and exclusion decisions take
priority. The ledger badges these pairs as `Internal transfer`.

### Check a replay by hand

Deposit £101 on Friday 3 January 2025. At a £100 close and 100 basis points
of trading costs, £1 pays the fee and £100 buys one unit. A Monday close
of £110 leaves £110, a £9 net gain and a net time-weighted return of
£9 / £101, approximately 8.91%. A Tuesday quote or deposit cannot change
Monday's answer. [The integration test](tests/test_mcp.py) runs this example
through the CLI, HTTP, JSON export and MCP using the same synthetic ledger.

Use `--as-of 2025-01-06` or `as_of=2025-01-06` to set the cutoff. Every
strategy uses the same funding and common executable dates. A weekend deposit
keeps its investor date for XIRR and waits in cash until the next common
close. Check `requested_as_of`, `effective_as_of`, `valuation` and warnings
in the JSON export for coverage and any unapplied funding. Actual performance
requires GBP snapshots for the selected accounts on the effective day.

The engine reports XIRR, time-weighted return, max drawdown, net contributions
versus market value, monthly and annual cash-flow breakdowns, and strategy
versus benchmark terminals. Fixture prices are total-return series in GBP.
Official ONS CPIH (`L522`) restates terminal value, contributions, profit and
XIRR in today's purchasing power. Months after `inflation_as_of` hold the last
published index flat. The `CASH` benchmark compounds the official Bank of
England Bank Rate (`IUDBEDR`) at `rate / 365` per calendar day.

The dashboard is split into Overview, Positions, Ledger, Planning and
Connections. Hash routes such as `#ledger` survive refresh and the back button.
The overview stays limited to portfolio value, contributions, gain, XIRR, an
account filter, the actual-versus-benchmark chart and a compact strategy table.
A Nominal / Real (CPIH-adjusted) toggle switches Overview figures between cash
GBP and inflation-adjusted purchasing power. The dashboard draws interactive SVG
charts for contributions versus strategy and benchmark, underwater drawdown, and
monthly cash flow. Preset chips run `100% VWRL`, `60/40 VWRL/VUSA`,
`100% S&P 500 (VUSA)` and equal-weight with one tap. **Compare Strategies**
replays the same ledger against `100% VWRP Global Acc`, `100% VUAG S&P 500 Acc`,
`100% VWRL`, `60/40 Global/Gilts` and `BoE Cash`. **More benchmarks** adds
`100% VUSA`, `80/20 Global/Cash`, `Gold (SGLN)` and `Overnight Cash (CSH2)`.
The UK ISA panel tracks
subscriptions from 6 April to 5 April against the £20,000 allowance, days left
in the tax year, and trailing 3-, 6- and 12-month contribution pace. The
Planning tab includes a real-GBP goal simulator: starting value, monthly
contribution, a 5–30 year horizon, Conservative 3% / Base 5% / Optimistic 7%
real-return bands, years to a £500k / £1M / £3.5M target, a UK Tax Band
selector (Basic / Higher / Additional, default Higher) and an ISA
(£20,000 tax-free) versus GIA illustration that taxes realised gains at the
selected 2026/27 CGT rate (18% basic / 24% higher and additional) above the
£3,000 allowance. `GET /api/projection` defaults to the live portfolio and
recent contribution pace. `/api/export/tax-summary` includes verified HMRC
schedules for 2024/25, 2025/26 and 2026/27 so past years keep the rates that
applied then. Calendar-year nominal and CPIH-real returns, max drawdown
and recovery days sit in a collapsed **Year-by-year & drawdowns** panel under
the strategy table so Overview stays quiet. Partial years are labelled, for
example `2020 (from Aug)` or `2026 YTD`. Year-end marks must be within five
calendar days of the boundary. With no valid prior close or initial opening
unit, the return starts at the first in-year observation and is partial.
A single close without an opening level gives no return. If the ledger has no funding
yet, **Preview with sample portfolio** loads 24 months of invented ISA,
Invest, IBKR and Monzo history in memory. A **Sample data** banner stays
visible until you exit preview. **Sync all** refreshes every configured
provider. On a phone, cash-flow and monthly tables become stacked cards.

The overview includes a monthly savings-rate table with ISA, GIA and cash
breakdowns. Backtest and Compare always return CPIH-adjusted real fields beside
the nominal figures. Pass `real=1` to prefer those fields in clients, or an
explicit `cpi` assumption to keep the older constant-rate deflator. Save a
named allocation from either panel and reload it in one tap. **Export CSV**
on Ledger downloads the cash-flow ledger with UK tax-year labels; **Tax-Year
Summary** downloads ISA versus GIA totals for each 6 April–5 April year.
Positions has its own **Export CSV**. **Export JSON** downloads the current backtest.
A header control switches light and dark themes and remembers the choice.

Import historical CSVs from the dashboard: Trading 212 activity exports, IBKR
Activity Statement CSV (`Deposits & Withdrawals`, `Dividends`, `Trades`) and
Monzo transaction CSV. Dropping a file opens a dry-run preview with new rows,
duplicates, date range and GBP net. Confirm writes only the new rows.
Re-importing the same file is idempotent. Uploads are capped at 10 MB and
require a matching Origin.

Read-only MCP tools at `/mcp` and `/mcp/`: `portfolio_overview`,
`list_cashflows`, `run_backtest`, `compare_strategies`, `planning_summary`,
`project_wealth` and `provider_status`.
The endpoint never returns secrets or tokens and never writes to the ledger.

## Offline checks

```sh
uv lock --check
uv run --locked ruff check
uv run --locked python -W error::SyntaxWarning -c "import alpholio.dashboard"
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

### Corporate actions

The ledger compares reported holdings with signed fills before using reference
data. When these disagree it replays the connected securities together from
zero. Events take effect before trading on their local effective date.
Ratios use exact fractions. A same-date broker split or stock dividend supplies
the quantity delta for that event, so the reference ratio is not added again.
A different split on a later date can still be reconciled. The resolver accepts
a reference adjustment only if every resulting share balance matches exactly.
Inspect `ledger.resolution.applied` locally for the event IDs and sources.
Booked cash and raw fills never change.

The bundled [catalog](trusted/actions.json) contains four issuer-sourced events
for two securities. It is a small offline baseline. Without a wider data feed,
other instruments rely on broker records or imported events. Neither the broker
nor the reference feed guarantees complete history.

**Automatic US refresh.** For an Alpaca market-data account with access to
[corporate actions](https://docs.alpaca.markets/us/reference/corporateactions-1),
configure dedicated credentials as ALPHOLIO_DATA_KEY_ID and
ALPHOLIO_DATA_SECRET_KEY in Actions. Use paper or data-only credentials. Do
not put a live trading key in this repository. On each new history audit or
share diagnostic, a separate step downloads market-wide US events using
process dates from 2013 through today. It sends no holdings or brokerage
credentials. With both secrets absent it announces bundled-only mode. An
incomplete configuration or failed refresh stops the job before the broker
step. Existing runs remain pinned to their original code. No scheduled job
or third-party subscription is created.

**Local use.** Supply APCA_API_KEY_ID and APCA_API_SECRET_KEY in a separate
market-data environment. In a trusted checkout run

```sh
python3 -I -S trusted/refresh_actions.py data/actions.json --start 2013-01-01
```

Set `ALPHOLIO_ACTIONS` to the absolute path of that file in the broker
environment before running history.py, share_replay.py or export_flows.py.
The refresh reads all pages and validates the snapshot before replacing
the active file. Local revisions are retained alongside it with a content
digest. Point ALPHOLIO_ACTIONS at a revision and retain the same source
commit to reproduce the reference inputs. The GitHub runner's copy is
ephemeral. Refresh before each local audit. Events are filtered by effective
date as of the snapshot. There is no historical publication-time model.

**Other exchanges.** The same setting accepts a reviewed version-1 JSON
catalog following trusted/actions.json. Supply the ISIN, exchange timezone,
effective date, unique ID, source and old/new share counts. A target ISIN
defaults to the source. Same-event duplicates collapse across sources.
Conflicting IDs fail validation and ambiguous same-day actions block inference.

| Kind | Effect on shares |
|---|---|
| split | Exchange old shares for new shares, including reverse splits |
| stock_dividend | Use the total post-event ratio, such as 105 for 100 |
| rename | Convert 1 for 1, with a dated identity or listing change |
| merger | Convert the original holding to the acquiring security |
| spin_off | Keep the parent and credit the new security |

The adapter uses the provider's ex-date for splits and distributions, effective
date for stock mergers and processing date for name changes. It uses explicit
ISINs or US identifiers derived from CUSIPs. Listings without usable identity,
ambiguous quotes and unpaired broker movements can remain unresolved.
No inferred rounding, cash in lieu, withholding, mixed cash-and-stock deals,
rights elections or cost-basis allocation. Those require broker evidence.
Cash dividends continue to use actual broker payments. Linked holdings block
single-ticker counterfactuals until a combined flow history is available.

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
