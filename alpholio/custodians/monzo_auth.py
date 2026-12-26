"""Private, local OAuth for Monzo confidential clients. Never log the callback."""

import json
import os
import secrets
import tempfile
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

CALLBACK = "http://127.0.0.1:8765/callback"
BASE = "https://api.monzo.com"


class MonzoError(Exception):
    pass


def callback_code(path, expected, *, callback_path="/callback"):
    url = urlsplit(path)
    params = parse_qs(url.query)
    state = params.get("state", [])
    codes = params.get("code", [])
    if (url.path == callback_path and len(state) == len(codes) == 1
            and secrets.compare_digest(state[0].encode(), expected.encode())
            and "error" not in params):
        return codes[0]
    return None


def authorize_url(client_id, redirect_uri, state):
    return "https://auth.monzo.com/?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "state": state,
    })


def browser_login(client_id):
    nonce = secrets.token_urlsafe(32)
    url = authorize_url(client_id, CALLBACK, nonce)
    code = None

    class Callback(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def do_GET(self):
            nonlocal code
            if self.headers.get("Host") == "127.0.0.1:8765":
                code = callback_code(self.path, nonce)
            self.send_response(200 if code else 400)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b"Return to Alpholio and approve in Monzo." if code else b"Invalid callback.")

    with HTTPServer(("127.0.0.1", 8765), Callback) as server:
        server.timeout = 1
        print("Open this link on this computer and approve access in Monzo.", url, sep="\n", flush=True)
        end = time.monotonic() + 300
        while code is None and time.monotonic() < end:
            server.handle_request()
    if not code:
        raise MonzoError("Monzo approval timed out")
    return code


class Tokens:
    def __init__(self, path, client_id, secret, *, transport=None):
        self.path = Path(path)
        self.client_id = client_id
        self.secret = secret
        self.transport = transport

    def _save(self, data):
        with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False) as tmp:
            json.dump(data, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, self.path)
        os.chmod(self.path, 0o600)

    def access(self, *, code=None, rejected=None, redirect_uri=None):
        import fcntl

        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self.path.with_name(self.path.name + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if code:
                fields = dict(grant_type="authorization_code", code=code,
                              redirect_uri=redirect_uri or CALLBACK)
            else:
                if not self.path.is_file() or self.path.stat().st_mode & 0o077:
                    raise MonzoError("Monzo token file missing or permissions too broad")
                old = json.loads(self.path.read_text())
                if (old["access_token"] != rejected and old["expires_at"] > time.time() + 90):
                    return old["access_token"]
                fields = dict(grant_type="refresh_token", refresh_token=old["refresh_token"])
            with httpx.Client(base_url=BASE, timeout=20, transport=self.transport,
                              trust_env=False, follow_redirects=False) as client:
                response = client.post("/oauth2/token", data=dict(
                    client_id=self.client_id, client_secret=self.secret, **fields))
                if response.status_code != 200:
                    raise MonzoError("Monzo authorisation failed")
                result = response.json()
            if not result.get("refresh_token") or not result.get("access_token"):
                raise MonzoError("Monzo requires a confidential client")
            self._save(dict(access_token=result["access_token"], refresh_token=result["refresh_token"],
                            expires_at=time.time() + int(result["expires_in"])))
            return result["access_token"]
