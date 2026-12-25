"""Read-only HTTP status page and health probes for a long-running process."""

import json
import threading
from contextlib import closing
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from alpholio.database import connect
from alpholio.sync import ingest_configured, prepare_storage

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Alpholio</title>
<style>
body{font:16px/1.4 sans-serif;margin:2rem;max-width:52rem}
table{border-collapse:collapse;width:100%}
th,td{border-bottom:1px solid #ccc;padding:.4rem;text-align:left}
.muted{color:#555}
</style></head><body>
<h1>Alpholio</h1>
<p class="muted">Read-only ledger. Amounts stay on this host. Sync runs from the configured accounts.</p>
%s
</body></html>
"""


def ready(settings):
    prepare_storage(settings)
    with closing(connect(settings.db)) as db:
        db.execute("SELECT 1")
    return True


def snapshot(settings):
    prepare_storage(settings)
    with closing(connect(settings.db)) as db:
        accounts = db.execute(
            "SELECT a.provider,a.label,s.observed_at,s.currency,s.total,s.cash,s.investments,"
            "(SELECT count(*) FROM positions p WHERE p.run=s.run) "
            "FROM accounts a LEFT JOIN snapshots s ON s.account=a.id AND s.observed_at=("
            "SELECT max(observed_at) FROM snapshots WHERE account=a.id) "
            "ORDER BY a.provider,a.label"
        ).fetchall()
        runs = db.execute(
            "SELECT provider,label,started_at,finished_at,error_type FROM sync_runs "
            "ORDER BY id DESC LIMIT 20"
        ).fetchall()
    return dict(
        accounts=[dict(provider=row[0], label=row[1], observed_at=row[2], currency=row[3],
                       total=row[4], cash=row[5], investments=row[6], positions=row[7])
                  for row in accounts],
        runs=[dict(provider=row[0], label=row[1], started_at=row[2], finished_at=row[3],
                   error=row[4]) for row in runs],
        configured=list(settings.accounts()),
        interval=settings.sync_interval,
    )


def render(data):
    rows = []
    for account in data["accounts"]:
        rows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                    "<td>%s</td><td>%s</td><td>%s</td></tr>" % tuple(
                        escape("" if value is None else str(value))
                        for value in (account["provider"], account["label"], account["observed_at"],
                                      account["currency"], account["total"], account["cash"],
                                      account["investments"], account["positions"])))
    table = ("<table><thead><tr><th>Provider</th><th>Label</th><th>Observed</th>"
             "<th>Currency</th><th>Total</th><th>Cash</th><th>Investments</th>"
             "<th>Positions</th></tr></thead><tbody>"
             + ("".join(rows) or "<tr><td colspan=8>No accounts ingested yet.</td></tr>")
             + "</tbody></table>")
    recent = "".join(
        "<li>%s %s %s %s</li>" % tuple(escape("" if value is None else str(value))
                                      for value in (run["started_at"], run["provider"],
                                                    run["label"], run["error"] or "ok"))
        for run in data["runs"]
    ) or "<li>No sync runs yet.</li>"
    configured = escape(", ".join(data["configured"]) or "none")
    return PAGE.replace("%s", table + "<h2>Recent syncs</h2><ul>" + recent + "</ul>"
                        + "<p class=muted>Configured sync accounts: " + configured + "</p>", 1)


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
            path = self.path.split("?", 1)[0]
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
            if path in ("/", "/api/status"):
                try:
                    data = snapshot(status.settings)
                except Exception:
                    self._send(503, "unavailable\n", "text/plain; charset=utf-8")
                    return
                if path == "/api/status":
                    self._send(200, json.dumps(data), "application/json")
                else:
                    self._send(200, render(data), "text/html; charset=utf-8")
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
