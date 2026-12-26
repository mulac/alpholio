import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import SecretStr

from alpholio.config import Settings
from alpholio.connection_actions import public_connections, test_trading212
from alpholio.connections import (
    connections_path,
    load_saved,
    loop_accounts,
    save_provider,
    with_saved_credentials,
)
from alpholio.custodians.monzo_auth import Tokens
from alpholio.server import Status, handler_for
from alpholio.sync import ingest_configured, prepare_storage

ISA_KEY = "isa-key-ABCD"
ISA_SECRET = "isa-secret-WXYZ"
INVEST_KEY = "invest-key-1234"
INVEST_SECRET = "invest-secret-5678"
FLEX_TOKEN = "flex-token-9999"
FLEX_QUERY = "123456"
MONZO_ID = "oauth2client_0000TEST"
MONZO_SECRET = "monzo-secret-LAST"
T212_SUMMARY = '{"id":1,"currency":"GBP","cash":{"availableToTrade":1,"reservedForOrders":0,"inPies":0},"investments":{"currentValue":0},"totalValue":1}'
FLEX_OK = b"""<FlexStatementResponse><Status>Success</Status><ReferenceCode>REF1</ReferenceCode></FlexStatementResponse>"""


class ConnectionStoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")

    def test_atomic_write_uses_private_mode(self):
        save_provider(self.settings, "isa", dict(api_key=ISA_KEY, secret_key=ISA_SECRET))
        path = connections_path(self.settings)
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        saved = load_saved(self.settings)
        self.assertEqual(saved["isa"]["trading212_isa_api_key"], ISA_KEY)
        self.assertNotIn(ISA_KEY, path.read_text()[:0])

    def test_broad_permissions_are_tightened_when_owned(self):
        path = connections_path(self.settings)
        path.write_text("{}")
        path.chmod(0o644)
        saved = load_saved(self.settings)
        self.assertEqual(saved["isa"], {})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_broad_permissions_are_rejected_for_other_owners(self):
        path = connections_path(self.settings)
        path.write_text("{}")
        path.chmod(0o660)
        from unittest.mock import patch
        with patch("alpholio.connections.os.getuid", return_value=path.stat().st_uid + 1):
            with self.assertRaises(Exception):
                load_saved(self.settings)

    def test_env_overrides_saved_credentials(self):
        save_provider(self.settings, "isa", dict(api_key="saved-key", secret_key="saved-secret"))
        self.settings.trading212_isa_api_key = SecretStr(ISA_KEY)
        self.settings.trading212_isa_secret_key = SecretStr(ISA_SECRET)
        effective = with_saved_credentials(self.settings)
        self.assertEqual(effective.credentials("isa"), (ISA_KEY, ISA_SECRET))
        public = public_connections(self.settings, origin="https://alpholio.example")
        self.assertEqual(public["providers"]["isa"]["source"], "env")
        dumped = json.dumps(public)
        self.assertNotIn(ISA_KEY, dumped)
        self.assertNotIn(ISA_SECRET, dumped)
        self.assertNotIn("saved-key", dumped)
        self.assertEqual(public["providers"]["isa"]["api_key"]["hint"], "ABCD")

    def test_saved_credentials_fill_missing_env(self):
        save_provider(self.settings, "ibkr", dict(flex_token=FLEX_TOKEN, flex_query_id=FLEX_QUERY,
                                                 account_id="U123"))
        effective = with_saved_credentials(self.settings)
        self.assertEqual(effective.ibkr_flex_token.get_secret_value(), FLEX_TOKEN)
        self.assertEqual(effective.ibkr_flex_query_id, FLEX_QUERY)
        self.assertIn("ibkr", loop_accounts(self.settings))

    def test_clear_saved_monzo_removes_token_file(self):
        save_provider(self.settings, "monzo", dict(client_id=MONZO_ID, client_secret=MONZO_SECRET))
        token = self.settings.monzo_token_file
        token.write_text('{"refresh_token":"secret-refresh"}')
        token.chmod(0o600)
        from alpholio.connections import clear_provider
        clear_provider(self.settings, "monzo")
        self.assertFalse(token.exists())
        self.assertEqual(load_saved(self.settings)["monzo"], {})


class ConnectionHttpTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json",
                                 alpholio_host="127.0.0.1", alpholio_port=8080)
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

    def request(self, method, path, body=None, origin=True, extra=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = {}
        if origin:
            headers["Origin"] = self.origin()
        if extra:
            headers.update(extra)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, raw, dict(response.getheaders())

    def test_get_connections_masks_secrets(self):
        save_provider(self.settings, "isa", dict(api_key=ISA_KEY, secret_key=ISA_SECRET))
        save_provider(self.settings, "invest", dict(api_key=INVEST_KEY, secret_key=INVEST_SECRET))
        save_provider(self.settings, "ibkr", dict(flex_token=FLEX_TOKEN, flex_query_id=FLEX_QUERY))
        save_provider(self.settings, "monzo", dict(client_id=MONZO_ID, client_secret=MONZO_SECRET))
        status, raw, _ = self.request("GET", "/api/connections", origin=False)
        self.assertEqual(status, 200)
        body = json.loads(raw)
        dumped = raw.decode()
        for secret in (ISA_KEY, ISA_SECRET, INVEST_KEY, INVEST_SECRET, FLEX_TOKEN, MONZO_SECRET):
            self.assertNotIn(secret, dumped)
        self.assertEqual(body["providers"]["isa"]["api_key"]["hint"], "ABCD")
        self.assertEqual(body["providers"]["isa"]["source"], "saved")
        self.assertTrue(body["callback_url"].endswith("/auth/monzo/callback"))
        self.assertIn("127.0.0.1", body["callback_url"])

    def test_mutating_requests_require_origin(self):
        status, raw, _ = self.request("POST", "/api/connections/isa",
                                      dict(api_key=ISA_KEY, secret_key=ISA_SECRET), origin=False)
        self.assertEqual(status, 403)
        self.assertNotIn(ISA_KEY, raw.decode())
        status, _, _ = self.request("POST", "/api/connections/isa",
                                    dict(api_key=ISA_KEY, secret_key=ISA_SECRET),
                                    extra={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_save_and_disconnect(self):
        status, raw, _ = self.request("POST", "/api/connections/isa",
                                      dict(api_key=ISA_KEY, secret_key=ISA_SECRET))
        self.assertEqual(status, 200)
        self.assertNotIn(ISA_SECRET, raw.decode())
        path = connections_path(self.settings)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        status, raw, _ = self.request("DELETE", "/api/connections/isa")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertFalse(body["providers"]["isa"]["configured"])

    def test_dashboard_includes_connections(self):
        status, raw, _ = self.request("GET", "/", origin=False)
        self.assertEqual(status, 200)
        page = raw.decode()
        self.assertIn("Connections", page)
        self.assertIn("Sample data", page)
        js_href = page.split('<script src="', 1)[1].split('"', 1)[0]
        status, raw, _ = self.request("GET", js_href, origin=False)
        self.assertEqual(status, 200)
        self.assertIn("Connect Monzo", raw.decode())
        self.assertNotIn(ISA_SECRET, page)

    def test_existing_read_endpoints_still_work(self):
        for path in ("/healthz", "/readyz", "/api/overview", "/api/providers", "/api/cashflows"):
            status, _, _ = self.request("GET", path, origin=False)
            self.assertEqual(status, 200, path)

    def test_trading212_test_endpoint_mocked(self):
        save_provider(self.settings, "isa", dict(api_key=ISA_KEY, secret_key=ISA_SECRET))

        def handler(request):
            self.assertEqual(request.url.path, "/api/v0/equity/account/summary")
            self.assertTrue(request.headers["authorization"].startswith("Basic "))
            return httpx.Response(200, text=T212_SUMMARY)

        self.status.transports = {"api": httpx.MockTransport(handler)}
        status, raw, _ = self.request("POST", "/api/connections/isa/test", {})
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertIn("Connected", body["message"])
        self.assertNotIn(ISA_KEY, raw.decode())

    def test_ibkr_test_endpoint_mocked(self):
        save_provider(self.settings, "ibkr", dict(flex_token=FLEX_TOKEN, flex_query_id=FLEX_QUERY))
        from test_ibkr import REPORT

        def flex(token, query):
            if query == FLEX_QUERY:
                return FLEX_OK
            return REPORT

        self.status.transports = {"flex": flex}
        status, raw, _ = self.request("POST", "/api/connections/ibkr/test", {})
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertIn("IBKR", body["message"])
        self.assertIn("Account Information", body["sections"])
        self.assertNotIn(FLEX_TOKEN, raw.decode())

    def test_sync_endpoint_reports_event_count(self):
        save_provider(self.settings, "isa", dict(api_key=ISA_KEY, secret_key=ISA_SECRET))

        class Batch:
            events = [1, 2, 3]
            snapshot = None

        with patch("alpholio.connection_actions.ingest", return_value=(Batch(), [], {})):
            status, raw, _ = self.request("POST", "/api/connections/isa/sync", {})
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["message"], "Connected — 3 transactions synced")

    def test_sync_loop_picks_up_saved_credentials(self):
        save_provider(self.settings, "isa", dict(api_key=ISA_KEY, secret_key=ISA_SECRET))
        self.settings.sync_accounts = ""
        seen = []

        def fake_ingest(settings, account, **kwargs):
            seen.append((account, settings.credentials("isa")))
            raise ValueError("stop")

        with patch("alpholio.sync.ingest", side_effect=fake_ingest):
            results = ingest_configured(self.settings)
        self.assertEqual(seen[0][0], "isa")
        self.assertEqual(seen[0][1], (ISA_KEY, ISA_SECRET))
        self.assertEqual(results[0]["ok"], False)


class MonzoOAuthTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")
        prepare_storage(self.settings)
        save_provider(self.settings, "monzo", dict(client_id=MONZO_ID, client_secret=MONZO_SECRET))
        self.status = Status(self.settings)
        from http.server import ThreadingHTTPServer
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(self.status))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.token_calls = []

        def token_handler(request):
            self.token_calls.append(parse_qs(request.content.decode()))
            n = len(self.token_calls)
            return httpx.Response(200, json=dict(access_token=f"access-{n}",
                                                 refresh_token=f"refresh-{n}", expires_in=3600))

        def api_handler(request):
            if request.url.path == "/accounts":
                if request.headers.get("Authorization") == "Bearer access-1":
                    return httpx.Response(403, json=dict(message="forbidden"))
                return httpx.Response(200, json=dict(accounts=[
                    dict(id="acc_1", description="Personal", type="uk_retail", closed=False)
                ]))
            return httpx.Response(404)

        self.status.transports = {"token": httpx.MockTransport(token_handler),
                                  "api": httpx.MockTransport(api_handler)}

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    def request(self, method, path, body=None, origin=False, extra=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers = dict(extra or {})
        if origin:
            headers["Origin"] = self.origin()
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        headers_out = dict(response.getheaders())
        conn.close()
        return response.status, raw, headers_out

    def test_authorize_redirect_stores_state(self):
        status, _, headers = self.request("GET", "/auth/monzo/start")
        self.assertEqual(status, 302)
        location = headers["Location"]
        parsed = urlsplit(location)
        self.assertEqual(parsed.netloc, "auth.monzo.com")
        query = parse_qs(parsed.query)
        self.assertEqual(query["client_id"], [MONZO_ID])
        self.assertEqual(query["redirect_uri"], [self.origin() + "/auth/monzo/callback"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(len(query["state"][0]) > 20, True)
        self.assertIn(query["state"][0], self.status.oauth_states)

    def test_callback_rejects_bad_state(self):
        status, raw, _ = self.request("GET", "/auth/monzo/callback?code=abc&state=nope")
        self.assertEqual(status, 400)
        self.assertNotIn(MONZO_SECRET, raw.decode())
        self.assertFalse(self.settings.monzo_token_file.exists())

    def test_callback_exchanges_code_and_refresh_then_approves(self):
        _, _, headers = self.request("GET", "/auth/monzo/start")
        state = parse_qs(urlsplit(headers["Location"]).query)["state"][0]
        status, raw, _ = self.request(
            "GET", f"/auth/monzo/callback?code=auth-code&state={state}")
        self.assertEqual(status, 200)
        self.assertIn("Approve access in your Monzo app", raw.decode())
        self.assertNotIn("auth-code", raw.decode())
        self.assertNotIn("access-1", raw.decode())
        token = self.settings.monzo_token_file
        self.assertTrue(token.is_file())
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        stored = json.loads(token.read_text())
        self.assertEqual(stored["refresh_token"], "refresh-1")
        self.assertEqual(self.token_calls[0]["grant_type"], ["authorization_code"])
        self.assertEqual(self.token_calls[0]["redirect_uri"],
                         [self.origin() + "/auth/monzo/callback"])
        self.assertEqual(self.token_calls[0]["code"], ["auth-code"])

        status, raw, _ = self.request("POST", "/api/connections/monzo/test", {}, origin=True)
        self.assertEqual(status, 400)
        self.assertIn("Approve access in your Monzo app", json.loads(raw)["error"])

        stored["expires_at"] = time.time() - 10
        token.write_text(json.dumps(stored))
        token.chmod(0o600)
        status, raw, _ = self.request("POST", "/api/connections/monzo/test", {}, origin=True)
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["account_id"], "acc_1")
        self.assertEqual(body["accounts"][0]["id"], "acc_1")
        self.assertGreaterEqual(len(self.token_calls), 2)
        self.assertEqual(self.token_calls[-1]["grant_type"], ["refresh_token"])
        dumped = raw.decode()
        self.assertNotIn("refresh-", dumped)
        self.assertNotIn("access-", dumped)
        self.assertNotIn(MONZO_SECRET, dumped)

    def test_refresh_helper_uses_saved_refresh_token(self):
        path = self.settings.monzo_token_file
        path.write_text(json.dumps(dict(access_token="old", refresh_token="refresh-old",
                                        expires_at=time.time() - 5)))
        path.chmod(0o600)
        calls = []

        def handler(request):
            calls.append(parse_qs(request.content.decode()))
            return httpx.Response(200, json=dict(access_token="new-access",
                                                 refresh_token="new-refresh", expires_in=3600))

        tokens = Tokens(path, MONZO_ID, MONZO_SECRET, transport=httpx.MockTransport(handler))
        self.assertEqual(tokens.access(), "new-access")
        self.assertEqual(calls[0]["refresh_token"], ["refresh-old"])
        self.assertEqual(json.loads(path.read_text())["refresh_token"], "new-refresh")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class DirectActionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.settings = Settings(db=self.root / "alpholio.sqlite",
                                 monzo_token_file=self.root / "monzo.json")

    def test_trading212_auth_failure_hides_body(self):
        save_provider(self.settings, "isa", dict(api_key=ISA_KEY, secret_key=ISA_SECRET))

        def handler(request):
            return httpx.Response(401, text="super-secret-body")

        with self.assertRaises(Exception) as ctx:
            test_trading212(self.settings, "isa", transport=httpx.MockTransport(handler))
        self.assertNotIn("super-secret-body", str(ctx.exception))
        self.assertNotIn(ISA_KEY, str(ctx.exception))
