"""Self-contained dashboard markup for the read-only serve UI."""

import hashlib

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#1d4e89">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Alpholio">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/favicon.ico" sizes="32x32">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/icon-192.png">
<title>Alpholio</title>
<style>
:root,html[data-theme="light"]{--bg:#f4f1ea;--ink:#1c1915;--muted:#5c564c;--line:#d7d0c4;--card:#fffdf8;--ok:#1f7a4d;--bad:#9b2c2c;--accent:#1d4e89;--chip:#efe8dc;--in:#1f7a4d;--out:#9b2c2c;--bench:#8a5a12;--contrib:#8a8175;--tip:#1c1915;--tipink:#fffdf8;--btnink:#fff;--series1:#1d4e89;--series2:#8a5a12;--series3:#1f7a4d;--series4:#9b2c2c;--banner:#8a5a12;color-scheme:light}
html[data-theme="dark"]{--bg:#141311;--ink:#f3efe6;--muted:#b3aa9c;--line:#3a342c;--card:#1d1b18;--ok:#6fbf8d;--bad:#e08a8a;--accent:#8cb4e0;--chip:#2a261f;--in:#6fbf8d;--out:#e08a8a;--bench:#e0b15a;--contrib:#9a9184;--tip:#f3efe6;--tipink:#141311;--btnink:#141311;--series1:#8cb4e0;--series2:#e0b15a;--series3:#6fbf8d;--series4:#e08a8a;--banner:#c4923a;color-scheme:dark}
*{box-sizing:border-box} html,body{max-width:100%;overflow-x:hidden} body{margin:0;font:16px/1.45 "Iowan Old Style",Georgia,serif;background:var(--bg);color:var(--ink)}
header,main{max-width:72rem;margin:0 auto;padding:1rem}
header{display:flex;justify-content:space-between;gap:1rem;align-items:end;border-bottom:1px solid var(--line);flex-wrap:wrap}
h1{margin:0;font-size:1.8rem} h2{margin:1.4rem 0 .6rem;font-size:1.15rem} h3{margin:.2rem 0 .5rem;font-size:1.05rem}
.muted{color:var(--muted)} nav{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center}
nav a{color:var(--accent);text-decoration:none;padding:.45rem .6rem;border:1px solid var(--line);background:var(--card);min-height:2.75rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));gap:.75rem}
.card{background:var(--card);border:1px solid var(--line);padding:.8rem}
.card strong{display:block;font-size:1.25rem}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%}
table{border-collapse:collapse;width:100%;max-width:100%;background:var(--card);min-width:36rem}
th,td{border-bottom:1px solid var(--line);padding:.4rem .45rem;text-align:left;vertical-align:top}
th{font-size:.85rem;color:var(--muted);font-weight:600}
.ok{color:var(--ok)} .bad{color:var(--bad)} .pending{color:var(--muted)}
form{display:flex;flex-wrap:wrap;gap:.6rem;align-items:end;margin:.6rem 0 1rem}
label{display:flex;flex-direction:column;gap:.2rem;font-size:.9rem;color:var(--muted);min-width:0}
input,select,button,textarea{font:inherit;padding:.55rem .65rem;border:1px solid var(--line);background:var(--card);color:var(--ink);min-height:2.75rem;max-width:100%}
button{background:var(--accent);color:var(--btnink);border-color:var(--accent);cursor:pointer}
button.secondary{background:var(--card);color:var(--ink);border-color:var(--line)}
button.danger{background:var(--bad);border-color:var(--bad);color:#fff}
a.connect-link{display:flex;align-items:center;justify-content:center;flex:1 1 8rem;min-height:2.75rem;background:var(--accent);color:var(--btnink);text-decoration:none;padding:.55rem .65rem}
.chart-wrap{position:relative;margin:.6rem 0 1rem;max-width:100%}
svg.chart{width:100%;height:240px;background:var(--card);border:1px solid var(--line);touch-action:none;display:block}
.legend{display:flex;flex-wrap:wrap;gap:.7rem;font-size:.88rem;color:var(--muted);margin:.2rem 0 .5rem}
.swatch{display:inline-block;width:.85rem;height:.2rem;margin-right:.3rem;vertical-align:middle}
.tooltip{position:absolute;pointer-events:none;background:var(--tip);color:var(--tipink);padding:.45rem .55rem;font-size:.82rem;line-height:1.35;max-width:16rem;display:none;z-index:3}
.err{color:var(--bad)}
.conn-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(17rem,100%),1fr));gap:.85rem}
.conn-card form{display:flex;flex-direction:column;align-items:stretch;margin:.4rem 0}
.conn-card input,.conn-card select{width:100%}
.actions{display:flex;flex-wrap:wrap;gap:.5rem;margin-top:.6rem}
.actions button,.actions a.export-link{flex:1 1 8rem}
.steps{margin:.3rem 0 .7rem;padding-left:1.2rem;color:var(--muted);font-size:.92rem}
.copy-row{display:flex;flex-direction:column;gap:.4rem;align-items:stretch}
.copy-row input,.copy-row button{width:100%;min-width:0}
.status-line{min-height:1.3rem;margin:.4rem 0 0}
.badge{display:inline-block;font-size:.8rem;padding:.1rem .4rem;border:1px solid var(--line);margin-left:.3rem}
.banner{display:none;position:sticky;top:0;z-index:5;background:var(--banner);color:#fff;padding:.7rem 1rem;align-items:center;justify-content:space-between;gap:.7rem;flex-wrap:wrap}
.banner.on{display:flex}
.banner.warn{background:#8a5a12}
#asof-banner{display:none;background:#8a5a12;color:#fff;padding:.7rem 1rem;margin:0}
#asof-banner.on{display:block}
.banner strong{letter-spacing:.02em}
.chips{display:flex;flex-wrap:wrap;gap:.45rem;margin:.4rem 0 .8rem}
.chips button{background:var(--chip);color:var(--ink);border-color:var(--line);min-height:2.5rem}
.chips button.active{outline:2px solid var(--accent)}
.hero{display:flex;flex-wrap:wrap;gap:.7rem;align-items:center;margin:.6rem 0 1rem}
.hero button{min-height:3rem;padding:.7rem 1rem;font-size:1.05rem}
.pills{display:flex;flex-wrap:wrap;gap:.5rem;margin:.4rem 0 .8rem}
.pill{background:var(--card);border:1px solid var(--line);padding:.35rem .65rem;border-radius:999px;font-size:.9rem}
#import-panel form{align-items:stretch}
#import-panel input[type=file]{width:100%}
.progress{height:.85rem;background:var(--chip);border:1px solid var(--line);margin:.45rem 0 .7rem}
.progress>span{display:block;height:100%;background:var(--accent);max-width:100%}
.stack-cards{display:none}
.flow-card,.month-card{background:var(--card);border:1px solid var(--line);padding:.7rem .8rem}
.flow-card strong,.month-card strong{display:block;font-size:1.05rem}
.kv{display:grid;grid-template-columns:7.5rem 1fr;gap:.15rem .5rem;font-size:.92rem;margin-top:.35rem}
.kv span:nth-child(odd){color:var(--muted)}
.year-label,th.year-head,#yearly-table th{white-space:nowrap}
#yearly-table .kv{grid-template-columns:max-content minmax(0,1fr);gap:.25rem .7rem}
#yearly-table .kv .year-label,#yearly-table .kv span:nth-child(odd){white-space:nowrap}
.rank-best{background:color-mix(in srgb, var(--ok) 16%, var(--card))}
.rank-dd{outline:2px solid var(--ok)}
.strategy-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(14rem,100%),1fr));gap:.7rem;margin:.6rem 0}
.strategy-grid input{width:100%}
.sync-all,.theme-toggle{min-height:2.75rem}
#sync-all-status{max-width:72rem;margin:0 auto;padding:0 1rem}
.card strong{overflow-wrap:anywhere}
.dropzone{border:1px dashed var(--line);background:var(--chip);padding:1rem;text-align:center;margin:.4rem 0 .7rem}
.dropzone.over{outline:2px solid var(--accent)}
.preview-card{display:none;margin-top:.7rem}
.preview-card.on{display:block}
.preview-summary{font-size:1.05rem;margin:.2rem 0 .6rem}
.toolbar{display:flex;flex-wrap:wrap;gap:.6rem;align-items:end;margin:.4rem 0 .8rem}
.toolbar label{min-width:8rem}
.check{flex-direction:row;align-items:center;gap:.45rem;min-height:2.75rem}
.export-link{display:inline-flex;align-items:center;justify-content:center;min-height:2.75rem;padding:.45rem .7rem;border:1px solid var(--line);background:var(--card);color:var(--ink);text-decoration:none}
.saved-presets{display:flex;flex-wrap:wrap;gap:.45rem;margin:.3rem 0 .7rem}
.saved-presets button{background:var(--chip);color:var(--ink);border-color:var(--line)}
.drawer{display:none;margin:.5rem 0 1rem}
.drawer.on{display:block}
.row-actions{display:flex;flex-wrap:wrap;gap:.35rem}
.row-actions button{min-height:2.2rem;padding:.3rem .5rem;font-size:.85rem}
.badge.transfer{background:var(--chip);color:var(--ink)}
.market-strip{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center;justify-content:space-between;margin:.4rem 0 .8rem;padding:.55rem .7rem;border:1px solid var(--line);background:var(--card)}
.market-strip .muted{font-size:.9rem}
tr.excluded td,article.excluded{opacity:.62}
.page[hidden]{display:none !important}
nav.tabs{gap:.35rem}
nav.tabs a{border-radius:999px;padding:.4rem .85rem}
nav.tabs a.active{outline:2px solid var(--accent);background:var(--chip)}
.page-head{margin:.2rem 0 1rem}
.page-head h2{margin:.2rem 0 .25rem}
.pager{display:flex;flex-wrap:wrap;gap:.5rem;align-items:center;margin:.6rem 0}
.note{font-size:.92rem;color:var(--muted);margin:.2rem 0 .7rem}
details.quiet{margin:.8rem 0 1rem;border:1px solid var(--line);background:var(--card);padding:.6rem .8rem}
details.quiet summary{cursor:pointer;font-weight:600}
.health-error{display:block;max-width:28rem;white-space:normal}
.segmented{display:inline-flex;border:1px solid var(--line);background:var(--card);border-radius:999px;overflow:hidden}
.segmented button{background:transparent;color:var(--ink);border:0;border-radius:0;min-height:2.5rem;padding:.4rem .9rem}
.segmented button.active{background:var(--accent);color:var(--btnink)}
.compare-busy{opacity:.58;transition:opacity .15s ease}
.loading-dot{display:inline-block;width:.55rem;height:.55rem;border-radius:50%;background:var(--accent);margin-right:.4rem;animation:pulse 1s ease-in-out infinite;vertical-align:middle}
@keyframes pulse{50%{opacity:.35}}
.macro-strip{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center;justify-content:space-between;margin:.2rem 0 .8rem}
.slider-pair{display:flex;flex-direction:column;gap:.25rem;min-width:12rem;flex:1 1 12rem}
.slider-pair input[type=range]{width:100%;padding:0;min-height:2.2rem}
.band-conservative{color:var(--series2)} .band-base{color:var(--accent)} .band-optimistic{color:var(--ok)}
@media (max-width: 640px){
  header,main{padding:.85rem}
  #sync-all-status{padding:0 .85rem}
  table{min-width:0}
  nav a,nav button{flex:1 1 auto;text-align:center}
  nav.tabs a{flex:1 1 30%}
  svg.chart{height:210px}
  .desktop-table{display:none}
  .stack-cards{display:grid;gap:.6rem}
  input,select,textarea{width:100%}
  input[type=checkbox],input[type=file]{width:auto;min-height:1.2rem}
  form label{flex:1 1 100%}
  .check{flex:1 1 100%;align-items:center}
  h1{font-size:1.5rem}
}
@media (max-width: 400px){
  header,main{padding:.7rem}
  nav{gap:.35rem}
  .kv{grid-template-columns:6.2rem 1fr}
  #yearly-table .kv{grid-template-columns:max-content minmax(0,1fr);gap:.25rem .65rem}
}
</style></head><body>
<div id="sample-banner" class="banner" role="status">
  <div><strong>Sample data</strong> — preview only. Sample figures stay in memory. CSV import still writes to your real ledger.</div>
  <button type="button" class="secondary" id="exit-sample">Exit preview</button>
</div>
<div id="asof-banner" class="banner warn" role="status"></div>
<header>
  <div><h1>Alpholio</h1><p class="muted">A calm view of contributions, holdings and progress. Amounts stay on this host.</p></div>
  <nav class="tabs" aria-label="Primary">
    <a href="#overview" data-page="overview">Overview</a>
    <a href="#positions" data-page="positions">Positions</a>
    <a href="#ledger" data-page="ledger">Ledger</a>
    <a href="#planning" data-page="planning">Planning</a>
    <a href="#connections" data-page="connections">Connections</a>
    <button type="button" class="theme-toggle secondary" id="theme-toggle" aria-pressed="false">Dark theme</button>
    <button type="button" class="sync-all" id="sync-all">Sync all</button>
  </nav>
