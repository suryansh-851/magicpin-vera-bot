"""Small thread-safe LRU cache for composed messages.

Key = hash of (composer version, model, the version of every context that fed the message).
A new version of any of them gives a new key, so a stale message can never be served (invalidate-by-construction).
"""
from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from typing import Any, Optional

from . import COMPOSER_VERSION


def make_key(model: str, parts: Any) -> str:
    raw = json.dumps([COMPOSER_VERSION, model, parts], sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def content_key(model: str, category: dict, merchant: dict, trigger: dict, customer: Optional[dict],
                reference: str = "") -> str:
    """Used by bot.compose() where no store versions exist: hash the actual content."""
    return make_key(model, [category, merchant, trigger, customer, reference])


class Cache:
    def __init__(self, size: int = 4000) -> None:
        self._d: OrderedDict = OrderedDict()
        self._size = max(10, size)
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: str):
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                self.hits += 1
                return self._d[key]
            self.misses += 1
            return None

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._d[key] = value
            self._d.move_to_end(key)
            while len(self._d) > self._size:
                self._d.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._d.clear()
            self.hits = self.misses = 0

    def __len__(self) -> int:
        return len(self._d)
