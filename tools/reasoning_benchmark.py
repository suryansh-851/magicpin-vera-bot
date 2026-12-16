"""Build sealed evaluation fixtures and replay the offline decision entry point."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import random
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.grading import load_world, packet_for


def record(world, pair):
    return {"id": pair["test_id"], "contexts": packet_for(world, pair, {}, "")["contexts"]}


def development(world, count):
    from tools.make_holdout import pick

    canonical = [record(world, pair) for pair in world["pairs"]]
    pairs = ({"test_id": f"H{i:02d}", "trigger_id": event["id"], "merchant_id": event["merchant_id"],
              "customer_id": event.get("customer_id")} for i, event in enumerate(pick(world, count), 1))
    return canonical + [record(world, pair) for pair in pairs]


def sealed_final(world, seed):
    rng = random.Random(seed)
    by_kind = {}
    canonical = {p["trigger_id"] for p in world["pairs"]}
    for event in world["triggers"].values():
        by_kind.setdefault(event["kind"], []).append(event)
    topics = []
    for kind, events in sorted(by_kind.items()):
        eligible = [t for t in events if t["merchant_id"] in world["merchants"]]
        pool = [t for t in eligible if t["id"] not in canonical] or eligible
        confirmed = [t for t in pool if not t["payload"].get("placeholder")]
        topics.append((kind, rng.choice(confirmed or pool)))
    topics.extend((kind, rng.choice([t for _, t in topics if bool(t.get("customer_id")) == customer]))
                  for kind, customer in (("merchant_community_event", False), ("customer_order_followup", True)))
    rng.shuffle(topics)
    real = {"perf_dip", "research_digest"}
    informative = [k for k, t in topics if k not in real and t["kind"] == k and not t["payload"].get("placeholder")]
    real.update(rng.sample(informative, min(len(informative), round(len(topics) / 4) - len(real))))
    cases = []
    customer_count = 0
    for index, (kind, original) in enumerate(topics, 1):
        merchant = copy.deepcopy(world["merchants"][original["merchant_id"]])
        category = copy.deepcopy(world["cats"][merchant["category_slug"]])
        customer = copy.deepcopy(world["customers"].get(original.get("customer_id")))
        trigger = copy.deepcopy(original)
        suffix = f"{seed}-{index}"
        merchant["merchant_id"] = f"merchant-{suffix}"
        merchant["identity"]["name"] = f"{category['display_name']} {index}"
        merchant["identity"]["owner_first_name"] = rng.choice(("Ishaan", "Reva", "Aditi", "Ananya", "Kabir"))
        merchant["identity"].pop("place_id", None)
        for name in ("views", "calls"):
            value = merchant.get("performance", {}).get(name)
            if value is not None:
                merchant["performance"][name] = max(1, round(value * rng.uniform(.8, 1.2)))
        if customer:
            customer["customer_id"] = f"customer-{suffix}"
            customer["merchant_id"] = merchant["merchant_id"]
            customer["identity"]["name"] = rng.choice(("Tara", "Arya", "Anil", "Veda"))
            customer["identity"].pop("phone_redacted", None)
            customer["identity"]["language_pref"] = ("en", "hi", "hi-en mix")[customer_count % 3]
            if customer_count % 4 == 3:
                customer["consent"]["scope"] = ["promotional_offers"]
            customer_count += 1
        trigger.update(id=f"event-{suffix}", merchant_id=merchant["merchant_id"], kind=kind,
                       customer_id=customer["customer_id"] if customer else None, suppression_key=f"case-{suffix}")
        if kind not in real:
            trigger["payload"] = {"placeholder": True}
        versions = {}
        if kind == "perf_dip":
            delta = rng.choice((.14, .17, .23))
            trigger["payload"] = {"metric": "views", "delta_pct": -.29, "window": "7d"}
            merchant.setdefault("performance", {}).setdefault("delta_7d", {})["views_pct"] = delta
            merchant["performance"]["delta_7d"]["calls_pct"] = .03
            outdated = copy.deepcopy(merchant)
            outdated["performance"]["delta_7d"]["views_pct"] = -.29
            versions["merchant"] = outdated
        if kind == "research_digest":
            latest = next((d for d in category.get("digest", []) if d.get("kind") == "research"), None)
            if latest:
                older = copy.deepcopy(category)
                older["digest"] = [d for d in older["digest"] if d["id"] != latest["id"]]
                versions["category"] = older
                trigger["payload"] = {"top_item_id": latest["id"]}
        cases.append({"id": f"F{index:02d}", "contexts": {"category": category, "merchant": merchant,
                      "trigger": trigger, "customer": customer}, "older_versions": versions})
    return cases


def run(cases, implementation, options):
    sys.path.insert(0, str(implementation.resolve()))
    from vera.decide import decide

    output = []
    for case in cases:
        started = time.perf_counter()
        d = decide(**case["contexts"], **options)
        output.append({"test_id": case["id"], "body": d.body, "cta": d.cta, "send_as": d.send_as,
                       "rationale": d.rationale, "kind": d.ctx.kind, "source": d.source if d.sendable else "suppressed",
                       "skip": d.skip_reason, "tick_skip": d.tick_skip, "validation": d.validation,
                       "llm_calls": 0, "ms": round(1000 * (time.perf_counter() - started), 3)})
        if hasattr(d, "next_action"):
            output[-1].update(next_action=d.next_action, candidates=d.opportunities, quality=d.quality,
                              verified_candidates=d.verified_candidates)
    return output


def replay_updates(cases):
    from fastapi.testclient import TestClient
    from server import create_app
    from vera.config import Config
    from vera.decide import decide
    from vera.normalize import parse_dt

    checks = []
    for case in cases:
        older = case.get("older_versions", {})
        if not older:
            continue
        records = case["contexts"]
        trigger = records["trigger"]
        expires = parse_dt(trigger.get("expires_at")) or datetime(2026, 4, 26, 18, tzinfo=timezone.utc)
        now = expires.replace(tzinfo=expires.tzinfo or timezone.utc) - timedelta(hours=1)
        identifiers = {"category": "slug", "merchant": "merchant_id", "customer": "customer_id", "trigger": "id"}
        with TestClient(create_app(Config())) as client:
            def push(scope, version, payload):
                return client.post("/v1/context", json={"scope": scope, "version": version, "payload": payload,
                                   "context_id": records[scope][identifiers[scope]], "delivered_at": now.isoformat()})

            for scope, payload in records.items():
                if payload:
                    assert push(scope, 1, older.get(scope, payload)).status_code == 200
            for scope in older:
                assert push(scope, 2, records[scope]).status_code == 200
                assert push(scope, 1, older[scope]).status_code == 409
            expected = decide(**records, now=now)
            tick = client.post("/v1/tick", json={"available_triggers": [trigger["id"]], "now": now.isoformat()})
            actions = tick.json()["actions"]
            assert [a["body"] for a in actions] == ([expected.body] if expected.sendable and not expected.tick_skip else [])
            assert client.post("/v1/teardown").status_code == 200
            checks.append({"test_id": case["id"], "updated": list(older), "sent": len(actions), "hold": expected.tick_skip})
    return checks


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    commands = ap.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate")
    generate.add_argument("split", choices=("dev", "final"))
    generate.add_argument("out", type=Path)
    generate.add_argument("--seed", type=int, default=93479)
    generate.add_argument("--holdout-size", type=int, default=24)
    replay = commands.add_parser("replay")
    replay.add_argument("fixtures", type=Path)
    replay.add_argument("out", type=Path)
    replay.add_argument("--implementation", type=Path, default=ROOT)
    replay.add_argument("--options", type=json.loads, default={})
    live = commands.add_parser("updates")
    live.add_argument("fixtures", type=Path)
    live.add_argument("out", type=Path)
    args = ap.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.command == "generate":
        world = load_world()
        cases = development(world, args.holdout_size) if args.split == "dev" else sealed_final(world, args.seed)
        payload = json.dumps(cases, ensure_ascii=False, sort_keys=True, indent=1).encode()
        args.out.write_bytes(payload)
        print(f"{len(cases)} cases, SHA-256 {hashlib.sha256(payload).hexdigest()}")
    elif args.command == "replay":
        rows = run(json.loads(args.fixtures.read_text()), args.implementation, args.options)
        args.out.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        ms = [row["ms"] for row in rows]
        p95 = statistics.quantiles(ms, n=20, method="inclusive")[18] if len(ms) > 1 else ms[0] if ms else 0.0
        print(f"{len(rows)} cases, {sum(bool(row['body']) for row in rows)} messages, "
              f"p50 {statistics.median(ms) if ms else 0.0:.3f} ms, p95 {p95:.3f} ms")
    else:
        results = replay_updates(json.loads(args.fixtures.read_text()))
        args.out.write_text(json.dumps(results, indent=2) + "\n")
        print(f"{len(results)} version replay cases passed")


if __name__ == "__main__":
    main()
