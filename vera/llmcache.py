"""Persistent cache of LLM answers (JSON lines). For OFFLINE tools only (building submission.jsonl, grading runs).

Key = sha256(primary model + system prompt + user prompt + a hash of the 4 contexts). The same inputs therefore give
the same answer on every re-run, and a free-tier quota is never spent twice on the same message.

The live server never enables this: the challenge says nothing may survive teardown, and an answer is derived from
merchant / customer data. `Config.llm_cache_path` is empty unless an offline tool sets LLM_CACHE_PATH.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from typing import Optional


def key_of(model: str, system: str, user: str, extra: str = "") -> str:
    raw = "\x1f".join([model or "", system or "", user or "", extra or ""])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def contexts_hash(category: dict, merchant: dict, trigger: dict, customer: Optional[dict]) -> str:
    raw = json.dumps([category, merchant, trigger, customer], sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class DiskCache:
    def __init__(self, path: str) -> None:
        self.path = path
        self._d: dict = {}
        self._lock = threading.Lock()
        self.hits = 0
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                        self._d[r["key"]] = r
                    except Exception:
                        continue

    def get(self, key: str) -> Optional[dict]:
        with self._lock:
            r = self._d.get(key)
            if r is not None:
                self.hits += 1
            return r

    def put(self, key: str, data: dict, provider: str, model: str, usage: Optional[dict] = None) -> None:
        rec = {"key": key, "data": data, "provider": provider, "model": model, "usage": usage or {}}
        with self._lock:
            self._d[key] = rec
            d = os.path.dirname(self.path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def __len__(self) -> int:
        return len(self._d)
