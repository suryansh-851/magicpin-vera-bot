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
import logging
import re
import time
from dataclasses import dataclass
from typing import Optional

from . import cache as cache_mod
from .analysis import trigger_urgency
from .decide import Decision, decide
from .normalize import as_dict, as_str, stable_int, trigger_customer_id, trigger_merchant_id
from .playbooks import get as get_playbook
from .state import BotState, Conversation, parse_now

log = logging.getLogger(__name__)


@dataclass
class Candidate:
    tid: str
    decision: Decision
    score: float
    merchant_key: str          # id used to key per-merchant state
    cache_key: str
    customer_facing: bool
    customer_key: str = ""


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
    if cid and customer and store.resolve("merchant", customer.get("merchant_id")) != store.resolve("merchant", mid):
        return None
    parts = [("trigger", store.resolve("trigger", trigger_id), store.version("trigger", trigger_id)),
             ("merchant", store.resolve("merchant", mid), store.version("merchant", mid)),
             ("category", store.resolve("category", cat.get("slug")) or cat.get("slug"), store.version("category", cat.get("slug"))),
             ("customer", store.resolve("customer", cid) if cid else None, store.version("customer", cid) if cid else 0)]
    return cat, merchant, trg, (customer if isinstance(customer, dict) else None), parts


def cache_key_for(state: BotState, parts, d: Optional[Decision] = None) -> str:
    # Offer/slot availability can change with the judge clock even when no version has changed.
    planned = [d.body, [f.text for f in d.ctx.facts.facts]] if d else []
    return cache_mod.make_key(state.engine.cache_identity, [state.generation, parts, planned])


def score(d: Decision, is_new: bool, age: Optional[dt.timedelta]) -> float:
    plan = d.plan
    evidence = {"confirmed": 10, "weak": -3, "unverifiable": -5, "contradicted": -14}.get(plan.evidence, 0)
    lead = next((f for f in d.ctx.facts.facts if f.key == plan.lead_key), None)
    personal = 5 if lead and lead.source.startswith(("merchant.", "customer.")) else 0
    continuity = 15 if plan.draft else 6 if "continuity" in plan.lever else 0
    relevance = 6 if not d.ctx.placeholder else 0
    freshness = (4 if is_new else 0) + (3 if age is not None and dt.timedelta() <= age < dt.timedelta(minutes=15) else 0)
    actionable = 3 if plan.ask and plan.cta != "none" else 0
    fit = -8 if plan.adapted else 0
    return 7 * d.urgency + evidence + personal + continuity + relevance + freshness + actionable + fit + 6 * d.opportunity_score


def is_expired(state: BotState, entry, now: dt.datetime) -> bool:
    """Honor expiry. The unchanged local simulator can opt into replaying old fixtures."""
    exp = parse_now(as_str(entry.payload.get("expires_at")))
    if exp is None or now < exp:
        return False
    if not state.cfg.replay_expired_fixtures:
        return True
    delivered = parse_now(entry.delivered_at)
    return delivered is not None and delivered <= exp


def outreach_hold(state: BotState, merchant_key: str, customer_key: str, urgency: int, now: dt.datetime) -> str:
    if customer_key:
        key = (merchant_key, customer_key)
        until = state.customer_waits.get(key)
        if key in state.customer_optouts:
            return "suppress: customer opted out"
        if until and now < until:
            return "wait: customer requested a delay"
    ms = state.merchants.get(merchant_key)
    if ms is None:
        return ""
    if ms.opt_out_until and now < ms.opt_out_until:
        return "suppress: merchant opted out"
    if ms.wait_until and now < ms.wait_until:
        return "wait: merchant requested a delay"
    if not customer_key and ms.unanswered >= state.cfg.max_unanswered and urgency < 5:
        return "wait: unanswered message cap"
    if (not customer_key and ms.last_proactive_at and urgency < state.cfg.gap_bypass_urgency
            and now - ms.last_proactive_at < dt.timedelta(minutes=state.cfg.min_gap_minutes)):
        return "wait: minimum outreach interval"
    return ""


