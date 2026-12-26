import gzip
import json
import tempfile
import threading
import unittest
import warnings
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from alpholio.config import Settings
from alpholio.connections import save_provider
from alpholio.server import Status, handler_for
from alpholio.sync import prepare_storage


class Wave4HttpTests(unittest.TestCase):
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

    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    def request(self, method, path, body=None, origin=False, extra=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=8)
        headers = dict(extra or {})
        if origin:
            headers["Origin"] = self.origin()
        payload = None
        if body is not None:
            payload = json.dumps(body).encode() if not isinstance(body, (bytes, bytearray)) else body
            headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        headers_out = {key.lower(): value for key, value in response.getheaders()}
        status = response.status
        conn.close()
        return status, raw, headers_out

    def test_gzip_compresses_large_payloads_and_sets_vary(self):
        status, raw, headers = self.request("GET", "/", extra={"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-encoding"), "gzip")
        self.assertEqual(headers.get("vary"), "Accept-Encoding")
        page = gzip.decompress(raw).decode()
        self.assertIn("Compare Strategies", page)
        self.assertGreaterEqual(len(page.encode()), 512)
        status, raw, headers = self.request("GET", "/api/overview?sample=1",
                                            extra={"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-encoding"), "gzip")
        overview = json.loads(gzip.decompress(raw))
        self.assertTrue(overview["sample"])

    def test_gzip_skips_small_health_and_mcp(self):
        for path in ("/healthz", "/readyz"):
            status, raw, headers = self.request("GET", path, extra={"Accept-Encoding": "gzip"})
            self.assertEqual(status, 200)
            self.assertEqual(raw, b"ok\n")
            self.assertNotIn("content-encoding", headers)
        status, raw, headers = self.request(
            "POST", "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "portfolio_overview", "arguments": {"sample": True}}},
            extra={"Accept-Encoding": "gzip", "Accept": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertNotIn("content-encoding", headers)
        body = json.loads(raw)
        self.assertFalse(body["result"]["isError"])

    def test_manifest_favicon_and_svg_icon(self):
        status, raw, headers = self.request("GET", "/manifest.webmanifest")
        self.assertEqual(status, 200)
        self.assertIn("application/manifest+json", headers.get("content-type", ""))
        manifest = json.loads(raw)
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["name"], "Alpholio")
        self.assertTrue(manifest["icons"])
        status, raw, headers = self.request("GET", "/favicon.ico")
        self.assertEqual(status, 200)
        self.assertIn("image/x-icon", headers.get("content-type", ""))
        self.assertGreater(len(raw), 16)
        self.assertEqual(raw[:4], b"\x00\x00\x01\x00")
        status, raw, headers = self.request("GET", "/icon.svg")
        self.assertEqual(status, 200)
        self.assertIn("image/svg+xml", headers.get("content-type", ""))
        self.assertIn(b"<svg", raw)
        status, raw, _ = self.request("GET", "/")
        page = raw.decode()
        self.assertIn('rel="manifest"', page)
        self.assertIn("/favicon.ico", page)
        self.assertIn("Sync all", page)
        self.assertIn("/static/dashboard.", page)
        css_href = page.split('rel="stylesheet" href="', 1)[1].split('"', 1)[0]
        self.assertTrue(css_href.startswith("/static/dashboard.") and css_href.endswith(".css"))
        status, raw, headers = self.request("GET", css_href)
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers.get("content-type", ""))
        self.assertIn("max-age=31536000", headers.get("cache-control", ""))
        self.assertTrue(headers.get("etag"))
        css = raw.decode()
        self.assertIn("@media (max-width: 640px)", css)
        self.assertIn("stack-cards", css)
        status, raw, headers = self.request("GET", css_href, extra={"If-None-Match": headers["etag"]})
        self.assertEqual(status, 304)

    def test_isa_and_planning_endpoints_support_sample(self):
        status, raw, _ = self.request("GET", "/api/isa?sample=1")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertTrue(body["sample"])
        self.assertEqual(body["isa"]["allowance"], "20000")
        self.assertIn("days_left", body["isa"])
        self.assertIn("avg_3m", body["pace"])
        status, raw, _ = self.request("GET", "/api/planning?sample=1")
        self.assertEqual(status, 200)
        planning = json.loads(raw)
        self.assertIn("projection", planning)
        status, raw, _ = self.request("GET", "/api/projection?start=10000&monthly=400&rate=0.06&target=500000")
        self.assertEqual(status, 200)
        projection = json.loads(raw)
        self.assertIsNotNone(projection["years"])
        self.assertTrue(projection["curve"])

    def test_sync_all_requires_origin_and_summarises(self):
        status, raw, _ = self.request("POST", "/api/connections/sync-all", {})
        self.assertEqual(status, 403)
        save_provider(self.settings, "isa", dict(api_key="isa-key-ABCD", secret_key="isa-secret-WXYZ"))
        save_provider(self.settings, "invest", dict(api_key="invest-key-1234", secret_key="invest-secret-5678"))

        def fake_sync(settings, provider, transports=None):
            if provider == "invest":
                from alpholio.connections import ConnectionError
                raise ConnectionError("Save credentials for this provider first")
            return dict(ok=True, message="Connected — 3 transactions synced", events=3)

        with patch("alpholio.connection_actions.sync_provider", side_effect=fake_sync):
            status, raw, _ = self.request("POST", "/api/connections/sync-all", {}, origin=True)
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["synced"], 1)
        self.assertEqual(body["failed"], 1)
        self.assertIn("Synced 1/2 providers", body["summary"])
        dumped = raw.decode()
        self.assertNotIn("isa-secret", dumped)
        self.assertNotIn("invest-secret", dumped)

    def test_dashboard_import_has_no_syntax_warning(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error", SyntaxWarning)
            import importlib
            import alpholio.dashboard as dashboard
            importlib.reload(dashboard)
        self.assertIn("Alpholio", dashboard.PAGE)
