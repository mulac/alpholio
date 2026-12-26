"""Self-contained dashboard markup for the read-only serve UI."""

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Alpholio</title>
<style>
:root{--bg:#f4f1ea;--ink:#1c1915;--muted:#5c564c;--line:#d7d0c4;--card:#fffdf8;--ok:#1f7a4d;--bad:#9b2c2c;--accent:#1d4e89;--chip:#efe8dc;--in:#1f7a4d;--out:#9b2c2c;--bench:#8a5a12;--contrib:#8a8175;--tip:#1c1915;--tipink:#fffdf8}
@media (prefers-color-scheme:dark){:root{--bg:#141311;--ink:#f3efe6;--muted:#b3aa9c;--line:#3a342c;--card:#1d1b18;--ok:#6fbf8d;--bad:#e08a8a;--accent:#8cb4e0;--chip:#2a261f;--in:#6fbf8d;--out:#e08a8a;--bench:#e0b15a;--contrib:#9a9184;--tip:#f3efe6;--tipink:#141311}}
*{box-sizing:border-box} body{margin:0;font:16px/1.45 "Iowan Old Style",Georgia,serif;background:var(--bg);color:var(--ink)}
header,main{max-width:72rem;margin:0 auto;padding:1rem}
header{display:flex;justify-content:space-between;gap:1rem;align-items:end;border-bottom:1px solid var(--line);flex-wrap:wrap}
h1{margin:0;font-size:1.8rem} h2{margin:1.4rem 0 .6rem;font-size:1.15rem} h3{margin:.2rem 0 .5rem;font-size:1.05rem}
.muted{color:var(--muted)} nav{display:flex;gap:.5rem;flex-wrap:wrap}
nav a{color:var(--accent);text-decoration:none;padding:.45rem .6rem;border:1px solid var(--line);background:var(--card);min-height:2.75rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));gap:.75rem}
.card{background:var(--card);border:1px solid var(--line);padding:.8rem}
.card strong{display:block;font-size:1.25rem}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
table{border-collapse:collapse;width:100%;background:var(--card);min-width:36rem}
th,td{border-bottom:1px solid var(--line);padding:.4rem .45rem;text-align:left;vertical-align:top}
th{font-size:.85rem;color:var(--muted);font-weight:600}
.ok{color:var(--ok)} .bad{color:var(--bad)} .pending{color:var(--muted)}
form{display:flex;flex-wrap:wrap;gap:.6rem;align-items:end;margin:.6rem 0 1rem}
label{display:flex;flex-direction:column;gap:.2rem;font-size:.9rem;color:var(--muted)}
input,select,button,textarea{font:inherit;padding:.55rem .65rem;border:1px solid var(--line);background:var(--card);color:var(--ink);min-height:2.75rem}
button{background:var(--accent);color:#fff;border-color:var(--accent);cursor:pointer}
@media (prefers-color-scheme:dark){button{color:#141311}}
button.secondary{background:var(--card);color:var(--ink);border-color:var(--line)}
button.danger{background:var(--bad);border-color:var(--bad);color:#fff}
a.connect-link{display:flex;align-items:center;justify-content:center;flex:1 1 8rem;min-height:2.75rem;background:var(--accent);color:#fff;text-decoration:none;padding:.55rem .65rem}
.chart-wrap{position:relative;margin:.6rem 0 1rem}
svg.chart{width:100%;height:240px;background:var(--card);border:1px solid var(--line);touch-action:none;display:block}
.legend{display:flex;flex-wrap:wrap;gap:.7rem;font-size:.88rem;color:var(--muted);margin:.2rem 0 .5rem}
.swatch{display:inline-block;width:.85rem;height:.2rem;margin-right:.3rem;vertical-align:middle}
.tooltip{position:absolute;pointer-events:none;background:var(--tip);color:var(--tipink);padding:.45rem .55rem;font-size:.82rem;line-height:1.35;max-width:16rem;display:none;z-index:3}
.err{color:var(--bad)}
.conn-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(17rem,1fr));gap:.85rem}
.conn-card form{display:flex;flex-direction:column;align-items:stretch;margin:.4rem 0}
.conn-card input,.conn-card select{width:100%}
.actions{display:flex;flex-wrap:wrap;gap:.5rem;margin-top:.6rem}
.actions button{flex:1 1 8rem}
.steps{margin:.3rem 0 .7rem;padding-left:1.2rem;color:var(--muted);font-size:.92rem}
.copy-row{display:flex;flex-direction:column;gap:.4rem;align-items:stretch}
.copy-row input,.copy-row button{width:100%;min-width:0}
.status-line{min-height:1.3rem;margin:.4rem 0 0}
.badge{display:inline-block;font-size:.8rem;padding:.1rem .4rem;border:1px solid var(--line);margin-left:.3rem}
.banner{display:none;position:sticky;top:0;z-index:5;background:#8a5a12;color:#fff;padding:.7rem 1rem;align-items:center;justify-content:space-between;gap:.7rem;flex-wrap:wrap}
.banner.on{display:flex}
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
@media (max-width:40rem){header,main{padding:.85rem} table{min-width:28rem} nav a{flex:1 1 auto;text-align:center} svg.chart{height:210px}}
</style></head><body>
<div id="sample-banner" class="banner" role="status">
  <div><strong>Sample data</strong> — preview only. Sample figures stay in memory. CSV import still writes to your real ledger.</div>
  <button type="button" class="secondary" id="exit-sample">Exit preview</button>
</div>
<header>
  <div><h1>Alpholio</h1><p class="muted">Cash-flow ledger and backtests. Amounts stay on this host.</p></div>
  <nav>
    <a href="#overview">Overview</a><a href="#connections">Connections</a><a href="#import">Import CSV</a>
    <a href="#providers">Providers</a><a href="#flows">Cash flows</a><a href="#backtest">Backtest</a>
  </nav>
</header>
<main>
  <section id="overview"><h2>Overview</h2>
    <div class="hero" id="sample-cta">
      <button type="button" id="preview-sample">Preview with sample portfolio</button>
      <span class="muted">See charts and a backtest before any live history is imported.</span>
    </div>
    <div id="cards" class="grid"></div>
    <div class="pills" id="savings-pills"></div>
    <h2>Accounts</h2><div id="accounts"></div>
    <h2>Monthly net cash flow</h2>
    <div class="legend"><span><i class="swatch" style="background:var(--in)"></i>Inflows</span><span><i class="swatch" style="background:var(--out)"></i>Outflows</span></div>
    <div class="chart-wrap"><svg id="cashflow-chart" class="chart" viewBox="0 0 640 240" preserveAspectRatio="none" role="img" aria-label="Monthly net cash flow"></svg><div class="tooltip" id="cashflow-tip"></div></div>
  </section>
  <section id="connections"><h2>Connections</h2>
    <p class="muted">Save provider credentials on this host. Existing environment or Kubernetes secrets still win and show as configured via environment. Secrets are never shown again after saving.</p>
    <div id="connections-grid" class="conn-grid"></div>
  </section>
  <section id="import"><h2>Import CSV</h2>
    <p class="muted">Upload a Trading 212, IBKR Activity Statement, or Monzo CSV. Preview first, then commit. Re-uploading the same file does not duplicate rows.</p>
    <div class="card" id="import-panel">
      <form id="csv-form">
        <label>Provider
          <select name="provider" id="csv-provider">
            <option value="trading212">Trading 212</option>
            <option value="ibkr">Interactive Brokers</option>
            <option value="monzo">Monzo</option>
          </select>
        </label>
        <label>CSV file <input type="file" id="csv-file" accept=".csv,text/csv"></label>
        <div class="actions">
          <button type="button" class="secondary" id="csv-preview">Preview import</button>
          <button type="submit">Import into ledger</button>
        </div>
      </form>
      <p class="status-line" id="csv-status"></p>
      <div id="csv-preview-box"></div>
    </div>
  </section>
  <section id="providers"><h2>Provider sync health</h2><div id="health"></div></section>
  <section id="flows"><h2>Cash-flow timeline</h2><div id="flows-table"></div>
    <h2>Monthly breakdown</h2><div id="monthly"></div></section>
  <section id="backtest"><h2>Backtest scenario runner</h2>
    <div class="chips" id="preset-chips">
      <button type="button" data-weights="VWRL:1" data-benchmark="VWRL">100% VWRL</button>
      <button type="button" data-weights="VWRL:0.6,VUSA:0.4" data-benchmark="VWRL">60/40 VWRL/VUSA</button>
      <button type="button" data-weights="VUSA:1" data-benchmark="VUSA">100% S&amp;P 500 (VUSA)</button>
      <button type="button" data-weights="VWRL:0.5,VUSA:0.5" data-benchmark="VWRL">Equal-weight</button>
    </div>
    <form id="scenario">
      <label>Weights <input name="weights" id="weights" value="VWRL:0.6,VUSA:0.4" size="24"></label>
      <label>Benchmark <input name="benchmark" id="benchmark" value="VWRL" size="8"></label>
      <label>Rebalance
        <select name="rebalance"><option>on_flow</option><option>monthly</option><option>never</option></select>
      </label>
      <label>Cost bps <input name="cost_bps" type="number" value="0" min="0" max="9999"></label>
      <button type="submit">Run backtest</button>
    </form>
    <div id="backtest-status" class="muted">Uses offline fixture prices unless PRICE_SERIES is configured.</div>
    <div id="metrics" class="grid"></div>
    <h3>Portfolio and benchmark</h3>
    <div class="legend"><span><i class="swatch" style="background:var(--contrib);border-top:1px dashed var(--contrib);height:0"></i>Net contributions</span><span><i class="swatch" style="background:var(--accent)"></i>Strategy</span><span><i class="swatch" style="background:var(--bench)"></i>Benchmark</span></div>
    <div class="chart-wrap"><svg id="chart" class="chart" viewBox="0 0 640 240" preserveAspectRatio="none" role="img" aria-label="Contributions, strategy and benchmark"></svg><div class="tooltip" id="chart-tip"></div></div>
    <h3>Underwater drawdown</h3>
    <div class="legend"><span><i class="swatch" style="background:var(--accent)"></i>Strategy</span><span><i class="swatch" style="background:var(--bench)"></i>Benchmark</span></div>
    <div class="chart-wrap"><svg id="drawdown-chart" class="chart" viewBox="0 0 640 240" preserveAspectRatio="none" role="img" aria-label="Drawdown from peak"></svg><div class="tooltip" id="drawdown-tip"></div></div>
    <div id="compare"></div>
  </section>
</main>
<script>
const gbp = n => n==null || n==="" ? "—" : Number(n).toLocaleString("en-GB",{style:"currency",currency:"GBP"});
const pct = n => n==null || n==="" ? "—" : (Number(n)*100).toFixed(2) + "%";
const when = n => !n ? "—" : String(n).replace("T"," ").replace(/\\.\\d+/, "").replace("+00:00"," UTC");
let sampleMode = false;
function qs(){ return sampleMode ? "sample=1" : ""; }
function withSample(path){
  if(!sampleMode) return path;
  return path + (path.includes("?") ? "&" : "?") + "sample=1";
}
function table(headers, rows){
  return "<div class=scroll><table><thead><tr>"+headers.map(h=>"<th>"+h+"</th>").join("")+"</tr></thead><tbody>"+
    (rows.length? rows.map(r=>"<tr>"+r.map(c=>"<td>"+c+"</td>").join("")+"</tr>").join("") :
     "<tr><td colspan="+headers.length+">None yet.</td></tr>")+"</tbody></table></div>";
}
function setSample(on){
  sampleMode = !!on;
  document.getElementById("sample-banner").classList.toggle("on", sampleMode);
  document.getElementById("sample-cta").style.display = sampleMode ? "none" : "flex";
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
  const contrib = series.map(p=>Number(p.contributions||0));
  const nav = series.map(p=>Number(p.nav||0));
  const bench = series.map(p=>Number(p.benchmark_nav||p.nav||0));
  const min = Math.min(...nav,...contrib,...bench,0), max = Math.max(...nav,...contrib,...bench,1);
  const x = i => 36 + i*(568/Math.max(series.length-1,1));
  const y = v => 210 - ((v-min)/(max-min||1))*180;
  const poly = (vals,color,dash) => "<polyline fill='none' stroke='"+color+"' stroke-width='2'"+(dash?" stroke-dasharray='5 4'":"")+" points='"+vals.map((v,i)=>x(i)+","+y(v)).join(" ")+"'/>";
  const points = series.map((p,i)=>({x:x(i), tip:"<strong>"+p.date+"</strong><br>Contributions "+gbp(p.contributions)+"<br>Strategy "+gbp(p.nav)+"<br>Benchmark "+gbp(p.benchmark_nav)+"<br>Delta "+gbp(Number(p.nav)-Number(p.benchmark_nav||0))}));
  const paint = (pt, idx, cross) => {
    svg.innerHTML = poly(contrib, getComputedStyle(document.documentElement).getPropertyValue("--contrib").trim()||"#8a8175", true)
      + poly(nav, getComputedStyle(document.documentElement).getPropertyValue("--accent").trim()||"#1d4e89")
      + poly(bench, getComputedStyle(document.documentElement).getPropertyValue("--bench").trim()||"#8a5a12")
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
      + poly(dd, getComputedStyle(document.documentElement).getPropertyValue("--accent").trim()||"#1d4e89")
      + poly(bdd, getComputedStyle(document.documentElement).getPropertyValue("--bench").trim()||"#8a5a12")
      + "<rect x='"+(x(worstI)-3)+"' y='"+(y(worst)-3)+"' width='6' height='6' fill='"+ (getComputedStyle(document.documentElement).getPropertyValue("--bad").trim()||"#9b2c2c") +"'/>"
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
async function load(){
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
  document.getElementById("cards").innerHTML = [
    ["Net external flows", gbp(overview.net_external)],
    ["Posted cash flows", overview.cash_flows],
    ["Missing FX", overview.missing_fx],
    ["Accounts", overview.accounts.length]
  ].map(([k,v])=>"<div class=card><span class=muted>"+k+"</span><strong>"+v+"</strong></div>").join("");
  document.getElementById("savings-pills").innerHTML = [
    ["Net inflow", gbp(savings.net_inflow||overview.net_external)],
    ["Savings rate", savings.savings_rate==null?"—":pct(savings.savings_rate)],
    ["Deposits", gbp(savings.deposits)],
    ["Withdrawals", gbp(savings.withdrawals)]
  ].map(([k,v])=>"<span class=pill>"+k+": <strong>"+v+"</strong></span>").join("");
  document.getElementById("accounts").innerHTML = table(
    ["Provider","Label","Observed","Ccy","Total","Cash","Investments","Positions"],
    overview.accounts.map(a=>[a.provider,a.label,when(a.observed_at),a.currency||"—",a.total||"—",a.cash||"—",a.investments||"—",a.positions??"—"]));
  document.getElementById("health").innerHTML = table(
    ["Provider","Label","Status","Last success","Last error","Events"],
    providers.providers.map(p=>[p.provider,p.label,"<span class="+p.status+">"+p.status+"</span>",
      when(p.last_success_at), p.last_error||"—", p.events]));
  document.getElementById("flows-table").innerHTML = table(
    ["When","Provider","Type","Native","GBP","Description"],
    flows.cash_flows.slice(-80).reverse().map(f=>[when(f.occurred_at),f.provider+"/"+f.label,f.flow_type,
      f.amount+" "+f.currency, f.amount_base||"—", f.description||f.kind]));
  const months = Object.entries(overview.monthly||{});
  document.getElementById("monthly").innerHTML = table(
    ["Month","Deposit","Withdrawal","Dividend","Interest","Fee","Spending","Transfer"],
    months.map(([m,v])=>[m,v.deposit||"0",v.withdrawal||"0",v.dividend||"0",v.interest||"0",v.fee||"0",v.spending||"0",v.transfer||"0"]));
  barChart(document.getElementById("cashflow-chart"), document.getElementById("cashflow-tip"), monthFlows(overview.monthly));
}
async function runBacktest(ev){
  if(ev) ev.preventDefault();
  const form = document.getElementById("scenario");
  const data = new FormData(form);
  const q = new URLSearchParams(data);
  if(sampleMode) q.set("sample","1");
  const status = document.getElementById("backtest-status");
  status.textContent = "Running…";
  const res = await fetch("/api/backtest?"+q.toString());
  const body = await res.json();
  if(!res.ok){status.innerHTML = "<span class=err>"+(body.error||"Backtest failed")+"</span>";return;}
  status.textContent = (body.sample?"Sample data · ":"")+"As of "+body.as_of+" using "+body.currency+" prices.";
  const m = body.strategy.metrics;
  document.getElementById("metrics").innerHTML = [
    ["Terminal value", gbp(m.terminal_value)],
    ["Net contributions", gbp(m.net_contributions)],
    ["XIRR", pct(m.xirr)], ["TWR", pct(m.twr)],
    ["Max drawdown", pct(m.max_drawdown)]
  ].map(([k,v])=>"<div class=card><span class=muted>"+k+"</span><strong>"+v+"</strong></div>").join("");
  document.getElementById("compare").innerHTML = table(
    ["Book","Terminal","XIRR","TWR"],
    [["Strategy", gbp(body.comparison.strategy_terminal), pct(body.comparison.strategy_xirr), pct(body.comparison.strategy_twr)],
     ["Benchmark", gbp(body.comparison.benchmark_terminal), pct(body.comparison.benchmark_xirr), pct(body.comparison.benchmark_twr)],
     ["Difference", gbp(body.comparison.difference), "—", "—"]]);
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
  await runBacktest();
};
document.getElementById("exit-sample").onclick = async ()=>{
  setSample(false);
  document.getElementById("metrics").innerHTML = "";
  document.getElementById("compare").innerHTML = "";
  document.getElementById("chart").innerHTML = "";
  document.getElementById("drawdown-chart").innerHTML = "";
  await load();
};
async function sendCsv(dry){
  const file = document.getElementById("csv-file").files[0];
  const status = document.getElementById("csv-status");
  if(!file){ status.className="status-line err"; status.textContent="Choose a CSV file first."; return; }
  const body = new FormData();
  body.append("provider", document.getElementById("csv-provider").value);
  body.append("file", file);
  if(dry) body.append("dry_run","1");
  status.className="status-line muted"; status.textContent = dry?"Previewing…":"Importing…";
  const res = await fetch("/api/import/csv"+(dry?"?dry_run=1":""), {method:"POST", body});
  const data = await res.json().catch(()=>({error:"Import failed"}));
  if(!res.ok){ status.className="status-line err"; status.textContent=data.error||"Import failed"; return; }
  status.className="status-line ok";
  status.textContent = (data.dry_run?"Preview: ":"Imported: ")+data.rows+" rows from "+data.start+" to "+data.end
    +(data.dry_run?"":" · inserted "+data.inserted+", already present "+data.skipped);
  document.getElementById("csv-preview-box").innerHTML = table(
    ["Kind","When","Amount","Ccy","Description"],
    (data.sample||[]).map(r=>[r.kind, when(r.occurred_at), r.amount, r.currency, r.description||"—"]));
  if(!data.dry_run) load().catch(()=>{});
}
document.getElementById("csv-preview").onclick = ()=>sendCsv(true);
document.getElementById("csv-form").addEventListener("submit", ev=>{ ev.preventDefault(); sendCsv(false); });
load().catch(err=>{document.getElementById("cards").innerHTML="<p class=err>Ledger unavailable.</p>";});
loadConnections().catch(()=>{document.getElementById("connections-grid").innerHTML="<p class=err>Connections unavailable.</p>";});

function sourceLabel(source){
  if(source==="env") return "Configured via environment";
  if(source==="saved") return "Saved on this host";
  if(source==="mixed") return "Environment overrides saved values";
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
  el.className = "status-line "+(ok===true?"ok":ok===false?"err":"muted");
  el.textContent = text || "";
}
function esc(value){
  return String(value||"").replace(/[&<>"']/g, c=>({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;"}[c]||"&quot;"));
}
function fieldInput(name, label, type, placeholder, value){
  return "<label>"+label+"<input name='"+name+"' type='"+type+"' autocomplete='off' spellcheck='false' placeholder='"+esc(placeholder)+"' value='"+esc(value)+"'></label>";
}
function cardShell(id, title, badge, steps, formHtml, extra){
  return "<article class='card conn-card' id='card-"+id+"'><h3>"+title+(badge?"<span class=badge>"+badge+"</span>":"")+"</h3>"+
    "<ol class=steps>"+steps.map(s=>"<li>"+s+"</li>").join("")+"</ol>"+formHtml+(extra||"")+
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
      "<button type=submit>Save ISA credentials</button></form>"),
    cardShell("invest","Trading 212 Invest", sourceLabel(invest.source), t212steps,
      "<form data-save='invest'>"+fieldInput("api_key","API key","password", hintText(invest.api_key))+
      fieldInput("secret_key","API secret","password", hintText(invest.secret_key))+
      "<button type=submit>Save Invest credentials</button></form>"),
    cardShell("ibkr","IBKR Flex", sourceLabel(ibkr.source),
      ["Open IBKR Client Portal.","Go to Performance & Reports → Flex Queries.","Create an Activity Flex Query with Cash Transactions, Trades and Open Positions.","Enable Flex Web Service and paste the token plus query ID."],
      "<form data-save='ibkr'>"+fieldInput("flex_token","Flex token","password", hintText(ibkr.flex_token))+
      fieldInput("flex_query_id","Flex query ID","text", hintText(ibkr.flex_query_id), ibkr.flex_query_id.value||"")+
      fieldInput("account_id","Account ID (optional)","text", "", ibkr.account_id.value||"")+
      "<button type=submit>Save IBKR credentials</button></form>"),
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
      "<button type=submit class=secondary>Save account</button></form>")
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
document.getElementById("connections-grid").addEventListener("submit", async ev=>{
  const form = ev.target.closest("form");
  if(!form) return;
  ev.preventDefault();
  const provider = form.getAttribute("data-save");
  const payload = Object.fromEntries(new FormData(form).entries());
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
    if(act==="sync") load().catch(()=>{});
  }catch(err){ setStatus("status-"+provider, err.message, false); }
});
</script>
</body></html>
"""
