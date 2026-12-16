"""Generate and rank relevant work before deciding how to phrase it."""
from __future__ import annotations

from copy import copy
from dataclasses import dataclass, replace

from .analysis import Analysis
from .context import Ctx, Plan
from .kinds_merchant import add_lever_facts, ask_for, cap, yes_to
from .levers import Lever, compute_levers
from .normalize import as_num

WEIGHTS = {"relevance": .30, "evidence": .23, "impact": .15, "actionability": .15,
           "timing": .07, "personalization": .10}

CONVERSION = {"views_up_calls_down", "calls_down", "calls_gap", "ctr_gap", "reach_gap", "views_down", "views_gap"}
RETENTION = {"retention_gap", "lapsed_customers", "churn_above_peer"}
VISIBILITY = {"stale_posts", "no_recent_post", "unverified", "delivery_gap", "trend"}
EXPLORATORY = {"dormant_with_vera", "curious_ask_due", "competitor_opened", "milestone_reached"}

_CALL_DRAFTS = {
    "dentists": ("a profile post inviting patients to call for appointment times", "appointment times ke liye call wala post chahiye toh"),
    "salons": ("a profile post asking customers to call for available slots", "available slots ke liye call wala post chahiye toh"),
    "restaurants": ("a profile post inviting customers to call about the menu", "menu ke liye call wala post chahiye toh"),
    "gyms": ("a profile post inviting people to call about classes", "classes ke liye call wala post chahiye toh"),
    "pharmacies": ("a profile post showing customers how to check stock by phone", "stock check karne ke liye call wala post chahiye toh"),
}
_CALL_SUBJECTS = {"dentists": "appointment times", "salons": "available slots", "restaurants": "the menu",
                  "gyms": "classes", "pharmacies": "medicine availability"}
_NEEDS_SUPPORT = {"regulation_change", "supply_alert", "research_digest", "cde_opportunity"}
_PRIMARY_LEVERS = {
    "dentists": {"views_up_calls_down", "calls_down", "calls_gap", "unverified"},
    "salons": {"trend", "views_up_calls_down", "calls_gap"},
    "restaurants": {"delivery_gap", "reach_gap", "pos_theme"},
    "gyms": RETENTION | {"trend"},
    "pharmacies": {"delivery_gap", "calls_gap", "unverified"},
}


@dataclass
class Opportunity:
    key: str
    ctx: Ctx
    plan: Plan
    action: str
    evidence_keys: tuple[str, ...]
    features: dict[str, float]
    score: float = 0.0


def next_action(plan: Plan, analysis: Analysis) -> str:
    if plan.no_message:
        return "suppress"
    if plan.tick_skip:
        return "wait"
    if plan.draft:
        return "draft"
    if analysis.pending and ("continuity" in plan.lever or plan.intent_key):
        return "follow_up"
    if plan.cta == "open_ended" and plan.ask.rstrip().endswith("?"):
        return "qualify"
    return "recommend" if plan.ask else "inform"


def _facts_for_plan(ctx: Ctx, plan: Plan) -> tuple[str, ...]:
    anchors = [key for key in (plan.lead_key, *plan.support_keys) if ctx.facts.has(key)]
    return tuple(dict.fromkeys(anchors or [fact.key for fact in ctx.facts.facts]))


def _opportunity(key: str, ctx: Ctx, plan: Plan, analysis: Analysis, *, relevance: float, impact: float) -> Opportunity:
    keys = _facts_for_plan(ctx, plan)
    facts = [f for f in ctx.facts.facts if f.key in keys]
    direct = any(f.source.startswith(("merchant.", "customer.", "trigger.")) for f in facts)
    personal = any(f.source.startswith(("merchant.", "customer.")) for f in facts)
    return Opportunity(key, ctx, plan, next_action(plan, analysis), keys, {
        "relevance": relevance,
        "evidence": 1.0 if direct else .8 if facts else .25,
        "impact": impact,
        "actionability": 1.0 if plan.draft else .9 if plan.ask and plan.action_subject else .7 if plan.ask else .35,
        "timing": analysis.timing,
        "personalization": 1.0 if personal else .5 if analysis.pending else .3,
    })


def _business_impact(lever: Lever, analysis: Analysis) -> float:
    if lever.key in {"calls_gap", "views_gap", "reach_gap", "ctr_gap"}:
        metric = {"calls_gap": "calls", "ctr_gap": "ctr"}.get(lever.key, "views")
        peer_key = "avg_ctr" if metric == "ctr" else f"avg_{metric}_30d"
        current, peer = analysis.performance.get(metric), analysis.peers.get(peer_key)
        if current is not None and peer:
            return min(1, abs(current - peer) / peer)
    return min(1, lever.strength / 10)


