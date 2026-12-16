"""Pipeline: Decision (fallback text already built) -> optional LLM wording -> validator -> retry once -> fallback.

The fallback body exists BEFORE the LLM is called, so the answer is never "late": if the LLM is off, slow, wrong
or rate-limited we return the deterministic text instantly. Nothing is silent: every Final says who wrote the text
(`source`), which provider/model, and WHY it is a fallback when it is (`reason`).
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional

from . import selector, validator, writer
from .cache import Cache
from .config import Config
from .decide import Decision
from .llm import LLM
from .semantic_verifier import Assessment, SemanticVerifier, audit_facts

_TRANSIENT_AUDITS = {"semantic_unavailable", "semantic_deadline", "semantic_invalid_response", "semantic_model_mismatch"}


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
        self.verifier_calls = 0
        self.verifier_outcomes: dict = {}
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
        self._cache_generation = 0
        self.verification_required = bool(cfg.verifier_base_url or cfg.verifier_model)
        self.verifier = None
        writers = {model.rsplit("/", 1)[-1].casefold() for model in (cfg.llm_model, cfg.backup_model)}
        if self.verification_required and cfg.verifier_model.rsplit("/", 1)[-1].casefold() not in writers:
            try:
                self.verifier = SemanticVerifier(cfg.verifier_base_url, cfg.verifier_model)
            except ValueError:
                pass  # A broken optional verifier setting keeps verified deterministic output available.

    def invalidate(self) -> None:
        self._cache_generation += 1
        self.cache.clear()
        self.stats = Stats()

    @property
    def model(self) -> str:
        return self.llm.model if self.llm.enabled else "fallback"

    @property
    def cache_identity(self) -> str:
        return f"{self.model}|{self.cfg.verifier_model}|{self.cfg.verifier_base_url}"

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
        return bool(d.sendable and self.llm.enabled and (not self.verification_required or self.verifier))

    def _fallback_before_writer(self, d: Decision) -> Final:
        reason = "semantic_config" if self.llm.enabled and self.verification_required else ""
        return self._fallback(d, reason=reason)

    def _angles(self) -> tuple:
        n = max(1, min(self.cfg.llm_candidates, len(writer.ANGLE_ORDER)))
        return writer.ANGLE_ORDER[:n] if n > 1 else ("",)

    def _choose(self, d: Decision, good: list, previous: tuple) -> Final:
        """good: list of (angle, body, attempt, LLMResult). One candidate wins; the fallback text competes too."""
        fallback_body = d.body if not previous or not self._judge(d, d.body, previous) else ""
        idx, body, scores = selector.pick([(a, b) for a, b, _, _ in good], d.plan.lead_numbers, fallback_body, decision=d)
        if idx < 0 or (self.verifier and body == fallback_body):
            reason = "selector_preferred_fallback" if idx < 0 else "writer_matched_fallback"
            final = self._fallback(d, reason=reason, attempts=good[0][2])
            final.candidates = scores
            return final
        _, _, attempt, res = good[idx]
        return Final(body, "llm", attempt, provider=res.provider, model=res.model, candidates=scores)

    def _record_audit(self, result: Assessment) -> None:
        outcomes = self.stats.verifier_outcomes
        outcomes[result.status] = outcomes.get(result.status, 0) + 1

    async def verify_rewrite(self, text: str, facts, timeout: float) -> Assessment:
        if not self.verifier or timeout < .1:
            return Assessment("deadline" if self.verifier else "config")
        generation = self._cache_generation
        self.stats.verifier_calls += 1
        result = await self.verifier.aaudit(text, facts, timeout)
        if generation == self._cache_generation:
            self._record_audit(result)
        return result

    def _verified_final(self, d: Decision, fin: Final, audit: Assessment) -> Final:
        if not audit.ok:
            fallback = self._fallback(d, attempts=fin.attempts, reason=f"semantic_{audit.status}")
            fallback.candidates = fin.candidates
            return fallback
        self.stats.llm_used += 1
        return fin

    def _audit_text(self, d: Decision, fin: Final) -> str:
        # The composer already inserted and checked this exact block.
        return fin.body.replace(d.plan.draft.strip(), "", 1) if d.plan.draft else fin.body

    def writer_budget(self, total: float) -> float:
        reserve = min(self.cfg.verifier_timeout_s, total / 2) if self.verifier else 0.0
        return total - reserve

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
            return self._fallback_before_writer(d)
        fields = writer.fields_for(d)
        budget = budget_s if budget_s is not None else min(28.0, self.cfg.llm_timeout_s)
        start = time.monotonic()
        deadline = start + self.writer_budget(budget)
        angles = self._angles()
        good: list = []
        errors: list = []
        llm_error = None
        for angle in angles:
            left = deadline - time.monotonic()
            if left <= 0.1:
                llm_error = "deadline"
                break
            r = self.llm.complete(writer.SYSTEM_PROMPT, writer.build_brief(d, angle=angle), fields, timeout=left,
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
            fin = self._choose(d, good, previous)
        elif errors and not llm_error and (left := deadline - time.monotonic()) > 0.1:
            r = self.llm.complete(writer.SYSTEM_PROMPT, writer.build_brief(d, errors, "", angle=angles[0]), fields, timeout=left,
                                  extra_key=(cache_key or "") + "|retry")
            self.stats.retries += 1
            if r.ok:
                body = writer.assemble(d, r.data)
                errs = self._judge(d, body, previous)
                if not errs:
                    fin = self._choose(d, [(angles[0], body, 2, r)], previous)
                else:
                    self.stats.llm_rejected += 1
                    fin = self._fallback(d, errs, None, attempts=2)
            else:
                self.stats.llm_failed += 1
                fin = self._fallback(d, errors, r.error, attempts=2)
        else:
            fin = self._fallback(d, errors, llm_error, attempts=1 if llm_error else 0)
        if fin.source == "llm":
            audit = Assessment("pass")
            if self.verifier:
                timeout = min(self.cfg.verifier_timeout_s, start + budget - time.monotonic())
                if timeout >= .1:
                    self.stats.verifier_calls += 1
                    audit = self.verifier.audit(self._audit_text(d, fin), audit_facts(d.ctx, d.plan), timeout)
                    self._record_audit(audit)
                else:
                    audit = Assessment("deadline")
            fin = self._verified_final(d, fin, audit)
        # a fallback caused by a transient API problem is not cached, so the next call can try the LLM again
        if cache_key and not (fin.source == "fallback" and (llm_error or fin.llm_error or fin.reason in _TRANSIENT_AUDITS)):
            self.cache.put(cache_key, fin)
        return fin

    # -- async (server) -----------------------------------------------------------
    async def compose_async(self, d: Decision, cache_key: Optional[str] = None, budget_s: Optional[float] = None,
                            previous: tuple = ()) -> Final:
        generation = self._cache_generation
        if not d.sendable:
            return Final("", "fallback", reason="nothing_to_send")
        if cache_key:
            hit = self.cache.get(cache_key)
            if hit:
                self.stats.cache_hits += 1
                return Final(hit.body, "cache", provider=hit.provider, model=hit.model, candidates=hit.candidates)
        if not self._can_use_llm(d):
            return self._fallback_before_writer(d)
        budget = budget_s if budget_s is not None else self.cfg.tick_deadline_s
        loop = asyncio.get_running_loop()
        start = loop.time()
        t_end = start + self.writer_budget(budget)
        fields = writer.fields_for(d)
        errors: list = []
        prev_text = ""
        llm_error = None
        for attempt in (1, 2):
            left = t_end - loop.time()
            if left < 0.15:
                llm_error = llm_error or "deadline"
                break
            if attempt == 2:
                self.stats.retries += 1
            try:
                async with asyncio.timeout(left):
                    r = await self.llm.acomplete(writer.SYSTEM_PROMPT, writer.build_brief(d, errors, prev_text), fields,
                                                 timeout=min(self.cfg.llm_timeout_s, left), extra_key=(cache_key or "") + f"|a{attempt}")
            except TimeoutError:
                llm_error = "deadline"
                break
            if generation != self._cache_generation:
                return Final("", "fallback", reason="evaluation_reset")
            if not r.ok:
                llm_error = r.error
                self.stats.llm_failed += 1
                break
            body = writer.assemble(d, r.data)
            errors = self._judge(d, body, previous)
            if not errors:
                fin = self._choose(d, [("", body, attempt, r)], previous)
                if fin.source == "llm":
                    audit = Assessment("pass")
                    if self.verifier:
                        timeout = min(self.cfg.verifier_timeout_s, start + budget - loop.time())
                        audit = await self.verify_rewrite(self._audit_text(d, fin), audit_facts(d.ctx, d.plan), timeout)
                        if generation != self._cache_generation:
                            return Final("", "fallback", reason="evaluation_reset")
                    fin = self._verified_final(d, fin, audit)
                if cache_key and fin.reason not in _TRANSIENT_AUDITS:
                    self.cache.put(cache_key, fin)
                return fin
            self.stats.llm_rejected += 1
            prev_text = body or ""
        if generation != self._cache_generation:
            return Final("", "fallback", reason="evaluation_reset")
        fin = self._fallback(d, errors, llm_error, attempts=2 if errors else 1)
        # a fallback caused by a transient API problem is not cached, so the next tick can try the LLM again
        if cache_key and not llm_error and generation == self._cache_generation:
            self.cache.put(cache_key, fin)
        return fin
