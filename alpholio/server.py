"""Read-only HTTP dashboard, JSON API and health probes for a long-running process."""

import json
import threading
from contextlib import closing
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from alpholio.backtest.engine import parse_weights, run
from alpholio.backtest.prices import PriceError, load_prices
from alpholio.dashboard import PAGE
from alpholio.database import connect
from alpholio.ledger import cash_flows, overview, provider_health
from alpholio.sync import ingest_configured, prepare_storage


def ready(settings):
    prepare_storage(settings)
    with closing(connect(settings.db)) as db:
        db.execute("SELECT 1")
    return True


def snapshot(settings):
    prepare_storage(settings)
    with closing(connect(settings.db)) as db:
        data = overview(db, settings.accounts())
        runs = db.execute(
            "SELECT provider,label,started_at,finished_at,error_type FROM sync_runs "
            "ORDER BY id DESC LIMIT 20"
        ).fetchall()
    data["runs"] = [dict(provider=row[0], label=row[1], started_at=row[2], finished_at=row[3],
                         error=row[4]) for row in runs]
    data["configured"] = list(settings.accounts())
    data["interval"] = settings.sync_interval
    return data


def _json(data):
    return json.dumps(data, default=str)


def _prices(settings, symbols, live=False):
    cache = settings.price_cache
    csv_path = settings.price_series
    return load_prices(symbols=symbols, csv_path=csv_path, cache_path=cache, live=live)


class Status:
    def __init__(self, settings):
        self.settings = settings
        self.lock = threading.Lock()
        self.stop = threading.Event()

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
        if not self.settings.accounts() or interval <= 0:
            return
        while not self.stop.is_set():
            self.sync_once()
            self.stop.wait(interval)


def handler_for(status):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, code, body, content_type):
            payload = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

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
                prepare_storage(status.settings)
                with closing(connect(status.settings.db)) as db:
                    if path == "/api/providers":
                        self._send(200, _json(dict(
                            providers=provider_health(db, status.settings.accounts())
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
            except (PriceError, ValueError) as exc:
                self._send(400, _json(dict(error=str(exc))), "application/json")
                return
            except Exception:
                self._send(503, "unavailable\n", "text/plain; charset=utf-8")
                return
            self._send(404, "not found\n", "text/plain; charset=utf-8")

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
