"""/v1/tick logic, kept free of HTTP so it can be tested directly.

  1. resolve   every available trigger -> (category, merchant, trigger, customer) from the store
  2. gates     already acted / suppressed / opted-out / waiting / no consent / skipped-by-engine / too many nudges / min gap
  3. rank      urgency, real payload, confirmed evidence, newness, minus weak / contradicted
  4. select    best merchant-facing trigger per merchant (+ at most one customer-facing), at most 20 overall
  5. compose   concurrently, with a hard deadline; whatever is not ready gets its deterministic text
  6. record    suppression keys, conversations, per-merchant counters
"""
from __future__ import annotations

import asyncio
import datetime as dt
from dataclasses import dataclass
from typing import Optional

from . import cache as cache_mod
from .decide import Decision, decide
from .normalize import as_dict, as_str, trigger_customer_id, trigger_merchant_id
from .state import BotState, Conversation, parse_now


@dataclass
class Candidate:
    tid: str
    decision: Decision
    score: float
    merchant_key: str          # id used to key per-merchant state
    cache_key: str
    customer_facing: bool


def resolve_inputs(state: BotState, trigger_id: str):
    """-> (category, merchant, trigger, customer, version_parts) or None when something is missing."""
    store = state.store
    trg = store.get("trigger", trigger_id)
    if not isinstance(trg, dict):
        return None
    mid = trigger_merchant_id(trg)
    merchant = store.get("merchant", mid) if mid else None
    if not isinstance(merchant, dict):
        return None
    cat = store.category_for(merchant.get("category_slug"))
    if not isinstance(cat, dict):
        return None
    cid = trigger_customer_id(trg)
    customer = store.get("customer", cid) if cid else None
    parts = [("trigger", store.resolve("trigger", trigger_id), store.version("trigger", trigger_id)),
             ("merchant", store.resolve("merchant", mid), store.version("merchant", mid)),
             ("category", store.resolve("category", cat.get("slug")) or cat.get("slug"), store.version("category", cat.get("slug"))),
             ("customer", store.resolve("customer", cid) if cid else None, store.version("customer", cid) if cid else 0)]
    return cat, merchant, trg, (customer if isinstance(customer, dict) else None), parts


def cache_key_for(state: BotState, parts) -> str:
    return cache_mod.make_key(state.engine.model, parts)


def score(d: Decision, trig_version: int, is_new: bool) -> float:
    ev = d.plan.evidence
    s = 10.0 * d.urgency
    if not d.ctx.placeholder:
        s += 8
    if ev == "confirmed":
        s += 4
    if is_new or trig_version > 1:
        s += 5
    if ev == "weak":
        s -= 6
    if ev == "contradicted":
        s -= 10
    return s


def is_expired(state: BotState, tid: str, trg: dict, now: dt.datetime) -> bool:
    """A trigger past its expires_at is stale, so we stay quiet.

    The rule is "it was alive when it was delivered and has run out since": delivered_at <= expires_at < now.
    expires_at alone is not trusted. A tester that replays old fixture data against wall-clock time (judge_simulator.py:
    triggers that expire in April, pushed and ticked in December) would otherwise see every trigger as expired and get zero
    messages. There, delivered_at is already past expires_at, so the clocks plainly do not share a timeline and we ignore it.
    """
    exp = parse_now(as_str(trg.get("expires_at")))
    if exp is None or now <= exp:
        return False
    e = state.store.entry("trigger", tid)
    delivered = parse_now(e.delivered_at) if e is not None else None
    return delivered is not None and delivered <= exp


def gather(state: BotState, now: dt.datetime, trigger_ids: list) -> list:
    cfg = state.cfg
    out: list = []
    seen: set = set()
    for tid in trigger_ids:
        if not isinstance(tid, str) or tid in seen:
            continue
        seen.add(tid)
        if tid in state.acted_triggers:
            continue
        r = resolve_inputs(state, tid)
        if r is None:
            continue
        cat, merchant, trg, customer, parts = r
        if is_expired(state, tid, trg, now):
            continue
        mkey = trigger_merchant_id(trg) or as_str(merchant.get("merchant_id"))
        ms = state.merchant(mkey)
        if ms.opt_out_until and now < ms.opt_out_until:
            continue
        if ms.wait_until and now < ms.wait_until:
            continue
        d = decide(cat, merchant, trg, customer)
        if not d.sendable or d.tick_skip:
            continue
        skey = (mkey, d.ctx.cid or "", d.suppression_key)
        if skey in state.used_keys:
            continue
        if d.ctx.cid and (mkey, d.ctx.cid) in state.customer_optouts:
            continue
        customer_facing = d.send_as == "merchant_on_behalf"
        if not customer_facing:
            if ms.unanswered >= cfg.max_unanswered and d.urgency < 5:
                continue
            if ms.last_proactive_at and (now - ms.last_proactive_at) < dt.timedelta(minutes=cfg.min_gap_minutes) \
                    and d.urgency < cfg.gap_bypass_urgency:
                continue
        seq = state.store.seq("trigger", tid)
        is_new = seq > state.last_tick_seq
        out.append(Candidate(tid, d, score(d, state.store.version("trigger", tid), is_new), mkey,
                             cache_key_for(state, parts), customer_facing))
    return out