</header>
<p class="status-line" id="sync-all-status"></p>
<main>
  <section class="page" id="page-overview" data-page="overview">
    <div class="page-head"><h2>Overview</h2><p class="muted">Portfolio value, contributions and how the actual book compares with a benchmark.</p></div>
    <div class="hero">
      <div class="segmented" id="terms-toggle" role="group" aria-label="Nominal or real purchasing power">
        <button type="button" class="active" data-terms="nominal">Nominal</button>
        <button type="button" data-terms="real">Real (CPIH-adjusted)</button>
      </div>
      <span class="muted" id="inflation-note">Official ONS CPIH. Later months hold the last published index.</span>
    </div>
    <div class="hero" id="sample-cta">
      <button type="button" id="preview-sample">Preview with sample portfolio</button>
      <span class="muted">See charts and a backtest before any live history is imported.</span>
    </div>
    <div class="chips" id="account-pills"></div>
    <div id="cards" class="grid"></div>
    <div class="pills" id="savings-pills"></div>
    <p class="note" id="savings-note"></p>
    <section id="overview">
      <h3>Actual vs benchmark</h3>
      <div class="legend"><span><i class="swatch" style="background:var(--contrib);border-top:1px dashed var(--contrib);height:0"></i>Net contributions</span><span><i class="swatch" style="background:var(--accent)"></i>Actual / strategy</span><span><i class="swatch" style="background:var(--bench)"></i>Benchmark</span></div>
      <div class="chart-wrap"><svg id="chart" class="chart" viewBox="0 0 640 240" preserveAspectRatio="none" role="img" aria-label="Contributions, strategy and benchmark"></svg><div class="tooltip" id="chart-tip"></div></div>
    </section>
    <section id="compare-strategies">
      <h3>Compare Strategies</h3>
      <p class="muted">Same cash flows against the default UK benchmarks. Open the editor to change weights.</p>
      <div class="hero">
        <button type="button" id="run-compare">Compare strategies</button>
        <button type="button" class="secondary" id="more-benchmarks" aria-pressed="false">More benchmarks</button>
      </div>
      <p class="status-line" id="compare-status"></p>
      <div id="compare-table"></div>
      <details class="quiet" id="yearly-panel">
        <summary>Year-by-year &amp; drawdowns</summary>
        <p class="muted">Calendar-year returns in nominal GBP and CPIH-real purchasing power, plus max drawdown depth and recovery time.</p>
        <p class="status-line" id="yearly-status"></p>
        <h4>Risk &amp; drawdown metrics</h4>
        <p class="muted" id="yearly-risk-note">Annualised volatility, Sharpe &amp; Sortino vs live BoE Bank Rate, max drawdown and recovery time.</p>
        <div id="yearly-risk-table"></div>
        <h4>Calendar-year returns</h4>
        <div id="yearly-table"></div>
        <div class="legend"><span><i class="swatch" style="background:var(--accent)"></i>Underwater</span></div>
        <div class="chart-wrap"><svg id="yearly-drawdown-chart" class="chart" viewBox="0 0 640 240" preserveAspectRatio="none" role="img" aria-label="Underwater drawdown curve"></svg><div class="tooltip" id="yearly-drawdown-tip"></div></div>
      </details>
      <details class="quiet">
        <summary>Edit comparison weights and chart</summary>
        <div class="saved-presets" id="compare-presets"></div>
        <div class="strategy-grid" id="strategy-editors">
          <label>100% VWRP Global Acc <input data-strategy="0" data-name="100% VWRP Global Acc" value="VWRP:1"></label>
          <label>100% VUAG S&amp;P 500 Acc <input data-strategy="1" data-name="100% VUAG S&amp;P 500 Acc" value="VUAG:1"></label>
          <label>100% VWRL <input data-strategy="2" data-name="100% VWRL" value="VWRL:1"></label>
          <label>60/40 Global/Gilts <input data-strategy="3" data-name="60/40 Global/Gilts" value="VWRP:0.6,IGLT:0.4"></label>
          <label>BoE Cash <input data-strategy="4" data-name="BoE Cash" value="CASH:1"></label>
        </div>
        <div class="strategy-grid" id="optional-editors" hidden>
          <label>100% VUSA <input data-optional="1" data-name="100% VUSA" value="VUSA:1"></label>
          <label>80/20 Global/Cash <input data-optional="1" data-name="80/20 Global/Cash" value="VWRP:0.8,CASH:0.2"></label>
          <label>Gold (SGLN) <input data-optional="1" data-name="Gold (SGLN)" value="SGLN:1"></label>
          <label>Overnight Cash (CSH2) <input data-optional="1" data-name="Overnight Cash (CSH2)" value="CSH2:1"></label>
        </div>
        <div class="toolbar">
          <label>Rebalance all strategies
            <select id="compare-rebalance"><option>on_flow</option><option>monthly</option><option>never</option></select>
          </label>
          <label>Cost bps <input id="compare-cost" type="number" value="0" min="0" max="9999" required></label>
          <label class="check"><input type="checkbox" id="compare-real"> Real terms (inflation-adjusted)</label>
          <label>Save first strategy as <input id="compare-preset-name" placeholder="US Tilt 70/30" maxlength="80"></label>
          <button type="button" class="secondary" id="save-compare-preset">Save preset</button>
        </div>
        <div class="legend" id="compare-legend"></div>
        <div class="chart-wrap"><svg id="compare-chart" class="chart" viewBox="0 0 640 240" preserveAspectRatio="none" role="img" aria-label="Strategy comparison"></svg><div class="tooltip" id="compare-tip"></div></div>
      </details>
    </section>
    <details class="quiet" id="backtest">
      <summary>Backtest scenario runner</summary>
      <div class="market-strip" id="market-strip">
        <div><strong>Market data</strong> <span class="muted" id="market-status">Checking cached prices…</span>
          <div class="muted" id="macro-status">Checking CPIH and Bank Rate…</div></div>
        <button type="button" class="secondary" id="refresh-prices">Refresh</button>
      </div>
      <div class="chips" id="preset-chips">
        <button type="button" data-weights="VWRL:1" data-benchmark="VWRL">100% VWRL</button>
        <button type="button" data-weights="VWRL:0.6,VUSA:0.4" data-benchmark="VWRL">60/40 VWRL/VUSA</button>
        <button type="button" data-weights="VUSA:1" data-benchmark="VUSA">100% S&amp;P 500 (VUSA)</button>
        <button type="button" data-weights="VWRL:0.5,VUSA:0.5" data-benchmark="VWRL">Equal-weight</button>
      </div>
      <div class="saved-presets" id="saved-presets"></div>
      <form id="scenario">
        <label>Weights <input name="weights" id="weights" value="VWRL:0.6,VUSA:0.4" size="24"></label>
        <label>Benchmark <input name="benchmark" id="benchmark" value="VWRL" size="8"></label>
        <label>Rebalance
          <select name="rebalance" id="rebalance"><option>on_flow</option><option>monthly</option><option>never</option></select>
        </label>
        <label>Cost bps <input name="cost_bps" id="cost-bps" type="number" value="0" min="0" max="9999"></label>
        <label class="check"><input type="checkbox" id="real-terms"> Real terms (CPIH-adjusted)</label>
        <button type="submit">Run backtest</button>
      </form>
      <div class="toolbar">
        <label>Preset name <input id="preset-name" placeholder="All-World 100%" maxlength="80"></label>
        <button type="button" class="secondary" id="save-preset">Save preset</button>
        <a class="export-link" id="export-json" href="/api/export/backtest.json">Export JSON</a>
      </div>
      <div id="backtest-status" class="muted">Refresh market data or supply a GBP total-return CSV for personal reports.</div>
      <div id="metrics" class="grid"></div>
      <div id="compare"></div>
      <h3>Underwater drawdown</h3>
      <div class="legend"><span><i class="swatch" style="background:var(--accent)"></i>Strategy</span><span><i class="swatch" style="background:var(--bench)"></i>Benchmark</span></div>
      <div class="chart-wrap"><svg id="drawdown-chart" class="chart" viewBox="0 0 640 240" preserveAspectRatio="none" role="img" aria-label="Drawdown from peak"></svg><div class="tooltip" id="drawdown-tip"></div></div>
    </details>
  </section>
  <section class="page" id="page-positions" data-page="positions" hidden>
    <div class="page-head"><h2>Positions</h2><p class="muted">Holdings, cash and weights in GBP. Foreign amounts stay in native currency until converted.</p></div>
    <div class="actions">
      <a class="export-link" id="export-positions" href="/api/export/positions.csv">Export CSV</a>
      <a class="export-link" id="export-tax-positions" href="/api/export/tax-summary?download=1">Tax-Year Summary</a>
    </div>
    <h3>Concentration</h3>
    <div id="concentration-cards" class="grid"></div>
    <h3>Economic Currency Exposure</h3>
    <div class="hero">
      <div class="segmented" id="currency-basis-toggle" role="group" aria-label="Economic or settlement currency">
        <button type="button" class="active" data-basis="economic">Economic</button>
        <button type="button" data-basis="settlement">Settlement</button>
      </div>
    </div>
    <p class="note" id="currency-exposure-note">Look-through currency of the underlying assets. Trading 212 records US shares in the GBP wallet, so settlement can hide USD risk.</p>
    <div id="currency-exposure"></div>
    <h3>Accounts</h3><div id="accounts"></div>
    <h3>Holdings</h3><div id="positions"></div>
  </section>
  <section class="page" id="page-ledger" data-page="ledger" hidden>
    <div class="page-head"><h2>Ledger</h2><p class="muted">Full transaction and cash-flow history. Search, filter and page through the book.</p></div>
    <div class="actions">
      <a class="export-link" id="export-csv" href="/api/export/ledger.csv">Export CSV</a>
      <a class="export-link" id="export-tax" href="/api/export/tax-summary?download=1">Tax-Year Summary</a>
    </div>
    <details class="quiet" id="tax-year-panel">
      <summary>UK tax-year totals</summary>
      <p class="muted">ISA subscriptions versus the £20,000 allowance, with GIA and IBKR cash flows kept separate for Self Assessment. Tax years run from 6 April to 5 April.</p>
      <p class="status-line muted" id="tax-year-status"></p>
      <div id="tax-year-summary"></div>
    </details>
    <div class="toolbar" id="ledger-filters">
      <label>Search <input id="ledger-search" type="search" placeholder="Description, ticker or account"></label>
      <label>Provider
        <select id="ledger-provider"><option value="">All providers</option><option value="trading212">Trading 212</option><option value="ibkr">IBKR</option><option value="monzo">Monzo</option><option value="manual">Manual</option></select>
      </label>
      <label>Account <input id="ledger-account" placeholder="isa, invest, default"></label>
      <label>Type
        <select id="ledger-type"><option value="">All types</option><option>deposit</option><option>withdrawal</option><option>dividend</option><option>interest</option><option>fee</option><option>buy</option><option>sell</option><option>transfer</option><option>spending</option></select>
      </label>
    </div>
    <div class="pager"><button type="button" class="secondary" id="ledger-prev">Previous</button><span class="muted" id="ledger-page-label">Page 1</span><button type="button" class="secondary" id="ledger-next">Next</button></div>
  <section id="flows"><h3>Cash-flow timeline</h3>
    <div class="hero">
      <button type="button" id="add-cashflow-toggle">+ Add cash flow</button>
      <button type="button" class="secondary" id="detect-transfers">Detect internal transfers</button>
      <span class="muted">Matched Monzo ↔ broker moves are badged Internal transfer and kept out of savings totals.</span>
    </div>
    <div class="card drawer" id="cashflow-drawer">
      <form id="cashflow-form">
        <label>Date <input name="date" id="cf-date" type="date" required></label>
        <label>Account <input name="account" id="cf-account" placeholder="Manual Pension" maxlength="80" required></label>
        <label>Kind
          <select name="kind" id="cf-kind">
            <option value="deposit">deposit</option>
            <option value="withdrawal">withdrawal</option>
            <option value="dividend">dividend</option>
            <option value="fee">fee</option>
          </select>
        </label>
        <label>Amount (£) <input name="amount" id="cf-amount" type="number" step="0.01" required></label>
        <label>Note <input name="note" id="cf-note" maxlength="240" placeholder="Optional note"></label>
        <button type="submit">Save cash flow</button>
      </form>
      <p class="status-line" id="cashflow-form-status"></p>
    </div>
    <p class="status-line" id="cashflow-status"></p>
    <div id="flows-table"></div>
    <h3>Monthly breakdown</h3><div id="monthly"></div>
    <h3>Monthly net cash flow</h3>
    <div class="legend"><span><i class="swatch" style="background:var(--in)"></i>Inflows</span><span><i class="swatch" style="background:var(--out)"></i>Outflows</span></div>
    <div class="chart-wrap"><svg id="cashflow-chart" class="chart" viewBox="0 0 640 240" preserveAspectRatio="none" role="img" aria-label="Monthly net cash flow"></svg><div class="tooltip" id="cashflow-tip"></div></div>
  </section>
  </section>
  <section class="page" id="page-planning" data-page="planning" hidden>
    <div class="page-head"><h2>Planning</h2><p class="muted">ISA allowance, contribution pace, monthly savings and a real-GBP goal simulator.</p></div>
    <div class="market-strip" id="planning-macro-strip">
      <div><strong>UK macro data</strong> <span class="muted" id="planning-macro-status">Checking CPIH and Bank Rate…</span></div>
      <button type="button" class="secondary" id="refresh-macro">Refresh macro</button>
    </div>
    <section id="isa"><h3>UK ISA allowance</h3>
      <p class="muted">Subscriptions into ISA accounts count toward the £20,000 tax-year allowance (6 April to 5 April).</p>
      <div id="isa-cards" class="grid"></div>
      <div class="progress" id="isa-progress" aria-hidden="true"><span id="isa-progress-bar" style="width:0"></span></div>
      <div class="pills" id="pace-pills"></div>
    </section>
    <h3>Monthly savings</h3>
    <p class="muted">Net contributions are deposits plus transfers minus withdrawals. Interest and dividends are listed separately so they are not mixed into funding totals.</p>
    <div class="pills" id="monthly-savings-pills"></div>
    <div id="monthly-savings"></div>
    <section id="planner"><h3>Real-GBP goal simulator</h3>
      <p class="muted">Projects future value in today's purchasing power. Defaults use your live portfolio and recent monthly pace. Conservative 3%, Base 5% and Optimistic 7% are editable.</p>
      <form id="planner-form">
        <label class="slider-pair">Starting portfolio (£)
          <input name="start" id="plan-start" type="number" min="0" step="any" value="0">
          <input id="plan-start-slider" type="range" min="0" max="500000" step="500" value="0">
        </label>
        <label class="slider-pair">Monthly contribution (£)
          <input name="monthly" id="plan-monthly" type="number" min="0" step="any" value="500">
          <input id="plan-monthly-slider" type="range" min="0" max="5000" step="50" value="500">
        </label>
        <label class="slider-pair">Horizon (years)
          <input name="horizon" id="plan-horizon" type="number" min="5" max="30" step="1" value="20">
          <input id="plan-horizon-slider" type="range" min="5" max="30" step="1" value="20">
        </label>
        <label>Conservative real return <input name="conservative" id="plan-conservative" type="number" min="-0.5" max="0.25" step="0.005" value="0.03"></label>
        <label>Base real return <input name="base" id="plan-base" type="number" min="-0.5" max="0.25" step="0.005" value="0.05"></label>
        <label>Optimistic real return <input name="optimistic" id="plan-optimistic" type="number" min="-0.5" max="0.25" step="0.005" value="0.07"></label>
        <label>Target in today's GBP
          <select name="target" id="plan-target">
            <option value="500000">£500k</option>
            <option value="1000000" selected>£1M</option>
            <option value="3500000">£3.5M</option>
          </select>
        </label>
        <label>UK Tax Band
          <select name="tax_band" id="plan-tax-band">
            <option value="basic">Basic</option>
            <option value="higher" selected>Higher</option>
            <option value="additional">Additional</option>
          </select>
        </label>
        <button type="submit">Project trajectory</button>
      </form>
      <div id="planner-cards" class="grid"></div>
      <div class="legend"><span><i class="swatch" style="background:var(--series2)"></i>Conservative</span><span><i class="swatch" style="background:var(--accent)"></i>Base</span><span><i class="swatch" style="background:var(--ok)"></i>Optimistic</span><span><i class="swatch" style="background:var(--contrib);border-top:1px dashed var(--contrib);height:0"></i>Contributions</span></div>
      <div class="chart-wrap"><svg id="planner-chart" class="chart" viewBox="0 0 640 240" preserveAspectRatio="none" role="img" aria-label="Real GBP projection bands"></svg><div class="tooltip" id="planner-tip"></div></div>
      <h3>ISA vs GIA tax drag</h3>
      <p class="muted" id="tax-drag-note">Filling the £20,000 ISA allowance keeps future gains tax-free. A GIA illustration taxes realised gains at the selected UK tax-band CGT rate above the £3,000 allowance.</p>
      <div id="tax-drag-cards" class="grid"></div>
    </section>
    <section id="gilts-calculator"><h3>UK Gilt vs Taxed Savings</h3>
      <p class="muted">Compare CGT-exempt UK zero-coupon gilts (held to maturity, TCGA 1992 s.115) against taxed cash savings using official Bank of England 5-year and 10-year gilt yields and your HMRC tax band.</p>
      <form id="gilts-form">
        <label>Cash amount (£) <input name="principal" id="gilt-principal" type="number" min="100" max="100000000" step="500" value="50000"></label>
        <label>UK Tax Band
          <select name="tax_band" id="gilt-tax-band">
            <option value="basic">Basic (20% · £1,000 PSA)</option>
            <option value="higher" selected>Higher (40% · £500 PSA)</option>
            <option value="additional">Additional (45% · £0 PSA)</option>
          </select>
        </label>
        <label>Savings rate % <input name="savings_rate_pct" id="gilt-savings-rate" type="number" min="0" max="25" step="0.05" placeholder="BoE Bank Rate"></label>
        <label class="check"><input type="checkbox" id="gilt-psa-used"> PSA already used elsewhere</label>
        <button type="submit">Compare gilts vs savings</button>
      </form>
      <p class="status-line" id="gilts-status"></p>
      <div id="gilts-cards" class="grid"></div>
      <div id="gilts-table"></div>
      <p class="muted" id="gilts-note"></p>
    </section>
  </section>
  <section class="page" id="page-connections" data-page="connections" hidden>
    <div class="page-head"><h2>Connections</h2><p class="muted">Save provider credentials on this host. Environment or Kubernetes secrets still win and show as Environment. Secrets are never shown again after saving.</p></div>
    <section id="connections">
      <div id="connections-grid" class="conn-grid"></div>
    </section>
    <section id="providers"><h3>Provider sync health</h3>
      <div class="hero"><button type="button" id="sync-all-providers">Sync all</button><span class="muted">Refresh every configured provider in one tap.</span></div>
      <div id="health"></div>
    </section>
    <section id="import"><h3>Import CSV</h3>
      <p class="muted">Drop a Trading 212, IBKR Activity Statement, or Monzo CSV. Alpholio previews new versus duplicate rows before anything is written.</p>
      <div class="card" id="import-panel">
        <form id="csv-form">
          <label>Provider
            <select name="provider" id="csv-provider">
              <option value="">Detect from file</option>
              <option value="trading212">Trading 212</option>
              <option value="ibkr">Interactive Brokers</option>
              <option value="monzo">Monzo</option>
            </select>
          </label>
          <div class="dropzone" id="csv-drop">Drop a CSV here, or choose a file below.</div>
          <label>CSV file <input type="file" id="csv-file" accept=".csv,text/csv"></label>
          <div class="actions">
            <button type="button" class="secondary" id="csv-preview">Preview import</button>
          </div>
        </form>
        <p class="status-line" id="csv-status"></p>
        <div class="card preview-card" id="csv-preview-card">
          <p class="preview-summary" id="csv-preview-summary"></p>
          <div id="csv-preview-box"></div>
          <div class="actions">
            <button type="button" id="csv-confirm">Confirm Import</button>
            <button type="button" class="secondary" id="csv-cancel">Cancel</button>
          </div>
        </div>
      </div>
    </section>
  </section>
