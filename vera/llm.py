"""LLM adapter: Gemini / Groq (OpenAI-compatible HTTP) and Anthropic (official SDK). Provider, model and key come from env vars.

Rules this file enforces:
  * the prompt/payload goes only to the configured LLM provider; it is never logged (only error codes + counters)
  * every failure is returned as a short error code, never raised, so the caller can say WHY it fell back
  * pacing: at most `rpm` requests a minute per provider; a 429 is waited out (Retry-After / retryDelay) while there is
    budget, a DAILY-quota 429 parks that provider for an hour and the backup takes over
  * temperature 0 is sent to OpenAI-compatible providers (dropped once, and remembered, if the API rejects it);
    Anthropic models reject sampling parameters, so nothing is sent there
  * a provider answer is cached on disk only when an offline tool sets LLM_CACHE_PATH (never in the live server)
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional

import httpx

from .config import Config
from .llmcache import DiskCache, key_of


@dataclass
class LLMResult:
    data: Optional[dict] = None
    error: Optional[str] = None      # short code, never contains prompt text
    usage: Optional[dict] = None
    provider: str = ""
    model: str = ""
    latency_ms: int = 0
    cached: bool = False
    waited_s: float = 0.0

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


# ----------------------------------------------------------------------------
# endpoints (primary, backup)
# ----------------------------------------------------------------------------


class Endpoint:
    def __init__(self, provider: str, model: str, api_key: str, base_url: str, rpm: float, cfg: Config) -> None:
        self.provider, self.model, self.api_key, self.base_url, self.rpm = provider, model, api_key, base_url, rpm
        self.use_temp = cfg.llm_temperature is not None and provider != "anthropic"
        self.temperature = cfg.llm_temperature
        self.use_format = bool(cfg.llm_structured)
        self.use_effort = bool(cfg.llm_effort)
        self.effort = cfg.llm_effort
        self.max_tokens = cfg.llm_max_tokens
        self.daily_cap = cfg.llm_rpd if provider == cfg.llm_provider else 0
        self._lock = threading.Lock()
        self._next_at = 0.0
        self.blocked_until = 0.0
        self._day = ""
        self._day_n = 0

    @property
    def usable(self) -> bool:
        return bool(self.api_key and self.model)

    def reserve(self, budget_left: float) -> Optional[float]:
        """Claim the next request slot. Returns seconds to wait, or None when waiting would eat the whole budget."""
        with self._lock:
            now = time.monotonic()
            if self.daily_cap:
                day = time.strftime("%Y-%m-%d", time.gmtime())
                if day != self._day:
                    self._day, self._day_n = day, 0
                if self._day_n >= self.daily_cap:
                    return None
            interval = 60.0 / self.rpm if self.rpm and self.rpm > 0 else 0.0
            start = max(now, self._next_at)
            wait = start - now
            if wait > max(0.0, budget_left - 0.5):
                return None
            self._next_at = start + interval
            self._day_n += 1
            return wait

    def push_back(self, seconds: float) -> None:
        with self._lock:
            self._next_at = max(self._next_at, time.monotonic() + seconds)


def parse_retry_seconds(headers, text: str) -> float:
    try:
        ra = headers.get("retry-after")
        if ra:
            return max(0.0, float(ra))
    except Exception:
        pass
    t = (text or "").lower()
    m = re.search(r'retrydelay"?\s*[:=]\s*"?(\d+(?:\.\d+)?)s', t)
    if m:
        return float(m.group(1))
    m = re.search(r"try again in\s+(?:(\d+)m(?!s))?\s*(?:(\d+(?:\.\d+)?)s)?\s*(?:(\d+(?:\.\d+)?)ms)?", t)
    if m and any(m.groups()):
        return (int(m.group(1) or 0) * 60) + float(m.group(2) or 0) + float(m.group(3) or 0) / 1000.0
    return 10.0


_DAILY = re.compile(r"per ?day|perday|\bdaily\b|\brpd\b|\btpd\b|requests per day|tokens per day")


class LLM:
    def __init__(self, cfg: Config, client=None, async_client=None) -> None:
        self.cfg = cfg
        self.model = cfg.llm_model
        self._client = client
        self._aclient = async_client
        self._sems: dict = {}
        self._hx_async: dict = {}
        self._hx_sync = None
        self.endpoints: list = []
        prim = Endpoint(cfg.llm_provider, cfg.llm_model, cfg.llm_api_key, cfg.llm_base_url, cfg.llm_rpm, cfg)
        if prim.usable:
            self.endpoints.append(prim)
        if cfg.backup_provider and cfg.backup_api_key and cfg.backup_model:
            self.endpoints.append(Endpoint(cfg.backup_provider, cfg.backup_model, cfg.backup_api_key,
                                           cfg.backup_base_url, cfg.backup_rpm, cfg))
        self._anthropic = None
        if cfg.llm_enabled and any(ep.provider == "anthropic" for ep in self.endpoints):
            try:
                import anthropic
            except Exception:  # The SDK is optional for the other providers.
                pass
            else:
                self._anthropic = anthropic
        needs_sdk = bool(self.endpoints) and self.endpoints[0].provider == "anthropic"
        self.enabled = bool(cfg.llm_enabled and (not needs_sdk or self._anthropic is not None or client or async_client))
        self.disk = DiskCache(cfg.llm_cache_path) if cfg.llm_cache_path else None
        self.calls = 0
        self.http_requests: dict = {}
        self.errors = 0
        self.rate_limit_hits = 0
        self.log: list = []

    # -- bookkeeping --------------------------------------------------------
    def _record(self, r: LLMResult) -> None:
        self.calls += 0 if r.cached else 1
        if r.error:
            self.errors += 1
        if len(self.log) < 20000:
            self.log.append({"provider": r.provider, "model": r.model, "ok": r.ok, "error": r.error,
                             "latency_ms": r.latency_ms, "waited_s": round(r.waited_s, 2), "cached": r.cached})

    def summary(self) -> dict:
        """Per provider: calls, errors, latency p50/p95 of successful non-cached calls, time spent waiting on 429s."""
        out: dict = {}
        for e in self.log:
            k = f"{e['provider']}:{e['model']}"
            s = out.setdefault(k, {"calls": 0, "ok": 0, "cached": 0, "errors": {}, "lat": [], "waited_s": 0.0})
            if e["cached"]:
                s["cached"] += 1
                continue
            s["calls"] += 1
            s["waited_s"] += e["waited_s"]
            if e["ok"]:
                s["ok"] += 1
                s["lat"].append(e["latency_ms"])
            else:
                s["errors"][e["error"]] = s["errors"].get(e["error"], 0) + 1
        for s in out.values():
            lat = sorted(s.pop("lat"))
            s["latency_ms_p50"] = lat[len(lat) // 2] if lat else None
            s["latency_ms_p95"] = lat[min(len(lat) - 1, int(0.95 * len(lat)))] if lat else None
            s["waited_s"] = round(s["waited_s"], 1)
        return {"providers": out, "rate_limit_hits": self.rate_limit_hits,
                "openai_http_requests": dict(self.http_requests)}

    def _count_http_request(self, ep: Endpoint) -> None:
        key = f"{ep.provider}:{ep.model}"
        self.http_requests[key] = self.http_requests.get(key, 0) + 1

    # -- plumbing -----------------------------------------------------------
    def _sem(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        s = self._sems.get(id(loop))
        if s is None:
            s = self._sems[id(loop)] = asyncio.Semaphore(self.cfg.llm_concurrency)
        return s

    def _hx(self):
        if self._hx_sync is None:
            self._hx_sync = httpx.Client()
        return self._hx_sync

    def _ahx(self):
        loop = asyncio.get_running_loop()
        c = self._hx_async.get(id(loop))
        if c is None:
            c = self._hx_async[id(loop)] = httpx.AsyncClient()
        return c

    async def aclose(self) -> None:
        loop_key = id(asyncio.get_running_loop())
        client = self._hx_async.pop(loop_key, None)
        if client is not None:
            await client.aclose()
        self._sems.pop(loop_key, None)
        if close := getattr(self._aclient, "close", None):
            await close()
            self._aclient = None

    # -- OpenAI-compatible (Gemini, Groq) -------------------------------------------
    @staticmethod
    def _oa_url(ep: Endpoint) -> str:
        return ep.base_url.rstrip("/") + "/chat/completions"

    @staticmethod
    def _oa_headers(ep: Endpoint) -> dict:
        return {"Authorization": f"Bearer {ep.api_key}", "Content-Type": "application/json"}

    @staticmethod
    def _oa_payload(ep: Endpoint, system: str, user: str) -> dict:
        body = {"model": ep.model, "max_tokens": ep.max_tokens,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if ep.use_temp and ep.temperature is not None:
            body["temperature"] = ep.temperature
        if ep.use_format:
            body["response_format"] = {"type": "json_object"}
        if ep.use_effort and ep.effort:
            body["reasoning_effort"] = ep.effort
        return body

    def _oa_interpret(self, ep: Endpoint, resp) -> tuple:
        """-> ('ok', data, usage) | ('drop', option) | ('wait', seconds, daily) | ('transient', code) | ('error', code)"""
        st = resp.status_code
        text = ""
        try:
            text = resp.text or ""
        except Exception:
            pass
        if st == 200:
            try:
                j = resp.json()
                ch = (j.get("choices") or [{}])[0]
                content = (ch.get("message") or {}).get("content") or ""
                u = j.get("usage") or {}
                usage = {"in": u.get("prompt_tokens"), "out": u.get("completion_tokens")}
            except Exception:
                return ("error", "bad_response")
            if ch.get("finish_reason") == "length" and not content.strip():
                return ("error", "truncated")          # all tokens went into thinking
            data = parse_json_text(content)
            if data is None:
                return ("error", "truncated" if ch.get("finish_reason") == "length" else "bad_json")
            return ("ok", data, usage)
        low = text[:2000].lower()
        if st == 400:
            if ep.use_temp and "temperature" in low:
                return ("drop", "temp")
            if ep.use_format and ("response_format" in low or "json_object" in low or "json mode" in low):
                return ("drop", "format")
            if ep.use_effort and ("reasoning" in low or "effort" in low or "thinking" in low):
                return ("drop", "effort")
            return ("error", "bad_request")
        if st == 401:
            return ("error", "auth")
        if st == 403:
            return ("error", "permission")
        if st == 404:
            return ("error", "model_not_found")
        if st == 429:
            self.rate_limit_hits += 1
            return ("wait", parse_retry_seconds(resp.headers, text), bool(_DAILY.search(low)))
        if st in (500, 502, 503, 504):
            return ("transient", f"http_{st}")           # overloaded / blip: one short retry on the same provider, then the backup
        return ("error", f"http_{st}")

    @staticmethod
    def _drop(ep: Endpoint, what: str) -> None:
        if what == "temp":
            ep.use_temp = False
        elif what == "format":
            ep.use_format = False
        elif what == "effort":
            ep.use_effort = False

    async def _oa_async(self, ep: Endpoint, system: str, user: str, deadline: float) -> LLMResult:
        loop = asyncio.get_running_loop()
        waited, last, blips = 0.0, "error", 0
        for _ in range(5):
            left = deadline - loop.time()
            if left < 0.8:
                return LLMResult(error="deadline" if last == "error" else last, waited_s=waited)
            if ep.blocked_until > time.monotonic():
                return LLMResult(error="quota_exhausted", waited_s=waited)
            w = ep.reserve(left)
            if w is None:
                return LLMResult(error="rate_limited_local", waited_s=waited)
            if w:
                await asyncio.sleep(w)
                waited += w
            left = deadline - loop.time()
            try:
                self._count_http_request(ep)
                resp = await self._ahx().post(self._oa_url(ep), headers=self._oa_headers(ep),
                                              json=self._oa_payload(ep, system, user), timeout=max(1.0, left))
            except httpx.TimeoutException:
                return LLMResult(error="timeout", waited_s=waited)
            except httpx.HTTPError:
                return LLMResult(error="connection", waited_s=waited)
            res = self._oa_interpret(ep, resp)
            if res[0] == "ok":
                return LLMResult(data=res[1], usage=res[2], waited_s=waited)
            if res[0] == "drop":
                self._drop(ep, res[1])
                continue
            if res[0] == "transient":
                blips += 1
                if blips > 1 or deadline - loop.time() < 4.0:
                    return LLMResult(error=res[1], waited_s=waited)
                await asyncio.sleep(2.0)
                waited += 2.0
                continue
            if res[0] == "wait":
                secs, daily = res[1], res[2]
                if daily:
                    ep.blocked_until = time.monotonic() + 3600
                    return LLMResult(error="quota_exhausted", waited_s=waited)
                secs = min(secs, self.cfg.llm_429_wait_s)
                last = "rate_limited"
                if secs > deadline - loop.time() - 1.0:
                    return LLMResult(error="rate_limited", waited_s=waited)
                ep.push_back(secs)
                await asyncio.sleep(secs + 0.25)
                waited += secs + 0.25
                continue
            return LLMResult(error=res[1], waited_s=waited)
        return LLMResult(error=last, waited_s=waited)

    def _oa_sync(self, ep: Endpoint, system: str, user: str, deadline: float) -> LLMResult:
        waited, last, blips = 0.0, "error", 0
        for _ in range(5):
            left = deadline - time.monotonic()
            if left < 0.8:
                return LLMResult(error="deadline" if last == "error" else last, waited_s=waited)
            if ep.blocked_until > time.monotonic():
                return LLMResult(error="quota_exhausted", waited_s=waited)
            w = ep.reserve(left)
            if w is None:
                return LLMResult(error="rate_limited_local", waited_s=waited)
            if w:
                time.sleep(w)
                waited += w
            left = deadline - time.monotonic()
            try:
                self._count_http_request(ep)
                resp = self._hx().post(self._oa_url(ep), headers=self._oa_headers(ep),
                                       json=self._oa_payload(ep, system, user), timeout=max(1.0, left))
            except httpx.TimeoutException:
                return LLMResult(error="timeout", waited_s=waited)
            except httpx.HTTPError:
                return LLMResult(error="connection", waited_s=waited)
            res = self._oa_interpret(ep, resp)
            if res[0] == "ok":
                return LLMResult(data=res[1], usage=res[2], waited_s=waited)
            if res[0] == "drop":
                self._drop(ep, res[1])
                continue
            if res[0] == "transient":
                blips += 1
                if blips > 1 or deadline - time.monotonic() < 4.0:
                    return LLMResult(error=res[1], waited_s=waited)
                time.sleep(2.0)
                waited += 2.0
                continue
            if res[0] == "wait":
                secs, daily = res[1], res[2]
                if daily:
                    ep.blocked_until = time.monotonic() + 3600
                    return LLMResult(error="quota_exhausted", waited_s=waited)
                secs = min(secs, self.cfg.llm_429_wait_s)
                last = "rate_limited"
                if secs > deadline - time.monotonic() - 1.0:
                    return LLMResult(error="rate_limited", waited_s=waited)
                ep.push_back(secs)
                time.sleep(secs + 0.25)
                waited += secs + 0.25
                continue
            return LLMResult(error=res[1], waited_s=waited)
        return LLMResult(error=last, waited_s=waited)

    # -- Anthropic (official SDK) ------------------------------------------------------
    def _a_sync_client(self):
        if self._client is None:
            self._client = self._anthropic.Anthropic(api_key=self.cfg.llm_api_key, timeout=self.cfg.llm_timeout_s,
                                                    max_retries=self.cfg.llm_max_retries)
        return self._client

    def _a_async_client(self):
        if self._aclient is None:
            self._aclient = self._anthropic.AsyncAnthropic(api_key=self.cfg.llm_api_key, timeout=self.cfg.llm_timeout_s,
                                                          max_retries=self.cfg.llm_max_retries)
        return self._aclient

    def _a_kwargs(self, ep: Endpoint, system: str, user: str, fields: tuple) -> dict:
        kw = dict(model=ep.model, max_tokens=ep.max_tokens, system=system, messages=[{"role": "user", "content": user}])
        oc: dict = {}
        if ep.use_effort and ep.effort:
            oc["effort"] = ep.effort
        if ep.use_format:
            oc["format"] = {"type": "json_schema", "schema": _schema_for(fields)}
        if oc:
            kw["output_config"] = oc
        return kw

    def _a_read(self, resp) -> LLMResult:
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

    def _a_classify(self, ep: Endpoint, e: Exception) -> tuple:
        sdk = self._anthropic
        if sdk is None:
            return "error", None
        if isinstance(e, sdk.BadRequestError):
            msg = str(getattr(e, "message", "") or e).lower()
            if ep.use_format and ("output_config" in msg or "format" in msg or "json_schema" in msg):
                return "bad_request_format", "format"
            if ep.use_effort and "effort" in msg:
                return "bad_request_effort", "effort"
            return "bad_request", None
        if isinstance(e, sdk.AuthenticationError):
            return "auth", None
        if isinstance(e, sdk.PermissionDeniedError):
            return "permission", None
        if isinstance(e, sdk.NotFoundError):
            return "model_not_found", None
        if isinstance(e, sdk.RateLimitError):
            self.rate_limit_hits += 1
            return "rate_limited", None
        if isinstance(e, sdk.APITimeoutError):
            return "timeout", None
        if isinstance(e, sdk.APIConnectionError):
            return "connection", None
        if isinstance(e, sdk.APIStatusError):
            return f"http_{getattr(e, 'status_code', 'x')}", None
        return "error", None

    async def _a_async(self, ep: Endpoint, system: str, user: str, fields: tuple, left: float) -> LLMResult:
        for _ in range(2):
            try:
                c = self._a_async_client().with_options(timeout=max(1.0, left))
                return self._a_read(await c.messages.create(**self._a_kwargs(ep, system, user, fields)))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                code, drop = self._a_classify(ep, e)
                if drop:
                    self._drop(ep, drop)
                    continue
                return LLMResult(error=code)
        return LLMResult(error="error")

    def _a_sync(self, ep: Endpoint, system: str, user: str, fields: tuple, left: float) -> LLMResult:
        for _ in range(2):
            try:
                c = self._a_sync_client().with_options(timeout=max(1.0, left))
                return self._a_read(c.messages.create(**self._a_kwargs(ep, system, user, fields)))
            except Exception as e:
                code, drop = self._a_classify(ep, e)
                if drop:
                    self._drop(ep, drop)
                    continue
                return LLMResult(error=code)
        return LLMResult(error="error")

    # -- public calls ---------------------------------------------------------------------
    def _cached(self, system: str, user: str, extra_key: str):
        if self.disk is None:                 # NB: an empty DiskCache is falsy (it has __len__), so never test `not self.disk`
            return None, None
        ck = key_of(self.model, system, user, extra_key)
        hit = self.disk.get(ck)
        if hit:
            return ck, LLMResult(data=hit["data"], usage=hit.get("usage"), provider=hit.get("provider", ""),
                                 model=hit.get("model", ""), cached=True)
        return ck, None

    def _finish(self, r: LLMResult, ep: Endpoint, t0: float, ck: Optional[str], clock: float) -> LLMResult:
        r.provider, r.model = ep.provider, ep.model
        r.latency_ms = int((clock - t0) * 1000)
        if r.ok and self.disk is not None and ck:
            self.disk.put(ck, r.data, r.provider, r.model, r.usage)
        return r

    async def acomplete(self, system: str, user: str, fields: tuple = ("body",), timeout: Optional[float] = None,
                        extra_key: str = "") -> LLMResult:
        if not self.enabled or not self.endpoints:
            return LLMResult(error="llm_disabled")
        ck, hit = self._cached(system, user, extra_key)
        if hit:
            self._record(hit)
            return hit
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        deadline = t0 + (self.cfg.llm_timeout_s if timeout is None else timeout)
        try:
            async with asyncio.timeout_at(deadline), self._sem():
                for i, ep in enumerate(self.endpoints):
                    start = loop.time()
                    # Give a configured backup a chance inside short live request budgets.
                    cutoff = deadline if i == len(self.endpoints) - 1 else deadline - min(2.0, (deadline - start) / 3)
                    try:
                        async with asyncio.timeout_at(cutoff):
                            if ep.provider == "anthropic":
                                r = await self._a_async(ep, system, user, fields, cutoff - start)
                            else:
                                r = await self._oa_async(ep, system, user, cutoff)
                    except TimeoutError:
                        r = LLMResult(error="timeout")
                    r = self._finish(r, ep, start, ck, loop.time())
                    self._record(r)
                    if r.ok:
                        return r
                return r
        except TimeoutError:
            return LLMResult(error="deadline", latency_ms=int((loop.time() - t0) * 1000))

    def complete(self, system: str, user: str, fields: tuple = ("body",), timeout: Optional[float] = None,
                 extra_key: str = "") -> LLMResult:
        if not self.enabled or not self.endpoints:
            return LLMResult(error="llm_disabled")
        ck, hit = self._cached(system, user, extra_key)
        if hit:
            self._record(hit)
            return hit
        t0 = time.monotonic()
        deadline = t0 + (timeout or self.cfg.llm_timeout_s)
        r = LLMResult(error="error")
        for ep in self.endpoints:
            if time.monotonic() >= deadline:
                break
            if ep.provider == "anthropic":
                r = self._a_sync(ep, system, user, fields, deadline - time.monotonic())
            else:
                r = self._oa_sync(ep, system, user, deadline)
            r = self._finish(r, ep, t0, ck, time.monotonic())
            if r.ok:
                break
            self._record(r)
        if r.ok:
            self._record(r)
        return r
