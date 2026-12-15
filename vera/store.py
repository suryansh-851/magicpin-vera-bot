"""Versioned in-memory context store.

Rules (from the testing brief + api examples):
  * key = (scope, context_id)
  * a higher version replaces the old one atomically
  * same or lower version -> rejected as 'stale_version' (HTTP 409), nothing changes
  * nothing is preloaded; teardown wipes everything
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

VALID_SCOPES = ("category", "merchant", "customer", "trigger")


@dataclass
class Entry:
    version: int
    payload: dict
    seq: int  # global arrival order -> lets the tick know what is "new"
    delivered_at: Optional[str]
    stored_wall: float


class ContextStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict = {}
        self._alias: dict = {}      # (scope, id found inside the payload) -> context_id
        self._seq = 0
        self.started = time.time()

    # -- writes ---------------------------------------------------------
    def put(self, scope: str, context_id: str, version: int, payload: dict,
            delivered_at: Optional[str] = None) -> tuple:
        """Returns ('ok', version) or ('stale', current_version)."""
        with self._lock:
            cur = self._data.get((scope, context_id))
            if cur is not None and cur.version >= version:
                return "stale", cur.version
            self._seq += 1
            # a single dict assignment = the atomic replace
            self._data[(scope, context_id)] = Entry(version, payload, self._seq, delivered_at, time.time())
            # the docs use the id inside the payload and the context_id interchangeably: accept both
            key = {"merchant": "merchant_id", "customer": "customer_id", "trigger": "id", "category": "slug"}.get(scope)
            inner = payload.get(key) if isinstance(payload, dict) and key else None
            if isinstance(inner, str) and inner and inner != context_id:
                self._alias[(scope, inner)] = context_id
            return "ok", version

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._alias.clear()
            self._seq = 0

    def resolve(self, scope: str, context_id: Any) -> Optional[str]:
        """exact id -> alias from a payload -> a unique stored id that starts with it (or the reverse)."""
        if not isinstance(context_id, str) or not context_id:
            return None
        if (scope, context_id) in self._data:
            return context_id
        a = self._alias.get((scope, context_id))
        if a and (scope, a) in self._data:
            return a
        if len(context_id) >= 5:
            cands = [cid for (sc, cid) in self._data.keys()
                     if sc == scope and (cid.startswith(context_id) or context_id.startswith(cid))]
            if len(cands) == 1:
                return cands[0]
        return None

    # -- reads ----------------------------------------------------------
    def get(self, scope: str, context_id: Any) -> Optional[dict]:
        rid = self.resolve(scope, context_id)
        e = self._data.get((scope, rid)) if rid else None
        return e.payload if e else None

    def entry(self, scope: str, context_id: Any) -> Optional[Entry]:
        rid = self.resolve(scope, context_id)
        return self._data.get((scope, rid)) if rid else None

    def version(self, scope: str, context_id: Any) -> int:
        e = self.entry(scope, context_id)
        return e.version if e else 0

    def seq(self, scope: str, context_id: Any) -> int:
        e = self.entry(scope, context_id)
        return e.seq if e else 0

    def max_seq(self) -> int:
        return self._seq

    def counts(self) -> dict:
        out = {s: 0 for s in VALID_SCOPES}
        with self._lock:
            for (scope, _cid) in self._data.keys():
                out[scope] = out.get(scope, 0) + 1
        return out

    def ids(self, scope: str) -> list:
        with self._lock:
            return [cid for (s, cid) in self._data.keys() if s == scope]

    def category_for(self, slug: Any) -> Optional[dict]:
        """Category is keyed by context_id, but merchants point at it by slug; accept either."""
        if not isinstance(slug, str):
            return None
        direct = self.get("category", slug)
        if direct is not None:
            return direct
        for cid in self.ids("category"):
            p = self.get("category", cid)
            if isinstance(p, dict) and p.get("slug") == slug:
                return p
        return None

    def customers_of(self, merchant_id: str) -> list:
        out = []
        for cid in self.ids("customer"):
            p = self.get("customer", cid)
            if isinstance(p, dict) and p.get("merchant_id") == merchant_id:
                out.append(p)
        return out
