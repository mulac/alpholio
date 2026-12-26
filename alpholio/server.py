"""Read-only HTTP dashboard, JSON API and health probes for a long-running process."""

import json
import secrets
import threading
import time
from contextlib import closing
from datetime import date
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from alpholio.backtest.engine import parse_weights, run
from alpholio.backtest.prices import PriceError, load_prices
from alpholio.connection_actions import (
    public_connections,
    save_oauth_meta,
    sync_provider,
    test_provider,
)
from alpholio.connections import (
    PROVIDERS,
    ConnectionError,
    clear_provider,
    configured_accounts,
    save_provider,
    with_saved_credentials,
)
from alpholio.custodians.monzo_auth import Tokens, authorize_url, callback_code
from alpholio.dashboard import PAGE
from alpholio.database import connect
from alpholio.ledger import cash_flows, overview, provider_health
from alpholio.sync import ingest_configured, prepare_storage

MAX_BODY = 32 * 1024
OAUTH_TTL = 600
CALLBACK_PATH = "/auth/monzo/callback"


def ready(settings):
    prepare_storage(settings)
    with closing(connect(settings.db)) as db:
        db.execute("SELECT 1")
    return True


def snapshot(settings):
    prepare_storage(settings)
    configured = configured_accounts(settings)
    with closing(connect(settings.db)) as db:
        data = overview(db, configured)
        runs = db.execute(
            "SELECT provider,label,started_at,finished_at,error_type FROM sync_runs "
            "ORDER BY id DESC LIMIT 20"
        ).fetchall()
    data["runs"] = [dict(provider=row[0], label=row[1], started_at=row[2], finished_at=row[3],
                         error=row[4]) for row in runs]
    data["configured"] = list(configured)
    data["interval"] = settings.sync_interval
    return data


def _json(data):
    return json.dumps(data, default=str)


def _prices(settings, symbols, live=False):
    cache = settings.price_cache
    csv_path = settings.price_series
    return load_prices(symbols=symbols, csv_path=csv_path, cache_path=cache, live=live)


