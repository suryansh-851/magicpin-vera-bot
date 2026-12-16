"""Public entry point of the Vera bot.

    compose(category, merchant, trigger, customer=None) -> {body, cta, send_as, suppression_key, rationale}

The HTTP server (server.py) uses the very same decision engine, writer, validator and fallback, so what the
tests see is what the judge sees. With no LLM key configured the deterministic fallback composer answers.
`uvicorn bot:app` also works (the FastAPI app is created lazily, so importing `bot` stays light).
"""
from __future__ import annotations

from typing import Optional

from vera import config as config_mod
from vera.cache import content_key
from vera.decide import Decision, decide
from vera.engine import Engine

_engine: Optional[Engine] = None


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = Engine(config_mod.load())
    return _engine


class LLMRequired(RuntimeError):
    """require_llm=True and the message was not written by the LLM (the reason is in the message)."""


def compose_full(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None,
                 use_llm: Optional[bool] = None, engine: Optional[Engine] = None, require_llm: bool = False,
                 budget_s: Optional[float] = None) -> Decision:
    """Whole Decision (plan, facts, validation errors). d.body is the final text; d.source says who wrote it and
    d.source_reason says why it is a fallback when it is. Nothing falls back silently.

    use_llm=None -> use the LLM when one is configured; False -> deterministic fallback only.
    require_llm=True -> raise LLMRequired instead of returning a fallback (offline tools use this).
    budget_s -> seconds the LLM may take for this message, including waiting out a 429 (offline tools pass a big one).
    """
    eng = engine or get_engine()
    d = decide(category, merchant, trigger, customer, weights=eng.cfg.opportunity_weights)
    if not d.sendable:
        d.source, d.source_reason = "fallback", "nothing_to_send"
        return d
    if use_llm is False:
        d.source, d.source_reason = "fallback", "llm_not_requested"
        if require_llm:
            raise LLMRequired("llm_not_requested")
        return d
    key = content_key(eng.cache_identity, category, merchant, trigger, customer, d.body)
    fin = eng.compose_sync(d, key, budget_s=budget_s)
    if fin.body:
        d.body, d.source = fin.body, fin.source
    d.source_reason, d.provider, d.model, d.candidates = fin.reason, fin.provider, fin.model, fin.candidates
    if require_llm and d.source == "fallback":
        raise LLMRequired(d.source_reason or "fallback")
    return d


def compose(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None,
            use_llm: Optional[bool] = None, engine: Optional[Engine] = None) -> dict:
    d = compose_full(category, merchant, trigger, customer, use_llm, engine)
    out = {"body": d.body, "cta": d.cta, "send_as": d.send_as, "suppression_key": d.suppression_key,
           "rationale": d.rationale}
    if d.skip_reason:
        out["skip_reason"] = d.skip_reason
    return out


def __getattr__(name: str):  # lazy `app` for `uvicorn bot:app`
    if name == "app":
        from server import app  # noqa: WPS433 (imported on demand)
        return app
    raise AttributeError(name)
