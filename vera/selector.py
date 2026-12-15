"""Candidate selector. NOT the grader: it only looks at cheap, checkable features, so picking among candidates never
turns into tuning against the evaluator. The fallback text competes too (with a small penalty), so a worse LLM rewrite
can never beat a better deterministic message.
"""
from __future__ import annotations

import re

from .normalize import number_tokens

FILLER = re.compile(r"hope you|just checking|touch base|reaching out|wanted to reach|circle back|as per my last|kindly", re.I)
TINY_REPLY = re.compile(r"reply\s+(1|yes|confirm|2)\b|\b1 (for|to)\b|likh(iye|ie| dijiye)|just say|one word|a photo", re.I)


def _sentences(text: str) -> list:
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def score(body: str, must_include: list, is_fallback: bool = False) -> float:
    sents = _sentences(body)
    words = len(re.findall(r"\S+", body))
    sc = 0.0
    if len(sents) >= 2 and number_tokens(sents[1] if sents[0].count(" ") < 4 else sents[0]):
        sc += 2.0                                    # the opening names a concrete number / date / price
    have = set(number_tokens(body))
    sc += 1.5 * min(3, sum(1 for n in must_include if str(n) in have))
    last = sents[-1] if sents else ""
    if TINY_REPLY.search(body[-160:]) or "?" in last:
        sc += 2.0                                    # one tiny reply is enough
    sc += 1.0 if 25 <= words <= 70 else -1.0
    if FILLER.search(body):
        sc -= 3.0
    if len(sents) > 5:
        sc -= 1.0
    return sc - (0.5 if is_fallback else 0.0)


def pick(candidates: list, must_include: list, fallback_body: str) -> tuple:
    """candidates: list of (angle, body). Returns (index_or_-1_for_fallback, body, scores)."""
    scored = [(score(b, must_include), i, b) for i, (a, b) in enumerate(candidates)]
    if fallback_body:
        scored.append((score(fallback_body, must_include, True), -1, fallback_body))
    scored.sort(key=lambda x: (-x[0], x[1] < 0, x[1]))
    best = scored[0]
    return best[1], best[2], {("fallback" if i < 0 else f"c{i}"): round(s, 2) for s, i, _ in scored}
