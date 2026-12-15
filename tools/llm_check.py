"""Does the real LLM answer? Run this BEFORE you build or deploy. It fails loudly: exit code 0 only if EVERY sample line
was written by the LLM, not by the template fallback.

    .venv/bin/python tools/llm_check.py            # GEMINI_API_KEY (+ GROQ_API_KEY backup) from env or .env

Checks, in order: (1) a key and a model are configured, (2) one raw round-trip (key, model name, request parameters),
(3) three sample messages through the real pipeline with require_llm=True, (4) latency p50/p95 and 429 hits.
Costs a handful of free-tier requests. Prints no secrets.
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from bot import LLMRequired, compose_full, get_engine  # noqa: E402
from grading import load_world  # noqa: E402

SAMPLES = ("T22", "T01", "T28")


def main() -> int:
    eng = get_engine()
    cfg = eng.cfg
    eps = [f"{e.provider}:{e.model}" for e in eng.llm.endpoints]
    print("endpoints:", eps or "<none>", "| temperature:", cfg.llm_temperature, "| max_tokens:", cfg.llm_max_tokens,
          "| candidates:", cfg.llm_candidates)
    if not eng.llm.enabled:
        print("FAIL: LLM is OFF. Put GEMINI_API_KEY (and optionally GROQ_API_KEY) in .env. "
              "The template fallback would answer every message.")
        return 2

    r = eng.llm.complete('Reply with a JSON object {"body": "ok"} and nothing else.', "ping", ("body",), timeout=60)
    print("raw call:", "OK" if r.ok else f"FAIL ({r.error})", f"| provider={r.provider} model={r.model} {r.latency_ms} ms")
    if not r.ok:
        print("FAIL: key / model name / request shape is wrong, or the free quota is used up. Fix this first.")
        return 1

    world = load_world()
    bad = 0
    for tid in SAMPLES:
        p = next(p for p in world["pairs"] if p["test_id"] == tid)
        t, m = world["triggers"][p["trigger_id"]], world["merchants"][p["merchant_id"]]
        c = world["customers"].get(p["customer_id"]) if p.get("customer_id") else None
        try:
            d = compose_full(world["cats"][m["category_slug"]], m, t, c, use_llm=True, require_llm=True, budget_s=120)
            print(f"\n--- {tid} {t['kind']}  source={d.source} provider={d.provider}:{d.model}  validator={d.validation or 'clean'}")
            print(d.body)
        except LLMRequired as e:
            bad += 1
            print(f"\n--- {tid} {t['kind']}  FAIL: written by the template fallback. reason: {e}")
    print("\nllm summary:", json.dumps(eng.llm.summary(), ensure_ascii=False))
    print("engine stats:", json.dumps(eng.stats.as_dict(), ensure_ascii=False))
    if bad:
        print(f"\nFAIL: {bad}/{len(SAMPLES)} sample lines were template fallbacks.")
        return 1
    print("\nPASS: every sample line was written by the LLM.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