</main>
<script>
const gbp = n => n==null || n==="" ? "—" : Number(n).toLocaleString("en-GB",{style:"currency",currency:"GBP"});
const pct = n => n==null || n==="" ? "—" : (Number(n)*100).toFixed(2) + "%";
const when = n => !n ? "—" : String(n).replace("T"," ").replace(/\.\d+/, "").replace("+00:00"," UTC");
let sampleMode = false;
let pendingCsv = null;
let realTerms = false;
let moreBenchmarks = false;
let currencyBasis = "economic";
let lastPositions = null;
let lastOverview = null;
let accountFilter = {provider:"", account:""};
let ledgerRows = [];
let ledgerPage = 0;
const LEDGER_PAGE_SIZE = 25;
const PAGES = ["overview","positions","ledger","planning","connections"];
const PAGE_ALIASES = {isa:"planning", planner:"planning", flows:"ledger", import:"connections", providers:"connections", backtest:"overview", "compare-strategies":"overview"};
function currentPage(){
  const raw = (location.hash || "#overview").replace(/^#/, "").split("?")[0];
  const name = PAGE_ALIASES[raw] || raw;
  return PAGES.includes(name) ? name : "overview";
}
function showPage(name){
  const page = PAGES.includes(name) ? name : "overview";
  document.querySelectorAll(".page").forEach(el=>{ el.hidden = el.getAttribute("data-page") !== page; });
  document.querySelectorAll("nav.tabs a[data-page]").forEach(link=>{
    link.classList.toggle("active", link.getAttribute("data-page") === page);
  });
}
function filterParams(){
  const q = new URLSearchParams();
  if(accountFilter.provider) q.set("provider", accountFilter.provider);
  if(accountFilter.account) q.set("account", accountFilter.account);
  return q;
}
window.addEventListener("hashchange", ()=>showPage(currentPage()));
function qs(){ return sampleMode ? "sample=1" : ""; }
function withSample(path){
  if(!sampleMode) return path;
  return path + (path.includes("?") ? "&" : "?") + "sample=1";
}
const reportWarnings = {backtest:[], compare:[]};
function showAsOfWarning(name, body){
  reportWarnings[name] = body?.warnings || [];
  const warnings = [...new Set(Object.values(reportWarnings).flat())];
  const banner = document.getElementById("asof-banner");
  banner.classList.toggle("on", !!warnings.length);
  banner.textContent = warnings.join(" ");
}
function cssVar(name, fallback){
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
}
function currentTheme(){
  return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
}
function applyTheme(theme){
  const next = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", next);
  const button = document.getElementById("theme-toggle");
  if(button){
    button.textContent = next === "dark" ? "Light theme" : "Dark theme";
    button.setAttribute("aria-pressed", next === "dark" ? "true" : "false");
  }
  const meta = document.querySelector('meta[name="theme-color"]');
  if(meta) meta.setAttribute("content", next === "dark" ? "#141311" : "#1d4e89");
}
function initTheme(){
  let stored = null;
  try{ stored = localStorage.getItem("alpholio-theme"); }catch(err){}
  const preferred = stored || (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  applyTheme(preferred);
}
initTheme();
function table(headers, rows, mobile){
  return "<div class='scroll"+(mobile?" desktop-table":"")+"'><table><thead><tr>"+headers.map(h=>"<th>"+h+"</th>").join("")+"</tr></thead><tbody>"+
    (rows.length? rows.map(r=>"<tr>"+r.map(c=>"<td>"+c+"</td>").join("")+"</tr>").join("") :
     "<tr><td colspan="+headers.length+">None yet.</td></tr>")+"</tbody></table></div>";
}
function cards(items, kind){
  if(!items.length) return "<div class='stack-cards'><article class='"+kind+"'><span class=muted>None yet.</span></article></div>";
  return "<div class=stack-cards>"+items.join("")+"</div>";
}
function flowBadge(f){
  return f.internal_transfer ? " <span class='badge transfer'>Internal transfer</span>" : "";
}
function flowActions(f){
  const excludeLabel = f.excluded ? "Include" : "Exclude";
  let html = "<div class=row-actions><button type=button class=secondary data-flow-exclude='"+esc(f.id)+"' data-excluded='"+(f.excluded?"0":"1")+"'>"+excludeLabel+"</button>";
  if(f.manual) html += "<button type=button class=danger data-flow-delete='"+esc(f.id)+"'>Delete</button>";
  return html+"</div>";
}
function flowCards(rows){
  return cards(rows.map(f=>"<article class='flow-card"+(f.excluded?" excluded":"")+"'><strong>"+gbp(f.amount_base)+"</strong><span class=muted>"+esc(f.flow_type)+" · "+esc(f.provider)+"/"+esc(f.label)+flowBadge(f)+"</span><div class=kv><span>When</span><span>"+when(f.occurred_at)+"</span><span>Native</span><span>"+esc(f.amount)+" "+esc(f.currency)+"</span><span>Detail</span><span>"+esc(f.description||f.kind)+"</span></div>"+flowActions(f)+"</article>"), "flow-card");
}
function monthCards(months){
  return cards(months.map(([m,v])=>"<article class=month-card><strong>"+esc(m)+"</strong><div class=kv><span>Deposit</span><span>"+gbp(v.deposit||0)+"</span><span>Withdrawal</span><span>"+gbp(v.withdrawal||0)+"</span><span>Dividend</span><span>"+gbp(v.dividend||0)+"</span><span>Interest</span><span>"+gbp(v.interest||0)+"</span><span>Fee</span><span>"+gbp(v.fee||0)+"</span><span>Spending</span><span>"+gbp(v.spending||0)+"</span><span>Transfer</span><span>"+gbp(v.transfer||0)+"</span></div></article>"), "month-card");
}
function accountMoney(account, amount){
  if(amount==null || !account.currency) return "—";
  return esc(account.currency)+" "+Number(amount).toLocaleString("en-GB",{minimumFractionDigits:2, maximumFractionDigits:2});
}
function accountCards(accounts){
  return cards((accounts||[]).map(a=>"<article class=flow-card><strong>"+esc(a.provider)+"/"+esc(a.label)+"</strong><div class=kv><span>Total</span><span>"+accountMoney(a, a.total)+"</span><span>Cash</span><span>"+accountMoney(a, a.cash)+"</span><span>Investments</span><span>"+accountMoney(a, a.investments)+"</span><span>Observed</span><span>"+when(a.observed_at)+"</span></div></article>"), "flow-card");
}
function yearsLabel(value){
  if(value==null || value==="") return "Not reached";
  return Number(value).toFixed(2);
}
function setSample(on){
  sampleMode = !!on;
  document.getElementById("sample-banner").classList.toggle("on", sampleMode);
  document.getElementById("sample-cta").style.display = sampleMode ? "none" : "flex";
  setStatus("cashflow-status", "", null);
  setStatus("cashflow-form-status", "", null);
}
function noteCashflow(text, ok){
  setStatus("cashflow-status", text, ok);
  const el = document.getElementById("cashflow-status");
  if(el && text) el.scrollIntoView({block:"nearest", behavior:"smooth"});
}
function monthFlows(monthly){
  return Object.entries(monthly||{}).map(([month,v])=>{
    const deposit = Number(v.deposit||0), withdrawal = Number(v.withdrawal||0);
    const dividend = Number(v.dividend||0), interest = Number(v.interest||0);
    const fee = Number(v.fee||0), spending = Number(v.spending||0), transfer = Number(v.transfer||0);
    const inflow = Math.max(deposit,0)+Math.max(dividend,0)+Math.max(interest,0)+Math.max(transfer,0);
    const outflow = Math.abs(Math.min(withdrawal,0))+Math.abs(Math.min(fee,0))+Math.abs(Math.min(spending,0))+Math.abs(Math.min(transfer,0))+Math.max(-deposit,0);
    return {month, inflow, outflow, net: inflow-outflow};
  });
}
function bindChart(svg, tip, points, paint){
  const drawAt = (clientX) => {
    if(!points.length) return;
    const rect = svg.getBoundingClientRect();
    const x = ((clientX-rect.left)/rect.width)*640;
    let best = 0, dist = 1e9;
    points.forEach((p,i)=>{ const d=Math.abs(p.x-x); if(d<dist){dist=d;best=i;} });
    paint(points[best], best, true);
    tip.style.display = "block";
    tip.innerHTML = points[best].tip;
    const left = Math.min(Math.max(points[best].x/640*rect.width + 8, 8), Math.max(rect.width-170, 8));
    tip.style.left = left+"px"; tip.style.top = "12px";
  };
  svg.onpointermove = ev => drawAt(ev.clientX);
  svg.onpointerdown = ev => {
    document.querySelectorAll(".tooltip").forEach(el=>{ if(el!==tip) el.style.display="none"; });
    svg.setPointerCapture(ev.pointerId); drawAt(ev.clientX);
  };
  svg.onpointerup = ev => { if(ev.pointerType!=="mouse") drawAt(ev.clientX); };
  svg.onpointerleave = ev => { if(ev.pointerType==="mouse"){ tip.style.display="none"; paint(null, -1, false); } };
}
function lineChart(svg, tip, series){
  if(!series.length){ svg.innerHTML=""; return; }
  const real = realTerms || (document.getElementById("real-terms") && document.getElementById("real-terms").checked);
  const contrib = series.map(p=>Number((real?p.real_contributions:p.contributions)||0));
  const nav = series.map(p=>Number((real?p.real_nav:p.nav)||0));
  const bench = series.map(p=>Number((real?(p.real_benchmark_nav||p.real_nav):(p.benchmark_nav||p.nav))||0));
  const min = Math.min(...nav,...contrib,...bench,0), max = Math.max(...nav,...contrib,...bench,1);
  const x = i => 36 + i*(568/Math.max(series.length-1,1));
  const y = v => 210 - ((v-min)/(max-min||1))*180;
  const poly = (vals,color,dash) => "<polyline fill='none' stroke='"+color+"' stroke-width='2'"+(dash?" stroke-dasharray='5 4'":"")+" points='"+vals.map((v,i)=>x(i)+","+y(v)).join(" ")+"'/>";
  const points = series.map((p,i)=>({x:x(i), tip:"<strong>"+p.date+"</strong><br>Contributions "+gbp(real?p.real_contributions:p.contributions)+"<br>Strategy "+gbp(real?p.real_nav:p.nav)+"<br>Benchmark "+gbp(real?p.real_benchmark_nav:p.benchmark_nav)+"<br>Delta "+gbp(Number(real?p.real_nav:p.nav)-Number((real?p.real_benchmark_nav:p.benchmark_nav)||0))}));
  const paint = (pt, idx, cross) => {
    svg.innerHTML = poly(contrib, cssVar("--contrib","#8a8175"), true)
      + poly(nav, cssVar("--accent","#1d4e89"))
      + poly(bench, cssVar("--bench","#8a5a12"))
      + (cross && pt ? "<line x1='"+pt.x+"' x2='"+pt.x+"' y1='20' y2='214' stroke='currentColor' stroke-dasharray='3 3'/>" : "");
  };
  paint(null,-1,false);
  bindChart(svg, tip, points, paint);
}
function drawdownChart(svg, tip, series){
  if(!series.length){ svg.innerHTML=""; return; }
  const dd = series.map(p=>Number(p.drawdown||0));
  const bdd = series.map(p=>Number(p.benchmark_drawdown||0));
  const min = Math.min(...dd,...bdd,-0.01), max = 0;
  const x = i => 36 + i*(568/Math.max(series.length-1,1));
  const y = v => 24 + ((max-v)/(max-min||1))*186;
  const poly = (vals,color) => "<polyline fill='none' stroke='"+color+"' stroke-width='2' points='"+vals.map((v,i)=>x(i)+","+y(v)).join(" ")+"'/>";
  let worst = 0, worstI = 0;
  dd.forEach((v,i)=>{ if(v<worst){worst=v;worstI=i;} });
  const points = series.map((p,i)=>({x:x(i), tip:"<strong>"+p.date+"</strong><br>Strategy "+pct(p.drawdown)+"<br>Benchmark "+pct(p.benchmark_drawdown)+(i===worstI?"<br>Max drawdown":"")}));
  const paint = (pt, idx, cross) => {
    svg.innerHTML = "<line x1='36' x2='604' y1='"+y(0)+"' y2='"+y(0)+"' stroke='currentColor' opacity='.25'/>"
      + poly(dd, cssVar("--accent","#1d4e89"))
      + poly(bdd, cssVar("--bench","#8a5a12"))
      + "<rect x='"+(x(worstI)-3)+"' y='"+(y(worst)-3)+"' width='6' height='6' fill='"+ cssVar("--bad","#9b2c2c") +"'/>"
      + (cross && pt ? "<line x1='"+pt.x+"' x2='"+pt.x+"' y1='20' y2='214' stroke='currentColor' stroke-dasharray='3 3'/>" : "");
  };
  paint(null,-1,false);
  bindChart(svg, tip, points, paint);
}
function barChart(svg, tip, rows){
  if(!rows.length){ svg.innerHTML=""; return; }
  const max = Math.max(...rows.map(r=>Math.max(r.inflow,r.outflow)), 1);
  const slot = 568/rows.length;
  const y = v => 210 - (v/max)*180;
  const points = rows.map((r,i)=>({x:36+i*slot+slot/2, tip:"<strong>"+r.month+"</strong><br>In "+gbp(r.inflow)+"<br>Out "+gbp(r.outflow)+"<br>Net "+gbp(r.net)}));
  const paint = (pt, idx, cross) => {
    let html = "";
    rows.forEach((r,i)=>{
      const x0 = 36+i*slot+slot*0.15, w = slot*0.32;
      html += "<rect x='"+x0+"' y='"+y(r.inflow)+"' width='"+w+"' height='"+(210-y(r.inflow))+"' fill='var(--in)'/>";
      html += "<rect x='"+(x0+w+2)+"' y='"+y(r.outflow)+"' width='"+w+"' height='"+(210-y(r.outflow))+"' fill='var(--out)'/>";
    });
    if(cross && pt) html += "<line x1='"+pt.x+"' x2='"+pt.x+"' y1='20' y2='214' stroke='currentColor' stroke-dasharray='3 3'/>";
    svg.innerHTML = html;
  };
  paint(null,-1,false);
  bindChart(svg, tip, points, paint);
}
function renderAccountPills(accounts){
  const host = document.getElementById("account-pills");
  if(!host) return;
  const items = [{provider:"", account:"", label:"All"}].concat((accounts||[]).map(a=>({
    provider:a.provider, account:a.label, label:(a.provider==="trading212"?("Trading 212 "+a.label):a.provider==="ibkr"?"IBKR":a.provider)+" · "+a.label
  })));
  host.innerHTML = items.map(item=>{
    const active = (accountFilter.provider||"")===(item.provider||"") && (accountFilter.account||"")===(item.account||"");
    return "<button type=button data-provider='"+esc(item.provider)+"' data-account='"+esc(item.account)+"' class='"+(active?"active":"")+"'>"+esc(item.label)+"</button>";
  }).join("");
}
function filteredLedger(){
  const search = (document.getElementById("ledger-search").value||"").toLowerCase();
  const provider = document.getElementById("ledger-provider").value;
  const account = (document.getElementById("ledger-account").value||"").toLowerCase();
  const type = document.getElementById("ledger-type").value;
  return ledgerRows.filter(f=>{
    if(provider && f.provider !== provider) return false;
    if(account && String(f.label||"").toLowerCase().indexOf(account) < 0) return false;
    if(type && f.flow_type !== type) return false;
    if(!search) return true;
    const hay = [f.description, f.kind, f.instrument, f.provider, f.label, f.flow_type].join(" ").toLowerCase();
    return hay.indexOf(search) >= 0;
  });
}
function renderLedger(){
  const rows = filteredLedger().slice().reverse();
  const pages = Math.max(1, Math.ceil(rows.length / LEDGER_PAGE_SIZE));
  if(ledgerPage >= pages) ledgerPage = pages - 1;
  if(ledgerPage < 0) ledgerPage = 0;
  const slice = rows.slice(ledgerPage * LEDGER_PAGE_SIZE, (ledgerPage + 1) * LEDGER_PAGE_SIZE);
  document.getElementById("ledger-page-label").textContent = "Page "+(ledgerPage+1)+" of "+pages+" · "+rows.length+" rows";
  document.getElementById("flows-table").innerHTML = table(
    ["When","Provider","Type","Native","GBP","Description","Actions"],
    slice.map(f=>[when(f.occurred_at),f.provider+"/"+f.label,
      esc(f.flow_type)+(f.internal_transfer?" <span class='badge transfer'>Internal transfer</span>":"")+(f.excluded?" <span class=badge>Excluded</span>":""),
      f.amount+" "+f.currency, f.amount_base||"—", esc(f.description||f.kind), flowActions(f)]), true) + flowCards(slice);
  document.querySelectorAll("#flows-table tbody tr").forEach((tr, idx)=>{
    if(slice[idx] && slice[idx].excluded) tr.classList.add("excluded");
  });
}
const revisions = {overview:0, backtest:0, compare:0};
const reportFields = {
  backtest: ["backtest-status","cards","metrics","compare","chart","chart-tip","drawdown-chart","drawdown-tip","inflation-note"],
  compare: ["compare-status","compare-table","compare-chart","compare-legend","compare-tip",
            "yearly-status","yearly-table","yearly-risk-table","yearly-risk-note","yearly-drawdown-chart","yearly-drawdown-tip"]
};
function resetReport(name){
  showAsOfWarning(name, null);
  for(const id of reportFields[name]){
    const el = document.getElementById(id);
    if(!el) continue;
    el.textContent = "";
    el.onpointermove = el.onpointerdown = el.onpointerup = el.onpointerleave = null;
    if(id.endsWith("-tip")) el.style.display = "none";
  }
  if(name==="backtest") document.getElementById("export-json").removeAttribute("href");
  return ++revisions[name];
}
async function readReport(name, revision, statusId, path, options){
  try{
    const body = await api(path, options);
    return revision===revisions[name] ? body : null;
  }catch(err){
    if(revision===revisions[name]) setStatus(statusId, err.message, false);
    return null;
  }
}
async function load(){
  const revision = ++revisions.overview;
  resetReport("backtest");
  resetReport("compare");
  const [overview, providers, flows] = await Promise.all([
    fetch(withSample("/api/overview")).then(r=>r.json()),
    fetch(withSample("/api/providers")).then(r=>r.json()),
    fetch(withSample("/api/cashflows")).then(r=>r.json())
  ]);
  if(!sampleMode && !overview.has_funding){
    document.getElementById("sample-cta").style.display = "flex";
  } else if(!sampleMode){
    document.getElementById("sample-cta").style.display = "flex";
  }
  const savings = overview.savings || {};
  let held = {positions:[], accounts:[], cash_gbp:0, total_value_gbp:0, unconverted:[]};
  try{ held = await fetch(withSample("/api/positions")).then(r=>r.json()); }catch(err){}
  let planning = {};
  try{ planning = await api(withSample("/api/planning")); }catch(err){ planning={error:err.message}; }
  if(revision!==revisions.overview) return;
  lastOverview = {hasFunding:!!overview.has_funding};
  renderAccountPills(overview.accounts||[]);
  const rateLabel = savings.savings_rate_label || "Savings rate";
  const pace = planning.pace || {};
  document.getElementById("savings-pills").innerHTML = [
    ["Net contributions", gbp(pace.net_contributions_gbp??savings.net_contributions_gbp)],
    [rateLabel, savings.savings_rate==null?"—":pct(savings.savings_rate)],
    ["Interest", gbp(savings.interest_gbp||0)],
    ["Dividends", gbp(savings.dividends_gbp||0)],
    ["Deposits", gbp(pace.deposits_gbp||savings.deposits_gbp||savings.deposits)],
    ["Withdrawals", gbp(pace.withdrawals_gbp||savings.withdrawals_gbp||savings.withdrawals)]
  ].map(([k,v])=>"<span class=pill>"+k+": <strong>"+v+"</strong></span>").join("");
  document.getElementById("savings-note").textContent = savings.savings_rate_note || "";
  renderMonthlySavings(overview.monthly_savings||{});
  document.getElementById("export-csv").href = withSample("/api/export/ledger.csv");
  const taxHref = withSample("/api/export/tax-summary?download=1");
  document.getElementById("export-tax").href = taxHref;
  document.getElementById("export-tax-positions").href = taxHref;
  document.getElementById("export-positions").href = withSample("/api/export/positions.csv");
  loadTaxSummary().catch(()=>{});
  document.getElementById("accounts").innerHTML = table(
    ["Provider","Label","Observed","Ccy","Total","Cash","Investments","Positions"],
    overview.accounts.map(a=>[a.provider,a.label,when(a.observed_at),a.currency||"—",a.total||"—",a.cash||"—",a.investments||"—",a.positions??"—"]), true) + accountCards(overview.accounts);
  lastPositions = held;
  const conc = held.concentration || {};
  document.getElementById("concentration-cards").innerHTML = [
    ["Top holding", conc.top_holding ? esc(conc.top_holding)+" · "+(conc.top_holding_weight_pct==null?"—":Number(conc.top_holding_weight_pct).toFixed(1)+"%") : "—"],
    ["Top 3 weight", conc.top3_weight_pct==null?"—":Number(conc.top3_weight_pct).toFixed(1)+"%"],
    ["Cash weight", conc.cash_weight_pct==null?"—":Number(conc.cash_weight_pct).toFixed(1)+"%"],
    ["Holdings", conc.holdings==null?"—":conc.holdings]
  ].map(([k,v])=>"<div class=card><span class=muted>"+k+"</span><strong>"+v+"</strong></div>").join("");
  renderCurrencyExposure(held);
  const unconvertedNote = (held.unconverted||[]).length ? "<p class=note>"+held.unconverted.length+" foreign amount(s) are shown in native currency and omitted from GBP totals.</p>" : "";
  document.getElementById("positions").innerHTML = table(
    ["Ticker","Account","Quantity","Value GBP","Native","Avg cost","Weight"],
    (held.positions||[]).map(p=>[esc(p.ticker), esc(p.account), p.quantity, p.value_gbp==null?"—":gbp(p.value_gbp), esc((p.value||"")+" "+(p.currency||"")), p.average_cost_gbp?gbp(p.average_cost_gbp):"—", p.weight_pct==null?"—":Number(p.weight_pct).toFixed(1)+"%"]), true)
    + "<p class=muted>Cash "+gbp(held.cash_gbp)+" · total "+gbp(held.total_value_gbp)+"</p>" + unconvertedNote;
  document.getElementById("health").innerHTML = table(
    ["Provider","Label","Status","Last success","Last error","Events"],
    providers.providers.map(p=>[p.provider,p.label,"<span class="+p.status+">"+p.status+"</span>",
      when(p.last_success_at), "<span class=health-error>"+esc(p.last_error||"—")+"</span>", p.events]));
  ledgerRows = flows.cash_flows || [];
  renderLedger();
  const months = Object.entries(overview.monthly||{});
  document.getElementById("monthly").innerHTML = table(
    ["Month","Deposit","Withdrawal","Dividend","Interest","Fee","Spending","Transfer"],
    months.map(([m,v])=>[m,v.deposit||"0",v.withdrawal||"0",v.dividend||"0",v.interest||"0",v.fee||"0",v.spending||"0",v.transfer||"0"]), true) + monthCards(months);
  barChart(document.getElementById("cashflow-chart"), document.getElementById("cashflow-tip"), monthFlows(overview.monthly));
  const total = (overview.accounts||[]).reduce((sum,a)=>sum+Number(a.currency==="GBP"?a.total||0:0),0);
  if(total) document.getElementById("plan-start").value = String(Math.round(total));
  renderPlanning(planning);
  await loadMarketStatus();
  if(revision===revisions.overview && (overview.has_funding || sampleMode)){
    await Promise.all([runBacktest(), runCompare()]);
  }
}
async function runBacktest(ev){
  if(ev) ev.preventDefault();
  const form = document.getElementById("scenario");
  const data = new FormData(form);
  const q = new URLSearchParams(data);
  if(sampleMode) q.set("sample","1");
  if(accountFilter.provider) q.set("provider", accountFilter.provider);
  if(accountFilter.account) q.set("account", accountFilter.account);
  const realOn = realTerms || document.getElementById("real-terms").checked;
  q.set("real", realOn ? "1" : "0");
  const revision = resetReport("backtest");
  const status = document.getElementById("backtest-status");
  setStatus("backtest-status","Running…",null);
  const body = await readReport("backtest", revision, "backtest-status", "/api/backtest?"+q);
  if(!body){
    if(revision===revisions.backtest) document.getElementById("cards").textContent = status.textContent;
    return;
  }
  document.getElementById("export-json").href = "/api/export/backtest.json?"+q;
  showAsOfWarning("backtest", body);
  const inflationNote = document.getElementById("inflation-note");
  if(inflationNote){
    inflationNote.textContent = body.inflation_as_of
      ? ("Official ONS CPIH as of "+body.inflation_as_of+". Later months hold that index flat.")
      : "Official ONS CPIH. Later months hold the last published index.";
  }
  status.textContent = (body.sample?"Sample data · ":"")+"As of "+(body.effective_as_of||body.as_of)+(body.requested_as_of && body.requested_as_of!==(body.effective_as_of||body.as_of)?" (requested "+body.requested_as_of+")":"")+" using "+body.currency+" prices · source "+(body.price_source||"unavailable")+(body.price_source==="fixture"?" (demonstration only)":"")+(realOn?" · real terms"+(body.inflation_as_of?" · CPIH as of "+body.inflation_as_of:""):"");
  const m = body.strategy.metrics;
  document.getElementById("metrics").innerHTML = [
    ["Terminal value", gbp(realOn?m.real_terminal_value:m.terminal_value)],
    ["Net contributions", gbp(realOn?(m.real_net_contributions||m.net_contributions):m.net_contributions)],
    ["XIRR", pct(realOn?m.real_xirr:m.xirr)], ["TWR", pct(m.twr)],
    ["Max drawdown", pct(m.max_drawdown)]
  ].map(([k,v])=>"<div class=card><span class=muted>"+k+"</span><strong>"+v+"</strong></div>").join("");
  const actualMetrics = (body.actual_portfolio||{}).metrics || {};
  const cardsHost = document.getElementById("cards");
  if(cardsHost){
    const portfolio = realOn ? actualMetrics.real_terminal_value : actualMetrics.terminal_value;
    const contributed = realOn ? actualMetrics.real_net_contributions : actualMetrics.net_contributions;
    const gain = realOn ? actualMetrics.real_profit : actualMetrics.net_profit;
    const xirr = realOn ? actualMetrics.real_xirr : actualMetrics.xirr;
    const accountCount = body.actual_portfolio?.accounts?.length ?? "—";
    cardsHost.innerHTML = [
      [realOn?"Real portfolio value":"Total portfolio value", gbp(portfolio)],
      [realOn?"Contributions in today's GBP":"Net contributions", gbp(contributed)],
      [realOn?"Real gain":"Total gain", gbp(gain)],
      ["Accounts", accountCount],
      [realOn?"Real XIRR":"XIRR", pct(xirr)]
    ].map(([k,v])=>"<div class=card><span class=muted>"+k+"</span><strong>"+v+"</strong></div>").join("");
  }
  document.getElementById("compare").innerHTML = table(
    ["Book","Terminal","XIRR","Real XIRR","TWR"],
    [["Strategy", gbp(realOn?body.comparison.strategy_real_terminal:body.comparison.strategy_terminal), pct(body.comparison.strategy_xirr), pct(body.comparison.strategy_real_xirr), pct(body.comparison.strategy_twr)],
     ["Benchmark", gbp(realOn?body.comparison.benchmark_real_terminal:body.comparison.benchmark_terminal), pct(body.comparison.benchmark_xirr), pct(body.comparison.benchmark_real_xirr), pct(body.comparison.benchmark_twr)],
     ["Actual portfolio", gbp(realOn?((body.actual_portfolio||{}).metrics||{}).real_terminal_value:((body.actual_portfolio||{}).metrics?body.actual_portfolio.metrics.terminal_value:body.comparison.actual_terminal)), pct((body.actual_portfolio||{}).metrics?body.actual_portfolio.metrics.xirr:body.comparison.actual_xirr), pct(((body.actual_portfolio||{}).metrics||{}).real_xirr), "—"],
     ["Difference", gbp(body.comparison.difference), "—", "—", "—"]]);
  lineChart(document.getElementById("chart"), document.getElementById("chart-tip"), body.series||[]);
  drawdownChart(document.getElementById("drawdown-chart"), document.getElementById("drawdown-tip"), body.series||[]);
}
document.getElementById("scenario").addEventListener("submit", runBacktest);
document.getElementById("preset-chips").addEventListener("click", ev=>{
  const button = ev.target.closest("button[data-weights]");
  if(!button) return;
  document.getElementById("weights").value = button.getAttribute("data-weights");
  document.getElementById("benchmark").value = button.getAttribute("data-benchmark");
  [...document.querySelectorAll("#preset-chips button")].forEach(b=>b.classList.toggle("active", b===button));
  runBacktest();
});
document.getElementById("preview-sample").onclick = async ()=>{
  setSample(true);
  await load();
  await loadPresets();
};
document.getElementById("exit-sample").onclick = async ()=>{
  setSample(false);
  await load();
  await loadPresets();
};
function signedGbp(value){
  const amount = Number(value||0);
  const text = gbp(Math.abs(amount));
  return (amount>0?"+":amount<0?"−":"")+text;
}
function hidePreview(){
  pendingCsv = null;
  document.getElementById("csv-preview-card").classList.remove("on");
  document.getElementById("csv-preview-box").innerHTML = "";
  document.getElementById("csv-preview-summary").textContent = "";
}
async function previewCsv(file){
  const status = document.getElementById("csv-status");
  const chosen = file || document.getElementById("csv-file").files[0];
  if(!chosen){ status.className="status-line err"; status.textContent="Choose a CSV file first."; return; }
  pendingCsv = chosen;
  const body = new FormData();
  const provider = document.getElementById("csv-provider").value;
  if(provider) body.append("provider", provider);
  body.append("file", chosen);
  status.className="status-line muted"; status.textContent = "Previewing…";
  const res = await fetch("/api/import/csv/preview", {method:"POST", body});
  const data = await res.json().catch(()=>({error:"Preview failed"}));
  if(!res.ok){ status.className="status-line err"; status.textContent=data.error||"Preview failed"; hidePreview(); return; }
  if(data.detected_provider) document.getElementById("csv-provider").value = data.detected_provider;
  const net = (data.net||{}).net;
  document.getElementById("csv-preview-summary").textContent =
    data.new_rows+" new rows · "+data.duplicate_rows+" duplicates skipped · "+data.min_date+" to "+data.max_date+" · "+signedGbp(net)+" net";
  const rows = data.preview || data.sample || [];
  document.getElementById("csv-preview-box").innerHTML = table(
    ["Kind","When","Amount","Ccy","GBP","Status"],
    rows.map(r=>[r.kind, when(r.occurred_at), r.amount, r.currency, r.amount_base||"—",
      (r.warnings&&r.warnings.length)?r.warnings.join(", "):(r.duplicate?"Duplicate":"New")]));
  if(data.warnings && data.warnings.length){
    status.className="status-line muted";
    status.textContent = data.warnings.join(" · ");
  } else {
    status.className="status-line ok";
    status.textContent = "Preview ready. Confirm to write new rows, or cancel.";
  }
  document.getElementById("csv-preview-card").classList.add("on");
}
async function confirmCsv(){
  const status = document.getElementById("csv-status");
  const file = pendingCsv || document.getElementById("csv-file").files[0];
  if(!file){ status.className="status-line err"; status.textContent="Choose a CSV file first."; return; }
  const body = new FormData();
  body.append("provider", document.getElementById("csv-provider").value);
  body.append("file", file);
  status.className="status-line muted"; status.textContent = "Importing…";
  const res = await fetch("/api/import/csv", {method:"POST", body});
  const data = await res.json().catch(()=>({error:"Import failed"}));
  if(!res.ok){ status.className="status-line err"; status.textContent=data.error||"Import failed"; return; }
  status.className="status-line ok";
  status.textContent = "Imported: "+data.rows+" rows from "+data.start+" to "+data.end
    +" · inserted "+data.inserted+", already present "+data.skipped;
  hidePreview();
  load().catch(()=>{});
}
document.getElementById("csv-preview").onclick = ()=>previewCsv();
document.getElementById("csv-form").addEventListener("submit", ev=>{ ev.preventDefault(); previewCsv(); });
document.getElementById("csv-file").addEventListener("click", ()=>{ document.getElementById("csv-file").value = ""; });
document.getElementById("csv-file").addEventListener("change", ()=>previewCsv());
document.getElementById("csv-confirm").onclick = ()=>confirmCsv();
document.getElementById("csv-cancel").onclick = ()=>{
  hidePreview();
  document.getElementById("csv-file").value = "";
  document.getElementById("csv-status").textContent = "";
};
const drop = document.getElementById("csv-drop");
["dragenter","dragover"].forEach(name=>drop.addEventListener(name, ev=>{ ev.preventDefault(); drop.classList.add("over"); }));
["dragleave","drop"].forEach(name=>drop.addEventListener(name, ev=>{ ev.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", ev=>{
  const file = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
  if(!file) return;
  const transfer = new DataTransfer();
  transfer.items.add(file);
  document.getElementById("csv-file").files = transfer.files;
  previewCsv(file);
});
function compareColors(){
  return [cssVar("--series1","#1d4e89"), cssVar("--series2","#8a5a12"), cssVar("--series3","#1f7a4d"), cssVar("--series4","#9b2c2c")];
}
function compareChart(svg, tip, overlay, names){
  if(!overlay.length){ svg.innerHTML=""; return; }
  const real = realTerms || (document.getElementById("compare-real") && document.getElementById("compare-real").checked);
  const series = names.map(name=>overlay.map(p=>Number(((real?p.real_values:p.values)||{})[name]||0)));
  const flat = series.flat();
  const min = Math.min(...flat,0), max = Math.max(...flat,1);
  const x = i => 36 + i*(568/Math.max(overlay.length-1,1));
  const y = v => 210 - ((v-min)/(max-min||1))*180;
  const poly = (vals,color) => "<polyline fill='none' stroke='"+color+"' stroke-width='2' points='"+vals.map((v,i)=>x(i)+","+y(v)).join(" ")+"'/>";
  const points = overlay.map((p,i)=>({x:x(i), tip:"<strong>"+p.date+"</strong><br>"+names.map(name=>esc(name)+" "+gbp(((real?p.real_values:p.values)||{})[name])).join("<br>")}));
  const colors = compareColors();
  const paint = (pt, idx, cross) => {
    svg.innerHTML = names.map((name,i)=>poly(series[i], colors[i%colors.length])).join("")
      + (cross && pt ? "<line x1='"+pt.x+"' x2='"+pt.x+"' y1='20' y2='214' stroke='currentColor' stroke-dasharray='3 3'/>" : "");
  };
  paint(null,-1,false);
  bindChart(svg, tip, points, paint);
}
function plannerChart(svg, tip, yearly, target){
  const curve = yearly || [];
  if(!curve.length){ svg.innerHTML=""; return; }
  const cons = curve.map(p=>Number(p.conservative||p.value||0));
  const base = curve.map(p=>Number(p.base||p.value||0));
  const opt = curve.map(p=>Number(p.optimistic||p.value||0));
  const contrib = curve.map(p=>Number(p.contributions||0));
  const min = Math.min(...cons,...base,...opt,...contrib,0);
  const max = Math.max(...cons,...base,...opt,...contrib, Number(target||0), 1);
  const x = i => 36 + i*(568/Math.max(curve.length-1,1));
  const y = v => 210 - ((v-min)/(max-min||1))*180;
  const poly = (vals,color,dash) => "<polyline fill='none' stroke='"+color+"' stroke-width='2'"+(dash?" stroke-dasharray='5 4'":"")+" points='"+vals.map((v,i)=>x(i)+","+y(v)).join(" ")+"'/>";
  const points = curve.map((p,i)=>({x:x(i), tip:"<strong>Year "+p.year+"</strong><br>Conservative "+gbp(p.conservative||p.value)+"<br>Base "+gbp(p.base||p.value)+"<br>Optimistic "+gbp(p.optimistic||p.value)+"<br>Contributions "+gbp(p.contributions)}));
  const paint = (pt, idx, cross) => {
    const goal = target ? "<line x1='36' x2='604' y1='"+y(Number(target))+"' y2='"+y(Number(target))+"' stroke='var(--bench)' stroke-dasharray='5 4'/>" : "";
    svg.innerHTML = goal
      + poly(contrib, cssVar("--contrib","#8a8175"), true)
      + poly(cons, cssVar("--series2","#8a5a12"))
      + poly(base, cssVar("--accent","#1d4e89"))
      + poly(opt, cssVar("--ok","#1f7a4d"))
      + (cross && pt ? "<line x1='"+pt.x+"' x2='"+pt.x+"' y1='20' y2='214' stroke='currentColor' stroke-dasharray='3 3'/>" : "");
  };
  paint(null,-1,false);
  bindChart(svg, tip, points, paint);
}
function yearlyDrawdownChart(svg, tip, series){
  if(!series.length){ svg.innerHTML=""; return; }
  const dd = series.map(p=>Number(p.drawdown||0));
  const real = series.map(p=>Number(p.real_drawdown||0));
  const min = Math.min(...dd,...real,-0.01), max = 0;
  const x = i => 36 + i*(568/Math.max(series.length-1,1));
  const y = v => 24 + ((max-v)/(max-min||1))*186;
  const poly = (vals,color) => "<polyline fill='none' stroke='"+color+"' stroke-width='2' points='"+vals.map((v,i)=>x(i)+","+y(v)).join(" ")+"'/>";
  const points = series.map((p,i)=>({x:x(i), tip:"<strong>"+p.date+"</strong><br>Nominal "+pct(p.drawdown)+"<br>CPIH-real "+pct(p.real_drawdown)}));
  const paint = (pt, idx, cross) => {
    svg.innerHTML = "<line x1='36' x2='604' y1='"+y(0)+"' y2='"+y(0)+"' stroke='currentColor' opacity='.25'/>"
      + poly(dd, cssVar("--accent","#1d4e89"))
      + poly(real, cssVar("--bench","#8a5a12"))
      + (cross && pt ? "<line x1='"+pt.x+"' x2='"+pt.x+"' y1='20' y2='214' stroke='currentColor' stroke-dasharray='3 3'/>" : "");
  };
  paint(null,-1,false);
  bindChart(svg, tip, points, paint);
}
function renderPlanning(data){
  const isa = data.isa || {};
  const used = Math.min(Number(isa.used_ratio||0)*100, 100);
  document.getElementById("isa-cards").innerHTML = [
    ["Tax year", isa.tax_year||"—"],
    ["Contributed", gbp(isa.contributed)],
    ["Remaining", gbp(isa.remaining)],
    ["Days left", isa.days_left==null?"—":isa.days_left]
  ].map(([k,v])=>"<div class=card><span class=muted>"+k+"</span><strong>"+v+"</strong></div>").join("");
  if(isa.error) document.getElementById("isa-cards").textContent = isa.error;
  document.getElementById("isa-progress-bar").style.width = used.toFixed(1)+"%";
  const pace = data.pace || {};
  document.getElementById("pace-pills").innerHTML = [
    ["3-month avg", gbp(pace.avg_3m)+"/mo"],
    ["6-month avg", gbp(pace.avg_6m)+"/mo"],
    ["12-month avg", gbp(pace.avg_12m)+"/mo"],
    ["Lifetime deposits", gbp(pace.deposits_gbp)],
    ["Lifetime transfers", gbp(pace.transfers_gbp)],
    ["Lifetime net contributions", gbp(pace.net_contributions_gbp)]
  ].map(([k,v])=>"<span class=pill>"+k+": <strong>"+v+"</strong></span>").join("");
  if(data.error){
    document.getElementById("isa-cards").textContent = data.error;
    document.getElementById("planner-cards").textContent = "";
    document.getElementById("planner-chart").textContent = "";
    return;
  }
  if(pace.avg_12m && Number(pace.avg_12m)>0) document.getElementById("plan-monthly").value = String(Math.round(Number(pace.avg_12m)));
  if(data.portfolio && Number(data.portfolio.value)>0) document.getElementById("plan-start").value = String(Math.round(Number(data.portfolio.value)));
  syncPlannerSliders();
  renderProjection(data.projection);
}
function renderProjection(body){
  if(!body) return;
  const bands = body.bands || {};
  const base = bands.base || {};
  document.getElementById("planner-cards").innerHTML = [
    ["Conservative years to target", yearsLabel((bands.conservative||{}).years_to_target)],
    ["Base years to target", yearsLabel(base.years_to_target!=null?base.years_to_target:body.years)],
    ["Optimistic years to target", yearsLabel((bands.optimistic||{}).years_to_target)],
    ["Base terminal", gbp(base.terminal||body.terminal)],
    ["Real contributions", gbp(base.total_contributions)],
    ["Compounding growth", gbp(base.compounding_growth)],
    ["Target", gbp(body.target)]
  ].map(([k,v])=>"<div class=card><span class=muted>"+k+"</span><strong>"+v+"</strong></div>").join("");
  plannerChart(document.getElementById("planner-chart"), document.getElementById("planner-tip"), body.yearly||body.curve||[], body.target);
  const tax = body.tax_drag || {};
  const note = document.getElementById("tax-drag-note");
  if(note) note.textContent = tax.assumption || "Filling the £20,000 ISA allowance keeps future gains tax-free. A GIA illustration taxes realised gains at the selected UK tax-band CGT rate above the £3,000 allowance.";
  if(tax.tax_band && document.getElementById("plan-tax-band")) document.getElementById("plan-tax-band").value = tax.tax_band;
  document.getElementById("tax-drag-cards").innerHTML = [
    ["Fill ISA terminal", gbp(tax.isa_fill_terminal)],
    ["All GIA terminal", gbp(tax.all_gia_terminal)],
    ["ISA advantage", gbp(tax.isa_advantage)],
    ["GIA tax paid", gbp(tax.gia_path_tax)],
    ["Tax saved by ISA", gbp(tax.tax_saved)],
    ["CGT rate", tax.cgt_rate==null?"—":(Number(tax.cgt_rate)*100).toFixed(0)+"% · "+esc((tax.tax_band||"higher"))]
  ].map(([k,v])=>"<div class=card><span class=muted>"+k+"</span><strong>"+v+"</strong></div>").join("");
}
function renderCurrencyExposure(held){
  const host = document.getElementById("currency-exposure");
  const note = document.getElementById("currency-exposure-note");
  if(!host) return;
  const conc = (held && held.concentration) || {};
  const economic = currencyBasis !== "settlement";
  const exposure = economic
    ? (held && (held.economic_currency_exposure || conc.economic_currency_exposure) || [])
    : (held && (held.settlement_currency_exposure || conc.settlement_currency_exposure || conc.currency_exposure) || []);
  if(note){
    note.textContent = economic
      ? "Look-through currency of the underlying assets. Trading 212 records US shares in the GBP wallet, so settlement can hide USD risk."
      : "Settlement currency is the broker wallet currency recorded on each cash and position row.";
  }
  if(!exposure.length){
    host.innerHTML = "<p class=muted>No currency exposure yet.</p>";
    return;
  }
  if(economic){
    host.innerHTML = table(
      ["Exposure","GBP","Weight","Basis"],
      exposure.map(row=>[esc(row.label||row.currency), row.gbp==null?"—":gbp(row.gbp), row.weight_pct==null?"—":Number(row.weight_pct).toFixed(1)+"%", esc(row.basis||"economic")]), true)
      + cards(exposure.map(row=>"<article class=flow-card><strong>"+esc(row.label||row.currency)+"</strong><div class=kv><span>GBP</span><span>"+(row.gbp==null?"—":gbp(row.gbp))+"</span><span>Weight</span><span>"+(row.weight_pct==null?"—":Number(row.weight_pct).toFixed(1)+"%")+"</span><span>Basis</span><span>"+esc(row.basis||"economic")+"</span></div></article>"), "flow-card");
  } else {
    host.innerHTML = table(
      ["Currency","Native","GBP","Weight"],
      exposure.map(row=>[esc(row.label||row.currency), row.native==null?"—":Number(row.native).toLocaleString("en-GB",{maximumFractionDigits:2})+" "+esc(row.currency), row.gbp==null?"—":gbp(row.gbp), row.weight_pct==null?"—":Number(row.weight_pct).toFixed(1)+"%"]), true)
      + cards(exposure.map(row=>"<article class=flow-card><strong>"+esc(row.label||row.currency)+"</strong><div class=kv><span>Native</span><span>"+(row.native==null?"—":Number(row.native).toLocaleString("en-GB",{maximumFractionDigits:2})+" "+esc(row.currency))+"</span><span>GBP</span><span>"+(row.gbp==null?"—":gbp(row.gbp))+"</span><span>Weight</span><span>"+(row.weight_pct==null?"—":Number(row.weight_pct).toFixed(1)+"%")+"</span></div></article>"), "flow-card");
  }
}
function setCompareBusy(on){
  const status = document.getElementById("compare-status");
  const table = document.getElementById("compare-table");
  if(table) table.classList.toggle("compare-busy", !!on);
  if(!status) return;
  if(on){
    status.className = "status-line muted";
    status.innerHTML = "<span class=loading-dot aria-hidden=true></span>Updating comparison…";
  }
}
function taxScheduleLabel(schedule){
  if(!schedule) return "—";
  const cgt = schedule.cgt_rates || {};
  const div = schedule.dividend_rates || {};
  const pct = n => n==null? "—" : (Number(n)*100).toFixed(2).replace(/\.00$/,"")+"%";
  let cgtText = pct(cgt.basic)+"/"+pct(cgt.higher);
  if(schedule.cgt_rate_periods && schedule.cgt_rate_periods.length){
    cgtText = "10%/20% until 29 Oct 2024, then 18%/24%";
  }
  return "CGT "+cgtText+" · div "+pct(div.basic)+"/"+pct(div.higher)+"/"+pct(div.additional);
}
async function loadTaxSummary(){
  const host = document.getElementById("tax-year-summary");
  const status = document.getElementById("tax-year-status");
  if(!host) return;
  if(status){ status.className = "status-line muted"; status.textContent = "Loading tax-year totals…"; }
  try{
    const data = await api(withSample("/api/export/tax-summary"));
    const years = data.years || [];
    if(data.complete === false){
      host.innerHTML = "";
      if(status){ status.className = "status-line err"; status.textContent =
        "Tax totals incomplete. "+years.map(y=>y.isa.error||"").filter(Boolean).join(" ")+
          (data.unclassified_accounts.length ?
          "Check account wrappers for "+data.unclassified_accounts.map(a=>a.join("/")).join(", ")+". " : "")+
          (data.missing_fx.length ? "Verify GBP conversion for "+data.missing_fx.length+" ledger entries." : ""); }
      return;
    }
    if(!years.length){
      host.innerHTML = "<p class=muted>No ISA or GIA cash flows yet.</p>";
      if(status) status.textContent = "";
      return;
    }
    host.innerHTML = "<div class=grid>"+years.slice().reverse().map(year=>{
      const isa = year.isa || {}, gia = year.gia || {};
      return "<article class=card><strong>"+esc(year.tax_year)+"</strong><div class=kv>"+
        "<span>ISA subscribed</span><span>"+gbp(isa.contributions)+"</span>"+
        "<span>ISA headroom</span><span>"+gbp(isa.remaining)+"</span>"+
        "<span>ISA dividends</span><span>"+gbp(isa.dividends)+"</span>"+
        "<span>GIA inflows</span><span>"+gbp(gia.inflows)+"</span>"+
        "<span>GIA dividends</span><span>"+gbp(gia.dividends)+"</span>"+
        "<span>GIA disposals</span><span>"+gbp(gia.disposals)+"</span>"+
        "<span>Fees / FX</span><span>"+gbp(Number(isa.fees||0)+Number(isa.fx_fees||0)+Number(gia.fees||0)+Number(gia.fx_fees||0))+"</span>"+
        (year.tax_schedule ? "<span>CGT / dividends</span><span>"+esc(taxScheduleLabel(year.tax_schedule))+"</span>" : "")+
        "</div></article>";
    }).join("")+"</div>";
    if(status) status.textContent = (data.sample?"Sample data · ":"")+"Current tax year "+(data.current_tax_year||"—")+" · allowance "+gbp(data.allowance);
  }catch(err){
    host.innerHTML = "";
    if(status){ status.className = "status-line err"; status.textContent = err.message || "Tax-year summary unavailable"; }
  }
}
function comparisonStrategy(input, index){
  const weights = input.value.trim();
  const label = weights===input.defaultValue ? input.dataset.name : "Custom "+(index+1);
  input.parentElement.firstChild.textContent = label+" ";
  return {name: weights===input.defaultValue ? label : label+" · "+weights, weights};
}
function comparisonRequest(){
  const inputs = [...document.querySelectorAll("#strategy-editors input")];
  if(moreBenchmarks) inputs.push(...document.querySelectorAll("#optional-editors input"));
  return {
    strategies: inputs.map(comparisonStrategy),
    rebalance: document.getElementById("compare-rebalance").value,
    cost_bps: Number(document.getElementById("compare-cost").value),
    sample: sampleMode, real: realTerms || document.getElementById("compare-real").checked,
    provider: accountFilter.provider||undefined, account: accountFilter.account||undefined
  };
}
function applyComparisonPreset(button){
  document.querySelector("#strategy-editors input").value = button.dataset.weights;
  document.getElementById("compare-rebalance").value = button.dataset.rebalance;
  document.getElementById("compare-cost").value = button.dataset.cost;
}
async function runCompare(){
  const status = document.getElementById("compare-status");
  const revision = resetReport("compare");
  if(!document.getElementById("compare-cost").reportValidity()){
    setCompareBusy(false);
    return;
  }
  setCompareBusy(true);
  const request = comparisonRequest();
  const realOn = request.real;
  const options = {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(request)};
  const body = await readReport("compare", revision, "compare-status", withSample("/api/backtest/compare"), options);
  if(revision!==revisions.compare) return;
  setCompareBusy(false);
  if(!body) return;
  showAsOfWarning("compare", body);
  status.textContent = (body.sample?"Sample data · ":"")+"As of "+(body.effective_as_of||body.as_of)+(body.requested_as_of && body.requested_as_of!==(body.effective_as_of||body.as_of)?" (requested "+body.requested_as_of+")":"")+" · source "+(body.price_source||"unavailable")+(body.price_source==="fixture"?" (demonstration only)":"")+" · best XIRR "+(body.ranking.best_xirr||"—")+" · lowest drawdown "+(body.ranking.lowest_max_drawdown||"—")+(realOn?" · best real XIRR "+(body.ranking.best_real_xirr||"—"):"");
  status.textContent += " · "+request.rebalance+" · "+request.cost_bps+" bps";
  const books = body.strategies.concat(body.actual_portfolio ? [body.actual_portfolio] : []);
  const names = body.strategies.map(s=>s.name);
  const colors = compareColors();
  document.getElementById("compare-legend").innerHTML = names.map((name,i)=>"<span><i class=swatch style='background:"+colors[i%colors.length]+"'></i>"+esc(name)+"</span>").join("");
  compareChart(document.getElementById("compare-chart"), document.getElementById("compare-tip"), body.overlay||[], names);
  const best = body.ranking.best_xirr, low = body.ranking.lowest_max_drawdown;
  const rows = books.map(s=>{
    const m = s.metrics;
    const marks = [];
    if(s.name===best) marks.push("best XIRR");
    if(s.name===low) marks.push("lowest drawdown");
    if(s.name==="Actual portfolio") marks.push(m.incomplete?"unavailable":"snapshot");
    return [esc(s.name)+(marks.length?" · "+marks.join(", "):""), gbp(realOn?m.real_terminal_value:m.terminal_value), gbp(realOn?(m.real_profit||m.real_net_profit||m.net_profit):m.net_profit), pct(m.xirr), pct(m.real_xirr), pct(m.twr), pct(m.max_drawdown)];
  });
  document.getElementById("compare-table").innerHTML = table(
    ["Strategy","Final value","Net profit","XIRR","Real XIRR","TWR","Max drawdown"], rows, true) + cards(books.map(s=>{
      const m = s.metrics;
      const marks = [];
      if(s.name===best) marks.push("best XIRR");
      if(s.name===low) marks.push("lowest drawdown");
      if(s.name==="Actual portfolio") marks.push(m.incomplete?"unavailable":"snapshot");
      return "<article class='flow-card"+(s.name===best?" rank-best":"")+"'><strong>"+esc(s.name)+"</strong><span class=muted>"+(marks.join(", ")||"")+"</span><div class=kv><span>Final value</span><span>"+gbp(realOn?m.real_terminal_value:m.terminal_value)+"</span><span>Net profit</span><span>"+gbp(realOn?(m.real_profit||m.net_profit):m.net_profit)+"</span><span>XIRR</span><span>"+pct(m.xirr)+"</span><span>Real XIRR</span><span>"+pct(m.real_xirr)+"</span><span>TWR</span><span>"+pct(m.twr)+"</span><span>Max drawdown</span><span>"+pct(m.max_drawdown)+"</span></div></article>";
    }), "flow-card");
  [...document.querySelectorAll("#compare-table tbody tr")].forEach((tr,i)=>{
    const name = books[i] && books[i].name;
    if(name===best) tr.classList.add("rank-best");
    if(name===low) tr.querySelector("td:last-child").classList.add("rank-dd");
  });
  await loadYearly(options, revision);
}
async function loadYearly(options, revision){
  const status = document.getElementById("yearly-status");
  if(!status) return;
  status.className = "status-line muted"; status.textContent = "Loading calendar-year returns…";
  const body = await readReport("compare", revision, "yearly-status", withSample("/api/backtest/yearly"), options);
  if(!body) return;
  status.textContent = (body.sample?"Sample data · ":"")+"As of "+(body.effective_as_of||body.as_of)+" · CPIH-real beside nominal · source "+(body.price_source||"unavailable");
  const years = body.calendar_years || [];
  const books = body.strategies || [];
  const labels = years.map((year, index)=>{
    const row = ((books[0]||{}).calendar_returns||[]).find(item=>item.year===year) || {};
    return row.label || (body.years||[])[index] || String(year);
  });
  const header = ["Strategy","Max DD","Recovery"].concat(labels.flatMap(label=>[
    "<span class=year-label>"+esc(label)+" nom</span>",
    "<span class=year-label>"+esc(label)+" real</span>",
  ]));
  const rows = books.map(book=>{
    const byYear = {};
    (book.calendar_returns||[]).forEach(row=>{ byYear[row.year] = row; byYear[String(row.year)] = row; });
    const recovery = book.recovered ? (book.recovery_days==null?"—":book.recovery_days+" days") : "Not recovered";
    return [esc(book.name), pct(book.max_drawdown), recovery].concat(years.flatMap(year=>{
      const row = byYear[year] || {};
      return [row.available?pct(row.nominal):"—", row.available?pct(row.real):"—"];
    }));
  });
  document.getElementById("yearly-table").innerHTML = table(header, rows, true) + cards(books.map(book=>{
    const byYear = {};
    (book.calendar_returns||[]).forEach(row=>{ byYear[row.year] = row; });
    const recovery = book.recovered ? (book.recovery_days==null?"—":book.recovery_days+" days") : "Not recovered";
    const yearBits = years.map((year, index)=>{
      const row = byYear[year] || {};
      const label = row.label || labels[index] || String(year);
      return "<span class=year-label>"+esc(label)+"</span><span>"+(row.available?pct(row.nominal):"—")+" nom · "+(row.available?pct(row.real):"—")+" real</span>";
    }).join("");
    return "<article class=flow-card><strong>"+esc(book.name)+"</strong><div class=kv><span>Max DD</span><span>"+pct(book.max_drawdown)+"</span><span>Recovery</span><span>"+recovery+"</span>"+yearBits+"</div></article>";
  }), "flow-card");
  const first = books[0] || {};
  yearlyDrawdownChart(document.getElementById("yearly-drawdown-chart"), document.getElementById("yearly-drawdown-tip"), first.underwater||[]);
  renderRiskMetrics(body);
}
function renderRiskMetrics(body){
  const host = document.getElementById("yearly-risk-table");
  if(!host) return;
  const note = document.getElementById("yearly-risk-note");
  if(note){
    const rfDate = body.bank_rate_as_of ? " (Bank Rate as of "+body.bank_rate_as_of+")" : "";
    note.textContent = "Annualised volatility, Sharpe & Sortino vs live BoE Bank Rate"+rfDate+", max drawdown and recovery time.";
  }
  const list = [];
  if(body.actual_portfolio) list.push(body.actual_portfolio);
  (body.strategies||[]).forEach(b=>list.push(b));
  const ratio = v => v==null || v==="" ? "—" : Number(v).toFixed(2);
  const recText = b => {
    if(b.max_drawdown==null || Number(b.max_drawdown)===0) return "—";
    return b.recovered ? (b.recovery_days==null ? "—" : b.recovery_days+" days") : "Not recovered";
  };
  const header = ["Strategy","Ann. Vol","Sharpe","Sortino","Max DD","Recovery"];
  const rows = list.map(book=>{
    const r = book.risk || {};
    return [
      esc(book.name),
      r.available ? pct(r.annualized_volatility) : "—",
      r.is_risk_free ? "—" : ratio(r.sharpe),
      r.is_risk_free ? "—" : ratio(r.sortino),
      book.max_drawdown==null ? "—" : pct(book.max_drawdown),
      recText(book),
    ];
  });
  host.innerHTML = table(header, rows, true) + cards(list.map(book=>{
    const r = book.risk || {};
    return "<article class=flow-card><strong>"+esc(book.name)+"</strong><div class=kv>"
      + "<span>Ann. Vol</span><span>"+(r.available?pct(r.annualized_volatility):"—")+"</span>"
      + "<span>Sharpe</span><span>"+(r.is_risk_free?"—":ratio(r.sharpe))+"</span>"
      + "<span>Sortino</span><span>"+(r.is_risk_free?"—":ratio(r.sortino))+"</span>"
      + "<span>Max DD</span><span>"+(book.max_drawdown==null?"—":pct(book.max_drawdown))+"</span>"
      + "<span>Recovery</span><span>"+recText(book)+"</span>"
      + "</div></article>";
  }), "flow-card");
}
function syncPlannerSliders(){
  const pairs = [["plan-start","plan-start-slider"],["plan-monthly","plan-monthly-slider"],["plan-horizon","plan-horizon-slider"]];
  pairs.forEach(([inputId, sliderId])=>{
    const input = document.getElementById(inputId);
    const slider = document.getElementById(sliderId);
    if(!input || !slider) return;
    const value = Number(input.value||0);
    if(value > Number(slider.max)) slider.max = String(Math.ceil(value*1.2) || slider.max);
    slider.value = String(value);
  });
}
async function runPlanner(ev){
  if(ev) ev.preventDefault();
  syncPlannerSliders();
  const q = new URLSearchParams({
    start: document.getElementById("plan-start").value || "0",
    monthly: document.getElementById("plan-monthly").value || "0",
    horizon: document.getElementById("plan-horizon").value || "20",
    conservative: document.getElementById("plan-conservative").value || "0.03",
    base: document.getElementById("plan-base").value || "0.05",
    optimistic: document.getElementById("plan-optimistic").value || "0.07",
    target: document.getElementById("plan-target").value,
    tax_band: document.getElementById("plan-tax-band").value || "higher"
  });
  const body = await fetch(withSample("/api/projection?"+q.toString())).then(r=>r.json());
  if(body.error){ document.getElementById("planner-cards").innerHTML = "<p class=err>"+esc(body.error)+"</p>"; return; }
  renderProjection(body);
}
function renderGilts(body){
  const status = document.getElementById("gilts-status");
  const cardsHost = document.getElementById("gilts-cards");
  const tableHost = document.getElementById("gilts-table");
  const note = document.getElementById("gilts-note");
  if(!status || !cardsHost || !tableHost) return;
  const pctNum = v => v==null || v==="" ? "—" : Number(v).toFixed(2)+"%";
  const srcLabel = body.gilt_yield_source==="boe" ? "live BoE" : (body.gilt_yield_source==="cache" ? "cached BoE" : "verified BoE snapshot");
  status.className = "status-line muted";
  status.textContent = "BoE GLC gilt curve "+(body.gilt_yield_date||"—")+" ("+srcLabel+") · BoE Bank Rate "+pctNum(body.boe_bank_rate_pct)+(body.bank_rate_as_of?" ("+body.bank_rate_as_of+")":"")+" · "+esc(body.tax_band)+" band ("+pctNum(body.savings_tax_rate_pct)+" tax · "+gbp(body.effective_psa_gbp)+" PSA)";
  const horizons = body.horizons || [];
  const h5 = horizons.find(h=>h.horizon_years===5) || {};
  const h10 = horizons.find(h=>h.horizon_years===10) || {};
  cardsHost.innerHTML = [
    ["5y Gilt Advantage", gbp(h5.advantage_gbp)],
    ["10y Gilt Advantage", gbp(h10.advantage_gbp)],
    ["5y Tax-Equiv Savings", pctNum(h5.tax_equivalent_savings_rate_pct)],
    ["10y Tax-Equiv Savings", pctNum(h10.tax_equivalent_savings_rate_pct)],
  ].map(([k,v])=>"<div class=card><span>"+k+"</span><strong>"+v+"</strong></div>").join("");
  const header = ["Horizon","Gilt Eff. Yield","Savings Net Yield","Tax-Equiv Savings","Gilt Terminal","Savings Terminal","Net Advantage"];
  const rows = horizons.map(h=>[
    h.horizon_years+" years",
    pctNum(h.gilt_effective_yield_pct),
    pctNum(h.savings_after_tax_yield_pct),
    pctNum(h.tax_equivalent_savings_rate_pct),
    gbp(h.gilt_terminal_gbp),
    gbp(h.savings_terminal_gbp),
    gbp(h.advantage_gbp),
  ]);
  tableHost.innerHTML = table(header, rows, true) + cards(horizons.map(h=>
    "<article class=flow-card><strong>"+h.horizon_years+"-year horizon</strong><div class=kv>"
    + "<span>Gilt Eff. Yield</span><span>"+pctNum(h.gilt_effective_yield_pct)+"</span>"
    + "<span>Savings Net</span><span>"+pctNum(h.savings_after_tax_yield_pct)+"</span>"
    + "<span>Tax-Equiv Rate</span><span>"+pctNum(h.tax_equivalent_savings_rate_pct)+"</span>"
    + "<span>Gilt Terminal</span><span>"+gbp(h.gilt_terminal_gbp)+"</span>"
    + "<span>Savings Terminal</span><span>"+gbp(h.savings_terminal_gbp)+"</span>"
    + "<span>Net Advantage</span><span>"+gbp(h.advantage_gbp)+"</span>"
    + "</div></article>"
  ), "flow-card");
  if(note) note.textContent = body.assumptions || "";
}
async function runGilts(ev){
  if(ev) ev.preventDefault();
  const status = document.getElementById("gilts-status");
  if(!status) return;
  const q = new URLSearchParams({
    principal: document.getElementById("gilt-principal").value || "50000",
    tax_band: document.getElementById("gilt-tax-band").value || "higher",
    psa_used: document.getElementById("gilt-psa-used").checked ? "1" : "0",
  });
  const customRate = (document.getElementById("gilt-savings-rate").value || "").trim();
  if(customRate !== "") q.set("savings_rate_pct", customRate);
  try{
    const res = await fetch("/api/planning/gilts?"+q.toString());
    const body = await res.json();
    if(!res.ok || body.error){ status.innerHTML = "<span class=err>"+esc(body.error||"Gilt calculation failed")+"</span>"; return; }
    renderGilts(body);
  }catch(err){
    status.innerHTML = "<span class=err>"+esc(err.message||"Gilt calculation failed")+"</span>";
  }
}
async function syncAll(){
  const statusIds = ["sync-all-status"];
  statusIds.forEach(id=>setStatus(id, "Syncing all providers…", null));
  try{
    const result = await api("/api/connections/sync-all",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
    setStatus("sync-all-status", result.summary || "Sync complete.", result.synced ? true : (result.ok ? null : false));
    await load();
  }catch(err){ setStatus("sync-all-status", err.message, false); }
}
document.querySelectorAll("#strategy-editors input, #optional-editors input, #compare-rebalance, #compare-cost")
  .forEach((input, index)=>input.addEventListener("input", ()=>{
    if(input.dataset.name) comparisonStrategy(input, index);
    resetReport("compare");
    setCompareBusy(false);
  }));
document.getElementById("run-compare").onclick = ()=>runCompare().catch(err=>{
  setCompareBusy(false);
  document.getElementById("compare-status").innerHTML = "<span class=err>"+esc(err.message||"Compare failed")+"</span>";
});
document.getElementById("planner-form").addEventListener("submit", runPlanner);
[["plan-start","plan-start-slider"],["plan-monthly","plan-monthly-slider"],["plan-horizon","plan-horizon-slider"]].forEach(([inputId, sliderId])=>{
  const input = document.getElementById(inputId);
  const slider = document.getElementById(sliderId);
  input.addEventListener("change", ()=>runPlanner());
  slider.addEventListener("input", ()=>{ input.value = slider.value; });
  slider.addEventListener("change", ()=>runPlanner());
});
["plan-conservative","plan-base","plan-optimistic","plan-target","plan-tax-band"].forEach(id=>{
  document.getElementById(id).addEventListener("change", ()=>{
    if(id==="plan-tax-band"){
      const gBand = document.getElementById("gilt-tax-band");
      if(gBand && gBand.value !== document.getElementById(id).value){
        gBand.value = document.getElementById(id).value;
        runGilts();
      }
    }
    runPlanner();
  });
});
const giltsForm = document.getElementById("gilts-form");
if(giltsForm){
  giltsForm.addEventListener("submit", runGilts);
  ["gilt-principal","gilt-tax-band","gilt-savings-rate","gilt-psa-used"].forEach(id=>{
    const el = document.getElementById(id);
    if(el) el.addEventListener("change", ()=>{
      if(id==="gilt-tax-band"){
        const pBand = document.getElementById("plan-tax-band");
        if(pBand && pBand.value !== el.value){
          pBand.value = el.value;
          runPlanner();
        }
      }
      runGilts();
    });
  });
  runGilts();
}
document.getElementById("currency-basis-toggle").addEventListener("click", ev=>{
  const button = ev.target.closest("button[data-basis]");
  if(!button) return;
  currencyBasis = button.getAttribute("data-basis") || "economic";
  [...document.querySelectorAll("#currency-basis-toggle button")].forEach(item=>{
    item.classList.toggle("active", item.getAttribute("data-basis")===currencyBasis);
  });
  renderCurrencyExposure(lastPositions);
});
document.getElementById("sync-all").onclick = syncAll;
document.getElementById("sync-all-providers").onclick = syncAll;
document.getElementById("theme-toggle").onclick = ()=>{
  const next = currentTheme() === "dark" ? "light" : "dark";
  try{ localStorage.setItem("alpholio-theme", next); }catch(err){}
  applyTheme(next);
};
function canBacktest(){
  return sampleMode || !!(lastOverview && lastOverview.hasFunding);
}
function setRealTerms(on){
  realTerms = !!on;
  const realBox = document.getElementById("real-terms");
  const compareBox = document.getElementById("compare-real");
  if(realBox) realBox.checked = realTerms;
  if(compareBox) compareBox.checked = realTerms;
  [...document.querySelectorAll("#terms-toggle button")].forEach(button=>{
    button.classList.toggle("active", (button.getAttribute("data-terms")==="real") === realTerms);
  });
}
document.getElementById("terms-toggle").addEventListener("click", ev=>{
  const button = ev.target.closest("button[data-terms]");
  if(!button) return;
  setRealTerms(button.getAttribute("data-terms")==="real");
  if(!canBacktest()) return;
  setCompareBusy(true);
  runBacktest();
  runCompare();
});
document.getElementById("more-benchmarks").onclick = ()=>{
  moreBenchmarks = !moreBenchmarks;
  const button = document.getElementById("more-benchmarks");
  button.setAttribute("aria-pressed", moreBenchmarks ? "true" : "false");
  button.textContent = moreBenchmarks ? "Fewer benchmarks" : "More benchmarks";
  const optional = document.getElementById("optional-editors");
  if(optional) optional.hidden = !moreBenchmarks;
  if(canBacktest()){ setCompareBusy(true); runCompare(); }
};
document.getElementById("real-terms").addEventListener("change", ()=>{
  setRealTerms(document.getElementById("real-terms").checked);
  if(!canBacktest()) return;
  runBacktest();
  runCompare();
});
document.getElementById("compare-real").addEventListener("change", ()=>{
  setRealTerms(document.getElementById("compare-real").checked);
  if(!canBacktest()) return;
  runBacktest();
  runCompare();
});
document.getElementById("save-preset").onclick = ()=>savePreset(
  document.getElementById("preset-name").value,
  document.getElementById("weights").value,
  document.getElementById("benchmark").value,
  document.getElementById("rebalance").value,
  document.getElementById("cost-bps").value
);
document.getElementById("save-compare-preset").onclick = ()=>{
  if(!document.getElementById("compare-cost").reportValidity()) return;
  const request = comparisonRequest();
  savePreset(document.getElementById("compare-preset-name").value, request.strategies[0].weights,
             "VWRL", request.rebalance, request.cost_bps);
};
function renderMonthlySavings(summary){
  const totals = summary.totals || {};
  const accounts = totals.accounts || {};
  document.getElementById("monthly-savings-pills").innerHTML = [
    ["Inflows", gbp(totals.inflows)],
    ["Outflows", gbp(totals.outflows)],
    ["Net savings", gbp(totals.net)],
    [totals.savings_rate_label || "Savings rate", totals.savings_rate==null?"—":pct(totals.savings_rate)],
    ["Net contributions", gbp(totals.net_contributions)],
    ["Interest", gbp(totals.interest||0)],
    ["Dividends", gbp(totals.dividends||0)],
    ["ISA net", gbp((accounts.isa||{}).net)],
    ["GIA net", gbp((accounts.gia||{}).net)],
    ["Cash net", gbp((accounts.cash||{}).net)]
  ].map(([k,v])=>"<span class=pill>"+k+": <strong>"+v+"</strong></span>").join("");
  const months = Object.entries(summary.months||{});
  document.getElementById("monthly-savings").innerHTML = table(
    ["Month","Inflows","Outflows","Net savings","Savings rate","ISA","GIA","Cash"],
    months.map(([month,row])=>[month, gbp(row.inflows), gbp(row.outflows), gbp(row.net),
      row.savings_rate==null?"—":pct(row.savings_rate),
      gbp((row.accounts.isa||{}).net), gbp((row.accounts.gia||{}).net), gbp((row.accounts.cash||{}).net)]), true)
    + cards(months.map(([month,row])=>"<article class=month-card><strong>"+esc(month)+"</strong><div class=kv><span>Inflows</span><span>"+gbp(row.inflows)+"</span><span>Outflows</span><span>"+gbp(row.outflows)+"</span><span>Net savings</span><span>"+gbp(row.net)+"</span><span>Savings rate</span><span>"+(row.savings_rate==null?"—":pct(row.savings_rate))+"</span><span>ISA</span><span>"+gbp((row.accounts.isa||{}).net)+"</span><span>GIA</span><span>"+gbp((row.accounts.gia||{}).net)+"</span><span>Cash</span><span>"+gbp((row.accounts.cash||{}).net)+"</span></div></article>"), "month-card");
}
function renderPresets(presets){
  const html = (presets||[]).map(item=>"<button type=button data-preset='"+item.id+"' data-weights='"+esc(item.weights)+"' data-benchmark='"+esc(item.benchmark)+"' data-rebalance='"+esc(item.rebalance)+"' data-cost='"+esc(item.cost_bps)+"'>"+esc(item.name)+"</button>").join("")
    || "<span class=muted>No saved presets yet.</span>";
  document.getElementById("saved-presets").innerHTML = html;
  document.getElementById("compare-presets").innerHTML = html;
}
async function loadPresets(){
  if(sampleMode){ renderPresets([]); return; }
  try{
    const data = await api("/api/presets");
    renderPresets(data.presets||[]);
  }catch(err){ renderPresets([]); }
}
async function savePreset(name, weights, benchmark, rebalance, cost){
  if(sampleMode){ setStatus("backtest-status", "Exit sample preview before saving a preset.", false); return; }
  try{
    const data = await api("/api/presets", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({name, weights, benchmark, rebalance, cost_bps: Number(cost||0)})});
    renderPresets(data.presets||[]);
    document.getElementById("preset-name").value = "";
    document.getElementById("compare-preset-name").value = "";
  }catch(err){ setStatus("backtest-status", err.message, false); }
}
function applyPreset(button){
  document.getElementById("weights").value = button.getAttribute("data-weights");
  document.getElementById("benchmark").value = button.getAttribute("data-benchmark") || "VWRL";
  document.getElementById("rebalance").value = button.getAttribute("data-rebalance") || "on_flow";
  document.getElementById("cost-bps").value = button.getAttribute("data-cost") || "0";
  runBacktest();
}
document.getElementById("saved-presets").addEventListener("click", ev=>{
  const button = ev.target.closest("button[data-weights]");
  if(button) applyPreset(button);
});
document.getElementById("compare-presets").addEventListener("click", ev=>{
  const button = ev.target.closest("button[data-weights]");
  if(button){ applyComparisonPreset(button); runCompare(); }
});
showPage(currentPage());
if(!location.hash) history.replaceState(null, "", "#overview");
document.getElementById("account-pills").addEventListener("click", ev=>{
  const button = ev.target.closest("button[data-provider],button[data-account]");
  if(!button) return;
  accountFilter = {provider: button.getAttribute("data-provider")||"", account: button.getAttribute("data-account")||""};
  load().catch(()=>{});
});
["ledger-search","ledger-provider","ledger-account","ledger-type"].forEach(id=>{
  document.getElementById(id).addEventListener("input", ()=>{ ledgerPage = 0; renderLedger(); });
  document.getElementById(id).addEventListener("change", ()=>{ ledgerPage = 0; renderLedger(); });
});
document.getElementById("ledger-prev").onclick = ()=>{ ledgerPage -= 1; renderLedger(); };
document.getElementById("ledger-next").onclick = ()=>{ ledgerPage += 1; renderLedger(); };
load().then(()=>{
  const status = document.getElementById("compare-status");
  if(!canBacktest()){
    status.className = "status-line muted";
    status.textContent = "Preview the sample portfolio or import funding, then compare strategies.";
  }
  loadPresets().catch(()=>{});
  showPage(currentPage());
}).catch(err=>{document.getElementById("cards").innerHTML="<p class=err>Ledger unavailable.</p>";});
loadConnections().catch(()=>{document.getElementById("connections-grid").innerHTML="<p class=err>Connections unavailable.</p>";});

function sourceLabel(source){
  if(source==="env") return "Environment";
  if(source==="saved") return "Saved";
  if(source==="mixed") return "Environment + saved";
  return "Not configured";
}
function hintText(field){
  if(!field || !field.configured) return "";
  return field.hint ? "Saved · ends "+field.hint : "Configured";
}
async function api(path, options){
  const res = await fetch(path, options);
  const body = await res.json().catch(()=>({error:"Request failed"}));
  if(!res.ok) throw new Error(body.error || "Request failed");
  return body;
}
function setStatus(id, text, ok){
  const el = document.getElementById(id);
  if(!el) return;
  el.className = "status-line "+(ok===true?"ok":ok===false?"err":"muted");
  el.textContent = text || "";
}
function esc(value){
  return String(value||"").replace(/[&<>"']/g, c=>({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;"}[c]||"&quot;"));
}
function fieldInput(name, label, type, placeholder, value, extra){
  return "<label>"+label+"<input name='"+name+"' type='"+type+"' autocomplete='off' spellcheck='false' placeholder='"+esc(placeholder)+"' value='"+esc(value)+"'"+(extra||"")+"></label>";
}
function cardShell(id, title, badge, steps, formHtml, extra){
  return "<article class='card conn-card' id='card-"+id+"'><h3>"+title+(badge?"<span class=badge>"+badge+"</span>":"")+"</h3>"+
    (extra && extra.last_error ? "<p class='status-line err'>Last sync error: "+esc(extra.last_error)+"</p>" : "")+
    "<ol class=steps>"+steps.map(s=>"<li>"+s+"</li>").join("")+"</ol>"+formHtml+(extra && extra.html ? extra.html : "")+
    "<div class=actions>"+
    "<button type=button data-act=test data-provider='"+id+"'>Test connection</button>"+
    "<button type=button data-act=sync data-provider='"+id+"'>Sync now</button>"+
    "<button type=button class=danger data-act=clear data-provider='"+id+"'>Disconnect</button></div>"+
    "<p class=status-line id='status-"+id+"'></p></article>";
}
function renderConnections(data){
  const p = data.providers;
  const isa = p.isa, invest = p.invest, ibkr = p.ibkr, monzo = p.monzo;
  const t212steps = ["Open the Trading 212 app.","Go to Settings → API (Beta).","Generate a key with Account data and History permissions.","Paste the API key and API secret below."];
  document.getElementById("connections-grid").innerHTML = [
    cardShell("isa","Trading 212 ISA", sourceLabel(isa.source), t212steps,
      "<form data-save='isa'>"+fieldInput("api_key","API key","password", hintText(isa.api_key))+
      fieldInput("secret_key","API secret","password", hintText(isa.secret_key))+
      "<button type=submit>Save ISA credentials</button></form>", {last_error: isa.last_error}),
    cardShell("invest","Trading 212 Invest", sourceLabel(invest.source), t212steps,
      "<form data-save='invest'>"+fieldInput("api_key","API key","password", hintText(invest.api_key))+
      fieldInput("secret_key","API secret","password", hintText(invest.secret_key))+
      "<button type=submit>Save Invest credentials</button></form>", {last_error: invest.last_error}),
    cardShell("ibkr","IBKR Flex", sourceLabel(ibkr.source),
      ["Open IBKR Client Portal.","Go to Performance & Reports → Flex Queries.","Create an Activity Flex Query that includes Account Information, Net Asset Value (NAV) in Base, Cash Transactions, Trades and Open Positions.","Set Period to Last 365 Calendar Days.","Enable Flex Web Service and paste the token plus numeric query ID."],
      "<form data-save='ibkr'>"+fieldInput("flex_token","Flex token","password", hintText(ibkr.flex_token))+
      fieldInput("flex_query_id","Flex query ID","text", hintText(ibkr.flex_query_id), ibkr.flex_query_id.value||"", " inputmode='numeric' pattern='[0-9]+'")+
      fieldInput("account_id","Account ID (optional)","text", "", ibkr.account_id.value||"")+
      "<button type=submit>Save IBKR credentials</button></form>", {last_error: ibkr.last_error}),
    cardShell("monzo","Monzo", sourceLabel(monzo.source),
      ["Open developers.monzo.com and create a New OAuth Client.","Choose Confidential.","Paste the callback URL below into the client settings.","Save the client ID and secret, then tap Connect Monzo."],
      "<div class=copy-row><input id=monzo-callback readonly>"+
      "<button type=button class=secondary id=copy-callback>Copy</button></div>"+
      "<form data-save='monzo'>"+fieldInput("client_id","Client ID","text", hintText(monzo.client_id), monzo.client_id.value||"")+
      fieldInput("client_secret","Client secret","password", hintText(monzo.client_secret))+
      "<button type=submit>Save Monzo client</button></form>"+
      "<div class=actions><a class=connect-link href='/auth/monzo/start'>Connect Monzo</a></div>"+
      "<p class=muted>"+(monzo.authorized?"Authorised. Approve access in the Monzo app if Test asks you to.":"Not authorised yet.")+"</p>"+
      "<form data-save='monzo' id=monzo-account-form>"+
      "<label>Account<select name=account_id id=monzo-account><option value=''>Auto-discover after connect</option></select></label>"+
      "<button type=submit class=secondary>Save account</button></form>", {last_error: monzo.last_error, html: ""})
  ].join("");
  document.getElementById("monzo-callback").value = monzo.callback_url || data.callback_url || "";
  document.getElementById("copy-callback").onclick = async ()=>{
    const value = document.getElementById("monzo-callback").value;
    try{ await navigator.clipboard.writeText(value); setStatus("status-monzo","Callback URL copied.", true); }
    catch(err){ document.getElementById("monzo-callback").select(); setStatus("status-monzo","Copy the selected callback URL.", null); }
  };
}
function fillMonzoAccounts(result){
  const select = document.getElementById("monzo-account");
  if(!select) return;
  const current = select.value;
  select.innerHTML = "<option value=''>Auto-discover after connect</option>";
  (result.accounts||[]).forEach(account=>{
    const opt = document.createElement("option");
    opt.value = account.id; opt.textContent = account.description || account.id;
    if(account.id===(result.account_id||current)) opt.selected = true;
    select.appendChild(opt);
  });
}
async function loadConnections(){
  renderConnections(await api("/api/connections"));
}
function macroLine(macro){
  if(!macro) return "Macro data unavailable";
  const cpih = macro.cpih_index ? ("CPIH "+macro.cpih_index+" as of "+(macro.inflation_as_of||"—")) : ("CPIH as of "+(macro.inflation_as_of||"—"));
  const rate = macro.bank_rate_pct!=null ? ("Bank Rate "+Number(macro.bank_rate_pct).toFixed(2)+"% as of "+(macro.bank_rate_as_of||"—")) : "Bank Rate unavailable";
  const source = macro.source || "fallback";
  return cpih+" · "+rate+" · "+source+(macro.fallback?" · bundled official fallback":"");
}
async function loadMarketStatus(){
  const el = document.getElementById("market-status");
  const macroEl = document.getElementById("macro-status");
  const planningEl = document.getElementById("planning-macro-status");
  if(!el) return;
  try{
    const data = await api(withSample("/api/prices/status"));
    const tickers = (data.tickers||[]).filter(t=>t.row_count).slice(0,4)
      .map(t=>t.ticker+" "+(t.first_date||"?")+"→"+(t.last_date||"?")+" · "+t.row_count+" rows").join(" · ");
    const source = data.price_source || data.source || "fixture";
    el.textContent = source+(source==="fixture"?" · demonstration only":"")+" · "+(tickers||"no cached rows")+(data.last_refresh?" · refreshed "+data.last_refresh:"");
    const line = macroLine(data.macro);
    if(macroEl) macroEl.textContent = line;
    if(planningEl) planningEl.textContent = line;
  }catch(err){ el.textContent = err.message; }
}
document.getElementById("refresh-prices").onclick = async ()=>{
  const el = document.getElementById("market-status");
  el.textContent = "Refreshing…";
  try{
    const data = await api("/api/prices/refresh",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
    if(!data.ok){ el.textContent = data.error || "Could not refresh market data"; return; }
    await loadMarketStatus();
  }catch(err){ el.textContent = err.message; }
};
document.getElementById("refresh-macro").onclick = async ()=>{
  const el = document.getElementById("planning-macro-status");
  if(el) el.textContent = "Refreshing official CPIH and Bank Rate…";
  try{
    await api("/api/prices/refresh",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
    await loadMarketStatus();
  }catch(err){ if(el) el.textContent = err.message; }
};
document.getElementById("add-cashflow-toggle").onclick = ()=>{
  document.getElementById("cashflow-drawer").classList.toggle("on");
};
document.getElementById("detect-transfers").onclick = async ()=>{
  if(sampleMode){ noteCashflow("Sample preview already shows matched transfers. Exit preview to detect on your ledger.", false); return; }
  try{
    const result = await api("/api/cashflows/detect-transfers",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
    await load();
    noteCashflow("Matched "+result.pairs+" internal transfer pair(s).", true);
  }catch(err){ noteCashflow(err.message, false); }
};
document.getElementById("cashflow-form").addEventListener("submit", async ev=>{
  ev.preventDefault();
  if(sampleMode){ noteCashflow("Exit sample preview before adding a cash flow.", false); return; }
  const payload = Object.fromEntries(new FormData(ev.target).entries());
  try{
    await api("/api/cashflows",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
    ev.target.reset();
    setStatus("cashflow-form-status","Cash flow saved.", true);
    await load();
    noteCashflow("Cash flow saved.", true);
  }catch(err){ setStatus("cashflow-form-status", err.message, false); noteCashflow(err.message, false); }
});
document.getElementById("flows-table").addEventListener("click", async ev=>{
  const exclude = ev.target.closest("[data-flow-exclude]");
  const remove = ev.target.closest("[data-flow-delete]");
  if(!exclude && !remove) return;
  if(sampleMode){ noteCashflow("Exit sample preview before changing cash flows.", false); return; }
  try{
    if(exclude){
      const excluded = exclude.getAttribute("data-excluded")==="1";
      await api("/api/cashflows/"+exclude.getAttribute("data-flow-exclude"),{method:"PATCH",headers:{"Content-Type":"application/json"},body:JSON.stringify({excluded: excluded})});
      await load();
      noteCashflow(excluded ? "Cash flow excluded from totals." : "Cash flow included in totals.", true);
    } else {
      await api("/api/cashflows/"+remove.getAttribute("data-flow-delete"),{method:"DELETE"});
      await load();
      noteCashflow("Manual cash flow deleted.", true);
    }
    setStatus("cashflow-form-status", "", null);
  }catch(err){ noteCashflow(err.message, false); }
});
document.getElementById("connections-grid").addEventListener("submit", async ev=>{
  const form = ev.target.closest("form");
  if(!form) return;
  ev.preventDefault();
  const provider = form.getAttribute("data-save");
  const payload = Object.fromEntries(new FormData(form).entries());
  if(provider==="ibkr" && payload.flex_query_id && !/^\d+$/.test(payload.flex_query_id.trim())){
    setStatus("status-ibkr", "IBKR Flex Query ID must be numeric digits only.", false);
    return;
  }
  try{
    renderConnections(await api("/api/connections/"+provider,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)}));
    setStatus("status-"+provider,"Saved.", true);
  }catch(err){ setStatus("status-"+provider, err.message, false); }
});
document.getElementById("connections-grid").addEventListener("click", async ev=>{
  const button = ev.target.closest("button[data-act]");
  if(!button) return;
  const provider = button.getAttribute("data-provider");
  const act = button.getAttribute("data-act");
  setStatus("status-"+provider, act==="sync"?"Syncing…":act==="test"?"Testing…":"Disconnecting…", null);
  try{
    if(act==="clear"){
      renderConnections(await api("/api/connections/"+provider,{method:"DELETE"}));
      setStatus("status-"+provider,"Disconnected saved credentials.", true);
      return;
    }
    const result = await api("/api/connections/"+provider+"/"+act,{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
    setStatus("status-"+provider, result.message || "Done.", true);
    if(provider==="monzo") fillMonzoAccounts(result);
    if(act==="sync"){ load().catch(()=>{}); loadConnections().catch(()=>{}); }
  }catch(err){ setStatus("status-"+provider, err.message, false); }
});
</script>
</body></html>
"""


def _between(text, start, end):
    begin = text.index(start) + len(start)
    finish = text.index(end, begin)
    return text[begin:finish]


CSS = _between(PAGE, "<style>", "</style>")
JS = _between(PAGE, "<script>", "</script>")
ASSET_HASH = hashlib.sha256((CSS + "\n" + JS).encode()).hexdigest()[:16]
CSS_PATH = f"/static/dashboard.{ASSET_HASH}.css"
JS_PATH = f"/static/dashboard.{ASSET_HASH}.js"
HTML = (
    PAGE.replace("<style>" + CSS + "</style>",
                 f'<link rel="stylesheet" href="{CSS_PATH}">', 1)
    .replace("<script>" + JS + "</script>",
             f'<script src="{JS_PATH}"></script>', 1)
)
CSS_BYTES = CSS.encode()
JS_BYTES = JS.encode()
HTML_BYTES = HTML.encode()
