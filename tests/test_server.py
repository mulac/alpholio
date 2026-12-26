import json
import os
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from alpholio.config import Settings
from alpholio.server import Status, ready, serve, snapshot
from alpholio.sync import ingest_configured, prepare_storage


class ServerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json",
                                 alpholio_host="127.0.0.1", alpholio_port=8080)

    def test_ready_creates_database(self):
        self.assertTrue(ready(self.settings))
        self.assertTrue(self.settings.db.is_file())
        self.assertEqual(snapshot(self.settings)["accounts"], [])

    def test_token_seed_copies_once_with_private_mode(self):
        seed = self.root / "seed.json"
        seed.write_text('{"refresh_token":"secret-token"}')
        seed.chmod(0o644)
        self.settings.monzo_token_seed = seed
        prepare_storage(self.settings)
        token = self.settings.monzo_token_file
        self.assertEqual(token.read_text(), seed.read_text())
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        token.write_text('{"refresh_token":"rotated"}')
        prepare_storage(self.settings)
        self.assertEqual(token.read_text(), '{"refresh_token":"rotated"}')

    def test_unknown_sync_account_rejected(self):
        self.settings.sync_accounts = "isa,bank"
        with self.assertRaises(ValueError):
            self.settings.accounts()

    def test_configured_sync_records_error_class_only(self):
        self.settings.sync_accounts = "isa"
        results = ingest_configured(self.settings)
        self.assertEqual(results, [dict(account="isa", ok=False, error="ValueError")])
        self.assertNotIn("secret", json.dumps(results))

    def test_health_and_status_endpoints(self):
        started = threading.Event()
        port = {}

        def run():
            from http.server import ThreadingHTTPServer
            from alpholio.server import Status, handler_for
            status = Status(self.settings)
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(status))
            port["value"] = server.server_address[1]
            started.set()
            server.timeout = 2
            for _ in range(14):
                server.handle_request()
            server.server_close()

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(started.wait(2))
        conn = HTTPConnection("127.0.0.1", port["value"], timeout=2)
        try:
            for path, expected in (("/healthz", b"ok\n"), ("/readyz", b"ok\n")):
                conn.request("GET", path)
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), expected)
            conn.request("GET", "/api/status")
            response = conn.getresponse()
            body = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertEqual(body["accounts"], [])
            conn.request("GET", "/")
            response = conn.getresponse()
            page = response.read().decode()
            self.assertEqual(response.status, 200)
            self.assertIn("Alpholio", page)
            self.assertIn("Preview with sample portfolio", page)
            self.assertIn("Import CSV", page)
            self.assertIn("100% VWRL", page)
            self.assertNotIn("SECRET", page)
            conn.request("GET", "/api/overview")
            overview = json.loads(conn.getresponse().read())
            self.assertEqual(overview["base_currency"], "GBP")
            conn.request("GET", "/api/providers")
            self.assertEqual(conn.getresponse().status, 200)
            conn.request("GET", "/api/cashflows")
            self.assertEqual(json.loads(conn.getresponse().read())["cash_flows"], [])
            conn.request("GET", "/api/backtest?weights=VWRL:1")
            failed = conn.getresponse()
            self.assertEqual(failed.status, 400)
            self.assertIn("error", json.loads(failed.read()))
            conn.request("GET", "/missing")
            self.assertEqual(conn.getresponse().status, 404)
        finally:
            conn.close()
            thread.join(3)

    def test_status_omits_source_payloads(self):
        prepare_storage(self.settings)
        data = snapshot(self.settings)
        dumped = json.dumps(data)
        self.assertNotIn("payload", dumped)
        self.assertEqual(data["configured"], [])

    def test_serve_once_exits(self):
        with patch.object(Status, "loop"):
            thread = threading.Thread(target=serve, args=(self.settings,), kwargs={"once": True})
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())


class SettingsEnvTests(unittest.TestCase):
    def test_container_environment_names(self):
        env = {
            "DB": "/data/alpholio.sqlite",
            "ALPHOLIO_HOST": "0.0.0.0",
            "ALPHOLIO_PORT": "8080",
            "SYNC_ACCOUNTS": "isa,invest",
            "SYNC_INTERVAL": "3600",
            "MONZO_TOKEN_FILE": "/data/monzo.json",
            "MONZO_TOKEN_SEED": "/secrets/monzo.json",
        }
        with patch.dict(os.environ, env, clear=False):
            settings = Settings(_env_file=None)
        self.assertEqual(settings.db, Path("/data/alpholio.sqlite"))
        self.assertEqual(settings.alpholio_host, "0.0.0.0")
        self.assertEqual(settings.accounts(), ("isa", "invest"))
        self.assertEqual(settings.sync_interval, 3600)
        self.assertEqual(settings.monzo_token_seed, Path("/secrets/monzo.json"))
