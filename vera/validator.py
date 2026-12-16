"""Validator: the gate every message passes (LLM output AND fallback output).

Checks (each returns a short error string; empty list = pass):
  url, numbers, dates, names, taboo, action_claims, language, cta, length, lead_numbers, repeat
Numbers/dates/names must be traceable to the fact sheet; that is how we keep "no hallucinated facts" honest.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .context import Ctx, Plan
from .grounding import verify as verify_grounding
from .normalize import GLOBAL_TABOO, MONTHS, WEEKDAYS, looks_hinglish, number_tokens

URL_RE = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\.(com|in|co|org|net|io|me|app|link)\b)", re.I)
DEVANAGARI = re.compile(r"[ऀ-ॿ]")

# capitalised words that are fine even when they are not in the fact sheet
NAME_ALLOW = {
    "whatsapp", "google", "vera", "magicpin", "yes", "no", "stop", "confirm", "cancel", "reschedule", "gbp", "ok", "okay",
    "india", "indian", "i", "i'm", "i'll", "i've", "we", "we'll", "we're", "you", "your", "the", "a", "an", "hi", "hello",
    "namaste", "namaskaram", "vanakkam", "namaskara", "sat", "sun", "mon", "tue", "wed", "thu", "fri", "saturday", "sunday",
    "monday", "tuesday", "wednesday", "thursday", "friday", "ji", "mr", "mrs", "ms", "dr", "sir", "madam", "ai", "sms", "qr",
    "gst", "upi", "cta", "ctr", "faq", "pm", "am", "rx", "id", "tv", "ac", "wifi", "diy", "vip", "i'd", "it's", "that's",
    "here's", "there's", "let's", "don't", "isn't", "wouldn't", "you're", "you've", "you'd", "we'd", "we've", "what's",
}
_MONTH_FULL = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]
NAME_ALLOW |= {m.lower() for m in MONTHS} | set(_MONTH_FULL)

ACTION_CLAIMS = [
    r"\b(i|we)(?:'ve| have)\s+(?:already\s+)?(sent|published|posted|booked|scheduled|attached|shared|updated|submitted|renewed)\b",
    r"\b(i|we)\s+(?:just\s+)?(sent|published|posted|booked|scheduled|attached|submitted|renewed)\b",
    r"\b(has|have)\s+been\s+(sent|published|posted|booked|scheduled|submitted|renewed)\b",
    r"\balready\s+(sent|published|posted|booked|scheduled)\b",
    r"\b(attached|attaching)\b",
]
CTA_PHRASES = re.compile(r"(reply|want me|shall we|would you|should i|can i|do you|which|what|how|kya|chahein|likhiye|likh dijiye|bataiye|bata dijiye|"
                         r"tell (us|me)|let (us|me) know|send (us|me)|message (us|me)|write (to )?(us|me)|just say|bata do|batao|likh do|bhej dijiye|bhej do|bhejiye|"
                         r"\?)", re.I)
_CAUSE = re.compile(r"\b(?:because|as a result of|as a direct result of|driven by|caused by|thanks to|"
                    r"led to|resulted in|which is why|the reason (?:is|was)|due to|(?:began|started) after)\b[^.!?]{0,65}", re.I)
_METRIC_CHANGE = re.compile(r"\b(calls?|views?|leads?|directions?)\s+(?:(?:were|are|have|has)\s+)?"
                            r"(up|rose|increased|climbed|grew|down|fell|dropped|declined|decreased)\s+"
                            r"(?:by\s+)?(\d+(?:\.\d+)?)\s*%"
                            r"(?:\s+(this week|this month|yesterday|(?:in|over) (?:the )?(?:last|past) \d{1,4} days?)\b)?", re.I)
_UP = {"up", "rose", "increased", "climbed", "grew"}
_WINDOW_DAYS = {"this week": 7, "this month": 30, "yesterday": 1}


_CASES: list = []


def _case_bodies() -> list:
    """The 10 published case-study messages (copying them counts as plagiarism)."""
    if not _CASES:
        import json
        import os
        try:
            path = os.path.join(os.path.dirname(__file__), "data", "case_bodies.json")
            _CASES.extend(json.load(open(path, encoding="utf-8")))
        except Exception:
            _CASES.append("")
    return _CASES


def _words(t: str) -> list:
    return re.sub(r"[^a-z0-9₹% ]+", " ", t.lower()).split()


def _grams(w: list, n: int) -> set:
    return {tuple(w[i:i + n]) for i in range(len(w) - n + 1)}


def case_similarity(text: str) -> tuple:
    """(max share of our word-4-grams found in one case study, max char-5-gram Jaccard)."""
    w = _words(text)
    g4 = _grams(w, 4)
    s1 = re.sub(r"\W+", " ", text.lower())
    c1 = {s1[i:i + 5] for i in range(len(s1) - 4)}
    best_w = best_c = 0.0
    for c in _case_bodies():
        if not c:
            continue
        best_w = max(best_w, len(g4 & _grams(_words(c), 4)) / max(1, len(g4)))
        s2 = re.sub(r"\W+", " ", c.lower())
        c2 = {s2[i:i + 5] for i in range(len(s2) - 4)}
        best_c = max(best_c, len(c1 & c2) / max(1, len(c1 | c2)))
    return best_w, best_c


SIM_WORD_MAX, SIM_CHAR_MAX = 0.30, 0.55


@dataclass
class Result:
    ok: bool
    errors: list = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.ok


def _body_without_draft(body: str, plan: Optional[Plan]) -> str:
    if plan is not None and plan.draft:
        return body.replace(plan.draft.strip(), " ")
    return body


_ABBR = re.compile(r"(?:\b(?:Dr|Mr|Mrs|Ms|Prof|vs|St|No|Rs|approx|etc|e\.g|i\.e)|\b[A-Z])\.$")


def _sentences(text: str) -> list:
    """Split into sentences without breaking on 'Dr.' / 'R.' and merge 'question? Reply YES.' into one CTA unit."""
    out: list = []
    for chunk in re.split(r"\n\s*\n", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        pieces = [s for s in re.split(r"(?<=[.!?])\s+", chunk) if s.strip()]
        merged: list = []
        for piece in pieces:
            if merged and (_ABBR.search(merged[-1].strip())
                           or (merged[-1].rstrip().endswith("?") and re.match(r"(just\s+)?reply\b", piece.strip(), re.I))):
                merged[-1] = merged[-1] + " " + piece
            else:
                merged.append(piece)
        out.extend(merged)
    return out


def _dates_in(text: str) -> set:
    out = set()
    for m in re.finditer(r"\b(\d{1,2})\s+(" + "|".join(MONTHS) + r")[a-z]*\b", text, re.I):
        out.add((int(m.group(1)), [x.lower() for x in MONTHS].index(m.group(2)[:3].lower()) + 1))
    for m in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
        out.add((int(m.group(3)), int(m.group(2))))
    return out


def check(body: str, ctx: Ctx, plan: Optional[Plan] = None, cta: Optional[str] = None,
          previous: Iterable = (), relax_length: bool = False, verify_claims: bool = True) -> Result:
    errs: list = []
    text = body or ""
    low = text.lower()
    if not text.strip():
        return Result(False, ["empty body"])

    # 1. URL ---------------------------------------------------------------
    if URL_RE.search(text):
        errs.append("contains a URL or domain")

    if re.search(r"</?[a-z][a-z0-9]*[^>]*>", text, re.I):
        errs.append("contains markup / tags")

    # 2. numbers must be in the fact sheet (or a harmless option digit) ------
    allowed = ctx.facts.numbers()
    extra = set(number_tokens(" ".join([ctx.biz, ctx.locality, ctx.city, ctx.owner, ctx.sal])))  # "Studio11", "Sector 17"
    if cta == "multi_choice_slot" or (plan and (plan.cta == "multi_choice_slot" or plan.options)):
        extra |= {"1", "2"}
    for tok in number_tokens(text):
        if tok in allowed or tok in extra:
            continue
        # '10+' style tiers and years are covered by the fact sheet text; anything else is a stranger
        errs.append(f"number '{tok}' is not in the fact sheet")

    # 3. dates ---------------------------------------------------------------
    known = ctx.facts.dates()
    for d in _dates_in(text):
        if d not in known:
            errs.append(f"date {d[0]} {MONTHS[d[1] - 1]} is not in the fact sheet")

    # 4. proper nouns -------------------------------------------------------
    corpus = ctx.facts.corpus()
    prices = set(number_tokens(" ".join(re.findall(r"₹\s*([\d,.]+)", corpus))))
    quoted_prices = set(number_tokens(" ".join(re.findall(r"(?:₹|\b(?:rs\.?|inr)\s+)\s*([\d,.]+)", low))))
    if quoted_prices - prices:
        errs.append("a quoted price is not an approved price in the facts")
    for precision in re.findall(r"\b(?:right after|immediately after|as a direct result|solely because)\b", low):
        if precision not in corpus:
            errs.append("unsupported timing or causal relationship")
            break
    words_ok = set(re.findall(r"[a-z][a-z'&-]*", corpus))
    for s in _sentences(_body_without_draft(text, plan)):
        toks = re.findall(r"[A-Za-z][A-Za-z'&-]*", s)
        for i, w in enumerate(toks):
            if i == 0 or not w[:1].isupper():
                continue
            before = s[: s.find(w)].rstrip()
            if before.endswith((".", "?", "!")) and not _ABBR.search(before):
                continue  # first word of a merged sentence ("... ? Reply YES.")
            if before.endswith((")", '"', "”", "(")):
                continue  # a new clause after a bracket or a quote
            lw = w.lower().strip("'-")
            if lw in NAME_ALLOW or lw in words_ok or w.isupper() and len(w) <= 4 and lw in corpus:
                continue
            if lw.endswith("'s") and lw[:-2] in words_ok:
                continue
            if w.isupper() and len(w) <= 6 and lw in NAME_ALLOW:
                continue
            # the first word of a sentence is skipped above; a capitalised word after a colon/dash starts a new clause
            if i > 0 and re.search(r"[:\-—–]\s*$", s[: s.find(w)]):
                continue
            errs.append(f"name/word '{w}' is not in the fact sheet")

    # 5. taboo ---------------------------------------------------------------
    for t in list(ctx.taboo) + list(GLOBAL_TABOO):
        t = (t or "").strip().lower()
        if len(t) >= 3 and re.search(rf"(?<![a-z]){re.escape(t)}(?![a-z])", low):
            errs.append(f"taboo word '{t}'")

    # 6. claims we cannot back ----------------------------------------------
    for pat in ACTION_CLAIMS:
        m = re.search(pat, low)
        if m:
            errs.append(f"claims an action we have not done: '{m.group(0)}'")
            break

    # 7. language ------------------------------------------------------------
    if DEVANAGARI.search(text):
        errs.append("Devanagari script (we write Roman script only)")
    if ctx.lang == "en" and ctx.scope == "customer" and looks_hinglish(text):
        errs.append("customer prefers English but the message reads as Hinglish")
    if ctx.lang in ("hi", "hinglish") and ctx.scope == "customer" and not looks_hinglish(text):
        errs.append(f"customer language is {ctx.lang} but the message has no Hindi words")

    # 8. CTA + length --------------------------------------------------------
    main = _body_without_draft(text, plan)
    sents = _sentences(main)
    qm = main.count("?")
    if qm > 1:
        errs.append("more than one question (one CTA only)")
    last = sents[-1] if sents else ""
    opt = re.search(r"\bSTOP\b", last) and ctx.scope == "customer" and plan is not None and plan.optout
    if opt and len(sents) >= 2:
        last = sents[-2]
    if cta and cta != "none" and not CTA_PHRASES.search(last):
        errs.append("the last sentence is not a call to action")
    if cta == "binary_yes_no" and not re.search(r"\byes\b|\bhaan\b|\bha\b|\?", last, re.I):
        errs.append("yes/no CTA is not clear")
    if cta == "binary_confirm_cancel" and not re.search(r"\bconfirm\b|\bcancel\b|\breschedule\b", last, re.I):
        errs.append("confirm/cancel CTA is not clear")
    if cta == "multi_choice_slot" and not re.search(r"\b1\b", last):
        errs.append("slot CTA does not say how to choose (1/2)")
    n_words = len(re.findall(r"\S+", main))
    if not relax_length:
        if len(sents) > 5 or n_words > 85:
            errs.append(f"too long ({len(sents)} sentences, {n_words} words)")
    elif n_words > 130:
        errs.append(f"too long even with a draft ({n_words} words outside the draft)")

    # 9. the lead fact must really be there ---------------------------------
    if plan is not None:
        if plan.lead:
            if verify_claims:
                errs.extend(verify_grounding(body, ctx, plan))
            allowed_text = " ".join((plan.greeting, plan.lead, *plan.supports, plan.ask, plan.optout)).lower()
            for match in _CAUSE.finditer(main):
                if match.group(0).lower().strip() not in allowed_text:
                    errs.append("causal wording changes the planner's evidence")
                    break
            reference_changes = _metric_changes(allowed_text)
            for metric, changes in _metric_changes(main).items():
                reference = reference_changes.get(metric, {})
                if changes.keys() - reference.keys():
                    errs.append("a change in performance switched metric, direction, or value")
                    break
                if any(windows and reference[change] and windows - reference[change] for change, windows in changes.items()):
                    errs.append("a comparison changed the performance window")
                    break
        if plan.draft and plan.lead:
            opening = text.split(plan.draft, 1)[0]
            if set(number_tokens(opening)) - set(number_tokens(plan.lead)):
                errs.append("the draft introduction added a number outside its planned opening")
        normalized = re.sub(r"\s+", " ", low)
        for claim in plan.protected_claims:
            if re.sub(r"\s+", " ", claim.lower()).strip() not in normalized:
                errs.append("a protected claim lost its wording or comparison")
                break
        if plan.ask and (plan.options or plan.slots or (plan.draft and cta == "binary_confirm_cancel")):
            if re.sub(r"\s+", " ", plan.ask.lower()) not in normalized:
                errs.append("the planned response options or confirmation wording changed")
        have = set(number_tokens(text))
        for n in plan.lead_numbers:
            n = str(n)
            toks = number_tokens(n)
            if n not in text and not (toks and all(t in have for t in toks)):
                errs.append(f"lead number '{n}' is missing")

    # 9b. light-consent messages must carry their opt-out line -------------
    if plan is not None and plan.optout and not re.search(r"\bSTOP\b", text):
        errs.append("opt-out line (STOP) is missing")

    # 9c. not a copy of a case study ------------------------------------------
    sw, sc = case_similarity(text)
    if sw >= SIM_WORD_MAX or sc >= SIM_CHAR_MAX:
        errs.append(f"too close to a published case study (word-4gram {sw:.2f}, char-5gram {sc:.2f})")

    # 10. never the same body twice -----------------------------------------
    norm = re.sub(r"\W+", " ", low).strip()
    for prev in previous:
        if re.sub(r"\W+", " ", (prev or "").lower()).strip() == norm:
            errs.append("identical to an earlier message")
            break

    return Result(not errs, errs)


def _metric_changes(text: str) -> dict:
    changes: dict = {}
    for metric, direction, value, window in _METRIC_CHANGE.findall(text.lower()):
        shifts = changes.setdefault(metric.rstrip("s"), {})
        windows = shifts.setdefault((direction in _UP, float(value)), set())
        if window:
            days = _WINDOW_DAYS.get(window)
            windows.add(days if days is not None else int(re.search(r"\d+", window).group()))
    return changes