def eligible(state: BotState, c: Candidate, now: dt.datetime) -> bool:
    d = c.decision
    if c.tid in state.acted_triggers or d.conversation_id in state.conversations:
        return False
    if d.plan.intent_key and (c.merchant_key, d.plan.intent_key) in state.delivered_intents:
        return False
    if (c.merchant_key, c.customer_key, d.suppression_key) in state.used_keys:
        return False
    hold = outreach_hold(state, c.merchant_key, c.customer_key, d.urgency, now)
    if hold:
        log.debug("Proactive action held: %s", hold)
    return not hold


def _opening_fingerprint(body: str) -> int:
    return stable_int(re.sub(r"\W+", " ", body.casefold()).strip())


def _repeat(state: BotState, c: Candidate, body: str, now: dt.datetime) -> bool:
    recent = state.recent_openings.get((c.merchant_key, c.customer_key), ())
    if not recent:
        return False
    key = _opening_fingerprint(body)
    return any(previous == key and now - sent_at < dt.timedelta(hours=24) for previous, sent_at in recent)


def gather(state: BotState, now: dt.datetime, trigger_ids: list, deadline: float) -> list:
    store = state.store
    out: list = []
    seen: set = set()
    replay_clock = None if state.cfg.replay_expired_fixtures else now
    for requested_id in trigger_ids:
        if time.monotonic() >= deadline:
            break
        tid = store.resolve("trigger", requested_id)
        if tid is None or tid in seen:
            continue
        seen.add(tid)
        if tid in state.acted_triggers:
            continue
        entry = store.entry("trigger", tid)
        if is_expired(state, entry, now):
            log.debug("Proactive action suppressed: expired trigger")
            continue
        r = resolve_inputs(state, tid)
        if r is None:
            continue
        cat, merchant, trg, customer, parts = r
        mkey = parts[1][1]
        ckey = parts[3][1] or ""
        pb = get_playbook(as_str(trg.get("kind")), trg.get("scope") == "customer" or bool(trigger_customer_id(trg)))
        hold = outreach_hold(state, mkey, ckey if pb.who == "customer" else "", trigger_urgency(trg, pb.urgency), now)
        if hold:
            log.debug("Proactive action held: %s", hold)
            continue
        d = decide(cat, merchant, trg, customer, now=replay_clock, weights=state.cfg.opportunity_weights)
        if not d.sendable or d.tick_skip:
            log.debug("Proactive action suppressed: %s", d.tick_skip or d.skip_reason)
            continue
        customer_facing = d.send_as == "merchant_on_behalf"
        delivered = parse_now(entry.delivered_at)
        key = cache_key_for(state, parts, d) if state.engine.llm.enabled else ""
        c = Candidate(tid, d, score(d, entry.seq > state.last_tick_seq, now - delivered if delivered else None),
                      mkey, key, customer_facing, ckey if customer_facing else "")
        if eligible(state, c, now) and not _repeat(state, c, d.body, now):
            out.append(c)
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
            ck = (c.merchant_key, c.customer_key)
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


def start_compose(state: BotState, decision: Decision, key: str, budget_s: float) -> Optional[asyncio.Task]:
    """Reuse a composition or use immediate fallback when the queue is full."""
    t = state.inflight.get(key)
    if t is not None and not t.done():
        return t
    if not state.engine.llm.enabled or len(state.inflight) >= 2 * state.cfg.llm_concurrency:
        return None
    loop = asyncio.get_running_loop()
    t = loop.create_task(state.engine.compose_async(decision, key, budget_s=budget_s))
    state.inflight[key] = t

    def finished(done):
        if state.inflight.get(key) is done:
            state.inflight.pop(key)
        if not done.cancelled():
            done.exception()     # a background failure is handled by the deterministic composer

    t.add_done_callback(finished)
    return t


