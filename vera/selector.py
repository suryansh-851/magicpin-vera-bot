"""Compare validated copy against the selected opportunity and its deterministic wording."""
from __future__ import annotations

import re

from .normalize import looks_hinglish, number_tokens
from .validator import _sentences

FILLER = re.compile(r"hope you|just checking|touch base|reaching out|wanted to reach|circle back|as per my last|kindly", re.I)
HYPE = re.compile(r"\b(amazing|massive|unbeatable|mind-blowing|act now|limited time only)\b|!{2,}", re.I)
TINY_REPLY = re.compile(r"reply\s+(1|yes|confirm|2)\b|\b1 (for|to)\b|likh(iye|ie| dijiye)|just say|one word|a photo", re.I)
_STOP = set("about after also and are but can for from had has have how just more now one our that the their them then this was were what who will with would you your".split())


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in _STOP}


def overlap(actual: set[str], planned: set[str]) -> float:
    return min(1.0, len(actual & planned) / max(1, min(5, len(planned))))


def score(body: str, must_include: list, *, decision=None) -> float:
    ctx = decision.ctx if decision is not None else None
    plan = decision.plan if decision is not None else None
    return sum(rubric_signals(body, must_include, ctx=ctx, plan=plan).values())


def rubric_signals(body: str, must_include: list, *, ctx=None, plan=None) -> dict[str, float]:
    sents = _sentences(body)
    opening = next((s for s in sents if len(words(s)) >= 4), sents[0] if sents else "")
    text_words = words(body)
    opening_words = words(opening)
    size = len(body.split())
    ending = " ".join(sents[-2:]) if sents else ""
    lead_values = {n for value in must_include for n in number_tokens(str(value))}
    opening_values = set(number_tokens(opening))
    specificity = 2 * bool(opening_values) + 2 * len(lead_values & opening_values) / max(1, len(lead_values))
    fit = 2.0 - 2.0 * bool(HYPE.search(body))
    merchant_fit, relevance = 0.0, 0.0
    engagement = 2.0 * bool(TINY_REPLY.search(ending) or "?" in ending)
    if ctx is not None and plan is not None:
        planned = words(plan.lead)
        relevance = 4.0 * overlap(opening_words, planned)
        anchor = ctx.facts.text(plan.lead_key)
        specificity += 2.0 * overlap(opening_words, words(anchor))
        local = [f for f in ctx.facts.facts if f.key in {plan.lead_key, *plan.support_keys}
                 and f.source.startswith(("merchant.", "customer."))]
        merchant_fit = 2.0 * max((overlap(text_words, words(f.text)) for f in local), default=0.0)
        if ctx.scope == "merchant":
            wants_mix = ctx.lang == "hinglish" and "clinical" not in ctx.tone
            fit += 1.0 if looks_hinglish(body) == wants_mix else -1.0
        fit += overlap(text_words, words(plan.lead + " " + plan.ask))
        engagement += 2.0 * overlap(words(ending), words(plan.ask)) if plan.cta != "none" else 1.0
    clean = -3.0 if FILLER.search(body) else 0.0
    clean -= max(0, size - (115 if plan and plan.draft else 58)) * 0.06
    clean -= max(0, len(sents) - (9 if plan and plan.draft else 4)) * 0.4
    return {"specificity": specificity, "category_fit": fit, "merchant_fit": merchant_fit,
            "trigger_relevance": relevance, "engagement": engagement + clean}


def pick(candidates: list, must_include: list, fallback_body: str, *, decision=None) -> tuple:
    """Return (winning model index or -1, body, scores). All participants must be validated."""
    scored = [(score(body, must_include, decision=decision), i, body) for i, (_, body) in enumerate(candidates)]
    if fallback_body:
        scored.append((score(fallback_body, must_include, decision=decision), -1, fallback_body))
    best = max(scored, key=lambda candidate: (candidate[0], candidate[1] >= 0, -candidate[1]))
    return best[1], best[2], {("fallback" if i < 0 else f"c{i}"): round(s, 2) for s, i, _ in scored}
