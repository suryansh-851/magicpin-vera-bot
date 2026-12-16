"""Build submission.jsonl with the REAL LLM (offline, paced for free-tier limits) and say how many lines are templates.

    .venv/bin/python tools/build_submission.py                      # 30 canonical pairs -> submission.jsonl
    .venv/bin/python tools/build_submission.py --strict             # exit 1 if even one line fell back to a template
    .venv/bin/python tools/build_submission.py --pairs WORK/holdout/holdout_pairs.json --out WORK/holdout/holdout.jsonl

Needs GEMINI_API_KEY (primary) and optionally GROQ_API_KEY (backup) in .env or the environment.
What it does differently from the live server:
  * 3 candidates per message (one per lead angle: stake / proof / question) and the selector picks one;
  * every LLM answer is written to a disk cache (LLM_CACHE_PATH, default .llm_cache/answers.jsonl, git/docker-ignored),
    so re-running never spends the free quota twice on the same message;
  * a 429 is waited out (up to LLM_429_WAIT_S) instead of giving up, with a generous per-message budget.
Writes a sidecar next to the output (<out>.sources.jsonl): source (llm|fallback), reason, provider, model per line.
Nothing falls back silently: the summary lists every fallback with its reason.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

os.environ.setdefault("LLM_CACHE_PATH", os.path.join(ROOT, ".llm_cache", "answers.jsonl"))
os.environ.setdefault("LLM_CANDIDATES", "3")

from bot import compose_full, get_engine  # noqa: E402
from grading import load_world  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs", default=os.path.join(ROOT, "expanded", "test_pairs.json"))
    ap.add_argument("--out", default=os.path.join(ROOT, "submission.jsonl"))
    ap.add_argument("--only", nargs="*", default=[], help="test ids to build (default: all)")
    ap.add_argument("--budget", type=float, default=300.0, help="seconds one message may take, 429 waits included")
    ap.add_argument("--strict", action="store_true", help="require an LLM for every sendable pair")
    ap.add_argument("--no-llm", action="store_true", help="generate validated deterministic output")
    a = ap.parse_args()

    eng = get_engine()
    cfg = eng.cfg
    eps = [f"{e.provider}:{e.model}" for e in eng.llm.endpoints]
    print("endpoints:", eps or "<none>", "| candidates:", cfg.llm_candidates, "| cache:", cfg.llm_cache_path)
    if not eng.llm.enabled or a.no_llm:
        print("Generating validated deterministic messages.")
        if a.strict:
            sys.exit(2)

    world = load_world()
    pairs = json.load(open(a.pairs))["pairs"]
    lines, side, t0 = [], [], time.time()
    for p in pairs:
        if a.only and p["test_id"] not in a.only:
            continue
        t = world["triggers"][p["trigger_id"]]
        m = world["merchants"][p["merchant_id"]]
        c = world["customers"].get(p["customer_id"]) if p.get("customer_id") else None
        d = compose_full(world["cats"][m["category_slug"]], m, t, c, use_llm=not a.no_llm, budget_s=a.budget)
        source = d.source if d.sendable else "suppressed"
        reason = d.source_reason if d.sendable else d.skip_reason or d.source_reason
        print(f"{p['test_id']:>4} {t['kind']:<28} {source:<10} {d.provider}:{d.model}"
              + (f"  [{reason}]" if source != "llm" else "")
              + (f"  cand={d.candidates}" if d.candidates else ""), flush=True)
        lines.append({"test_id": p["test_id"], "body": d.body, "cta": d.cta, "send_as": d.send_as,
                      "suppression_key": d.suppression_key, "rationale": d.rationale})
        side.append({"test_id": p["test_id"], "source": source, "reason": reason, "provider": d.provider,
                     "model": d.model, "candidates": d.candidates, "validator_errors": d.validation})

    with open(a.out, "w", encoding="utf-8") as f:
        for l in lines:
            f.write(json.dumps(l, ensure_ascii=False) + "\n")
    side_path = os.path.splitext(a.out)[0] + ".sources.jsonl"
    with open(side_path, "w", encoding="utf-8") as f:
        for s in side:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")

    n_llm = sum(1 for s in side if s["source"] == "llm")
    n_fb = [s for s in side if s["source"] in ("fallback", "cache")]
    n_suppressed = sum(1 for s in side if s["source"] == "suppressed")
    print(f"\nwrote {len(lines)} lines to {a.out} (sources: {side_path}) in {time.time() - t0:.0f}s")
    print(f"written by LLM: {n_llm} | deterministic fallback: {len(n_fb)} | suppressed: {n_suppressed}")
    for s in n_fb:
        print(f"  fallback {s['test_id']}: {s.get('reason')}")
    print("llm summary:", json.dumps(eng.llm.summary(), ensure_ascii=False))
    print("engine stats:", json.dumps(eng.stats.as_dict(), ensure_ascii=False))
    if a.strict and n_fb:
        sys.exit(1)


if __name__ == "__main__":
    main()