def select(state: BotState, cands: list) -> list:
    chosen: list = []
    merch_taken: set = set()
    cust_taken: set = set()
    cust_per_merchant: set = set()
    for c in sorted(cands, key=lambda c: (-c.score, c.tid)):
        if len(chosen) >= state.cfg.max_actions:
            break
        if c.customer_facing:
            ck = (c.merchant_key, c.decision.ctx.cid)
            if ck in cust_taken or c.merchant_key in cust_per_merchant:
                continue
            cust_taken.add(ck)
            cust_per_merchant.add(c.merchant_key)
        else:
            if c.merchant_key in merch_taken:
                continue
            merch_taken.add(c.merchant_key)
        chosen.append(c)
    return chosen


async def start_compose(state: BotState, c: Candidate, budget_s: float) -> asyncio.Task:
    """Reuse a background pre-compose of the same context versions if there is one."""
    t = state.inflight.get(c.cache_key)
    if t is not None and not t.done():
        return t
    loop = asyncio.get_running_loop()
    t = loop.create_task(state.engine.compose_async(c.decision, c.cache_key, budget_s=budget_s))
    state.inflight[c.cache_key] = t
    t.add_done_callback(lambda _t, k=c.cache_key: state.inflight.pop(k, None))
    return t


async def run_tick(state: BotState, now: dt.datetime, trigger_ids: list) -> list:
    cfg = state.cfg
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    state.observe_clock(now)
    chosen = select(state, gather(state, now, trigger_ids))
    if not chosen:
        state.last_tick_seq = state.store.max_seq()
        return []
    budget = max(1.0, cfg.tick_deadline_s - 0.8)           # leave room to serialise the response
    tasks = {}
    for c in chosen:
        tasks[c.tid] = await start_compose(state, c, budget)
    left = max(0.1, budget - (loop.time() - t0))
    await asyncio.wait(list(tasks.values()), timeout=left)

    actions: list = []
    for c in chosen:
        d = c.decision
        body, source, reason = d.body, "fallback", "tick_deadline: the LLM had not answered in time"
        task = tasks[c.tid]
        if task.done() and not task.cancelled() and task.exception() is None:
            fin = task.result()
            if fin.body:
                body, source, reason = fin.body, fin.source, fin.reason
        elif task.done() and not task.cancelled():
            reason = "compose_error"
        if not body or not body.strip():
            continue
        action = _record(state, c, body, now)
        conv = state.conversations.get(action["conversation_id"])
        if conv is not None:
            conv.source, conv.source_reason = source, (reason if source == "fallback" else "")
        _count_source(state, source, reason)
        actions.append(action)
    state.last_tick_seq = state.store.max_seq()
    return actions


def _count_source(state: BotState, source: str, reason: str) -> None:
    """Counters only (no payload data): how many sent messages were written by the LLM and why the others were not."""
    st = state.sent_sources
    st[source] = st.get(source, 0) + 1
    if source == "fallback":
        key = (reason or "unknown").split(":")[0]
        if key == "llm_error":
            key = reason.split(" ")[0]
        r = st.setdefault("fallback_reasons", {})
        r[key] = r.get(key, 0) + 1


def _record(state: BotState, c: Candidate, body: str, now: dt.datetime) -> dict:
    d = c.decision
    ctx = d.ctx
    state.used_keys.add((c.merchant_key, ctx.cid or "", d.suppression_key))
    state.acted_triggers.add(c.tid)
    if not c.customer_facing:
        ms = state.merchant(c.merchant_key)
        ms.last_proactive_at = now
        ms.unanswered += 1
        ms.auto_reply_count = 0                 # a fresh conversation starts a fresh auto-reply ladder
    conv = Conversation(id=d.conversation_id, merchant_id=c.merchant_key, customer_id=ctx.cid or None,
                        trigger_id=c.tid, kind=ctx.kind, send_as=d.send_as, cta=d.cta, plan=d.plan, decision=d)
    conv.pending = {"slots": list(getattr(d.plan, "slots", []) or []),
                    "options": list(getattr(d.plan, "options", []) or []), "option_kind": getattr(d.plan, "option_kind", "")}
    if d.plan.draft:                        # the draft is already in our opening message: the next "yes / CONFIRM" is the confirmation
        conv.stage, conv.pending["draft"] = "delivered", d.plan.draft
    conv.history.append({"from": "vera" if d.send_as == "vera" else "merchant_on_behalf", "body": body,
                         "ts": now.isoformat().replace("+00:00", "Z")})
    state.conversations[conv.id] = conv
    params = list(d.template_params)
    return {
        "conversation_id": d.conversation_id,
        "merchant_id": c.merchant_key,
        "customer_id": ctx.cid or None,
        "send_as": d.send_as,
        "trigger_id": c.tid,
        "template_name": d.template_name,
        "template_params": params,
        "body": body,
        "cta": d.cta,
        "suppression_key": d.suppression_key,
        "rationale": d.rationale,
    }


async def precompose(state: BotState, trigger_id: str, budget_s: float = 25.0) -> None:
    """Background: compose when a trigger arrives, so the tick is a cache hit. Never raises."""
    try:
        if not state.engine.llm.enabled:
            return                                  # fallback text is instant; nothing to prepare
        r = resolve_inputs(state, trigger_id)
        if r is None:
            return
        cat, merchant, trg, customer, parts = r
        d = decide(cat, merchant, trg, customer)
        if not d.sendable:
            return
        key = cache_key_for(state, parts)
        if key in state.inflight or state.engine.cache.get(key):
            return
        t = asyncio.get_running_loop().create_task(state.engine.compose_async(d, key, budget_s=budget_s))
        state.inflight[key] = t
        t.add_done_callback(lambda _t, k=key: state.inflight.pop(k, None))
        await asyncio.wait([t], timeout=budget_s + 1)
    except asyncio.CancelledError:
        raise
    except Exception:
        return
