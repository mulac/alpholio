"""Self-contained dashboard markup for the read-only serve UI."""

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Alpholio</title>
<style>
:root{--bg:#f4f1ea;--ink:#1c1915;--muted:#5c564c;--line:#d7d0c4;--card:#fffdf8;--ok:#1f7a4d;--bad:#9b2c2c;--accent:#1d4e89}
*{box-sizing:border-box} body{margin:0;font:16px/1.45 "Iowan Old Style",Georgia,serif;background:var(--bg);color:var(--ink)}
header,main{max-width:72rem;margin:0 auto;padding:1.25rem}
header{display:flex;justify-content:space-between;gap:1rem;align-items:end;border-bottom:1px solid var(--line)}
h1{margin:0;font-size:1.8rem} h2{margin:1.4rem 0 .6rem;font-size:1.15rem}
.muted{color:var(--muted)} nav{display:flex;gap:.5rem;flex-wrap:wrap}
nav a{color:var(--accent);text-decoration:none;padding:.2rem .45rem;border:1px solid var(--line);background:var(--card)}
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
input,select,button{font:inherit;padding:.35rem .5rem;border:1px solid var(--line);background:#fff}
button{background:var(--accent);color:#fff;border-color:var(--accent);cursor:pointer}
svg{width:100%;height:220px;background:var(--card);border:1px solid var(--line)}
.err{color:var(--bad)}
</style></head><body>
<header>
  <div><h1>Alpholio</h1><p class="muted">Read-only cash-flow ledger and backtests. Amounts stay on this host.</p></div>
  <nav>
    <a href="#overview">Overview</a><a href="#providers">Providers</a>
    <a href="#flows">Cash flows</a><a href="#backtest">Backtest</a>
  </nav>
</header>
<main>
  <section id="overview"><h2>Overview</h2><div id="cards" class="grid"></div>
    <h2>Accounts</h2><div id="accounts"></div></section>
  <section id="providers"><h2>Provider sync health</h2><div id="health"></div></section>
  <section id="flows"><h2>Cash-flow timeline</h2><div id="flows-table"></div>
    <h2>Monthly breakdown</h2><div id="monthly"></div></section>
  <section id="backtest"><h2>Backtest scenario runner</h2>
    <form id="scenario">
      <label>Weights <input name="weights" value="VWRL:0.6,VUSA:0.4" size="24"></label>
      <label>Benchmark <input name="benchmark" value="VWRL" size="8"></label>
      <label>Rebalance
        <select name="rebalance"><option>on_flow</option><option>monthly</option><option>never</option></select>
      </label>
      <label>Cost bps <input name="cost_bps" type="number" value="0" min="0" max="9999"></label>
      <button type="submit">Run backtest</button>
    </form>
    <div id="backtest-status" class="muted">Uses offline fixture prices unless PRICE_SERIES is configured.</div>
    <div id="metrics" class="grid"></div>
    <svg id="chart" viewBox="0 0 640 220" role="img" aria-label="Net contributions versus market value"></svg>
    <div id="compare"></div>
  </section>
</main>
<script>
const gbp = n => n==null || n==="" ? "—" : Number(n).toLocaleString("en-GB",{style:"currency",currency:"GBP"});
const pct = n => n==null || n==="" ? "—" : (Number(n)*100).toFixed(2) + "%";
const when = n => !n ? "—" : String(n).replace("T"," ").replace(/\.\d+/, "").replace("+00:00"," UTC");
function table(headers, rows){
  return "<div class=scroll><table><thead><tr>"+headers.map(h=>"<th>"+h+"</th>").join("")+"</tr></thead><tbody>"+
    (rows.length? rows.map(r=>"<tr>"+r.map(c=>"<td>"+c+"</td>").join("")+"</tr>").join("") :
     "<tr><td colspan="+headers.length+">None yet.</td></tr>")+"</tbody></table></div>";
}
async function load(){
  const [overview, providers, flows] = await Promise.all([
    fetch("/api/overview").then(r=>r.json()),
    fetch("/api/providers").then(r=>r.json()),
    fetch("/api/cashflows").then(r=>r.json())
  ]);
  document.getElementById("cards").innerHTML = [
    ["Net external flows", gbp(overview.net_external)],
    ["Posted cash flows", overview.cash_flows],
    ["Missing FX", overview.missing_fx],
    ["Accounts", overview.accounts.length]
  ].map(([k,v])=>"<div class=card><span class=muted>"+k+"</span><strong>"+v+"</strong></div>").join("");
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
}
function draw(series){
  const svg = document.getElementById("chart");
  if(!series.length){svg.innerHTML="";return;}
  const nav = series.map(p=>Number(p.nav)), contrib = series.map(p=>Number(p.contributions));
  const min = Math.min(...nav,...contrib,0), max = Math.max(...nav,...contrib,1);
  const x = i => 20 + i*(600/Math.max(series.length-1,1));
  const y = v => 200 - ((v-min)/(max-min||1))*180;
  const line = (vals,color) => "<polyline fill=none stroke='"+color+"' stroke-width=2 points='"+
    vals.map((v,i)=>x(i)+","+y(v)).join(" ")+"'/>";
  svg.innerHTML = line(contrib,"#8a8175")+line(nav,"#1d4e89");
}
async function runBacktest(ev){
  ev.preventDefault();
  const data = new FormData(ev.target);
  const q = new URLSearchParams(data);
  const status = document.getElementById("backtest-status");
  status.textContent = "Running…";
  const res = await fetch("/api/backtest?"+q.toString());
  const body = await res.json();
  if(!res.ok){status.innerHTML = "<span class=err>"+(body.error||"Backtest failed")+"</span>";return;}
  status.textContent = "As of "+body.as_of+" using "+body.currency+" prices.";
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
  draw(body.series||[]);
}
document.getElementById("scenario").addEventListener("submit", runBacktest);
load().catch(err=>{document.getElementById("cards").innerHTML="<p class=err>Ledger unavailable.</p>";});
</script>
</body></html>
"""