def _lever_plan(ctx: Ctx, base: Plan, lever: Lever, preserve_event: bool) -> Plan:
    plan = replace(base, angle=f"{ctx.kind}.{lever.key}", ask="", action_subject=lever.subject, action_channel="",
                   supports=[], support_keys=[], notes=[], cta="binary_yes_no")
    add_lever_facts(ctx, lever)
    if preserve_event:
        plan.supports = [lever.support or cap(lever.lead)]
        plan.support_keys = [fact[0] for fact in lever.facts]
    else:
        plan.lead = ctx.hello(lever.lead)
        plan.lead_key, plan.lead_numbers = lever.facts[0][0], lever.lead_numbers
        plan.protected_claims = []
        plan.evidence = "confirmed"
    if lever.key in CONVERSION and ctx.slug in _CALL_DRAFTS:
        plan.ask = yes_to(ctx, *_CALL_DRAFTS[ctx.slug])
        plan.action_subject = _CALL_SUBJECTS[ctx.slug]
        plan.action_channel = "call"
    else:
        plan.ask, _ = ask_for(ctx, lever.ask_key, plan.cta, lever.suggest, lever.subject)
    plan.lever = "a specific business action supported by the current record"
    plan.notes.append(f"The next action addresses {lever.why}.")
    return plan


def generate(ctx: Ctx, plan: Plan, analysis: Analysis, enabled: bool = True) -> list[Opportunity]:
    movement = analysis.movement
    preserve_event = bool(movement and plan.lead_key and plan.lead_numbers)
    exact_event = bool(analysis.trigger_facts) and plan.evidence not in {"unverifiable", "weak", "contradicted"}
    base_relevance = 1.0 if exact_event or plan.draft else .86 if preserve_event else .69
    base_impact = min(1, abs(movement.get("delta") or 0) / .30) if movement else .55
    choices = [_opportunity("event", ctx, plan, analysis, relevance=base_relevance, impact=base_impact)]
    if not enabled or ctx.scope == "customer" or plan.no_message or plan.draft or plan.intent_key or analysis.pending:
        return choices
    if "unverified_listing" in plan.support_keys or plan.action_subject and movement.get("grade") == "confirmed":
        return choices
    if not movement and (exact_event or ctx.kind not in EXPLORATORY):
        return choices
    if ctx.kind == "milestone_reached" and plan.lead_key == "customer_checkpoint":
        return choices
    if ctx.kind == "competitor_opened" and plan.lead_key == "strength_theme":
        return choices

    primary = _PRIMARY_LEVERS.get(ctx.slug, set())
    eligible = (CONVERSION | VISIBILITY | (RETENTION if ctx.slug == "gyms" else set())) if movement else primary
    if preserve_event:
        eligible = eligible - {"calls_down", "views_down", "views_up_calls_down"}
    levers = compute_levers(ctx, performance=analysis.performance, benchmarks=analysis.peers)
    relevant = [l for l in levers if l.key in eligible and l.facts]
    if movement.get("grade") in {"weak", "contradicted"}:
        relevant = [l for l in relevant if l.key != "unverified"
                    and (l.key not in CONVERSION or l.key in {"calls_gap", "reach_gap"})]
    elif ctx.kind == "curious_ask_due" and plan.ask:
        return choices
    for lever in relevant[:4]:
        candidate_ctx = copy(ctx)
        candidate_ctx.facts = ctx.facts.fork()
        candidate = _lever_plan(candidate_ctx, plan, lever, preserve_event)
        relevance = (.90 if lever.key in primary else .80) if preserve_event else (.78 if lever.key in primary else .65)
        if lever.key == "delivery_gap" and ctx.slug in {"restaurants", "pharmacies"}:
            relevance = 1.0
        if plan.action_subject and not lever.subject and lever.key != "delivery_gap":
            relevance -= .14
        opportunity = _opportunity(lever.key, candidate_ctx, candidate, analysis, relevance=relevance,
                                   impact=_business_impact(lever, analysis))
        if lever.key == "delivery_gap":
            opportunity.features["actionability"] = 1.0
        choices.append(opportunity)
    return choices


def rank(opportunities: list[Opportunity], weights: dict | None = None) -> list[Opportunity]:
    weights = weights or WEIGHTS
    effective = {k: w if (w := as_num(weights.get(k))) is not None and w >= 0 else default
                 for k, default in WEIGHTS.items()}
    scale = sum(effective.values()) or 1
    for op in opportunities:
        op.score = sum(op.features[k] * w for k, w in effective.items()) / scale
    return sorted(opportunities, key=lambda op: -op.score)


def candidate_plans(opportunity: Opportunity, enabled: bool = True) -> list[Plan]:
    plan = opportunity.plan
    alternatives = [plan]
    if (enabled and opportunity.ctx.scope == "merchant" and opportunity.ctx.kind not in _NEEDS_SUPPORT
            and "unverified_listing" not in plan.support_keys and plan.ask and not plan.draft and not plan.protected_claims):
        if len(plan.supports) > 1:
            alternatives.append(replace(plan, supports=plan.supports[:1], support_keys=plan.support_keys[:1]))
    return alternatives
