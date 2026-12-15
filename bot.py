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


def compose_full(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None,
                 use_llm: Optional[bool] = None, engine: Optional[Engine] = None) -> Decision:
    """Whole Decision (plan, facts, validation errors). d.body is the final text; d.source says who wrote it.

    use_llm=None -> use the LLM when one is configured; False -> deterministic fallback only.
    """
    d = decide(category, merchant, trigger, customer)
    if use_llm is False or not d.sendable:
        return d
    eng = engine or get_engine()
    if not eng.llm.enabled:
        return d
    key = content_key(eng.model, category, merchant, trigger, customer)
    fin = eng.compose_sync(d, key)
    if fin.body:
        d.body, d.source = fin.body, fin.source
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
