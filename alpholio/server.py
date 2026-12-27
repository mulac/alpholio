"""Read-only HTTP dashboard, JSON API and health probes for a long-running process."""

import gzip
import hashlib
import json
import secrets
import threading
import time
from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation
from email.parser import BytesParser
from email.policy import HTTP
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from alpholio.assets import (
    FAVICON_ICO,
    ICON_192,
    ICON_512,
    ICON_SVG,
    manifest_bytes,
)
from alpholio.backtest.engine import compare_strategies, parse_strategy_list, parse_weights, run
from alpholio.backtest.series import parse_series_resolution, present_compare
from alpholio.backtest.yearly import yearly_analytics
from alpholio.backtest.metrics import parse_cpi
from alpholio.backtest.prices import PriceError, price_status, refresh_prices, resolve_prices
from alpholio.connection_actions import (
    public_connections,
    save_oauth_meta,
    sync_all,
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
from alpholio.csv_import import MAX_CSV_BYTES, ImportError, import_csv, preview_csv
from alpholio.export import backtest_json, cashflows_csv
from alpholio.gilts import default_gilt_cache_path, gilt_comparison
from alpholio.runtime_cache import (
    CACHE,
    invalidate_runtime,
    ledger_fingerprint,
    macro_fingerprint,
    price_fingerprint,
)
from alpholio.tax_export import ledger_csv, positions_csv, tax_summary
from alpholio.custodians.monzo_auth import Tokens, authorize_url, callback_code
from alpholio.dashboard import CSS_BYTES, CSS_PATH, HTML, JS_BYTES, JS_PATH
from alpholio.database import connect
from alpholio.inputs import parse_bool, parse_iso_date, parse_limit
from alpholio.ledger import cash_flows, current_positions, overview, provider_health
from alpholio.macro import default_cache_path, load_macro, macro_status, refresh_macro
from alpholio.manual import ManualError, add_cashflow, delete_cashflow, patch_cashflow
from alpholio.mcp import MAX_MCP_BODY, handle_rpc
from alpholio.planning import (
    contribution_pace,
    planning_snapshot,
    portfolio_value,
    sample_as_of,
)
from alpholio.projection import projection_summary
from alpholio.presets import PresetError, delete_preset, list_presets, save_preset
from alpholio.sample import build_sample_db, is_sample
from alpholio.sync import ingest_configured, prepare_storage
from alpholio.transfers import TransferError, detect_transfers

MAX_BODY = 32 * 1024
OAUTH_TTL = 600
CALLBACK_PATH = "/auth/monzo/callback"
MCP_PATHS = {"/mcp", "/mcp/"}
NO_GZIP_PATHS = {"/healthz", "/readyz", "/mcp", "/mcp/"}
GZIP_MIN = 512
STATIC_CACHE = "public, max-age=31536000, immutable"
ASSET_CACHE = "public, max-age=86400"
HTML_CACHE = "no-cache"


def ready(settings):
    prepare_storage(settings)
    with closing(connect(settings.db)) as db:
        db.execute("SELECT 1")
    return True


def snapshot(settings, *, sample=False):
    if sample:
        db = build_sample_db()
        try:
            data = overview(db, ())
        finally:
            db.close()
        data["runs"] = []
        data["configured"] = []
        data["interval"] = settings.sync_interval
        data["sample"] = True
        return data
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
    data["sample"] = False
    return data


def parse_multipart(content_type, body):
    header = b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n"
    message = BytesParser(policy=HTTP).parsebytes(header + body)
    fields, files = {}, {}
    if not message.is_multipart():
        raise ImportError("Expected a multipart CSV upload")
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if not name:
            continue
        if filename:
            files[name] = payload
        else:
            fields[name] = payload.decode("utf-8", "replace")
    return fields, files


def _json(data):
    return json.dumps(data, default=str, separators=(",", ":"))


def _etag(payload):
    raw = payload.encode() if isinstance(payload, str) else payload
    return '"' + hashlib.sha256(raw).hexdigest() + '"'


def _positive(value):
    try:
        return Decimal(str(value or 0)) > 0
    except Exception:
        return False


def _flag(query, name, default="0"):
    return (query.get(name) or [default])[0] in {"1", "true", "yes", "on"}


def _cpi(query, body=None):
    body = body or {}
    raw = body.get("cpi")
    if raw is None:
        raw = (query.get("cpi") or [None])[0]
    if raw in (None, "", "cpih", "CPIH"):
        return None
    return parse_cpi(raw)


def _real(query, body=None):
    body = body or {}
    if "real" in body:
        return parse_bool(body.get("real"), name="real")
    if "real" not in query:
        return False
    return parse_bool((query.get("real") or [None])[0], name="real")


def _cache_path(settings):
    if settings.price_cache:
        return settings.price_cache
    return settings.db.parent / "price-cache.json"


def _macro_cache_path(settings):
    return default_cache_path(settings.db)


def _macro(settings):
    return load_macro(cache_path=_macro_cache_path(settings))


def _prices(settings, symbols, live=False, db=None, sample=False):
    if sample:
        from alpholio.backtest.prices import load_fixture
        return load_fixture(symbols, macro=_macro(settings)), "fixture"
    cache = _cache_path(settings)
    csv_path = settings.price_series
    owned = False
    if db is None:
        prepare_storage(settings)
        db = connect(settings.db)
        owned = True
    try:
        cache_file = cache if cache.is_file() else None
        macro_path = _macro_cache_path(settings)
        key = (
            "sample" if sample else str(settings.db),
            tuple(symbols),
            bool(live),
            price_fingerprint(None if sample else db, csv_path=csv_path, cache_path=cache_file),
            macro_fingerprint(macro_path),
        )
        cached = None if live else CACHE.get("prices", key)
        if cached is not None:
            return cached
        series, source = resolve_prices(
            symbols=symbols, csv_path=csv_path,
            cache_path=cache_file,
            live=live, db=db,
            macro=_macro(settings),
            macro_cache=macro_path,
        )
        payload = (series, source)
        if not live:
            CACHE.set("prices", key, payload)
        return payload
    finally:
        if owned:
            db.close()


def _requested_as_of(raw):
    if raw:
        return date.fromisoformat(raw)
    from alpholio.planning import london_today
    return london_today()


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
        invalidate_runtime()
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
            extra = dict(extra or {})
            cache = extra.pop("Cache-Control", "no-store")
            path = urlsplit(self.path).path
            accept = (self.headers.get("Accept-Encoding") or "").lower()
            if (path not in NO_GZIP_PATHS and "gzip" in accept and len(payload) >= GZIP_MIN
                    and "Content-Encoding" not in extra):
                payload = gzip.compress(payload, compresslevel=6)
                extra["Content-Encoding"] = "gzip"
                extra.setdefault("Vary", "Accept-Encoding")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", cache)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(payload)))
            for key, value in extra.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload)

        def _send_cached(self, body, content_type, cache):
            payload = body.encode() if isinstance(body, str) else body
            etag = _etag(payload)
            extra = {"Cache-Control": cache, "ETag": etag, "Vary": "Accept-Encoding"}
            if (self.headers.get("If-None-Match") or "") == etag:
                self.send_response(304)
                self.send_header("Cache-Control", cache)
                self.send_header("ETag", etag)
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                return
            self._send(200, payload, content_type, extra=extra)

        def _json_error(self, code, message):
            self._send(code, _json(dict(error=message, ok=False)), "application/json")

        def _read_raw(self, limit):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > limit:
                raise ConnectionError("Invalid request body")
            return self.rfile.read(length)

        def _read_json(self, limit=MAX_BODY):
            raw = self._read_raw(limit)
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
            if path in MCP_PATHS:
                self._mcp_get()
                return
            if path == "/manifest.webmanifest":
                self._send_cached(manifest_bytes(), "application/manifest+json", ASSET_CACHE)
                return
            if path == "/favicon.ico":
                self._send_cached(FAVICON_ICO, "image/x-icon", ASSET_CACHE)
                return
            if path in {"/icon.svg", "/favicon.svg"}:
                self._send_cached(ICON_SVG, "image/svg+xml; charset=utf-8", ASSET_CACHE)
                return
            if path == "/icon-192.png":
                self._send_cached(ICON_192, "image/png", ASSET_CACHE)
                return
            if path == "/icon-512.png":
                self._send_cached(ICON_512, "image/png", ASSET_CACHE)
                return
            if path == CSS_PATH:
                self._send_cached(CSS_BYTES, "text/css; charset=utf-8", STATIC_CACHE)
                return
            if path == JS_PATH:
                self._send_cached(JS_BYTES, "text/javascript; charset=utf-8", STATIC_CACHE)
                return
            try:
                sample = is_sample(query)
                if path in ("/", "/index.html"):
                    self._send_cached(HTML, "text/html; charset=utf-8", HTML_CACHE)
                    return
                if path == "/api/status":
                    self._send(200, _json(snapshot(status.settings, sample=sample)), "application/json")
                    return
                if path == "/api/overview":
                    self._send(200, _json(snapshot(status.settings, sample=sample)), "application/json")
                    return
                if path == "/api/connections":
                    self._send(200, _json(public_connections(
                        status.settings, origin=request_origin(self))), "application/json")
                    return
                db = build_sample_db() if sample else None
                try:
                    if db is None:
                        prepare_storage(status.settings)
                        db = connect(status.settings.db)
                    if path == "/api/providers":
                        configured = () if sample else configured_accounts(status.settings)
                        self._send(200, _json(dict(
                            sample=sample,
                            providers=provider_health(db, configured),
                        )), "application/json")
                        return
                    if path == "/api/cashflows":
                        provider = (query.get("provider") or [None])[0]
                        account = (query.get("account") or query.get("label") or [None])[0]
                        flow_type = (query.get("flow_type") or [None])[0]
                        start = parse_iso_date((query.get("start") or [None])[0], name="start")
                        end = parse_iso_date((query.get("end") or [None])[0], name="end")
                        limit = parse_limit((query.get("limit") or [None])[0])
                        rows = cash_flows(db, provider=provider, label=account,
                                          flow_type=flow_type,
                                          start=start, end=end, limit=limit)
                        self._send(200, _json(dict(sample=sample, base_currency="GBP",
                                                   cash_flows=rows)),
                                   "application/json")
                        return
                    if path == "/api/prices/status":
                        cache = _cache_path(status.settings)
                        payload = price_status(
                            csv_path=status.settings.price_series,
                            cache_path=cache if cache.is_file() else None,
                            db=None if sample else db,
                        )
                        payload["sample"] = sample
                        payload["macro"] = macro_status(cache_path=_macro_cache_path(status.settings))
                        self._send(200, _json(payload), "application/json")
                        return
                    if path == "/api/macro/status":
                        payload = macro_status(cache_path=_macro_cache_path(status.settings))
                        payload["sample"] = sample
                        self._send(200, _json(payload), "application/json")
                        return
                    if path == "/api/positions":
                        payload = current_positions(db)
                        payload["sample"] = sample
                        self._send(200, _json(payload), "application/json")
                        return
                    if path == "/api/backtest":
                        weights = parse_weights((query.get("weights") or ["VWRL:1"])[0])
                        benchmark = (query.get("benchmark") or ["VWRL"])[0].upper()
                        rebalance = (query.get("rebalance") or ["on_flow"])[0]
                        cost_bps = int((query.get("cost_bps") or ["0"])[0])
                        as_of = query.get("as_of", [None])[0]
                        live = (query.get("live") or ["0"])[0] in {"1", "true", "yes"}
                        symbols = tuple(dict.fromkeys([*weights, benchmark, "CASH"]))
                        prices, source = _prices(status.settings, symbols, live=live, db=db, sample=sample)
                        requested = _requested_as_of(as_of)
                        provider = (query.get("provider") or [None])[0]
                        account = (query.get("account") or [None])[0]
                        result = run(db, prices, weights=weights, benchmark=benchmark,
                                     rebalance=rebalance, cost_bps=cost_bps,
                                     as_of=requested,
                                     real=_real(query), cpi=_cpi(query),
                                     price_source=source, provider=provider, account=account,
                                     macro=_macro(status.settings))
                        payload = result.as_dict()
                        payload["sample"] = sample
                        payload["price_source"] = source
                        payload["provider"] = provider
                        payload["account"] = account
                        self._send(200, _json(payload), "application/json")
                        return
                    if path == "/api/presets":
                        if sample:
                            self._send(200, _json(dict(sample=True, presets=[])), "application/json")
                            return
                        self._send(200, _json(dict(sample=False, presets=list_presets(db))),
                                   "application/json")
                        return
                    if path == "/api/export/cashflows.csv":
                        payload = cashflows_csv(db)
                        self._send(200, payload, "text/csv; charset=utf-8", extra={
                            "Content-Disposition": 'attachment; filename="alpholio-cashflows.csv"',
                        })
                        return
                    if path == "/api/export/ledger.csv":
                        payload = ledger_csv(db)
                        self._send(200, payload, "text/csv; charset=utf-8", extra={
                            "Content-Disposition": 'attachment; filename="alpholio-ledger.csv"',
                        })
                        return
                    if path == "/api/export/positions.csv":
                        payload = positions_csv(db)
                        self._send(200, payload, "text/csv; charset=utf-8", extra={
                            "Content-Disposition": 'attachment; filename="alpholio-positions.csv"',
                        })
                        return
                    if path == "/api/export/tax-summary":
                        as_of = query.get("as_of", [None])[0]
                        day = date.fromisoformat(as_of) if as_of else None
                        payload = tax_summary(db, as_of=day)
                        payload["sample"] = sample
                        download = _flag(query, "download")
                        extra = {
                            "Content-Disposition": 'attachment; filename="alpholio-tax-summary.json"',
                        } if download else None
                        self._send(200, _json(payload), "application/json", extra=extra)
                        return
                    if path == "/api/export/backtest.json":
                        weights = parse_weights((query.get("weights") or ["VWRL:1"])[0])
                        benchmark = (query.get("benchmark") or ["VWRL"])[0].upper()
                        rebalance = (query.get("rebalance") or ["on_flow"])[0]
                        cost_bps = int((query.get("cost_bps") or ["0"])[0])
                        as_of = query.get("as_of", [None])[0]
                        live = (query.get("live") or ["0"])[0] in {"1", "true", "yes"}
                        symbols = tuple(dict.fromkeys([*weights, benchmark, "CASH"]))
                        prices, source = _prices(status.settings, symbols, live=live, db=db, sample=sample)
                        requested = _requested_as_of(as_of)
                        provider = (query.get("provider") or [None])[0]
                        account = (query.get("account") or [None])[0]
                        result = run(db, prices, weights=weights, benchmark=benchmark,
                                     rebalance=rebalance, cost_bps=cost_bps,
                                     as_of=requested,
                                     real=_real(query), cpi=_cpi(query),
                                     price_source=source, provider=provider, account=account,
                                     macro=_macro(status.settings))
                        payload = result.as_dict()
                        payload["sample"] = sample
                        payload["price_source"] = source
                        payload["provider"] = provider
                        payload["account"] = account
                        self._send(200, backtest_json(payload), "application/json", extra={
                            "Content-Disposition": 'attachment; filename="alpholio-backtest.json"',
                        })
                        return
                    if path == "/api/backtest/compare":
                        self._compare(db, sample, query)
                        return
                    if path == "/api/backtest/yearly":
                        self._yearly(db, sample, query)
                        return
                    if path in {"/api/isa", "/api/planning"}:
                        as_of = query.get("as_of", [None])[0]
                        day = date.fromisoformat(as_of) if as_of else (
                            sample_as_of(db) if sample else None)
                        configured = () if sample else configured_accounts(status.settings)
                        tax_band = (query.get("tax_band") or [None])[0]
                        payload = planning_snapshot(
                            db, configured, as_of=day, sample=sample, tax_band=tax_band)
                        if path == "/api/isa":
                            self._send(200, _json(dict(
                                sample=sample, isa=payload["isa"], pace=payload["pace"],
                                as_of=payload["as_of"],
                            )), "application/json")
                        else:
                            self._send(200, _json(payload), "application/json")
                        return
                    if path == "/api/planning/gilts":
                        self._gilts(query)
                        return
                    if path == "/api/projection":
                        payload = self._projection_payload(db, sample, query)
                        self._send(200, _json(payload), "application/json")
                        return
                finally:
                    if db is not None:
                        db.close()
            except InvalidOperation:
                self._send(400, _json(dict(error="Invalid number")), "application/json")
                return
            except (PriceError, ValueError, ConnectionError, ImportError, PresetError,
                    ManualError, TransferError) as exc:
                self._send(400, _json(dict(error=str(exc))), "application/json")
                return
            except Exception:
                self._send(503, "unavailable\n", "text/plain; charset=utf-8")
                return
            self._send(404, "not found\n", "text/plain; charset=utf-8")

        def do_POST(self):
            path = urlsplit(self.path).path
            if path in MCP_PATHS:
                self._mcp_post()
                return
            if not self._require_csrf():
                return
            try:
                if path == "/api/backtest/compare":
                    self._compare_post()
                    return
                if path == "/api/backtest/yearly":
                    self._yearly_post()
                    return
                if path == "/api/projection":
                    self._projection_post()
                    return
                if path == "/api/connections/sync-all":
                    self._sync_all()
                    return
                if path.startswith("/api/connections/"):
                    self._mutate_connection(path, save=True)
                    return
                if path == "/api/import/csv":
                    self._import_csv()
                    return
                if path == "/api/import/csv/preview":
                    self._preview_csv()
                    return
                if path == "/api/presets":
                    self._save_preset()
                    return
                if path == "/api/cashflows":
                    self._add_cashflow()
                    return
                if path == "/api/cashflows/detect-transfers":
                    self._detect_transfers()
                    return
                if path == "/api/prices/refresh":
                    self._refresh_prices()
                    return
            except InvalidOperation:
                self._json_error(400, "Invalid number")
                return
            except (ConnectionError, ImportError, ValueError, PresetError,
                    ManualError, TransferError) as exc:
                self._json_error(400, str(exc))
                return
            except Exception:
                self._json_error(503, "unavailable")
                return
            self._send(404, "not found\n", "text/plain; charset=utf-8")

        def do_PATCH(self):
            path = urlsplit(self.path).path
            if not self._require_csrf():
                return
            try:
                if path.startswith("/api/cashflows/"):
                    self._patch_cashflow(path)
                    return
            except (ManualError, ValueError) as exc:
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
                if path.startswith("/api/presets/"):
                    self._delete_preset(path)
                    return
                if path.startswith("/api/cashflows/"):
                    self._delete_cashflow(path)
                    return
            except (ConnectionError, PresetError, ValueError, ManualError) as exc:
                self._json_error(400, str(exc))
                return
            except Exception:
                self._json_error(503, "unavailable")
                return
            self._send(404, "not found\n", "text/plain; charset=utf-8")

        def _compare(self, db, sample, query, body=None):
            body = body or {}
            raw = body.get("strategies")
            if raw is None:
                raw = (query.get("strategies") or [None])[0]
            specs = parse_strategy_list(raw)
            rebalance = body.get("rebalance") or (query.get("rebalance") or ["on_flow"])[0]
            cost_bps = int(body.get("cost_bps") if body.get("cost_bps") is not None
                           else (query.get("cost_bps") or ["0"])[0])
            as_of = body.get("as_of") or query.get("as_of", [None])[0]
            # Compare never waits on Yahoo, ONS or the Bank of England.
            live = False
            symbols = ["CASH"]
            for spec in specs:
                symbols.extend(spec["weights"])
            requested = _requested_as_of(as_of)
            provider = body.get("provider") or (query.get("provider") or [None])[0]
            account = body.get("account") or (query.get("account") or [None])[0]
            real = _real(query, body)
            cpi = _cpi(query, body)
            raw_resolution = body.get("series_resolution")
            if raw_resolution is None:
                raw_resolution = (query.get("series_resolution") or ["auto"])[0]
            resolution = parse_series_resolution(raw_resolution)
            cache_file = _cache_path(status.settings)
            cache_file = cache_file if cache_file.is_file() else None
            key = (
                "sample" if sample else str(status.settings.db),
                ledger_fingerprint(db),
                price_fingerprint(None if sample else db, csv_path=status.settings.price_series,
                                  cache_path=cache_file),
                macro_fingerprint(_macro_cache_path(status.settings)),
                json.dumps(specs, default=str, sort_keys=True),
                rebalance, cost_bps, requested.isoformat(), bool(real),
                None if cpi is None else str(cpi), provider, account,
            )
            cached = CACHE.get("compare", key)
            if cached is not None:
                payload = present_compare(cached, resolution)
                payload["cached"] = True
                self._send(200, _json(payload), "application/json")
                return
            prices, source = _prices(
                status.settings, tuple(dict.fromkeys(symbols)), live=live, db=db, sample=sample)
            payload = compare_strategies(
                db, prices, specs, rebalance=rebalance, cost_bps=cost_bps,
                as_of=requested,
                real=real, cpi=cpi,
                price_source=source, provider=provider, account=account,
                macro=_macro(status.settings),
            )
            payload["sample"] = sample
            payload["price_source"] = source
            payload["provider"] = provider
            payload["account"] = account
            payload["cached"] = False
            CACHE.set("compare", key, dict(payload))
            self._send(200, _json(present_compare(payload, resolution)), "application/json")

        def _open_ledger(self, sample):
            if sample:
                return build_sample_db()
            prepare_storage(status.settings)
            return connect(status.settings.db)

        def _compare_post(self):
            query = parse_qs(urlsplit(self.path).query)
            length = int(self.headers.get("Content-Length") or 0)
            body = self._read_json() if length else {}
            sample = is_sample(query) or bool(body.get("sample"))
            db = self._open_ledger(sample)
            try:
                self._compare(db, sample, query, body)
            finally:
                db.close()

        def _projection_defaults(self, db, sample):
            configured = () if sample else configured_accounts(status.settings)
            as_of = sample_as_of(db) if sample else None
            wealth = portfolio_value(db, configured)
            pace = contribution_pace(db, as_of=as_of)
            monthly = pace["avg_12m"] if _positive(pace.get("avg_12m")) else pace.get("avg_3m")
            return wealth.get("value") or "0", monthly or "0"

        def _projection_payload(self, db, sample, query, body=None):
            body = body or {}
            start = body.get("start")
            if start is None:
                start = (query.get("start") or [None])[0]
            monthly = body.get("monthly")
            if monthly is None:
                monthly = (query.get("monthly") or [None])[0]
            if start in (None, "") or monthly in (None, ""):
                default_start, default_monthly = self._projection_defaults(db, sample)
                if start in (None, ""):
                    start = default_start
                if monthly in (None, ""):
                    monthly = default_monthly
            payload = projection_summary(
                start=start,
                monthly=monthly,
                horizon=body.get("horizon") or (query.get("horizon") or [None])[0],
                target=body.get("target") if "target" in body else (query.get("target") or ["1000000"])[0],
                conservative=body.get("conservative") or (query.get("conservative") or [None])[0],
                base=body.get("base") or (query.get("base") or [None])[0],
                optimistic=body.get("optimistic") or (query.get("optimistic") or [None])[0],
                rate=body.get("rate") or body.get("annual_rate")
                or (query.get("rate") or query.get("annual_rate") or [None])[0],
                tax_band=body.get("tax_band") or (query.get("tax_band") or [None])[0],
            )
            payload["sample"] = sample
            return payload

        def _yearly(self, db, sample, query, body=None):
            body = body or {}
            raw = body.get("strategies")
            if raw is None:
                raw = (query.get("strategies") or [None])[0]
            specs = parse_strategy_list(raw)
            rebalance = body.get("rebalance") or (query.get("rebalance") or ["on_flow"])[0]
            cost_bps = int(body.get("cost_bps") if body.get("cost_bps") is not None
                           else (query.get("cost_bps") or ["0"])[0])
            as_of = body.get("as_of") or query.get("as_of", [None])[0]
            live = False
            symbols = ["CASH"]
            for spec in specs:
                symbols.extend(spec["weights"])
            prices, source = _prices(
                status.settings, tuple(dict.fromkeys(symbols)), live=live, db=db, sample=sample)
            requested = _requested_as_of(as_of)
            provider = body.get("provider") or (query.get("provider") or [None])[0]
            account = body.get("account") or (query.get("account") or [None])[0]
            compared = compare_strategies(
                db, prices, specs, rebalance=rebalance, cost_bps=cost_bps,
                as_of=requested,
                real=True, cpi=_cpi(query, body),
                price_source=source, provider=provider, account=account,
                macro=_macro(status.settings),
            )
            compared["sample"] = sample
            compared["price_source"] = source
            payload = yearly_analytics(
                compared, snapshot=_macro(status.settings))
            payload["sample"] = sample
            payload["price_source"] = source
            payload["provider"] = provider
            payload["account"] = account
            self._send(200, _json(payload), "application/json")

        def _yearly_post(self):
            query = parse_qs(urlsplit(self.path).query)
            length = int(self.headers.get("Content-Length") or 0)
            body = self._read_json() if length else {}
            sample = is_sample(query) or bool(body.get("sample"))
            db = self._open_ledger(sample)
            try:
                self._yearly(db, sample, query, body)
            finally:
                db.close()

        def _gilts(self, query):
            principal = (query.get("principal") or [None])[0]
            tax_band = (query.get("tax_band") or [None])[0]
            savings_rate = (query.get("savings_rate_pct") or [None])[0]
            psa_used = (query.get("psa_used") or [None])[0]
            live_raw = (query.get("live") or [None])[0]
            live = True if live_raw is None else str(live_raw).lower() in {"1", "true", "yes", "on"}
            payload = gilt_comparison(
                principal=principal,
                tax_band=tax_band,
                savings_rate_pct=savings_rate,
                psa_used=psa_used,
                macro=_macro(status.settings),
                gilt_cache_path=default_gilt_cache_path(status.settings.db),
                live_gilts=live,
            )
            self._send(200, _json(payload), "application/json")

        def _projection_post(self):
            query = parse_qs(urlsplit(self.path).query)
            body = self._read_json()
            sample = is_sample(query) or bool(body.get("sample"))
            db = self._open_ledger(sample)
            try:
                payload = self._projection_payload(db, sample, query, body)
            finally:
                db.close()
            self._send(200, _json(payload), "application/json")

        def _sync_all(self):
            prepare_storage(status.settings)
            transports = getattr(status, "transports", None)
            with status.lock:
                result = sync_all(status.settings, transports=transports)
            invalidate_runtime()
            self._send(200, _json(result), "application/json")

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
                invalidate_runtime()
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

        def _mcp_origin_ok(self):
            origin = self.headers.get("Origin")
            if not origin:
                return True
            return origin_allowed(self)

        def _mcp_get(self):
            if not self._mcp_origin_ok():
                self._send(403, _json(dict(error="Forbidden origin")), "application/json")
                return
            self._send(200, _json(dict(
                name="alpholio", transport="streamable-http", read_only=True,
            )), "application/json")

        def _mcp_post(self):
            if not self._mcp_origin_ok():
                self._send(403, _json(dict(jsonrpc="2.0", error=dict(
                    code=-32000, message="Forbidden origin"))), "application/json")
                return
            try:
                raw = self._read_raw(MAX_MCP_BODY)
                message = json.loads(raw.decode())
            except (ConnectionError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                self._send(400, _json(dict(jsonrpc="2.0", error=dict(
                    code=-32700, message="Parse error"))), "application/json")
                return
            if isinstance(message, list):
                self._send(400, _json(dict(jsonrpc="2.0", error=dict(
                    code=-32600, message="Batch requests are not supported"))),
                           "application/json")
                return

            def prices_loader(symbols):
                series, source = _prices(status.settings, symbols, live=False)
                return series, source

            payload, code = handle_rpc(status.settings, message, prices_loader)
            if payload is None:
                self.send_response(code)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(code, _json(payload), "application/json")

        def _csv_payload(self):
            content_type = self.headers.get("Content-Type") or ""
            raw = self._read_raw(MAX_CSV_BYTES)
            dry_run = False
            provider = None
            csv_text = None
            if content_type.startswith("multipart/form-data"):
                fields, files = parse_multipart(content_type, raw)
                provider = fields.get("provider")
                dry_run = str(fields.get("dry_run") or "").lower() in {"1", "true", "yes", "on"}
                blob = files.get("file") or files.get("csv")
                csv_text = blob.decode("utf-8-sig") if blob is not None else fields.get("csv")
            else:
                try:
                    data = json.loads(raw.decode())
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise ImportError("Expected a JSON object or CSV upload") from None
                if not isinstance(data, dict):
                    raise ImportError("Expected a JSON object or CSV upload")
                provider = data.get("provider")
                dry_run = bool(data.get("dry_run"))
                csv_text = data.get("csv")
            if csv_text is None:
                raise ImportError("CSV file is required")
            return provider, csv_text, dry_run

        def _preview_csv(self):
            provider, csv_text, _dry_run = self._csv_payload()
            result = preview_csv(status.settings.db, provider, csv_text)
            self._send(200, _json(result), "application/json")

        def _import_csv(self):
            provider, csv_text, dry_run = self._csv_payload()
            query = parse_qs(urlsplit(self.path).query)
            if (query.get("dry_run") or ["0"])[0] in {"1", "true", "yes"}:
                dry_run = True
            if dry_run:
                result = preview_csv(status.settings.db, provider, csv_text)
                self._send(200, _json(result), "application/json")
                return
            if not provider:
                raise ImportError("Provider and CSV file are required")
            prepare_storage(status.settings)
            with status.lock:
                result = import_csv(status.settings.db, provider, csv_text, dry_run=False)
            invalidate_runtime()
            self._send(200, _json(result), "application/json")

        def _save_preset(self):
            query = parse_qs(urlsplit(self.path).query)
            if is_sample(query):
                raise PresetError("Sample mode cannot save presets")
            payload = self._read_json()
            if payload.get("sample"):
                raise PresetError("Sample mode cannot save presets")
            prepare_storage(status.settings)
            db = connect(status.settings.db)
            try:
                preset = save_preset(db, payload)
            finally:
                db.close()
            self._send(200, _json(dict(ok=True, preset=preset, presets=self._preset_list())),
                       "application/json")

        def _preset_list(self):
            db = connect(status.settings.db)
            try:
                return list_presets(db)
            finally:
                db.close()

        def _reject_sample_mutation(self, payload=None):
            query = parse_qs(urlsplit(self.path).query)
            if is_sample(query) or (payload or {}).get("sample"):
                raise ManualError("Sample mode cannot change cash flows")

        def _add_cashflow(self):
            payload = self._read_json()
            self._reject_sample_mutation(payload)
            prepare_storage(status.settings)
            db = connect(status.settings.db)
            try:
                result = add_cashflow(db, payload)
            finally:
                db.close()
            invalidate_runtime()
            self._send(200, _json(result), "application/json")

        def _cashflow_id(self, path):
            parts = [item for item in path.split("/") if item]
            if len(parts) != 3 or parts[0] != "api" or parts[1] != "cashflows":
                raise ManualError("Unknown cash flow")
            if parts[2] == "detect-transfers":
                raise ManualError("Unknown cash flow")
            return parts[2]

        def _patch_cashflow(self, path):
            payload = self._read_json()
            self._reject_sample_mutation(payload)
            prepare_storage(status.settings)
            db = connect(status.settings.db)
            try:
                result = patch_cashflow(db, self._cashflow_id(path), payload)
            finally:
                db.close()
            invalidate_runtime()
            self._send(200, _json(result), "application/json")

        def _delete_cashflow(self, path):
            query = parse_qs(urlsplit(self.path).query)
            if is_sample(query):
                raise ManualError("Sample mode cannot change cash flows")
            prepare_storage(status.settings)
            db = connect(status.settings.db)
            try:
                result = delete_cashflow(db, self._cashflow_id(path))
            finally:
                db.close()
            invalidate_runtime()
            self._send(200, _json(result), "application/json")

        def _detect_transfers(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = self._read_json() if length else {}
            self._reject_sample_mutation(payload)
            prepare_storage(status.settings)
            db = connect(status.settings.db)
            try:
                result = detect_transfers(db)
            finally:
                db.close()
            invalidate_runtime()
            self._send(200, _json(result), "application/json")

        def _refresh_prices(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = self._read_json() if length else {}
            query = parse_qs(urlsplit(self.path).query)
            if is_sample(query) or payload.get("sample"):
                # Sample preview can still refresh the host cache; it does not write the ledger.
                pass
            cache = _cache_path(status.settings)
            prepare_storage(status.settings)
            db = connect(status.settings.db)
            try:
                extra = payload.get("tickers") or payload.get("symbols")
                symbols = None
                if extra:
                    if isinstance(extra, str):
                        symbols = tuple(item.strip().upper() for item in extra.split(",") if item.strip())
                    else:
                        symbols = tuple(str(item).strip().upper() for item in extra)
                    symbols = tuple(dict.fromkeys([*(symbols or ()), "VWRL", "VUSA", "CASH"]))
                result = refresh_prices(
                    symbols=symbols, cache_path=cache, db=db,
                    macro_cache=_macro_cache_path(status.settings),
                )
                result["macro"] = refresh_macro(cache_path=_macro_cache_path(status.settings))
            finally:
                db.close()
            invalidate_runtime(prices=True, macro=True)
            code = 200 if result.get("ok") or result.get("error") else 200
            self._send(code, _json(result), "application/json")

        def _delete_preset(self, path):
            query = parse_qs(urlsplit(self.path).query)
            if is_sample(query):
                raise PresetError("Sample mode cannot change presets")
            parts = [item for item in path.split("/") if item]
            if len(parts) != 3 or parts[0] != "api" or parts[1] != "presets":
                raise PresetError("Unknown preset")
            prepare_storage(status.settings)
            db = connect(status.settings.db)
            try:
                result = delete_preset(db, parts[2])
                result["presets"] = list_presets(db)
            finally:
                db.close()
            self._send(200, _json(result), "application/json")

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
