"""Pipeline: Decision (fallback text already built) -> optional LLM wording -> validator -> retry once -> fallback.

The fallback body exists BEFORE the LLM is called, so the answer is never "late": if the LLM is off, slow, wrong
or rate-limited we return the deterministic text instantly. Nothing is silent: every Final says who wrote the text
(`source`), which provider/model, and WHY it is a fallback when it is (`reason`).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional

from . import selector, validator, writer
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
    reason: str = ""                  # why it is a fallback (empty for llm / cache)
    provider: str = ""
    model: str = ""
    candidates: dict = field(default_factory=dict)


class Stats:
    def __init__(self) -> None:
        self.llm_used = 0
        self.fallback_used = 0
        self.llm_rejected = 0           # validator threw an LLM message away
        self.llm_failed = 0             # API error / bad JSON
        self.cache_hits = 0
        self.retries = 0
        self.fallback_reasons: dict = {}

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _reason(llm_enabled: bool, errors: list, llm_error: Optional[str], sendable: bool = True) -> str:
    if not llm_enabled:
        return "llm_disabled: no provider key and model configured"
    if llm_error:
        return f"llm_error:{llm_error}"
    if errors:
        return "validator_rejected: " + "; ".join(errors[:2])
    return "no_llm_attempt"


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
    def _fallback(self, d: Decision, errors=None, llm_error=None, attempts=0, reason: str = "") -> Final:
        self.stats.fallback_used += 1
        why = reason or _reason(self.llm.enabled, errors or [], llm_error)
        key = why.split(":")[0] + (":" + why.split(":", 1)[1].strip().split(" ")[0] if why.startswith("llm_error:") else "")
        self.stats.fallback_reasons[key] = self.stats.fallback_reasons.get(key, 0) + 1
        return Final(d.body, "fallback", attempts, errors or [], llm_error, reason=why)

    def _judge(self, d: Decision, body: Optional[str], previous: tuple = ()) -> list:
        if not body:
            return ["empty or malformed model output"]
        return validator.check(body, d.ctx, d.plan, d.cta, previous=previous, relax_length=bool(d.plan.draft)).errors

    def _can_use_llm(self, d: Decision) -> bool:
        return bool(d.sendable and self.llm.enabled)

    def _angles(self) -> tuple:
        n = max(1, min(self.cfg.llm_candidates, len(writer.ANGLE_ORDER)))
        return writer.ANGLE_ORDER[:n] if n > 1 else ("",)

    def _choose(self, d: Decision, good: list, first_res) -> Final:
        """good: list of (angle, body, attempt, LLMResult). One candidate wins; the fallback text competes too."""
        if len(good) == 1:
            angle, body, attempt, res = good[0]
            self.stats.llm_used += 1
            return Final(body, "llm", attempt, provider=res.provider, model=res.model)
        idx, body, scores = selector.pick([(a, b) for a, b, _, _ in good], d.plan.lead_numbers, d.body)
        if idx < 0:
            return self._fallback(d, reason="selector_preferred_fallback", attempts=1)
        res = good[idx][3]
        self.stats.llm_used += 1
        return Final(body, "llm", 1, provider=res.provider, model=res.model, candidates=scores)

    # -- sync (bot.compose, tests, offline tools) --------------------------------------------
    def compose_sync(self, d: Decision, cache_key: Optional[str] = None, previous: tuple = (), budget_s: Optional[float] = None) -> Final:
        if not d.sendable:
            return Final("", "fallback", reason="nothing_to_send")
        if cache_key:
            hit = self.cache.get(cache_key)
            if hit:
                self.stats.cache_hits += 1
                return Final(hit.body, "cache", provider=hit.provider, model=hit.model, candidates=hit.candidates)
        if not self._can_use_llm(d):
            return self._fallback(d)
        fields = writer.fields_for(d)
        budget = budget_s or self.cfg.llm_timeout_s
        angles = self._angles()
        good: list = []
        errors: list = []
        llm_error = None
        for angle in angles:
            r = self.llm.complete(writer.SYSTEM_PROMPT, writer.build_brief(d, angle=angle), fields, timeout=budget,
                                  extra_key=(cache_key or "") + "|" + angle)
            if not r.ok:
                llm_error = r.error
                self.stats.llm_failed += 1
                if len(angles) > 1 and r.error in ("rate_limited", "quota_exhausted", "rate_limited_local", "deadline", "auth", "model_not_found"):
                    break                                     # no point hammering a limited provider
                continue
            body = writer.assemble(d, r.data)
            errs = self._judge(d, body, previous)
            if not errs:
                good.append((angle, body, 1, r))
            else:
                self.stats.llm_rejected += 1
                errors = errs
        if good:
            fin = self._choose(d, good, None)
        elif errors and not llm_error:
            r = self.llm.complete(writer.SYSTEM_PROMPT, writer.build_brief(d, errors, "", angle=angles[0]), fields, timeout=budget,
                                  extra_key=(cache_key or "") + "|retry")
            self.stats.retries += 1
            if r.ok:
                body = writer.assemble(d, r.data)
                errs = self._judge(d, body, previous)
                if not errs:
                    self.stats.llm_used += 1
                    fin = Final(body, "llm", 2, provider=r.provider, model=r.model)
                else:
                    self.stats.llm_rejected += 1
                    fin = self._fallback(d, errs, None, attempts=2)
            else:
                self.stats.llm_failed += 1
                fin = self._fallback(d, errors, r.error, attempts=2)
        else:
            fin = self._fallback(d, errors, llm_error, attempts=1 if llm_error else 0)
        # a fallback caused by a transient API problem is not cached, so the next call can try the LLM again
        if cache_key and not (fin.source == "fallback" and (llm_error or fin.llm_error)):
            self.cache.put(cache_key, fin)
        return fin

    # -- async (server) -----------------------------------------------------------
    async def compose_async(self, d: Decision, cache_key: Optional[str] = None, budget_s: Optional[float] = None,
                            previous: tuple = ()) -> Final:
        if not d.sendable:
            return Final("", "fallback", reason="nothing_to_send")
        if cache_key:
            hit = self.cache.get(cache_key)
            if hit:
                self.stats.cache_hits += 1
                return Final(hit.body, "cache", provider=hit.provider, model=hit.model, candidates=hit.candidates)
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
                                         timeout=min(self.cfg.llm_timeout_s, left), extra_key=(cache_key or "") + f"|a{attempt}")
            if not r.ok:
                llm_error = r.error
                self.stats.llm_failed += 1
                break
            body = writer.assemble(d, r.data)
            errors = self._judge(d, body, previous)
            if not errors:
                self.stats.llm_used += 1
                fin = Final(body, "llm", attempt, provider=r.provider, model=r.model)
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
