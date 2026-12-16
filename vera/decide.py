"""Decision engine entry point: (category, merchant, trigger, customer) -> Decision.

Order of work:
  1. resolve everything once (Ctx)           2. pick the playbook for the kind
  3. customer gates (known? consent?)         4. planner builds Plan + FactSheet (never crashes)
  5. fallback text + validator                6. rationale built from the Plan notes (never from an LLM)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from . import fallback, playbooks, selector, validator
from .analysis import Analysis, analyze
from .context import Ctx, Plan
from .grounding import Claim, links
from .normalize import as_str, sanitize, stable_int
from .opportunities import Opportunity, candidate_plans, generate, rank

SEND_AS = {"merchant": "vera", "customer": "merchant_on_behalf"}


@dataclass
class Decision:
    ctx: Ctx
    plan: Plan
    playbook: playbooks.Playbook
    send_as: str
    cta: str
    urgency: int
    suppression_key: str
    conversation_id: str
    template_name: str
    template_params: list
    rationale: str
    consent: str = "n/a"
    body: str = ""
    skip_reason: Optional[str] = None       # cannot send at all
    tick_skip: Optional[str] = None         # skip in /tick only
    validation: list = field(default_factory=list)
    source: str = "fallback"                # who wrote d.body: "fallback" | "llm" | "cache"
    source_reason: str = ""                 # WHY it is a fallback (llm_disabled, llm_error:rate_limited, validator_rejected: ...)
    provider: str = ""                      # provider + model that wrote an LLM body
    model: str = ""
    candidates: dict = field(default_factory=dict)   # candidate scores when several were generated
    analysis: Optional[Analysis] = None
    opportunities: list[dict] = field(default_factory=list)
    opportunity_score: float = 0.0
    next_action: str = "inform"
    claims: tuple[Claim, ...] = ()
    quality: dict[str, float] = field(default_factory=dict)
    verified_candidates: int = 0

    @property
    def sendable(self) -> bool:
        return not (self.skip_reason or self.validation) and bool(self.body)


def _short_id(x: str, prefix: str) -> str:
    m = re.match(rf"({prefix}_?\d+)", x or "")
    return m.group(1) if m else f"{prefix}{stable_int(x) % 10000:04d}"


def conversation_id(ctx: Ctx) -> str:
    parts = ["conv", _short_id(ctx.mid, "m")]
    if ctx.cid:
        parts.append(_short_id(ctx.cid, "c"))
    parts.append(re.sub(r"[^a-z0-9]+", "", ctx.kind.lower())[:24] or "trigger")
    parts.append(format(stable_int(ctx.mid, ctx.cid, ctx.tid, ctx.kind), "x"))
    return "_".join(parts)


def suppression_key(ctx: Ctx) -> str:
    sk = as_str(ctx.trigger.get("suppression_key"))
    if sk:
        return sk
    return f"{ctx.kind}:{_short_id(ctx.mid, 'm')}" + (f":{_short_id(ctx.cid, 'c')}" if ctx.cid else "") + f":{ctx.tid or 'na'}"


def template_name(kind: str, who: str) -> str:
    k = re.sub(r"[^a-z0-9_]", "", (kind or "generic").lower())
    return f"vera_{k}_v1" if who == "merchant" else f"merchant_{k}_v1"


def _rationale(ctx: Ctx, plan: Plan, pb: playbooks.Playbook, consent: str, reason: str) -> str:
    who = "the merchant" if pb.who == "merchant" else "the customer on the merchant's behalf"
    bits = [f"{ctx.kind} -> message to {who}."]
    if plan.notes:
        bits.append(" ".join(n.strip() for n in plan.notes))
    if plan.lever:
        bits.append(f"Lever: {plan.lever}.")
    if plan.evidence and plan.evidence != "n/a":
        bits.append(f"Evidence check: {plan.evidence}.")
    if pb.who == "customer" and consent != "n/a":
        bits.append(f"Consent: {reason}.")
    if ctx.placeholder:
        bits.append("The trigger payload was a placeholder, so nothing was taken from it.")
    if plan.cta:
        bits.append(f"CTA: {plan.cta}.")
    return re.sub(r"\s+", " ", " ".join(bits)).strip()


def decide(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None, now=None, *,
           weights: Optional[dict] = None, rank_opportunities: bool = True, compose_strategies: bool = False,
           verify_claims: bool = True, quality_ranker: bool = True) -> Decision:
    ctx = Ctx(sanitize(category), sanitize(merchant), sanitize(trigger), sanitize(customer) if customer else None, now=now)
    has_customer = ctx.scope == "customer" or bool(ctx.cid)
    pb = playbooks.get(ctx.kind, has_customer)
    analysis = analyze(ctx, pb.who, pb.urgency)
    who = ctx.scope = pb.who
    consent, reason, skip = analysis.consent, analysis.consent_reason, analysis.stop_reason
    ctx.cmode = "full" if consent == "n/a" else consent
    plan: Plan
    if skip:
        plan = Plan(angle=ctx.kind, no_message=skip, notes=[skip + "."])
    else:
        try:
            plan = pb.planner(ctx)
        except Exception as e:  # the engine must never crash a tick
            try:
                plan = playbooks.GENERIC.planner(ctx) if who == "merchant" else Plan(no_message="customer trigger could not be verified")
                plan.notes.append(f"Planner could not use this trigger ({type(e).__name__}).")
            except Exception:
                plan = Plan(angle=ctx.kind, no_message="planner failed")

    opportunities = rank(generate(ctx, plan, analysis, rank_opportunities), weights)
    chosen, plan, body, errors, quality, count = _select_opening(opportunities, compose_strategies, verify_claims, quality_ranker)
    ctx = chosen.ctx
    send_as = SEND_AS[who]
    if not body:
        plan.cta = "none"
    cta = (plan.cta or "open_ended") if body else "none"
    params = [ctx.sal if who == "merchant" else (ctx.customer_info()["name"] if ctx.customer else ctx.biz),
              plan.lead.strip()[:160], plan.ask.strip()[:160]]
    rationale = _rationale(ctx, plan, pb, consent, reason)
    if errors:
        rationale += " Suppressed because the planned wording failed validation."
    return Decision(ctx=ctx, plan=plan, playbook=pb, send_as=send_as, cta=cta, urgency=analysis.urgency,
                    suppression_key=suppression_key(ctx), conversation_id=conversation_id(ctx),
                    template_name=template_name(ctx.kind, who), template_params=params, rationale=rationale,
                    consent=consent, body=body, skip_reason=plan.no_message or ("no validated grounded message" if errors else None),
                    tick_skip=plan.tick_skip, validation=errors, analysis=analysis,
                    opportunities=[{"key": op.key, "action": op.action,
                                    "evidence": tuple({"id": f.key, "source": f.source, "kind": f.kind}
                                                      for f in op.ctx.facts.facts if f.key in op.evidence_keys),
                                    "features": op.features, "score": op.score} for op in opportunities],
                    opportunity_score=chosen.score,
                    next_action=chosen.action if body else "suppress", claims=links(ctx, plan) if body else (),
                    quality=quality, verified_candidates=count)


def _select_opening(opportunities: list[Opportunity], strategies: bool, verify_claims: bool, use_quality: bool):
    initial = opportunities[0]
    if initial.plan.no_message:
        return initial, initial.plan, "", [], {}, 0
    first_errors = []
    for op in opportunities:
        valid = []
        for plan in candidate_plans(op, strategies):
            body = fallback.assemble(op.ctx, plan)
            result = validator.check(body, op.ctx, plan, plan.cta, relax_length=bool(plan.draft), verify_claims=verify_claims)
            if result.ok:
                quality = selector.rubric_signals(body, op.plan.lead_numbers, ctx=op.ctx, plan=op.plan)
                valid.append((plan, body, quality))
            elif not first_errors:
                first_errors = result.errors
        if valid:
            plan, body, quality = max(valid, key=lambda item: sum(item[2].values())) if use_quality else valid[0]
            return op, plan, body, [], quality, len(valid)
    return initial, initial.plan, "", first_errors, {}, 0
