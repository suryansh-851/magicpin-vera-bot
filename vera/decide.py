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

from . import fallback, playbooks, validator
from .context import Ctx, Plan
from .evidence import consent_mode, kind_fits
from .kinds_merchant import bare_plan
from .normalize import URL_ANY, as_dict, as_str, g, sanitize, stable_int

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

    @property
    def sendable(self) -> bool:
        return not self.skip_reason and bool(self.body)


def _short_id(x: str, prefix: str) -> str:
    m = re.match(rf"({prefix}_?\d+)", x or "")
    return m.group(1) if m else f"{prefix}{stable_int(x) % 10000:04d}"


def conversation_id(ctx: Ctx) -> str:
    parts = ["conv", _short_id(ctx.mid, "m")]
    if ctx.cid:
        parts.append(_short_id(ctx.cid, "c"))
    parts.append(re.sub(r"[^a-z0-9]+", "", ctx.kind.lower())[:24] or "trigger")
    parts.append(format(stable_int(ctx.mid, ctx.cid, ctx.tid, ctx.kind) % 0xFFFFFF, "06x"))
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


def decide(category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None, now=None) -> Decision:
    ctx = Ctx(sanitize(category), sanitize(merchant), sanitize(trigger), sanitize(customer) if customer else None, now=now)
    has_customer = bool(customer) or bool(ctx.cid)
    pb = playbooks.get(ctx.kind, has_customer)
    who = pb.who
    ctx.scope = "customer" if who == "customer" else "merchant"
    ctx.cmode = "full"
    consent, reason = "n/a", ""
    skip: Optional[str] = None

    if who == "customer":
        if not ctx.customer:
            skip = "customer-facing trigger but the customer record is not available"
        else:
            consent, reason = consent_mode(ctx.customer, ctx.kind)
            ctx.cmode = consent
            if consent == "none":
                skip = f"no message: {reason}"
    plan: Plan
    if skip:
        plan = Plan(angle=ctx.kind, no_message=skip, notes=[skip + "."])
    else:
        try:
            plan = pb.planner(ctx)
        except Exception as e:  # the engine must never crash a tick
            try:
                plan = bare_plan(ctx, f"fallback.{ctx.kind}") if who == "merchant" else playbooks.kc.plan_checkin(ctx, "Planner error, safe check-in used.")
                plan.notes.append(f"(planner fell back after {type(e).__name__})")
            except Exception:
                plan = Plan(angle=ctx.kind, no_message="planner failed")

    send_as = SEND_AS[who]
    body = "" if plan.no_message else fallback.assemble(ctx, plan)
    if body and URL_ANY.search(body):          # last line of defence: a URL can never leave the building
        body = re.sub(r"\s{2,}", " ", URL_ANY.sub("", body)).strip()
    cta = plan.cta or "open_ended"
    urgency = int(as_str(ctx.trigger.get("urgency")) or pb.urgency) if as_str(ctx.trigger.get("urgency")).isdigit() else pb.urgency
    params = [ctx.sal if who == "merchant" else (ctx.customer_info()["name"] if ctx.customer else ctx.biz),
              plan.lead.strip()[:160], plan.ask.strip()[:160]]
    d = Decision(ctx=ctx, plan=plan, playbook=pb, send_as=send_as, cta=cta, urgency=urgency,
                 suppression_key=suppression_key(ctx), conversation_id=conversation_id(ctx),
                 template_name=template_name(ctx.kind, who), template_params=params,
                 rationale=_rationale(ctx, plan, pb, consent, reason), consent=consent, body=body,
                 skip_reason=plan.no_message, tick_skip=plan.tick_skip)
    if d.body:
        res = validator.check(d.body, ctx, plan, cta, relax_length=bool(plan.draft))
        d.validation = res.errors
    return d
