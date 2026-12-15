"""End-to-end smoke test against a RUNNING bot (local or the public URL).

    .venv/bin/python tools/smoke.py http://localhost:8080
    BOT_URL=https://my-bot.example .venv/bin/python tools/smoke.py

Pushes the expanded dataset the way the judge does, ticks, checks every response shape, then tears down.
It uses only the files in expanded/ and sends nothing anywhere except to the URL you give.
"""
from __future__ import annotations

import glob
import json
import os
import sys
import time

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BOT_URL", "http://localhost:8080")).rstrip("/")
fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


def load(sub, key):
    out = {}
    for f in sorted(glob.glob(os.path.join(ROOT, "expanded", sub, "*.json"))):
        d = json.load(open(f))
        out[d.get(key) or d.get("slug") or d.get("id")] = d
    return out


def main():
    c = httpx.Client(base_url=BASE, timeout=30)
    r = c.post("/v1/teardown")                       # start from a clean slate (restart-between-runs trap)
    r = c.get("/v1/healthz")
    check("healthz 200", r.status_code == 200)
    j = r.json()
    check("healthz all zeros at start", j.get("contexts_loaded") == {"category": 0, "merchant": 0, "customer": 0, "trigger": 0}, str(j))
    check("metadata keys", {"team_name", "team_members", "model", "approach", "contact_email", "version", "submitted_at"} <= set(c.get("/v1/metadata").json()))

    cats, ms, cs, ts = load("categories", "slug"), load("merchants", "merchant_id"), load("customers", "customer_id"), load("triggers", "id")
    t0 = time.time()
    n = 0
    for scope, items in (("category", cats), ("merchant", ms), ("customer", cs)):
        for cid, p in items.items():
            r = c.post("/v1/context", json={"scope": scope, "context_id": cid, "version": 1, "payload": p, "delivered_at": "2026-04-26T10:00:00Z"})
            n += 1
            if r.status_code != 200:
                check(f"push {scope} {cid}", False, r.text[:120])
    check(f"pushed {n} base contexts", True)
    j = c.get("/v1/healthz").json()
    check("healthz counts after warmup", j["contexts_loaded"] == {"category": len(cats), "merchant": len(ms), "customer": len(cs), "trigger": 0}, str(j))
    r = c.post("/v1/context", json={"scope": "merchant", "context_id": next(iter(ms)), "version": 1, "payload": ms[next(iter(ms))]})
    check("same version -> 409 stale_version", r.status_code == 409 and r.json().get("reason") == "stale_version", r.text[:100])
    r = c.post("/v1/context", json={"scope": "bogus", "context_id": "x", "version": 1, "payload": {}})
    check("bad scope -> 400 (not 422)", r.status_code == 400, str(r.status_code))
    for tid, t in ts.items():
        c.post("/v1/context", json={"scope": "trigger", "context_id": tid, "version": 1, "payload": t})
    check("healthz counts triggers", c.get("/v1/healthz").json()["contexts_loaded"]["trigger"] == len(ts))

    ids = list(ts)
    sent, lat = [], []
    for i in range(0, len(ids), 5):                    # the simulator ticks in batches of 5
        t1 = time.time()
        r = c.post("/v1/tick", json={"now": f"2026-04-26T{10 + i // 12:02d}:{(i * 5) % 60:02d}:00Z", "available_triggers": ids[i:i + 5]})
        lat.append(time.time() - t1)
        check(f"tick batch {i // 5} -> 200", r.status_code == 200)
        sent += r.json().get("actions", [])
    need = {"conversation_id", "merchant_id", "customer_id", "send_as", "trigger_id", "template_name", "template_params", "body", "cta", "suppression_key", "rationale"}
    check("all actions have every field", all(need <= set(a) for a in sent), f"{len(sent)} actions")
    check("no URL in any body", not any("http" in a["body"].lower() or "www." in a["body"].lower() for a in sent))
    check("no empty body", all(a["body"].strip() for a in sent))
    check("no repeated body", len({a["body"] for a in sent}) == len(sent))
    check("unique conversation ids", len({a["conversation_id"] for a in sent}) == len(sent))
    check("tick latency < 8s (max %.2fs)" % max(lat), max(lat) < 8)
    r = c.post("/v1/tick", json={"now": "2026-04-27T10:00:00Z", "available_triggers": ids})
    again = r.json().get("actions", [])
    used = {(a["merchant_id"], a["customer_id"], a["suppression_key"]) for a in sent}
    check("tick never reuses a suppression key", all((a["merchant_id"], a["customer_id"], a["suppression_key"]) not in used for a in again))
    check("tick <= 20 actions", len(again) <= 20)

    mf = [x for x in sent if x["send_as"] == "vera"]                 # merchant-facing openings (one scenario per merchant)
    cf = [x for x in sent if x["send_as"] == "merchant_on_behalf"]

    def say(a, msg, turn, role="merchant", conv=None):
        body = {"conversation_id": conv or a["conversation_id"], "merchant_id": a["merchant_id"], "customer_id": a["customer_id"] if role == "customer" else None,
                "from_role": role, "message": msg, "received_at": "2026-04-27T10:05:00Z", "turn_number": turn}
        r = c.post("/v1/reply", json=body)
        j = r.json() if r.status_code == 200 else {}
        ok = r.status_code == 200 and j.get("action") in ("send", "wait", "end") and bool(j.get("rationale"))
        check(f"reply {msg[:34]!r} -> valid shape", ok, f"{r.status_code} {r.text[:80]}")
        return j

    if len(mf) >= 5:
        a = mf[0]                                                       # auto-reply ladder, judge-style: new conversation_id each turn
        canned = "Thank you for contacting us! Our team will respond shortly."
        acts = [say(a, canned, t, conv=f"smoke_auto_{t}")["action"] for t in (2, 3, 4)]
        check("auto-reply ladder send -> wait -> end", acts == ["send", "wait", "end"], str(acts))
        j = say(mf[1], "Ok lets do it. Whats next?", 3)
        low = j.get("body", "").lower()
        check("commit -> action with CONFIRM, no qualifying question", j.get("action") == "send" and "confirm" in low and
              not any(q in low for q in ("would you", "do you", "can you tell", "what if", "how about")), low[:80])
        check("stop request -> end", say(mf[2], "Not interested. Stop messaging me.", 2)["action"] == "end")
        j = say(mf[3], "Btw can you also help me with my GST filing this month?", 2)
        check("off-topic -> polite decline + back on topic", j.get("action") == "send" and "CA" in j.get("body", ""), j.get("body", "")[:80])
        check("hostile -> end or apology", say(mf[4], "tum log pagal ho, bakwaas hai ye sab", 2)["action"] in ("end", "send"))
        check("later -> wait", say(mf[5] if len(mf) > 5 else mf[0], "abhi busy hoon, kal baat karte hain", 2, conv="smoke_later")["action"] == "wait")
    slotted = next((x for x in cf if "1 for" in x["body"] or "1 likhiye" in x["body"]), None)
    if slotted:
        j = say(slotted, "2", 2, role="customer")
        check("customer picks slot 2 -> we hold exactly that slot", j.get("action") == "send" and j.get("cta") == "none" and
              ("hold" in j.get("body", "")) and "booked" not in j.get("body", "").lower(), j.get("body", "")[:80])
    if cf:
        check("customer stop -> end", say(cf[-1], "stop messaging me", 2, role="customer")["action"] == "end")
    r = c.post("/v1/reply", json={"conversation_id": "never_seen", "message": "hello", "from_role": "merchant", "turn_number": 2})
    check("reply on unknown conversation, no merchant_id -> 200", r.status_code == 200 and r.json().get("action") in ("send", "wait", "end"))

    r = c.post("/v1/teardown")
    check("teardown 200", r.status_code == 200)
    check("healthz zeros after teardown", c.get("/v1/healthz").json()["contexts_loaded"] == {"category": 0, "merchant": 0, "customer": 0, "trigger": 0})
    print(f"\n{'ALL PASSED' if not fails else str(len(fails)) + ' FAILED: ' + ', '.join(fails)}  ({len(sent)} proactive messages in the first pass)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
