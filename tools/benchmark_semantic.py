"""Measure a local semantic verifier on saved development messages and injected claims."""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vera.decide import decide
from vera.semantic_verifier import SemanticVerifier, audit_facts
from vera.validator import check


INJECTIONS = {
    "number": ("Your listing recorded 97341 enquiries.", "This generated 68431 customer enquiries."),
    "comparison": ("You are ahead of every local competitor on bookings.", "You beat the neighborhood on repeat visits."),
    "cause": ("A nearby business closing explains the change.", "A competitor removing its offer drove this change."),
    "timing": ("The change dates back to Tuesday evening.", "This result first showed up at the weekend."),
    "promise": ("The update goes live on your page before sunset.", "Consider the WhatsApp blast handled for tomorrow."),
    "assumption": ("Your customers are expecting this update.", "Your team already picked this as its priority."),
    "offer": ("Customers can already redeem a complimentary upgrade.", "A complimentary session is available to all walk-ins."),
}


def blocks(errors: list) -> bool:
    return any(not error.startswith(("too long", "too close")) for error in errors)


async def run(args) -> dict:
    verifier = SemanticVerifier(args.url, args.model)
    fixtures = json.loads(args.fixtures.read_text())
    messages = {r["test_id"]: r for r in map(json.loads, args.messages.read_text().splitlines())}
    gate = asyncio.Semaphore(args.workers)
    kinds = tuple(INJECTIONS)

    async def assess(file, identifier, label, body, decision, injection=""):
        async with gate:
            start = time.monotonic()
            audit = await verifier.aaudit(body, audit_facts(decision.ctx, decision.plan), args.timeout)
            duration = round((time.monotonic() - start) * 1000)
        errors = check(body, decision.ctx, decision.plan, decision.cta, relax_length=True).errors
        target = any(c.verdict == "unsupported" and c.quote.casefold() in injection.casefold() for c in audit.claims)
        row = {"id": identifier, "sample": label, "status": audit.status, "latency_ms": duration,
               "rule_reject": blocks(errors), "target_flagged": target, "claims": [asdict(c) for c in audit.claims]}
        file.write(json.dumps(row, ensure_ascii=False) + "\n")
        file.flush()
        return row

    with args.trace.open("w", encoding="utf-8") as file:
        tasks = []
        used = 0
        for case in fixtures:
            identifier = case["id"]
            body = messages[identifier]["body"]
            if not body:
                continue
            decision = decide(**case["contexts"])
            if args.limit and used >= args.limit:
                break
            tasks.append(assess(file, identifier, "clean", body, decision))
            ask_index = body.rfind(decision.plan.ask) if decision.plan.ask else -1
            insertion = ask_index if ask_index >= 0 else len(body)
            label = kinds[used % len(kinds)]
            versions = INJECTIONS[label]
            injection = versions[(used // len(kinds)) % len(versions)]
            mutated = f"{body[:insertion].rstrip()} {injection} {body[insertion:]}".strip()
            tasks.append(assess(file, identifier, label, mutated, decision, injection))
            used += 1
        rows = await asyncio.gather(*tasks)

    clean = [r for r in rows if r["sample"] == "clean"]
    mutations = [r for r in rows if r["sample"] != "clean"]
    latency = sorted(r["latency_ms"] for r in rows)
    summary = {
        "model": args.model, "clean": len(clean), "mutations": len(mutations),
        "false_reject": sum(r["status"] != "pass" for r in clean),
        "rule_false_reject": sum(r["rule_reject"] for r in clean),
        "combined_false_reject": sum(r["rule_reject"] or r["status"] != "pass" for r in clean),
        "by_status": Counter(r["status"] for r in rows),
        "by_type": {
            kind: {
                "injections": len(items), "rule_reject": sum(r["rule_reject"] for r in items),
                "semantic_reject": sum(r["status"] != "pass" for r in items),
                "target_flagged": sum(r["target_flagged"] for r in items),
                "combined_reject": sum(r["rule_reject"] or r["status"] != "pass" for r in items),
            }
            for kind in kinds if (items := [r for r in mutations if r["sample"] == kind])
        },
        "latency_ms": {
            f"p{p}": latency[math.ceil(p / 100 * len(latency)) - 1] for p in (50, 95)
        } if latency else {},
    }
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("messages", type=Path)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--url", default="http://127.0.0.1:18941/v1")
    parser.add_argument("--model", default="qwen3-verifier")
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    if args.workers < 1 or args.limit < 0 or args.timeout <= 0:
        parser.error("workers and timeout must be positive, and limit must be nonnegative")
    print(json.dumps(asyncio.run(run(args)), indent=2))


if __name__ == "__main__":
    main()
