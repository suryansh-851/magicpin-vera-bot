"""FastAPI server: 5 endpoints from the testing brief (+ teardown, + a counters-only /v1/stats).

Contract rules kept here:
  * malformed input is a 400 with a reason, never FastAPI's 422; /v1/tick and /v1/reply never answer 422/500
  * /v1/context: 200 accepted, 409 stale_version (same or lower version), 400 bad scope/body
  * /v1/healthz is all zeros at startup: nothing is preloaded
  * /v1/tick has a hard deadline; whatever is not ready gets its deterministic text, so it always answers in time
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from vera import config as config_mod
from vera import replies
from vera.state import BotState, parse_now
from vera.store import VALID_SCOPES
from vera.tick import precompose, run_tick

_ALLOWED_ACTIONS = ("send", "wait", "end")


def _iso_ms(d: Optional[dt.datetime] = None) -> str:
    d = d or dt.datetime.now(dt.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


async def _read_json(request: Request, limit: int):
    raw = bytearray()
    try:
        async with asyncio.timeout(3.0):
            async for chunk in request.stream():
                if len(raw) + len(chunk) > limit:
                    return None, "payload_too_large"
                raw.extend(chunk)
    except Exception:
        return None, "unreadable_body"
    try:
        v = json.loads(raw.decode("utf-8"), parse_constant=_invalid_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        return None, "invalid_json"
    if not isinstance(v, dict):
        return None, "invalid_body"
    nodes = [(v, 0)]
    while nodes:
        node, depth = nodes.pop()
        if depth > 64:
            return None, "body_too_deep"
        if isinstance(node, dict):
            nodes.extend((value, depth + 1) for value in node.values())
        elif isinstance(node, list):
            nodes.extend((value, depth + 1) for value in node)
    return v, None


def _invalid_constant(value: str):
    raise ValueError(f"Invalid JSON constant: {value}")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Non-finite number")
    return value


def create_app(cfg: Optional[config_mod.Config] = None, state: Optional[BotState] = None) -> FastAPI:
    cfg = cfg or config_mod.load()
    state = state or BotState(cfg)
    started_iso = _iso_ms()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            state.reset()
            await state.engine.llm.aclose()

    app = FastAPI(title="Vera bot", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.bot = state

    @app.exception_handler(RequestValidationError)
    async def _validation(_request, exc):  # never 422
        return JSONResponse({"accepted": False, "reason": "invalid_body", "details": "request could not be parsed"}, status_code=400)

    # -- context ---------------------------------------------------------------
    @app.post("/v1/context")
    async def context(request: Request):
        generation = state.generation
        body, err = await _read_json(request, cfg.max_body_bytes)
        if err:
            return JSONResponse({"accepted": False, "reason": err, "details": "body must be a JSON object under 500 KB"}, status_code=400)
        if state.generation != generation:
            return JSONResponse({"accepted": False, "reason": "evaluation_reset"}, status_code=409)
        scope, cid, version, payload = body.get("scope"), body.get("context_id"), body.get("version"), body.get("payload")
        if scope not in VALID_SCOPES:
            return JSONResponse({"accepted": False, "reason": "invalid_scope", "details": f"scope must be one of {list(VALID_SCOPES)}"}, status_code=400)
        if not isinstance(cid, str) or not cid.strip() or not cid.isprintable() or any(0xd800 <= ord(c) <= 0xdfff for c in cid):
            return JSONResponse({"accepted": False, "reason": "invalid_context_id", "details": "context_id must be a non-empty string"}, status_code=400)
        valid_version = type(version) is int or (type(version) is float and math.isfinite(version) and version.is_integer())
        if not valid_version or version < 0:
            return JSONResponse({"accepted": False, "reason": "invalid_version", "details": "version must be a non-negative integer"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"accepted": False, "reason": "invalid_payload", "details": "payload must be a JSON object"}, status_code=400)
        version = int(version)
        status, current = state.store.put(scope, cid, version, payload, body.get("delivered_at") if isinstance(body.get("delivered_at"), str) else None)
        if status == "stale":
            return JSONResponse({"accepted": False, "reason": "stale_version", "current_version": current}, status_code=409)
        state.observe_clock(parse_now(body.get("delivered_at")))
        if scope == "trigger" and cfg.precompose:
            precompose(state, cid)
        return {"accepted": True, "ack_id": f"ack_{cid}_v{version}", "stored_at": _iso_ms()}

    # -- tick ------------------------------------------------------------------
    @app.post("/v1/tick")
    async def tick(request: Request):
        generation = state.generation
        try:
            body, err = await _read_json(request, cfg.max_body_bytes)
            if err or body is None or state.generation != generation:
                return {"actions": []}
            now = parse_now(body.get("now")) or state.clock or dt.datetime.now(dt.timezone.utc)
            ids = body.get("available_triggers")
            ids = [i for i in ids if isinstance(i, str)] if isinstance(ids, list) else []
            actions = await asyncio.wait_for(run_tick(state, now, ids), timeout=min(8.0, cfg.tick_deadline_s + 0.3))
            return {"actions": actions[: cfg.max_actions]}
        except Exception:   # includes the outer timeout: an empty tick is always a valid answer
            return {"actions": []}

    # -- reply -----------------------------------------------------------------
    @app.post("/v1/reply")
    async def reply(request: Request):
        generation = state.generation
        safe_wait = {"action": "wait", "wait_seconds": 1800, "rationale": "Could not interpret the request; backing off."}
        try:
            body, err = await _read_json(request, cfg.max_body_bytes)
            if err or body is None or state.generation != generation:
                return safe_wait
            req = replies.Req.from_body(body, state.clock or dt.datetime.now(dt.timezone.utc))
            res = await asyncio.wait_for(replies.handle(state, req), timeout=min(26.0, cfg.reply_deadline_s))
            if not isinstance(res, dict) or res.get("action") not in _ALLOWED_ACTIONS:
                return safe_wait
            if res["action"] == "send" and not (isinstance(res.get("body"), str) and res["body"].strip()):
                return safe_wait
            return res
        except Exception:
            return safe_wait

    # -- health / identity / teardown ---------------------------------------------
    @app.get("/v1/healthz")
    async def healthz():
        return {"status": "ok", "uptime_seconds": int(time.time() - state.store.started), "contexts_loaded": state.store.counts()}

    @app.get("/v1/metadata")
    async def metadata():
        return {"team_name": cfg.team_name, "team_members": cfg.team_members,
                "model": cfg.llm_model if cfg.llm_enabled else "deterministic-fallback", "approach": cfg.approach,
                "contact_email": cfg.contact_email, "version": cfg.bot_version, "submitted_at": started_iso}

    @app.post("/v1/teardown")
    async def teardown():
        state.reset()
        return {"status": "ok", "wiped": True}

    @app.get("/v1/stats")
    async def stats():   # counters only, no payload data
        e = state.engine
        return {"engine": e.stats.as_dict(), "llm_calls": e.llm.calls, "llm_errors": e.llm.errors, "cache_entries": len(e.cache),
                "conversations": len(state.conversations), "suppression_keys_used": len(state.used_keys),
                "sent_by": dict(state.sent_sources), "llm": e.llm.summary()}

    @app.get("/")
    async def root():
        return {"status": "ok"}

    return app


app = create_app()
