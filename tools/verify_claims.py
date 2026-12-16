"""Measure which unsupported claim mutations the outbound verifier catches."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vera.decide import decide
from vera.validator import check

MUTATIONS = {
    "number": "Your listing got 97341 enquiries.",
    "comparison": "Your calls were triple the peer average.",
    "cause": "That happened because a competitor changed their prices.",
    "timing": "This offer ends tonight.",
    "promise": "We'll publish the update tomorrow.",
    "assumption": "You've already approved this change.",
    "offer": "Our new offer is live until midnight.",
}


def measured(fixtures, messages):
    totals, detected, prior = Counter(), Counter(), Counter()
    clean_count, clean_rejected = 0, []
    misses = []
    for case in fixtures:
        identifier = case["id"]
        row = messages[identifier]
        if not row["body"]:
            continue
        decision = decide(**case["contexts"])
        plan, ctx = decision.plan, decision.ctx
        good = row["body"]
        clean_count += 1
        checked = check(good, ctx, plan, row["cta"], relax_length=bool(plan.draft))
        if checked.errors:
            clean_rejected.append({"case": identifier, "errors": checked.errors})
        if not plan.ask or plan.ask not in good:
            continue
        index = good.rfind(plan.ask)
        for label, statement in MUTATIONS.items():
            if statement.lower() in good.lower():
                continue
            totals[label] += 1
            body = good[:index] + statement + " " + good[index:]
            comparison = dict(plan=plan, cta=row["cta"], relax_length=True)
            old = check(body, ctx, **comparison, verify_claims=False).errors
            new = check(body, ctx, **comparison).errors
            if any(not e.startswith(("too long", "too close")) for e in old):
                prior[label] += 1
            if any(not e.startswith(("too long", "too close")) for e in new):
                detected[label] += 1
            else:
                misses.append({"case": identifier, "mutation": label})
    return {"clean_messages": clean_count, "false_rejections": clean_rejected,
            "mutations": dict(totals), "old_detected": dict(prior), "new_detected": dict(detected), "misses": misses}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("fixtures", type=Path)
    ap.add_argument("messages", type=Path)
    ap.add_argument("out", type=Path)
    args = ap.parse_args()
    lines = {r["test_id"]: r for r in map(json.loads, args.messages.read_text().splitlines())}
    results = measured(json.loads(args.fixtures.read_text()), lines)
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    mutations = sum(results["mutations"].values())
    print(f"{mutations} injections, {sum(results['old_detected'].values())} baseline hits, "
          f"{sum(results['new_detected'].values())} current hits")
    print(f"{len(results['false_rejections'])} false rejections across {results['clean_messages']} saved messages")


if __name__ == "__main__":
    main()
