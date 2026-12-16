"""Render the 30 canonical (trigger, merchant, customer) pairs with NO LLM and show the decision next to each.

    .venv/bin/python tools/run_pairs.py            # print everything
    .venv/bin/python tools/run_pairs.py --write    # also write submission.jsonl (draft)
    .venv/bin/python tools/run_pairs.py T03 T25    # only these test ids
"""
from __future__ import annotations

import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from bot import compose_full  # noqa: E402


def load_dir(sub: str, key: str) -> dict:
    out = {}
    for f in glob.glob(os.path.join(ROOT, "expanded", sub, "*.json")):
        d = json.load(open(f))
        out[d.get(key) or d.get("slug") or d.get("id")] = d
    return out


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    write = "--write" in sys.argv
    cats = load_dir("categories", "slug")
    merchants = load_dir("merchants", "merchant_id")
    customers = load_dir("customers", "customer_id")
    triggers = load_dir("triggers", "id")
    pairs = json.load(open(os.path.join(ROOT, "expanded", "test_pairs.json")))["pairs"]
    lines, bad, suppressed = [], 0, 0
    for p in pairs:
        if args and p["test_id"] not in args:
            continue
        t, m = triggers[p["trigger_id"]], merchants[p["merchant_id"]]
        c = customers.get(p["customer_id"]) if p.get("customer_id") else None
        d = compose_full(cats[m["category_slug"]], m, t, c, use_llm=("--llm" in sys.argv) or False)
        flag = "BAD" if d.validation else "OK" if d.sendable else "SUPPRESSED"
        bad += flag == "BAD"
        suppressed += flag == "SUPPRESSED"
        print(f"\n=== {p['test_id']}  {t['kind']}  | {m['identity']['name']} ({m['category_slug']}, {m['identity']['city']})"
              + (f" | customer {c['identity']['name']} lang={c['identity'].get('language_pref')}" if c else "")
              + f"  [{flag}]")
        print(f"send_as={d.send_as}  cta={d.cta}  consent={d.consent}  evidence={d.plan.evidence}  urgency={d.urgency}")
        print("BODY:", d.body if d.body else f"<no message: {d.skip_reason}>")
        print("WHY :", d.rationale)
        if d.validation:
            print("VALIDATOR:", "; ".join(d.validation))
        lines.append({"test_id": p["test_id"], "body": d.body, "cta": d.cta, "send_as": d.send_as,
                      "suppression_key": d.suppression_key, "rationale": d.rationale})
    print(f"\n{len(lines)} pairs, {suppressed} policy suppressions, {bad} validator flags")
    if write:
        with open(os.path.join(ROOT, "submission.jsonl"), "w") as f:
            for l in lines:
                f.write(json.dumps(l, ensure_ascii=False) + "\n")
        print("wrote submission.jsonl (draft)")


if __name__ == "__main__":
    main()
