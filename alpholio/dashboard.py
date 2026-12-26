"""Self-contained dashboard markup for the read-only serve UI."""

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Alpholio</title>
<style>
:root{--bg:#f4f1ea;--ink:#1c1915;--muted:#5c564c;--line:#d7d0c4;--card:#fffdf8;--ok:#1f7a4d;--bad:#9b2c2c;--accent:#1d4e89}
*{box-sizing:border-box} body{margin:0;font:16px/1.45 "Iowan Old Style",Georgia,serif;background:var(--bg);color:var(--ink)}
header,main{max-width:72rem;margin:0 auto;padding:1rem}
header{display:flex;justify-content:space-between;gap:1rem;align-items:end;border-bottom:1px solid var(--line);flex-wrap:wrap}
h1{margin:0;font-size:1.8rem} h2{margin:1.4rem 0 .6rem;font-size:1.15rem} h3{margin:.2rem 0 .5rem;font-size:1.05rem}
.muted{color:var(--muted)} nav{display:flex;gap:.5rem;flex-wrap:wrap}
nav a{color:var(--accent);text-decoration:none;padding:.45rem .6rem;border:1px solid var(--line);background:var(--card);min-height:2.5rem}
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
input,select,button,textarea{font:inherit;padding:.55rem .65rem;border:1px solid var(--line);background:#fff;min-height:2.75rem}
button{background:var(--accent);color:#fff;border-color:var(--accent);cursor:pointer}
button.secondary{background:var(--card);color:var(--ink);border-color:var(--line)}
button.danger{background:var(--bad);border-color:var(--bad)}
a.connect-link{display:flex;align-items:center;justify-content:center;flex:1 1 8rem;min-height:2.75rem;background:var(--accent);color:#fff;text-decoration:none;padding:.55rem .65rem}
svg{width:100%;height:220px;background:var(--card);border:1px solid var(--line)}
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
@media (max-width:40rem){header,main{padding:.85rem} table{min-width:28rem} nav a{flex:1 1 auto;text-align:center}}
</style></head><body>
<header>
  <div><h1>Alpholio</h1><p class="muted">Read-only cash-flow ledger and backtests. Amounts stay on this host.</p></div>
  <nav>
    <a href="#overview">Overview</a><a href="#connections">Connections</a><a href="#providers">Providers</a>
    <a href="#flows">Cash flows</a><a href="#backtest">Backtest</a>
  </nav>
</header>
<main>
  <section id="overview"><h2>Overview</h2><div id="cards" class="grid"></div>
    <h2>Accounts</h2><div id="accounts"></div></section>
  <section id="connections"><h2>Connections</h2>
    <p class="muted">Save provider credentials on this host. Existing environment or Kubernetes secrets still win and show as configured via environment. Secrets are never shown again after saving.</p>
    <div id="connections-grid" class="conn-grid"></div>
  </section>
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
    <div id="backtest-status" class="muted">Requires GBP total-return prices. Only broker deposits and withdrawals fund scenarios.</div>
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
  for (const id of ["metrics", "compare", "chart"]) document.getElementById(id).replaceChildren();
  status.textContent = "Running…";
  const res = await fetch("/api/backtest?"+q.toString());
  const body = await res.json();
  if(!res.ok){status.textContent = body.error || "Backtest failed";return;}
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