async def run_tick(state: BotState, now: dt.datetime, trigger_ids: list) -> list:
    cfg = state.cfg
    deadline = time.monotonic() + min(8.0, cfg.tick_deadline_s)
    generation = state.generation
    state.observe_clock(now)
    now = state.clock or now
    revision = state.store.max_seq()
    chosen = select(state, gather(state, now, trigger_ids, deadline - 0.1))
    results = {}
    for c in chosen:
        hit = state.engine.cache.get(c.cache_key) if state.engine.llm.enabled else None
        if hit:
            results[c.cache_key] = (hit.body, "cache", hit.reason)

    left = deadline - time.monotonic() - 0.35
    if left > 0.15:
        tasks = {c.cache_key: task for c in chosen if c.cache_key not in results
                 if (task := start_compose(state, c.decision, c.cache_key, left)) is not None}
        if tasks:
            await asyncio.wait(set(tasks.values()), timeout=left)
        for key, task in tasks.items():
            if task.done() and not task.cancelled() and task.exception() is None:
                fin = task.result()
                if fin.body:
                    results[key] = (fin.body, fin.source, fin.reason)

    # Replan changed inputs and commit without yielding. Two overlapping ticks can
    # share a composition, but only one can commit the trigger or suppression key.
    if state.generation != generation:
        return []
    if state.store.max_seq() != revision or (state.clock and state.clock > now):
        now = state.clock or now
        chosen = select(state, gather(state, now, trigger_ids, deadline - 0.05))

    actions: list = []
    for c in chosen:
        d = c.decision
        if not eligible(state, c, now):
            continue
        fallback_reason = "tick_budget" if state.engine.llm.enabled else "llm_disabled"
        body, source, reason = results.get(c.cache_key, (d.body, "fallback", fallback_reason))
        if _repeat(state, c, body, now):
            body, source, reason = d.body, "fallback", "repeated_model_body"
            if _repeat(state, c, body, now):
                continue
        action = _record(state, c, body, now)
        history = state.recent_openings.setdefault((c.merchant_key, c.customer_key), [])
        history[:] = history[-7:] + [(_opening_fingerprint(body), now)]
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
    state.used_keys.add((c.merchant_key, c.customer_key, d.suppression_key))
    state.acted_triggers.add(c.tid)
    if d.plan.intent_key:
        state.delivered_intents.add((c.merchant_key, d.plan.intent_key))
    if not c.customer_facing:
        ms = state.merchant(c.merchant_key)
        ms.last_proactive_at = now
        ms.unanswered += 1
        ms.auto_reply_count = 0                 # a fresh conversation starts a fresh auto-reply ladder
    conv = Conversation(id=d.conversation_id, merchant_id=c.merchant_key, customer_id=c.customer_key or None,
                        trigger_id=c.tid, kind=ctx.kind, send_as=d.send_as, cta=d.cta, plan=d.plan, decision=d)
    conv.topic_versions = state.topic_revision(conv, now)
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


def precompose(state: BotState, trigger_id: str) -> None:
    """Speculate only when a slot is free and this trigger is eligible to send."""
    if not state.engine.llm.enabled or len(state.inflight) >= state.cfg.llm_concurrency:
        return
    if state.clock is not None:
        for c in gather(state, state.clock, [trigger_id], time.monotonic() + 0.1):
            if not state.engine.cache.get(c.cache_key):
                start_compose(state, c.decision, c.cache_key, state.cfg.tick_deadline_s)
        return
    resolved = resolve_inputs(state, trigger_id)
    if resolved is None:
        return
    cat, merchant, trigger, customer, parts = resolved
    decision = decide(cat, merchant, trigger, customer, weights=state.cfg.opportunity_weights)
    if decision.sendable and not decision.tick_skip:
        key = cache_key_for(state, parts, decision)
        if not state.engine.cache.get(key):
            start_compose(state, decision, key, state.cfg.tick_deadline_s)
