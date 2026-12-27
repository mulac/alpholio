import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from alpholio.config import Settings
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage

INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {},
               "clientInfo": {"name": "test", "version": "1"}},
}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


class McpHttpTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")
        prepare_storage(self.settings)
        self.status = Status(self.settings)
        from http.server import ThreadingHTTPServer
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.status))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def post(self, path, payload):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        body = json.dumps(payload).encode()
        conn.request("POST", path, body=body, headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        })
        response = conn.getresponse()
        raw = response.read()
        headers = {key.lower(): value for key, value in response.getheaders()}
        status = response.status
        conn.close()
        return status, raw, headers

    def assert_no_redirect(self, status, headers):
        self.assertEqual(status, 200)
        self.assertNotIn("location", headers)
        self.assertFalse(300 <= status < 400)

    def test_cli_http_export_and_mcp_replay_identical_dated_evidence(self):
        import subprocess
        import sys
        from contextlib import closing
        from alpholio.database import connect
        from alpholio.manual import add_cashflow

        quotes = self.root / "prices.csv"
        quotes.write_text("date,symbol,currency,close,kind\n"
                          "2025-01-03,VWRL,GBP,100,total_return\n"
                          "2025-01-06,VWRL,GBP,110,total_return\n"
                          "2025-01-07,VWRL,GBP,500,total_return\n")
        self.settings.price_series = quotes
        with closing(connect(self.settings.db)) as db:
            for day, amount in (("2025-01-03", 101), ("2025-01-07", 500)):
                add_cashflow(db, dict(account="main", date=day, amount=amount, kind="deposit"))
        before = self.settings.db.read_bytes()
        cli = json.loads(subprocess.check_output(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "main.py"),
             "backtest", "--as-of", "2025-01-06", "--cost-bps", "100"],
            cwd=self.root, env={"DB":str(self.settings.db), "PRICE_SERIES":str(quotes),
                                "ALPHOLIO_OFFLINE":"1"},
        ))
        self.assertEqual(cli["strategy"]["metrics"]["terminal_value"], "110")
        status, raw, _ = self.post("/mcp", {
            "jsonrpc":"2.0", "id":1, "method":"tools/call",
            "params":{"name":"run_backtest","arguments":{"as_of":"2025-01-06","cost_bps":100}},
        })
        self.assertEqual(status, 200)
        reports = [json.loads(raw)["result"]["structuredContent"]]
        for path in ("/api/backtest", "/api/export/backtest.json"):
            with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
                conn.request("GET", path+"?as_of=2025-01-06&cost_bps=100")
                reports.append(json.loads(conn.getresponse().read()))
        for report in reports:
            self.assertEqual({key:report[key] for key in cli}, cli)
        self.assertEqual(before, self.settings.db.read_bytes())

    def test_both_paths_initialize_list_and_call_without_redirects(self):
        for path in ("/mcp", "/mcp/"):
            status, raw, headers = self.post(path, INIT)
            self.assert_no_redirect(status, headers)
            body = json.loads(raw)
            self.assertEqual(body["result"]["serverInfo"]["name"], "alpholio")
            self.assertIn("tools", body["result"]["capabilities"])

            status, raw, headers = self.post(path, LIST)
            self.assert_no_redirect(status, headers)
            tools = {item["name"] for item in json.loads(raw)["result"]["tools"]}
            self.assertEqual(tools, {"portfolio_overview", "list_cashflows",
                                     "run_backtest", "provider_status",
                                     "compare_strategies", "planning_summary",
                                     "project_wealth", "get_positions"})

            status, raw, headers = self.post(path, {
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "portfolio_overview", "arguments": {"sample": True}},
            })
            self.assert_no_redirect(status, headers)
            result = json.loads(raw)["result"]
            self.assertFalse(result["isError"])
            overview = result["structuredContent"]
            self.assertTrue(overview["sample"])
            self.assertGreater(overview["cash_flows"], 0)
            dumped = raw.decode().lower()
            for secret in ("token", "secret", "password", "authorization"):
                self.assertNotIn(secret, dumped)

            status, raw, headers = self.post(path, {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "list_cashflows",
                           "arguments": {"sample": True, "flow_type": "deposit", "limit": 5}},
            })
            self.assert_no_redirect(status, headers)
            flows = json.loads(raw)["result"]["structuredContent"]["cash_flows"]
            self.assertTrue(flows)
            self.assertTrue(all(row["flow_type"] == "deposit" for row in flows))
            self.assertLessEqual(len(flows), 5)

            status, raw, headers = self.post(path, {
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "run_backtest",
                           "arguments": {"sample": True, "weights": "VWRL:1", "benchmark": "VWRL"}},
            })
            self.assert_no_redirect(status, headers)
            backtest = json.loads(raw)["result"]["structuredContent"]
            self.assertIn("summary", backtest)
            self.assertIsNotNone(backtest["summary"]["xirr"])

            status, raw, headers = self.post(path, {
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "compare_strategies", "arguments": {"sample": True}},
            })
            self.assert_no_redirect(status, headers)
            compared = json.loads(raw)["result"]["structuredContent"]
            self.assertEqual(len(compared["strategies"]), 5)
            self.assertIn("best_xirr", compared["ranking"])
            self.assertTrue(compared["overlay"])

            status, raw, headers = self.post(path, {
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "provider_status", "arguments": {"sample": True}},
            })
            self.assert_no_redirect(status, headers)
            providers = json.loads(raw)["result"]["structuredContent"]["providers"]
            self.assertTrue(providers)
            self.assertTrue(all("external_id" not in row for row in providers))

    def test_write_tools_are_absent(self):
        status, raw, headers = self.post("/mcp", LIST)
        names = [item["name"] for item in json.loads(raw)["result"]["tools"]]
        for banned in ("save_credentials", "sync", "import_csv", "disconnect"):
            self.assertNotIn(banned, names)
        status, raw, headers = self.post("/mcp/", {
            "jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"name": "import_csv", "arguments": {}},
        })
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["result"]["isError"])
