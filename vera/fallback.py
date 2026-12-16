"""Fallback composer: turns a Plan into the final WhatsApp text, with no LLM.

The planners already wrote the sentences from facts that carry sources, so this is only assembly:
    merchant-facing : lead (already has the salutation) + supports + [draft block] + ask
    customer-facing : greeting + lead + supports + ask + [opt-out line]
It is what gets sent when there is no LLM key, when the LLM output fails validation twice, or at the deadline.
"""
from __future__ import annotations

import re

from .context import Ctx, Plan

_SPACES = re.compile(r"[ \t]+")


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def _sentence(s: str) -> str:
    s = _SPACES.sub(" ", s or "").strip()
    return s


def _clean(text: str) -> str:
    text = re.sub(r"\.\.+", ".", text)
    return re.sub(r"\s+([,.?!])", r"\1", text).strip()


def assemble(ctx: Ctx, plan: Plan) -> str:
    parts: list = []
    if ctx.scope == "customer" or plan.greeting:
        if plan.greeting:
            parts.append(_sentence(plan.greeting))
        lead = _sentence(plan.lead)
        parts.append(_cap(lead) if plan.greeting else lead)
    else:
        parts.append(_sentence(plan.lead))
    for s in plan.supports:
        parts.append(_sentence(s))
    text = " ".join(p for p in parts if p)
    tail = _sentence(plan.ask)
    if plan.optout:
        tail = f"{tail} {_sentence(plan.optout)}".strip()
    if plan.draft:
        return "\n\n".join(part for part in (_clean(text), plan.draft.strip(), _clean(tail)) if part)
    return _clean(f"{text} {tail}")
