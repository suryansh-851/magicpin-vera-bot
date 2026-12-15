"""The playbook TABLE: trigger kind -> who we talk to, which planner builds the content, defaults.

Adding a new trigger kind = add one row here (+ one planner). Unknown kinds fall back to `GENERIC`,
which never claims an event and leads with the strongest verifiable merchant number.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from . import kinds_customer as kc
from . import kinds_merchant as km


@dataclass(frozen=True)
class Playbook:
    kind: str
    who: str                      # "merchant" (send_as vera) | "customer" (send_as merchant_on_behalf)
    planner: Callable
    urgency: int = 2              # default when the trigger carries no urgency
    one_line: str = ""            # what this kind is for (README / interview)


_ROWS = [
    # merchant-facing --------------------------------------------------------
    Playbook("research_digest", "merchant", km.plan_research_digest, 2, "digest item tied to the merchant's own cohort"),
    Playbook("regulation_change", "merchant", km.plan_regulation_change, 3, "rule + effective date + what to check"),
    Playbook("cde_opportunity", "merchant", km.plan_cde, 2, "event + credits + fee, weekday from the ISO date"),
    Playbook("competitor_opened", "merchant", km.plan_competitor, 3, "lead with OWN strength, never a price war"),
    Playbook("perf_dip", "merchant", km.plan_perf_dip, 4, "verified drop, else tell the truth and pivot"),
    Playbook("perf_spike", "merchant", km.plan_perf_spike, 3, "verified rise + likely driver, do not oversell"),
    Playbook("seasonal_perf_dip", "merchant", km.plan_seasonal_dip, 2, "this dip is normal; shift to retention"),
    Playbook("milestone_reached", "merchant", km.plan_milestone, 2, "milestone + gap, draft the review ask"),
    Playbook("review_theme_emerged", "merchant", km.plan_review_theme, 3, "theme + count + quote"),
    Playbook("dormant_with_vera", "merchant", km.plan_dormant, 1, "one fresh concrete fact, no guilt"),
    Playbook("winback_eligible", "merchant", km.plan_winback, 3, "expired plan + dip + lapsed customers"),
    Playbook("renewal_due", "merchant", km.plan_renewal, 3, "status-aware renewal"),
    Playbook("curious_ask_due", "merchant", km.plan_curious, 1, "a sharp question with a guess from own data"),
    Playbook("festival_upcoming", "merchant", km.plan_festival, 2, "festival from payload only; early = plan ahead"),
    Playbook("category_seasonal", "merchant", km.plan_category_seasonal, 2, "trend numbers + shelf action"),
    Playbook("supply_alert", "merchant", km.plan_supply_alert, 5, "batch + molecule + manufacturer; no invented counts"),
    Playbook("gbp_unverified", "merchant", km.plan_gbp_unverified, 2, "verification path; we cannot verify for them"),
    Playbook("ipl_match_today", "merchant", km.plan_ipl, 3, "advise against match-night promo unless it fits"),
    Playbook("active_planning_intent", "merchant", km.plan_planning, 4, "the draft itself, now"),
    # customer-facing --------------------------------------------------------
    Playbook("recall_due", "customer", kc.plan_recall, 3, "recall with real dates + slots"),
    Playbook("appointment_tomorrow", "customer", kc.plan_appointment, 4, "one binary confirm"),
    Playbook("chronic_refill_due", "customer", kc.plan_refill, 4, "medicines + run-out date, family-addressed"),
    Playbook("customer_lapsed_soft", "customer", kc.plan_lapsed, 2, "warm win-back, no shame"),
    Playbook("customer_lapsed_hard", "customer", kc.plan_lapsed, 2, "warm win-back, no shame"),
    Playbook("trial_followup", "customer", kc.plan_trial_followup, 3, "after a trial: next session slots"),
    Playbook("wedding_package_followup", "customer", kc.plan_wedding, 3, "days to wedding + next step"),
]

PLAYBOOKS = {p.kind: p for p in _ROWS}

GENERIC = Playbook("generic", "merchant", km.plan_generic, 2, "unknown kind: strongest verifiable merchant fact")


def get(kind: str, has_customer: bool = False) -> Playbook:
    pb = PLAYBOOKS.get(kind)
    if pb:
        return pb
    if has_customer:
        # An unseen customer-facing kind: a gentle check-in, never an invented event.
        safe = re.sub(r"[^a-z_]", "", kind.lower())
        why = f"Unseen customer trigger kind '{safe}': sent a light check-in that asserts only the last visit date."
        return Playbook(kind, "customer", lambda ctx: kc.plan_checkin(ctx, why), 2, "unseen customer kind: gentle check-in")
    return GENERIC