def request_origin(handler):
    host = (handler.headers.get("X-Forwarded-Host") or handler.headers.get("Host")
            or "127.0.0.1").split(",")[0].strip()
    proto = (handler.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip().lower()
    if proto not in {"http", "https"}:
        proto = "http"
    return f"{proto}://{host}"


def origin_allowed(handler):
    expected = request_origin(handler).rstrip("/")
    origin = handler.headers.get("Origin")
    if origin:
        return origin.rstrip("/") == expected
    referer = handler.headers.get("Referer")
    if referer:
        parsed = urlsplit(referer)
        return f"{parsed.scheme}://{parsed.netloc}".rstrip("/") == expected
    return False


class Status:
    def __init__(self, settings):
        self.settings = settings
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.oauth_lock = threading.Lock()
        self.oauth_states = {}
        self.transports = {}

    def sync_once(self):
        with self.lock:
            results = ingest_configured(self.settings)
        for item in results:
            if item["ok"]:
                print(f"sync {item['account']} ok", flush=True)
            else:
                print(f"sync {item['account']} failed ({item['error']})", flush=True)
        return results

    def loop(self):
        interval = self.settings.sync_interval
        if interval <= 0:
            return
        while not self.stop.is_set():
            self.sync_once()
            self.stop.wait(interval)

    def remember_state(self, state, redirect_uri):
        now = time.time()
        with self.oauth_lock:
            expired = [key for key, item in self.oauth_states.items() if item["expires"] < now]
            for key in expired:
                self.oauth_states.pop(key, None)
            self.oauth_states[state] = dict(redirect_uri=redirect_uri, expires=now + OAUTH_TTL)

    def take_state(self, state):
        with self.oauth_lock:
            item = self.oauth_states.pop(state, None)
        if not item or item["expires"] < time.time():
            return None
        return item


def handler_for(status):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, code, body, content_type, extra=None):
            payload = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(payload)))
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload)

        def _json_error(self, code, message):
            self._send(code, _json(dict(error=message, ok=False)), "application/json")

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                raise ConnectionError("Invalid request body")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode())
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ConnectionError("Expected a JSON object") from None
            if not isinstance(data, dict):
                raise ConnectionError("Expected a JSON object")
            return data

        def _require_csrf(self):
            if origin_allowed(self):
                return True
            self._json_error(403, "Cross-origin request blocked")
            return False

        def do_GET(self):
            parsed = urlsplit(self.path)
            path, query = parsed.path, parse_qs(parsed.query)
            if path == "/healthz":
                self._send(200, "ok\n", "text/plain; charset=utf-8")
                return
            if path == "/readyz":
                try:
                    ready(status.settings)
                except Exception:
                    self._send(503, "unready\n", "text/plain; charset=utf-8")
                    return
                self._send(200, "ok\n", "text/plain; charset=utf-8")
                return
            if path == "/auth/monzo/start":
                self._monzo_start()
                return
            if path == CALLBACK_PATH:
                self._monzo_callback(parsed)
                return
            try:
                if path in ("/", "/index.html"):
                    self._send(200, PAGE, "text/html; charset=utf-8")
                    return
                if path == "/api/status":
                    self._send(200, _json(snapshot(status.settings)), "application/json")
                    return
                if path == "/api/overview":
                    self._send(200, _json(snapshot(status.settings)), "application/json")
                    return
                if path == "/api/connections":
                    self._send(200, _json(public_connections(
                        status.settings, origin=request_origin(self))), "application/json")
                    return
                prepare_storage(status.settings)
                with closing(connect(status.settings.db)) as db:
                    if path == "/api/providers":
                        self._send(200, _json(dict(
                            providers=provider_health(db, configured_accounts(status.settings))
                        )), "application/json")
                        return
                    if path == "/api/cashflows":
                        provider = (query.get("provider") or [None])[0]
                        rows = cash_flows(db, provider=provider)
                        self._send(200, _json(dict(base_currency="GBP", cash_flows=rows)),
                                   "application/json")
                        return
                    if path == "/api/backtest":
                        weights = parse_weights((query.get("weights") or ["VWRL:1"])[0])
                        benchmark = (query.get("benchmark") or ["VWRL"])[0].upper()
                        rebalance = (query.get("rebalance") or ["on_flow"])[0]
                        cost_bps = int((query.get("cost_bps") or ["0"])[0])
                        as_of = query.get("as_of", [None])[0]
                        live = (query.get("live") or ["0"])[0] in {"1", "true", "yes"}
                        symbols = tuple(dict.fromkeys([*weights, benchmark, "CASH"]))
                        prices = _prices(status.settings, symbols, live=live)
                        result = run(db, prices, weights=weights, benchmark=benchmark,
                                     rebalance=rebalance, cost_bps=cost_bps,
                                     as_of=date.fromisoformat(as_of) if as_of else None)
                        self._send(200, _json(result.as_dict()), "application/json")
                        return
            except (PriceError, ValueError, ConnectionError) as exc:
                self._send(400, _json(dict(error=str(exc))), "application/json")
                return
            except Exception:
                self._send(503, "unavailable\n", "text/plain; charset=utf-8")
                return
            self._send(404, "not found\n", "text/plain; charset=utf-8")

        def do_POST(self):
            path = urlsplit(self.path).path
            if not self._require_csrf():
                return
            try:
                if path.startswith("/api/connections/"):
                    self._mutate_connection(path, save=True)
                    return
            except ConnectionError as exc:
                self._json_error(400, str(exc))
                return
            except Exception:
                self._json_error(503, "unavailable")
                return
            self._send(404, "not found\n", "text/plain; charset=utf-8")

        def do_DELETE(self):
            path = urlsplit(self.path).path
            if not self._require_csrf():
                return
            try:
                if path.startswith("/api/connections/"):
                    self._mutate_connection(path, save=False)
                    return
            except ConnectionError as exc:
                self._json_error(400, str(exc))
                return
            except Exception:
                self._json_error(503, "unavailable")
                return
            self._send(404, "not found\n", "text/plain; charset=utf-8")

        def _mutate_connection(self, path, *, save):
            parts = [item for item in path.split("/") if item]
            # api connections <provider> [test|sync]
            if len(parts) < 3 or parts[0] != "api" or parts[1] != "connections":
                raise ConnectionError("Unknown provider")
            provider = parts[2]
            action = parts[3] if len(parts) > 3 else None
            if provider not in PROVIDERS:
                raise ConnectionError("Unknown provider")
            prepare_storage(status.settings)
            transports = getattr(status, "transports", None)
            if not save:
                if action:
                    raise ConnectionError("Unknown action")
                clear_provider(status.settings, provider)
                self._send(200, _json(public_connections(
                    status.settings, origin=request_origin(self))), "application/json")
                return
            if action == "test":
                result = test_provider(status.settings, provider, transports=transports)
                self._send(200, _json(result), "application/json")
                return
            if action == "sync":
                with status.lock:
                    result = sync_provider(status.settings, provider, transports=transports)
                self._send(200, _json(result), "application/json")
                return
            if action:
                raise ConnectionError("Unknown action")
            payload = self._read_json()
            save_provider(status.settings, provider, payload)
            self._send(200, _json(public_connections(
                status.settings, origin=request_origin(self))), "application/json")

        def _monzo_start(self):
            effective = with_saved_credentials(status.settings)
            if not effective.monzo_client_id or not effective.monzo_client_secret:
                self._send(400, "Save the Monzo client ID and secret first.\n",
                           "text/plain; charset=utf-8")
                return
            redirect_uri = request_origin(self).rstrip("/") + CALLBACK_PATH
            state = secrets.token_urlsafe(32)
            status.remember_state(state, redirect_uri)
            location = authorize_url(effective.monzo_client_id, redirect_uri, state)
            self._send(302, "", "text/plain; charset=utf-8", extra={"Location": location})

        def _monzo_callback(self, parsed):
            query = parse_qs(parsed.query)
            states = query.get("state") or []
            if len(states) != 1:
                self._oauth_page(False, "Invalid Monzo callback.")
                return
            remembered = status.take_state(states[0])
            if not remembered:
                self._oauth_page(False, "Monzo authorisation expired. Start Connect Monzo again.")
                return
            code = callback_code(self.path, states[0], callback_path=CALLBACK_PATH)
            if not code:
                self._oauth_page(False, "Monzo authorisation was cancelled or invalid.")
                return
            effective = with_saved_credentials(status.settings)
            if not effective.monzo_client_id or not effective.monzo_client_secret:
                self._oauth_page(False, "Save the Monzo client ID and secret first.")
                return
            try:
                tokens = Tokens(effective.monzo_token_file.expanduser(), effective.monzo_client_id,
                                effective.monzo_client_secret.get_secret_value(),
                                transport=(getattr(status, "transports", None) or {}).get("token"))
                tokens.access(code=code, redirect_uri=remembered["redirect_uri"])
                save_oauth_meta(effective, dict(authorized_at=time.time()))
            except Exception:
                self._oauth_page(False, "Monzo authorisation failed. Check the client secret and callback URL.")
                return
            self._oauth_page(True, "Approve access in your Monzo app, then return to Alpholio and tap Test connection.")

        def _oauth_page(self, ok, message):
            title = "Monzo connected" if ok else "Monzo authorisation"
            body = (
                "<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
                "<meta name=viewport content='width=device-width,initial-scale=1'>"
                f"<title>{escape(title)}</title></head><body>"
                f"<p>{escape(message)}</p><p><a href='/#connections'>Back to Connections</a></p>"
                "</body></html>"
            )
            self._send(200 if ok else 400, body, "text/html; charset=utf-8")

    return Handler


def serve(settings, *, once=False):
    prepare_storage(settings)
    status = Status(settings)
    worker = threading.Thread(target=status.loop, name="alpholio-sync", daemon=True)
    worker.start()
    server = ThreadingHTTPServer((settings.alpholio_host, settings.alpholio_port), handler_for(status))
    print(f"listening on {settings.alpholio_host}:{settings.alpholio_port}", flush=True)
    try:
        if once:
            server.timeout = 0.2
            server.handle_request()
        else:
            server.serve_forever()
    finally:
        status.stop.set()
        server.server_close()
