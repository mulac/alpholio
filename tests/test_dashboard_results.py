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
