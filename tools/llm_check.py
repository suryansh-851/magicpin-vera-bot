"""Probe configured models and exercise the writer using self-contained synthetic inputs."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import replace

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from bot import compose_full  # noqa: E402
from vera.config import load  # noqa: E402
from vera.engine import Engine  # noqa: E402
from vera.llm import LLM  # noqa: E402

QUOTA_HEADERS = (
    "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests", "x-ratelimit-reset-requests",
    "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens", "retry-after",
)


def sample_cases():
    for slug, name, signal, kind, payload in (
        ("pharmacies", "Demo Corner Pharmacy", "delivery_not_set_up", "perf_spike",
         {"metric": "calls", "window": "7d", "delta_pct": .27}),
        ("salons", "Demo Cedar Studio", "", "perf_dip",
         {"metric": "views", "window": "7d", "delta_pct": -.19}),
        ("gyms", "Demo Larch Gym", "", "active_planning_intent", {"intent_topic": "a trial class reminder"}),
    ):
        yield (
            {"slug": slug, "peer_stats": {"avg_calls_30d": 38}},
            {"merchant_id": f"demo-{slug}", "category_slug": slug,
             "identity": {"name": name, "owner_first_name": "Demo", "languages": ["en"]},
             "performance": {"window_days": 30, "views": 312, "calls": 14,
                             "delta_7d": {"calls_pct": .27, "views_pct": -.19}},
             "signals": [signal] if signal else []},
            {"id": f"demo-{kind}", "merchant_id": f"demo-{slug}", "kind": kind,
             "scope": "merchant", "urgency": 2, "payload": payload},
        )


def quota_observer(records: list):
    def record(response: httpx.Response) -> None:
        result = {"status": response.status_code}
        for key in QUOTA_HEADERS:
            value = response.headers.get(key, "")
            if re.fullmatch(r"[0-9dhms.]+", value):
                result[key] = value
        if response.status_code == 429:
            try:
                response.read()
                details = response.json().get("error", {}).get("details", [])
                violations = [
                    {"quota_id": v["quotaId"], "limit": int(v["quotaValue"])}
                    for d in details
                    for v in d.get("violations", [])
                    if re.fullmatch(r"[A-Za-z0-9_]{1,110}", v.get("quotaId", "")) and "quotaValue" in v
                ]
                if violations:
                    result["reported_quota_limits"] = violations
            except (AttributeError, TypeError, ValueError):
                pass
        records.append(result)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-only", action="store_true")
    args = parser.parse_args()
    cfg = replace(load(), llm_cache_path="")
    eng = Engine(cfg)
    if not eng.llm.enabled:
        print("No enabled LLM endpoint. Set GEMINI_API_KEY or GROQ_API_KEY.")
        return 2

    failures = 0
    for endpoint in eng.llm.endpoints:
        probe_cfg = replace(cfg, llm_provider=endpoint.provider, llm_api_key=endpoint.api_key,
                            llm_model=endpoint.model, llm_base_url=endpoint.base_url, llm_rpm=0,
                            backup_provider="", backup_api_key="", backup_model="")
        probe = LLM(probe_cfg)
        responses = []
        try:
            if endpoint.provider != "anthropic":
                probe._hx_sync = httpx.Client(event_hooks={"response": [quota_observer(responses)]})
            result = probe.complete("Return a JSON object only.", 'Reply with {"body":"ok"}.', timeout=12)
            passed = result.ok and result.data.get("body") == "ok"
            failures += not passed
            print(f"{endpoint.provider}:{endpoint.model} {'OK' if passed else result.error or 'invalid_shape'} "
                  f"{result.latency_ms} ms {json.dumps(responses)}", flush=True)
        finally:
            if probe._hx_sync is not None:
                probe._hx_sync.close()

    if args.probe_only:
        return 1 if failures else 0
    try:
        for category, merchant, trigger in sample_cases():
            start = time.monotonic()
            result = compose_full(category, merchant, trigger, use_llm=True, engine=eng, budget_s=8)
            elapsed = round(1000 * (time.monotonic() - start))
            clean = result.sendable and not result.validation
            failures += not clean
            print(f"{trigger['id']} validated={clean} source={result.source} provider={result.provider or '-'} "
                  f"duration_ms={elapsed} reason={result.source_reason.split(':')[0] or '-'}", flush=True)
        print("Provider metrics", json.dumps(eng.llm.summary()))
        print("Engine metrics", json.dumps(eng.stats.as_dict()))
    finally:
        if eng.llm._hx_sync is not None:
            eng.llm._hx_sync.close()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
