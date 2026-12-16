"""Link material claims to evidence and check for unsupported additions."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .context import Ctx, Plan
from .evidence import consent_mode
from .normalize import number_tokens

_ASSERTIONS = {
    "cause": re.compile(r"\b(?:because|caused by|thanks to|driven by|which is why|led to|began after|started after)\b[^.!?]{0,85}", re.I),
    "timing": re.compile(r"\b(?:right after|immediately after|since then|since last \w+|last week|last month|yesterday|"
                         r"starts? (?:today|tomorrow)|ends? (?:today|tonight|tomorrow)|today only|tomorrow only|by tomorrow|"
                         r"limited time only|last chance|before midnight)\b", re.I),
    "promise": re.compile(r"\b(?:guaranteed?|ready in \d+\s*(?:min(?:ute)?s?|hours?|days?)|"
                          r"(?:i|we)(?:'ll| will) (?:send|book|publish|renew|verify|deliver)\b[^.!?]{0,45})", re.I),
    "assumption": re.compile(r"\b(?:you(?:'ve| have) (?:already )?(?:approved|agreed|requested|decided)|"
                             r"your (?:staff|team|customers|patients) (?:already |are )?(?:requested|chose|expect|waiting)|"
                             r"everyone (?:wants|loves|expects)|confirmed your booking)\b[^.!?]{0,55}", re.I),
    "offer": re.compile(r"\b(?:only \d+ slots? left|(?:your|our) (?:new |live |active )?offer (?:is |runs? )?(?:live|on|available)|"
                        r"(?:your|our) (?:live|active) [^.!?]{2,70}|(?:save|get) \d+\s*% (?:off|discount))\b", re.I),
    "comparison": re.compile(r"\b(?:(?:twice|double|triple|half) (?:the )?(?:usual|average|baseline|peer average)|"
                             r"\d+(?:\.\d+)?\s*% (?:higher|lower|more|less) than (?:the )?(?:peer|category|local|usual|average|last))\b[^.!?]{0,35}", re.I),
}
_SPECULATIVE = re.compile(r"\b(?:likely|may|might|could|estimated?|about|propos(?:e|ed|ing|al)|suggest(?:ed|ion)?|idea|would)\b", re.I)
_PRICE_PREFIX = re.compile(r"(?:₹|\b(?:rs\.?|inr)\s*)\s*([\d,]+(?:\.\d+)?)", re.I)


@dataclass(frozen=True)
class Claim:
    text: str
    kind: str
    sources: tuple[str, ...]


def _normalized(text: str) -> str:
    return " ".join(text.lower().replace("’", "'").replace("–", "-").split()).rstrip(" .!?")


def _assertions(text: str):
    for kind, pattern in _ASSERTIONS.items():
        for match in pattern.finditer(text):
            yield kind, match.group().rstrip(" ,—-")


def links(ctx: Ctx, plan: Plan) -> tuple[Claim, ...]:
    """Record the source paths of each planned line and each material figure it uses."""
    result = []
    sources = {f.key: f for f in ctx.facts.facts}
    normalized_sources = [(_normalized(f.text), f.source) for f in sources.values()]
    number_sources: dict[str, list[str]] = {}
    for fact in sources.values():
        for number in set(number_tokens(fact.text)):
            number_sources.setdefault(number, []).append(fact.source)
    anchor = (plan.lead_key, *plan.support_keys)
    primary = tuple(dict.fromkeys(sources[key].source for key in anchor if key in sources))
    for line in (plan.lead, *plan.supports, plan.draft, plan.ask):
        if not line:
            continue
        normalized = _normalized(line)
        ids = tuple(dict.fromkeys(source for text, source in normalized_sources if text in normalized))
        result.append(Claim(line, "proposal" if line == plan.ask else "planned", ids or primary))
        for number in dict.fromkeys(number_tokens(line)):
            matches = tuple(dict.fromkeys(number_sources.get(number, ())))
            if matches:
                result.append(Claim(number, "number", matches))
        for kind, assertion in _assertions(line):
            key = _normalized(assertion)
            matches = tuple(dict.fromkeys(source for text, source in normalized_sources if key in text))
            result.append(Claim(assertion, kind, matches or ids or primary))
    return tuple(result)


def verify(body: str, ctx: Ctx, plan: Plan) -> list[str]:
    """Use the selected plan and actual recipient record, independently of writer provenance."""
    if ctx.scope == "customer" and consent_mode(ctx.customer or {}, ctx.kind)[0] != "full":
        return ["customer outreach lacks consent for this action"]
    approved = (plan.greeting, plan.lead, *plan.supports, plan.ask, plan.optout)
    reference = " ".join(_normalized(line) for line in approved)
    text = body.replace(plan.draft, " ", 1) if plan.draft else body
    checks = []
    for kind, phrase in _assertions(text):
        if _normalized(phrase) not in reference:
            checks.append(f"unsupported {kind} claim")
    for fact in ctx.facts.facts:
        if fact.kind != "proposal" or not fact.source.startswith("category.offer_catalog"):
            continue
        prices = {p.replace(",", "") for p in _PRICE_PREFIX.findall(fact.text)}
        for section in re.split(r"(?<=[.!?])\s+", text):
            priced = {p.replace(",", "") for p in _PRICE_PREFIX.findall(section)}
            if (prices & priced and _normalized(section) not in reference and not _SPECULATIVE.search(section)
                    and not section.lower().startswith("reply yes for a draft")):
                checks.append("a proposed catalog price was presented as an approved offer")
    return list(dict.fromkeys(checks))
