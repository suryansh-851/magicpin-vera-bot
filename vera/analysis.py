"""Facts about the event, recipient and merchant at the time of a decision."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from .context import Ctx
from .evidence import DIRECTION, consent_mode, grade_perf, kind_fits, perf
from .levers import pending_thread
from .normalize import as_dict, as_num, as_str, parse_dt, trigger_customer_id


@dataclass(frozen=True)
class Analysis:
    performance: dict
    peers: dict
    offers: tuple
    trigger_facts: dict
    movement: dict
    consent: str
    consent_reason: str
    stop_reason: str
    pending: Optional[dict]
    last_exchange: Optional[datetime]
    expiry: Optional[datetime]
    urgency: int
    timing: float


def same_id(a: str, b: str) -> bool:
    return bool(a and b and (a == b or (min(len(a), len(b)) >= 5 and (a.startswith(b + "_") or b.startswith(a + "_")))))


def recipient_permission(ctx: Ctx, who: str) -> tuple[str, str, str]:
    if not ctx.merchant or not ctx.category:
        return "n/a", "", "merchant or category context is unavailable"
    if who == "merchant":
        wrong_recipient = ctx.scope == "customer" or bool(ctx.cid)
        return "n/a", "", "trigger recipient does not match the playbook" if wrong_recipient else ""
    if not ctx.customer:
        return "n/a", "", "customer-facing trigger but the customer record is not available"
    customer_id = trigger_customer_id(ctx.trigger)
    if customer_id and not same_id(customer_id, ctx.cid):
        return "n/a", "", "customer does not match the trigger"
    if not same_id(as_str(ctx.customer.get("merchant_id")), as_str(ctx.merchant.get("merchant_id"))):
        return "n/a", "", "customer does not belong to this merchant"
    if not kind_fits(ctx.kind, ctx.slug):
        return "n/a", "", "customer trigger is unrelated to this category"
    consent, reason = consent_mode(ctx.customer, ctx.kind)
    return consent, reason, f"no message: {reason}" if consent == "none" else ""


def _in_hours(later: datetime, earlier: datetime) -> float:
    return (later.replace(tzinfo=later.tzinfo or timezone.utc) - earlier.replace(tzinfo=earlier.tzinfo or timezone.utc)).total_seconds() / 3600


def trigger_urgency(trigger: dict, default: int) -> int:
    return max(1, min(5, int(as_num(trigger.get("urgency")) or default)))


def analyze(ctx: Ctx, who: str, default_urgency: int) -> Analysis:
    consent, reason, stop = recipient_permission(ctx, who)
    expiry = parse_dt(ctx.trigger.get("expires_at"))
    reference = ctx.ref_date
    urgency = trigger_urgency(ctx.trigger, default_urgency)
    hours = _in_hours(expiry, reference) if expiry and reference else None
    timing = urgency / 5
    if hours is not None and hours >= 0:
        timing = max(timing, 1 - min(1, hours / 168))
    latest = [stamp for h in ctx.history if (stamp := parse_dt(h.get("ts"))) is not None]
    pending = pending_thread(ctx) if who == "merchant" else None
    last_exchange = max(latest, key=lambda stamp: stamp.replace(tzinfo=stamp.tzinfo or timezone.utc), default=None)
    if pending and reference and last_exchange and not 0 <= _in_hours(reference, last_exchange) <= 24:
        pending = None
    movement = grade_perf(ctx.kind, ctx.merchant, ctx.payload) if ctx.kind in DIRECTION else {}
    peers = {k: v for k, raw in as_dict(ctx.category.get("peer_stats")).items() if (v := as_num(raw)) is not None}
    return Analysis(movement.get("pf") or perf(ctx.merchant), peers, tuple(ctx.active_offers()),
                    {} if ctx.placeholder else ctx.payload, movement, consent, reason, stop,
                    pending, last_exchange, expiry, urgency, timing)
