"""Load test against a RUNNING bot: ticks of 20 triggers at a fixed request rate, mixed with replies and context pushes.

    .venv/bin/python tools/load_test.py http://localhost:8080 --rps 10 --seconds 30

What it does
  1. tears the bot down, pushes the expanded dataset (categories, merchants, customers) like the judge's warmup
  2. clones the dataset's triggers into many fresh ones (new id + new suppression_key) so every tick has real work to do:
     nothing is "already acted", the bot has to decide and compose for each
  3. fires `--rps` requests per second for `--seconds`: mostly /v1/tick with 20 trigger ids, plus /v1/reply and /v1/context
  4. prints status-code counts, latency percentiles, actions sent, and exits 1 on any 5xx / non-JSON / timeout / slow tick

It sends nothing anywhere except to the URL you give. Judge-time (`now`) advances 45 minutes per tick so the per-merchant gap
and unanswered caps do not hide the work; that is a property of the test clock, not of the bot.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import datetime as dt
import glob
import itertools
import json
import os
import random
import statistics
import sys
import time

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(sub, key):
    out = {}
    for f in sorted(glob.glob(os.path.join(ROOT, "expanded", sub, "*.json"))):
        d = json.load(open(f))
        out[d.get(key) or d.get("slug") or d.get("id")] = d
    return out


def pct(xs, p):
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?", default=os.environ.get("BOT_URL", "http://localhost:8080"))
    ap.add_argument("--rps", type=float, default=10.0)
    ap.add_argument("--seconds", type=float, default=30.0)
    ap.add_argument("--per-tick", type=int, default=20)
    ap.add_argument("--max-tick-s", type=float, default=8.0, help="fail if any single tick takes longer")
    args = ap.parse_args()
    base = args.url.rstrip("/")

    cats, ms, cs, ts = load("categories", "slug"), load("merchants", "merchant_id"), load("customers", "customer_id"), load("triggers", "id")
    total_reqs = int(args.rps * args.seconds)
    n_ticks = max(1, int(total_reqs * 0.8))
    need = n_ticks * args.per_tick
    print(f"target {base}: {args.rps} rps for {args.seconds}s = {total_reqs} requests, ~{n_ticks} ticks x {args.per_tick} triggers")

    limits = httpx.Limits(max_connections=200, max_keepalive_connections=50)
    async with httpx.AsyncClient(base_url=base, timeout=30, limits=limits) as c:
        await c.post("/v1/teardown")
        t0 = time.time()
        for scope, items in (("category", cats), ("merchant", ms), ("customer", cs)):
            for cid, p in items.items():
                r = await c.post("/v1/context", json={"scope": scope, "context_id": cid, "version": 1, "payload": p,
                                                       "delivered_at": "2026-04-26T10:00:00Z"})
                assert r.status_code == 200, (scope, cid, r.text[:200])
        print(f"warmup pushed in {time.time() - t0:.1f}s")

        # fresh triggers, cloned from the real ones so every kind/shape is exercised
        base_t = list(ts.values())
        fresh = []
        for i in range(need):
            t = copy.deepcopy(base_t[i % len(base_t)])
            t["id"] = f"{t['id']}__L{i}"
            if t.get("suppression_key"):
                t["suppression_key"] = f"{t['suppression_key']}:L{i}"
            fresh.append(t)
        t0 = time.time()
        sem = asyncio.Semaphore(20)

        async def push_trigger(t):
            async with sem:
                r = await c.post("/v1/context", json={"scope": "trigger", "context_id": t["id"], "version": 1, "payload": t,
                                                       "delivered_at": "2026-04-26T10:00:00Z"})
                assert r.status_code == 200, r.text[:200]
        await asyncio.gather(*[push_trigger(t) for t in fresh])
        print(f"{len(fresh)} triggers pushed in {time.time() - t0:.1f}s")

        stats = {"tick": [], "reply": [], "context": []}
        codes: dict = {}
        problems: list = []
        actions_total = 0
        empty_ticks = 0
        sent_actions: list = []
        clock = dt.datetime(2026, 4, 26, 10, 30, tzinfo=dt.timezone.utc)
        id_iter = iter([t["id"] for t in fresh])
        rng = random.Random(7)
        lock = asyncio.Lock()

        def note(kind, r, dur):
            codes[(kind, r.status_code)] = codes.get((kind, r.status_code), 0) + 1
            stats[kind].append(dur)
            if r.status_code >= 500:
                problems.append(f"{kind} {r.status_code}")

        async def do_tick(now_iso, ids):
            nonlocal actions_total, empty_ticks
            t1 = time.time()
            try:
                r = await c.post("/v1/tick", json={"now": now_iso, "available_triggers": ids})
            except Exception as e:      # noqa: BLE001
                problems.append(f"tick exception {type(e).__name__}")
                return
            dur = time.time() - t1
            note("tick", r, dur)
            if dur > args.max_tick_s:
                problems.append(f"slow tick {dur:.1f}s")
            try:
                acts = r.json()["actions"]
            except Exception:           # noqa: BLE001
                problems.append("tick not json")
                return
            actions_total += len(acts)
            empty_ticks += 0 if acts else 1
            if len(acts) > 20:
                problems.append("more than 20 actions")
            for a in acts:
                need_keys = {"conversation_id", "merchant_id", "customer_id", "send_as", "trigger_id", "template_name",
                             "template_params", "body", "cta", "suppression_key", "rationale"}
                if not need_keys <= set(a) or "http" in a["body"].lower():
                    problems.append("malformed action")
            sent_actions.extend(acts)

        async def do_reply():
            if not sent_actions:
                return
            a = rng.choice(sent_actions)
            msg = rng.choice(["Yes please go ahead", "haan kar do", "Thank you for contacting us! Our team will respond shortly.",
                              "not now, kal baat karte hain", "stop messaging me", "what is GST filing date?", "ok"])
            body = {"conversation_id": a["conversation_id"], "merchant_id": a["merchant_id"], "from_role": "merchant",
                    "message": msg, "received_at": clock.isoformat().replace("+00:00", "Z"), "turn_number": 2}
            if a.get("customer_id"):
                body.update(from_role="customer", customer_id=a["customer_id"])
            t1 = time.time()
            try:
                r = await c.post("/v1/reply", json=body)
            except Exception as e:      # noqa: BLE001
                problems.append(f"reply exception {type(e).__name__}")
                return
            note("reply", r, time.time() - t1)
            try:
                if r.json().get("action") not in ("send", "wait", "end"):
                    problems.append("reply bad action")
            except Exception:           # noqa: BLE001
                problems.append("reply not json")

        async def do_context():
            mid = rng.choice(list(ms))
            m = copy.deepcopy(ms[mid])
            t1 = time.time()
            r = await c.post("/v1/context", json={"scope": "merchant", "context_id": mid, "version": 1, "payload": m})
            note("context", r, time.time() - t1)          # same version again -> 409 is the expected answer
            if r.status_code not in (200, 409):
                problems.append(f"context {r.status_code}")

        tasks = []
        start = time.time()
        for i in range(total_reqs):
            target = start + i / args.rps
            await asyncio.sleep(max(0.0, target - time.time()))
            roll = i % 10
            if roll < 8:
                ids = list(itertools.islice(id_iter, args.per_tick))
                if not ids:
                    continue
                clock += dt.timedelta(minutes=45)
                tasks.append(asyncio.create_task(do_tick(clock.isoformat().replace("+00:00", "Z"), ids)))
            elif roll == 8:
                tasks.append(asyncio.create_task(do_reply()))
            else:
                tasks.append(asyncio.create_task(do_context()))
        await asyncio.gather(*tasks)
        wall = time.time() - start

        h = (await c.get("/v1/healthz")).json()
        st = (await c.get("/v1/stats")).json()
        await c.post("/v1/teardown")

    print(f"\nfinished in {wall:.1f}s  ({sum(len(v) for v in stats.values())} requests, {sum(len(v) for v in stats.values()) / wall:.1f} rps achieved)")
    for kind, xs in stats.items():
        if xs:
            print(f"  {kind:8s} n={len(xs):4d}  p50={pct(xs, 50) * 1000:7.0f}ms  p95={pct(xs, 95) * 1000:7.0f}ms  p99={pct(xs, 99) * 1000:7.0f}ms  max={max(xs) * 1000:7.0f}ms  mean={statistics.mean(xs) * 1000:6.0f}ms")
    print("  status codes:", {f"{k}:{v}": n for (k, v), n in sorted(codes.items())})
    print(f"  actions sent: {actions_total}  (empty ticks: {empty_ticks})   healthz after: {h['contexts_loaded']}   llm_calls: {st.get('llm_calls')}")
    if problems:
        print("PROBLEMS:", sorted(set(problems)), f"({len(problems)} total)")
        return 1
    print("LOAD TEST PASSED: no 5xx, every tick answered in time, every action well-formed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
