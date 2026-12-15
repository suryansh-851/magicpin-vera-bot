"""Pipeline: Decision (fallback text already built) -> optional LLM wording -> validator -> retry once -> fallback.

The fallback body exists BEFORE the LLM is called, so the answer is never "late": if the LLM is off, slow, wrong
or rate-limited we return the deterministic text instantly.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional

from . import validator, writer
from .cache import Cache
from .config import Config
from .decide import Decision
from .llm import LLM


@dataclass
class Final:
    body: str
    source: str                       # "llm" | "fallback" | "cache"
    attempts: int = 0
    errors: list = field(default_factory=list)   # validator errors of the last rejected LLM attempt
    llm_error: Optional[str] = None


class Stats:
    def __init__(self) -> None:
        self.llm_used = 0
        self.fallback_used = 0
        self.llm_rejected = 0           # validator threw an LLM message away
        self.llm_failed = 0             # API error / bad JSON
        self.cache_hits = 0
        self.retries = 0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


class Engine:
    def __init__(self, cfg: Config, llm: Optional[LLM] = None, cache: Optional[Cache] = None) -> None:
        self.cfg = cfg
        self.llm = llm if llm is not None else LLM(cfg)
        self.cache = cache if cache is not None else Cache(cfg.cache_size)
        self.stats = Stats()

    @property
    def model(self) -> str:
        return self.llm.model if self.llm.enabled else "fallback"

    # -- shared helpers ------------------------------------------------------
    def _fallback(self, d: Decision, errors=None, llm_error=None, attempts=0) -> Final:
        self.stats.fallback_used += 1
        return Final(d.body, "fallback", attempts, errors or [], llm_error)

    def _judge(self, d: Decision, body: Optional[str], previous: tuple = ()) -> list:
        if not body:
            return ["empty or malformed model output"]
        return validator.check(body, d.ctx, d.plan, d.cta, previous=previous, relax_length=bool(d.plan.draft)).errors

    def _can_use_llm(self, d: Decision) -> bool:
        return bool(d.sendable and self.llm.enabled)

    # -- sync (bot.compose, tests) ---------------------------------------------
    def compose_sync(self, d: Decision, cache_key: Optional[str] = None, previous: tuple = ()) -> Final:
        if not d.sendable:
            return Final("", "fallback")
        if cache_key:
            hit = self.cache.get(cache_key)
            if hit:
                self.stats.cache_hits += 1
                return Final(hit.body, "cache")
        if not self._can_use_llm(d):
            return self._fallback(d)
        fields = writer.fields_for(d)
        errors: list = []
        prev_text = ""
        llm_error = None
        for attempt in (1, 2):
            if attempt == 2:
                self.stats.retries += 1
            r = self.llm.complete(writer.SYSTEM_PROMPT, writer.build_brief(d, errors, prev_text), fields,
                                  timeout=self.cfg.llm_timeout_s)
            if not r.ok:
                llm_error = r.error
                self.stats.llm_failed += 1
                break
            body = writer.assemble(d, r.data)
            errors = self._judge(d, body, previous)
            if not errors:
                self.stats.llm_used += 1
                fin = Final(body, "llm", attempt)
                if cache_key:
                    self.cache.put(cache_key, fin)
                return fin
            self.stats.llm_rejected += 1
            prev_text = body or ""
        fin = self._fallback(d, errors, llm_error, attempts=2 if errors else 1)
        if cache_key and not llm_error:
            self.cache.put(cache_key, fin)
        return fin

    # -- async (server) -----------------------------------------------------------
    async def compose_async(self, d: Decision, cache_key: Optional[str] = None, budget_s: Optional[float] = None,
                            previous: tuple = ()) -> Final:
        if not d.sendable:
            return Final("", "fallback")
        if cache_key:
            hit = self.cache.get(cache_key)
            if hit:
                self.stats.cache_hits += 1
                return Final(hit.body, "cache")
        if not self._can_use_llm(d):
            return self._fallback(d)
        budget = budget_s if budget_s is not None else self.cfg.tick_deadline_s
        loop = asyncio.get_running_loop()
        t_end = loop.time() + budget
        fields = writer.fields_for(d)
        errors: list = []
        prev_text = ""
        llm_error = None
        for attempt in (1, 2):
            left = t_end - loop.time()
            if left < 1.0:
                llm_error = llm_error or "deadline"
                break
            if attempt == 2:
                self.stats.retries += 1
            r = await self.llm.acomplete(writer.SYSTEM_PROMPT, writer.build_brief(d, errors, prev_text), fields,
                                         timeout=min(self.cfg.llm_timeout_s, left))
            if not r.ok:
                llm_error = r.error
                self.stats.llm_failed += 1
                break
            body = writer.assemble(d, r.data)
            errors = self._judge(d, body, previous)
            if not errors:
                self.stats.llm_used += 1
                fin = Final(body, "llm", attempt)
                if cache_key:
                    self.cache.put(cache_key, fin)
                return fin
            self.stats.llm_rejected += 1
            prev_text = body or ""
        fin = self._fallback(d, errors, llm_error, attempts=2 if errors else 1)
        # a fallback caused by a transient API problem is not cached, so the next tick can try the LLM again
        if cache_key and not llm_error:
            self.cache.put(cache_key, fin)
        return fin
