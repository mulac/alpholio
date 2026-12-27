"""Use the JavaScript runtime on CI when available. No browser packages required."""

import shutil
import subprocess
import unittest

from alpholio.dashboard import JS


@unittest.skipUnless(shutil.which("node"), "JavaScript runtime unavailable")
class DashboardResultsTests(unittest.TestCase):
    def test_stale_response_cannot_restore_invalidated_values(self):
        subprocess.run(["node", "--check"], input=JS, text=True, check=True)
        handlers = JS[JS.index("const reportWarnings") : JS.index("function cssVar")]
        handlers += JS[JS.index("const revisions") : JS.index("async function load()")]
        scenario = """
const assert = require("node:assert/strict");
const elements = {};
const document = {getElementById(id){
  return elements[id] ??= {textContent:"old", style:{}, classList:{toggle(){}},
    removeAttribute(key){delete this[key]}, onpointermove(){}, href:"old"};
}};
let release;
let api = () => new Promise(resolve => { release = resolve; });
const setStatus = (id,text) => {document.getElementById(id).textContent = text};
(async () => {
  const first = resetReport("backtest");
  const slow = readReport("backtest", first, "backtest-status", "/old");
  showAsOfWarning("compare", {warnings:["Review coverage"]});
  const next = resetReport("backtest");
  assert.equal(elements["asof-banner"].textContent, "Review coverage");
  api = async () => {throw new Error("Missing quotes")};
  assert.equal(await readReport("backtest", next, "backtest-status", "/new"), null);
  release({sample:true, terminal:100});
  assert.equal(await slow, null);
  assert.equal(elements["backtest-status"].textContent, "Missing quotes");
  assert.equal(elements["export-json"].href, undefined);
  assert.equal(elements.chart.onpointermove, null);
  assert.equal(elements.metrics.textContent, "");
  resetReport("compare");
  assert.equal(elements["yearly-table"].textContent, "");
  assert.equal(elements["yearly-risk-table"].textContent, "");
  assert.equal(elements["asof-banner"].textContent, "");
})().catch(err=>{ console.error(err); process.exitCode = 1; });
"""
        subprocess.run(["node"], input=handlers + scenario, text=True, check=True)

    def test_comparison_presets_and_yearly_use_the_same_request(self):
        handlers = JS[JS.index("function comparisonStrategy"):JS.index("function renderRiskMetrics")]
        scenario = """
const assert = require("node:assert/strict");
const elements = {};
const editor = {dataset:{name:"Global"}, defaultValue:"VWRP:1", value:"VWRP:1",
                parentElement:{firstChild:{}}};
const document = {
  getElementById(id){ return elements[id] ??= {style:{}, reportValidity:()=>true}; },
  querySelector(){ return editor; },
  querySelectorAll(selector){ return selector==="#strategy-editors input" ? [editor] : []; }
};
const moreBenchmarks=false, sampleMode=true, realTerms=true, accountFilter={account:"isa"};
const revisions={compare:1}, resetReport=()=>1, setCompareBusy=()=>{}, withSample=x=>x;
const showAsOfWarning=()=>{}, compareColors=()=>[], compareChart=()=>{}, table=()=>"", cards=()=>"";
const requests=[];
async function readReport(name, rev, id, path, options){
  requests.push(JSON.parse(options.body));
  return requests.length===1 ? {ranking:{}, strategies:[]} : null;
}
(async ()=>{
  assert.equal(comparisonRequest().strategies[0].name, "Global");
  applyComparisonPreset({dataset:{weights:"VUSA:1", rebalance:"monthly", cost:"25"}});
  await runCompare();
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[0], requests[1]);
  assert.equal(requests[0].rebalance, "monthly");
  assert.equal(requests[0].cost_bps, 25);
  assert.deepEqual(requests[0].strategies[0], {name:"Custom 1 · VUSA:1", weights:"VUSA:1"});
  assert.equal(editor.parentElement.firstChild.textContent.trim(), "Custom 1");
  editor.value = editor.defaultValue;
  assert.equal(comparisonRequest().strategies[0].name, "Global");
})().catch(err=>{ console.error(err); process.exitCode = 1; });
"""
        subprocess.run(["node"], input=handlers + scenario, text=True, check=True)
