"""Overfitting check: compose messages for triggers that are NOT among the 30 canonical test pairs.

    .venv/bin/python tools/make_holdout.py --n 24 --out WORK/holdout            # fallback composer only
    .venv/bin/python tools/make_holdout.py --n 24 --out WORK/holdout --llm      # real LLM (needs a key; cached on disk)

Writes WORK/holdout/holdout_pairs.json (same shape as expanded/test_pairs.json) and WORK/holdout/holdout.jsonl
(test_id, body, cta, send_as, suppression_key, rationale, source). Triggers are picked round-robin across trigger kinds
so every playbook is exercised, never by merchant name or id.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from bot import compose_full  # noqa: E402
from grading import load_world  # noqa: E402


def pick(world: dict, n: int) -> list:
    used = {p["trigger_id"] for p in world["pairs"]}
    by_kind: dict = {}
    for tid in sorted(world["triggers"]):
        t = world["triggers"][tid]
        if tid in used or t.get("merchant_id") not in world["merchants"]:
            continue
        cid = t.get("customer_id")
        if cid and cid not in world["customers"]:
            continue
        by_kind.setdefault(t["kind"], []).append(t)
    out, i = [], 0
    kinds = sorted(by_kind)
    while len(out) < n and any(by_kind.values()):
        k = kinds[i % len(kinds)]
        i += 1
        if by_kind[k]:
            out.append(by_kind[k].pop(0))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=24)
    ap.add_argument("--out", required=True)
    ap.add_argument("--llm", action="store_true")
    a = ap.parse_args()
    world = load_world()
    os.makedirs(a.out, exist_ok=True)
    pairs, lines = [], []
    for i, t in enumerate(pick(world, a.n), 1):
        tid = f"H{i:02d}"
        m = world["merchants"][t["merchant_id"]]
        c = world["customers"].get(t.get("customer_id")) if t.get("customer_id") else None
        d = compose_full(world["cats"][m["category_slug"]], m, t, c, use_llm=True if a.llm else False)
        pairs.append({"test_id": tid, "trigger_id": t["id"], "merchant_id": t["merchant_id"], "customer_id": t.get("customer_id")})
        lines.append({"test_id": tid, "body": d.body, "cta": d.cta, "send_as": d.send_as, "suppression_key": d.suppression_key,
                      "rationale": d.rationale, "source": d.source, "kind": t["kind"], "skip_reason": d.skip_reason})
    json.dump({"pairs": pairs}, open(os.path.join(a.out, "holdout_pairs.json"), "w"), indent=1)
    with open(os.path.join(a.out, "holdout.jsonl"), "w") as f:
        for l in lines:
            f.write(json.dumps(l, ensure_ascii=False) + "\n")
    sendable = [l for l in lines if l["body"]]
    print(f"{len(lines)} holdout triggers ({len(sendable)} sendable, {len(lines) - len(sendable)} skipped) across "
          f"{len({l['kind'] for l in lines})} kinds -> {a.out}")
    for l in lines:
        if not l["body"]:
            print("  no message:", l["test_id"], l["kind"], "-", l["skip_reason"])


if __name__ == "__main__":
    main()
