"""Thin Anthropic adapter (official SDK). Provider, model and key come from env vars.

Rules this file enforces:
  * the prompt/payload goes only to the LLM provider; it is never logged (only error classes + counters)
  * every failure is returned as a short error string, never raised, so the caller can fall back
  * no `temperature` is sent: current Claude models reject non-default sampling values, so run-to-run
    stability comes from the cache + validator + deterministic fallback instead
  * if the API rejects `output_config.format` or `effort` (older model), we drop that option once and remember it
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Optional

from .config import Config

try:  # the package is only needed when a key is configured
    import anthropic
except Exception:  # pragma: no cover
    anthropic = None  # type: ignore


@dataclass
class LLMResult:
    data: Optional[dict] = None
    error: Optional[str] = None      # short code, never contains prompt text
    usage: Optional[dict] = None

    @property
    def ok(self) -> bool:
        return self.data is not None


def _schema_for(fields: tuple) -> dict:
    return {"type": "object", "properties": {f: {"type": "string"} for f in fields},
            "required": list(fields), "additionalProperties": False}


_JSON_BLOCK = re.compile(r"\{.*\}", re.S)


def parse_json_text(text: str) -> Optional[dict]:
    """Strict JSON first; tolerate a ```json fence or stray prose around one object."""
    if not text:
        return None
    t = text.strip()
    cands = [t]
    m = _JSON_BLOCK.search(t)
    if m:
        cands.append(m.group(0))
    for cand in cands:
        try:
            v = json.loads(cand)
            if isinstance(v, dict):
                return v
        except Exception:
            continue
    return None


class LLM:
    def __init__(self, cfg: Config, client=None, async_client=None) -> None:
        self.cfg = cfg
        self.model = cfg.llm_model
        self.enabled = bool(cfg.llm_enabled and (anthropic is not None or client or async_client))
        self._client = client
        self._aclient = async_client
        self._sems: dict = {}
        self._use_format = cfg.llm_structured
        self._use_effort = bool(cfg.llm_effort)
        self.calls = 0
        self.errors = 0

    # -- plumbing ---------------------------------------------------------
    def _sync(self):
        if self._client is None:
            self._client = anthropic.Anthropic(api_key=self.cfg.llm_api_key, timeout=self.cfg.llm_timeout_s,
                                               max_retries=self.cfg.llm_max_retries)
        return self._client

    def _async(self):
        if self._aclient is None:
            self._aclient = anthropic.AsyncAnthropic(api_key=self.cfg.llm_api_key, timeout=self.cfg.llm_timeout_s,
                                                     max_retries=self.cfg.llm_max_retries)
        return self._aclient

    def _sem(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        s = self._sems.get(id(loop))
        if s is None:
            s = self._sems[id(loop)] = asyncio.Semaphore(self.cfg.llm_concurrency)
        return s

    def _kwargs(self, system: str, user: str, fields: tuple) -> dict:
        kw = dict(model=self.model, max_tokens=self.cfg.llm_max_tokens, system=system,
                  messages=[{"role": "user", "content": user}])
        oc: dict = {}
        if self._use_effort:
            oc["effort"] = self.cfg.llm_effort
        if self._use_format:
            oc["format"] = {"type": "json_schema", "schema": _schema_for(fields)}
        if oc:
            kw["output_config"] = oc
        return kw

    def _read(self, resp) -> LLMResult:
        usage = None
        try:
            u = resp.usage
            usage = {"in": getattr(u, "input_tokens", None), "out": getattr(u, "output_tokens", None)}
        except Exception:
            pass
        if getattr(resp, "stop_reason", None) == "refusal":
            return LLMResult(error="refusal", usage=usage)
        text = ""
        for b in getattr(resp, "content", None) or []:
            if getattr(b, "type", "") == "text":
                text = getattr(b, "text", "") or ""
                break
        data = parse_json_text(text)
        if data is None:
            return LLMResult(error="bad_json", usage=usage)
        return LLMResult(data=data, usage=usage)

    def _classify(self, e: Exception) -> tuple:
        """-> (error code, retry_without_option or None)"""
        if anthropic is None:
            return "error", None
        if isinstance(e, anthropic.BadRequestError):
            msg = str(getattr(e, "message", "") or e).lower()
            if self._use_format and ("output_config" in msg or "format" in msg or "json_schema" in msg):
                return "bad_request_format", "format"
            if self._use_effort and "effort" in msg:
                return "bad_request_effort", "effort"
            return "bad_request", None
        if isinstance(e, anthropic.AuthenticationError):
            return "auth", None
        if isinstance(e, anthropic.PermissionDeniedError):
            return "permission", None
        if isinstance(e, anthropic.NotFoundError):
            return "model_not_found", None
        if isinstance(e, anthropic.RateLimitError):
            return "rate_limited", None
        if isinstance(e, anthropic.APITimeoutError):
            return "timeout", None
        if isinstance(e, anthropic.APIConnectionError):
            return "connection", None
        if isinstance(e, anthropic.APIStatusError):
            return f"http_{getattr(e, 'status_code', 'x')}", None
        return "error", None

    # -- calls --------------------------------------------------------------
    async def acomplete(self, system: str, user: str, fields: tuple = ("body",), timeout: Optional[float] = None) -> LLMResult:
        if not self.enabled:
            return LLMResult(error="llm_disabled")
        async with self._sem():
            for _ in range(2):
                self.calls += 1
                try:
                    c = self._async()
                    if timeout:
                        c = c.with_options(timeout=max(1.0, timeout))
                    resp = await c.messages.create(**self._kwargs(system, user, fields))
                    r = self._read(resp)
                    if r.error:
                        self.errors += 1
                    return r
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    code, drop = self._classify(e)
                    if drop == "format":
                        self._use_format = False
                        continue
                    if drop == "effort":
                        self._use_effort = False
                        continue
                    self.errors += 1
                    return LLMResult(error=code)
        return LLMResult(error="error")

    def complete(self, system: str, user: str, fields: tuple = ("body",), timeout: Optional[float] = None) -> LLMResult:
        if not self.enabled:
            return LLMResult(error="llm_disabled")
        for _ in range(2):
            self.calls += 1
            try:
                c = self._sync()
                if timeout:
                    c = c.with_options(timeout=max(1.0, timeout))
                resp = c.messages.create(**self._kwargs(system, user, fields))
                r = self._read(resp)
                if r.error:
                    self.errors += 1
                return r
            except Exception as e:
                code, drop = self._classify(e)
                if drop == "format":
                    self._use_format = False
                    continue
                if drop == "effort":
                    self._use_effort = False
                    continue
                self.errors += 1
                return LLMResult(error=code)
        return LLMResult(error="error")
