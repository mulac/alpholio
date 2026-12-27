# Working on Alpholio

Start with a question that a user can check independently. For example, how
much would my actual deposits and withdrawals have been worth in a GBP
benchmark at the last common close on or before 6 January?

## Where changes belong

| Boundary | Responsibility | First test to read |
|---|---|---|
| Provider and storage | Keep raw evidence, stable account and event identity, native signs, dates and currency pairs. Save one batch and reconcile transfers in one transaction. | [IBKR movement replay](tests/test_ibkr.py) |
| Ledger | Select posted rows through the London cutoff. Apply explicit decisions and the requested transfer boundary on read. | [Query-only replay](tests/test_ledger_reads.py) |
| Valuation | Select one dated funding history and common trading calendar. Record which price observations and rules were used. | [Calendar and cutoff](tests/test_replay_calendar.py) |
| Calculation | Revalue opening units, account for cash and costs, then compute performance. Keep money and units in Decimal. Check numerical solver residuals before accepting rates. | [After-cost performance](tests/test_net_returns.py) |
| Presentation | Share the calculation across CLI, HTTP, JSON downloads and MCP. Reduce chart points only after computing risk and returns. | [Cross-interface comparison](tests/test_mcp.py) |

### What a report means

- A date-only input is a civil date. Convert a timestamp to Europe/London before
  choosing a tax year or cutoff. The ledger records the latest accepted facts.
  A historical run includes subsequent corrections to those facts. Reproducing
  what was known at an earlier time requires the corresponding ledger and
  market-data revisions.
- Keep a private copy of the request, JSON result, exact adjusted quotes, macro
  snapshot and ledger together with the Git revision to reproduce a report.
  The valuation section identifies the rule version, boundary, currency, source,
  original quote unit and first and last common observations. It contains no
  raw statements. Treat the report itself as personal financial data.
- A broker snapshot must be in GBP and on the effective London day. A missing,
  foreign or stale account makes the actual comparison unavailable. Intraday
  snapshots can differ from official closing marks. Check the observation times.
- A personal benchmark requires a GBP total-return series for each security.
  The CSV convention is an assertion by the supplier. Adjusted data embeds
  distributions. The engine excludes historical account fees and income from
  hypothetical funding and charges the specified trading cost on turnover.
- The simple calendar waits for every required leg to quote. Record a warning
  when an investor cash flow falls beyond the last common quote. The annualized
  money-weighted rate is unavailable if the cash flows do not establish a root.
  Sign-changing cash flows can have multiple roots.
- A transfer match and an exclusion are separate facts. Reconciliation stores
  decisions against stable cash-flow IDs. Passing an explicit set of overrides
  replaces that set. A subsequent sync reuses it. Changing a report boundary
  needs no write. The signed native account history still matters for cash
  reconciliation even if a movement is excluded from a portfolio report.

## Supported paths and standalone calculations

The supported application paths are the configured providers, CSV import,
manual entries, SQLite ledger, dashboard, CLI and read-only MCP tools described
in the README. The reporting modules include `backtest/`, `projection.py`,
`planning.py`, `gilts.py` and `tax_export.py`. The latter is a cash summary.
It does not compute a tax return. The chart and risk statistics share the same
after-cost performance index. Historical dates with no common observation are
absent from that index.

Treat standalone research and planning modules as experimental unless a
supported path explicitly calls them. Examples include `projections.py`,
`scenarios.py`, `attribution.py`, `estate_iht.py`, `fire_withdrawal.py` and
the models below. Their tests are executable synthetic examples. A passing
example does not verify a live provider, tax position or investment decision.

| Standalone example | Contract to check |
|---|---|
| [Ledger to CGT to accountant pack](tests/test_tax_boundaries.py) | Buy ten shares for £100. A 2-for-1 split leaves twenty shares. Selling six for £90 consumes £30 of basis, leaves £70 and realizes £60. ISA trades in the same security stay outside the pool. Supply a wrapper for raw events and an explicit mapping for ambiguous accounts. Supply splits as dated trade lots. |
| [Account reconciliation](tests/test_reconcile.py) | `events_from_ledger` converts signed posted quantities into directional magnitudes and preserves net cash. Supply both currency legs separately for FX reconciliation. |
| [Gilt ladder](tests/test_gilt_tax.py) | £2,000 of coupons in each of two tax years, £500 allowance and 40% tax gives £1,200 across all rungs. The dashboard's spot-curve comparison is indicative. A specific bond requires the dated cash-flow model in `fixed_income.py`. |
| [FX hedge](tests/test_fx_hedging.py) | With 10% local growth and 10% currency appreciation, £100 becomes £121. Selling the opening foreign notional forward costs £10 at zero carry and fees, leaving £111. |
| [Fee drag](tests/test_fee_drag.py) | A single contribution at the end of the horizon has no invested period. The implied growth rate is undefined. |
| [Bed and ISA](tests/test_bed_and_isa.py) | Supply one pooled holding per security for one taxpayer. The planner assumes external funding for CGT. |
| [Liquidity](tests/test_liquidity_ladder.py) | A one-year lock cannot fund next month's rent. Check the effective date and banking group against [FSCS deposit protection](https://www.fscs.org.uk/what-we-cover/banks-building-societies/). |
| [Mortgage overpayment](tests/test_mortgage_overpay_vs_invest.py) | £10,000 at 5% gross annual total return in a fee-free ISA becomes £10,500 regardless of the dividend split. |
| [Capital conservation](tests/test_capital_conservation.py) | A final disposal releases the entire remaining basis. Negative interest cannot cause a staged investment to borrow. |

The prototype ledger, automatic fixture substitution and unverified legacy
price caches are superseded. Both Monzo clients use the stored `tx:` identity
and a common normalizer. Use the configured provider for sync. Preserve the
raw report when an anonymous broker correction requires manual reconciliation.

## Before opening a PR

Keep the change small enough to check by hand. Identify the consumer or add a
standalone example. State units, dates, signs, rounding, assumptions and failure
behavior. Include a worked result and an invariant across a module boundary.
Use invented account data. Keep provider credentials and real statements off
GitHub. Run the [offline checks](README.md#offline-checks).
