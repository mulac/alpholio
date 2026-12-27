"""In-memory LRU caches keyed by ledger, price and macro data versions."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from pathlib import Path

DEFAULT_MAXSIZE = 64
DEFAULT_TTL = 3600


class RuntimeCache:
    def __init__(self, *, maxsize=DEFAULT_MAXSIZE, ttl=DEFAULT_TTL):
        self.maxsize = maxsize
        self.ttl = ttl
        self._lock = threading.Lock()
        self._stores = {}
        self.hits = 0
        self.misses = 0

    def _bucket(self, namespace):
        store = self._stores.get(namespace)
        if store is None:
            store = OrderedDict()
            self._stores[namespace] = store
        return store

    def get(self, namespace, key):
        now = time.monotonic()
        with self._lock:
            store = self._bucket(namespace)
            item = store.get(key)
            if item is None:
                self.misses += 1
                return None
            expires, value = item
            if expires < now:
                store.pop(key, None)
                self.misses += 1
                return None
            store.move_to_end(key)
            self.hits += 1
            return value

    def set(self, namespace, key, value):
        expires = time.monotonic() + self.ttl
        with self._lock:
            store = self._bucket(namespace)
            store[key] = (expires, value)
            store.move_to_end(key)
            while len(store) > self.maxsize:
                store.popitem(last=False)
        return value

    def clear(self, namespace=None):
        with self._lock:
            if namespace is None:
                self._stores.clear()
            else:
                self._stores.pop(namespace, None)
            self.hits = 0
            self.misses = 0

    def stats(self):
        with self._lock:
            return dict(
                hits=self.hits,
                misses=self.misses,
                sizes={name: len(store) for name, store in self._stores.items()},
            )


CACHE = RuntimeCache()
PRICE_GENERATION = 0
MACRO_GENERATION = 0


def bump_price_generation():
    global PRICE_GENERATION
    PRICE_GENERATION += 1
    CACHE.clear("prices")
    CACHE.clear("compare")
    return PRICE_GENERATION


def bump_macro_generation():
    global MACRO_GENERATION
    MACRO_GENERATION += 1
    CACHE.clear("macro")
    CACHE.clear("prices")
    CACHE.clear("compare")
    return MACRO_GENERATION


def reset_runtime_cache():
    global PRICE_GENERATION, MACRO_GENERATION
    CACHE.clear()
    PRICE_GENERATION = 0
    MACRO_GENERATION = 0


def invalidate_runtime(*, prices=False, macro=False):
    CACHE.clear("compare")
    if prices:
        bump_price_generation()
    if macro:
        bump_macro_generation()


def file_stamp(path):
    if not path:
        return None
    target = Path(path)
    try:
        stat = target.stat()
    except OSError:
        return None
    return (str(target), stat.st_mtime_ns, stat.st_size)


def ledger_fingerprint(db):
    """Fingerprint the economic fields used in a comparison, within its read transaction."""
    digest = hashlib.sha256()
    for query in (
        "SELECT id, provider, label FROM accounts ORDER BY id",
        """SELECT e.account, e.external_id, e.kind, e.occurred_at, e.amount, e.currency,
                  d.flow_type, d.status, d.fx_to_base, d.fx_target, d.excluded, d.exclude_locked,
                  d.transfer_pair_id, d.internal_transfer, d.category, d.description
           FROM events e LEFT JOIN event_details d USING(account, external_id)
           ORDER BY e.account, e.external_id""",
        """SELECT account, observed_at, currency, total, cash, investments
           FROM snapshots ORDER BY account, observed_at""",
    ):
        for row in db.execute(query):
            digest.update(repr(tuple(row)).encode())
    return digest.digest()


def price_fingerprint(db=None, *, csv_path=None, cache_path=None):
    sqlite = None
    if db is not None:
        try:
            meta = {key: value for key, value in db.execute(
                "SELECT key, value FROM market_price_meta"
            )}
            count = db.execute("SELECT count(*) FROM market_prices").fetchone()[0]
            sqlite = (meta.get("last_refresh"), meta.get("last_source"), count)
        except Exception:
            sqlite = None
    return (PRICE_GENERATION, sqlite, file_stamp(csv_path), file_stamp(cache_path))


def macro_fingerprint(cache_path=None):
    return (MACRO_GENERATION, file_stamp(cache_path) or ("fallback",))
