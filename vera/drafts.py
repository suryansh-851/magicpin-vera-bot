"""What we can actually DELIVER when a merchant says "yes, do it", and how we answer a factual question.

Everything here is built from stored facts only (the fact sheet of the message we sent, plus the merchant's live record):
no invented offers, prices, counts, attachments or steps that need an integration we do not have.

  Topic              the thread we are in: the Decision that produced our opening message (or a synthetic one)
  family(topic)      which artifact the merchant said yes to: post | wa_winback | wa_review | wa_supply | review_reply |
                     note | checklist | verify | plan | renewal | question
  artifact(topic)    (draft text, facts it used) for that family
  key_points(topic)  the facts behind our opener, as short bullet lines ("send me the abstract / details")
  lookup(...)        answer a merchant's factual question from their own record, or None
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from .context import Ctx, Plan
from .normalize import as_dict, as_list, as_num, as_str, count, g, human_label, inr, pct

SENT_RE = re.compile(r"(?<=[.!?])\s+")


@dataclass
class Topic:
    ctx: Ctx
    plan: Plan
    decision: Any = None            # the Decision that produced our opening message (None for synthetic topics)
    synthetic: bool = False

    @property
    def ask(self) -> str:
        return self.plan.ask.strip()

    @property
    def cta(self) -> str:
        return self.plan.cta or "open_ended"

    @property
    def merchant(self) -> dict:
        return self.ctx.merchant


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------


def _fact(topic: Topic, key: str, text: str, source: str) -> str:
    topic.ctx.facts.add(key, text, source, False)
    return text


def offers(ctx: Ctx) -> list:
    return [as_str(o.get("title")) for o in ctx.active_offers() if as_str(o.get("title"))]


def suggested_offer(ctx: Ctx) -> str:
    t = ctx.facts.text("suggested_offer")
    m = re.search(r"offer\):\s*(.+?)\.?$", t)
    return m.group(1).strip() if m else ""


def positive_theme(ctx: Ctx) -> Optional[tuple]:
    best = None
    for th in as_list(ctx.merchant.get("review_themes")):
        th = as_dict(th)
        n = as_num(th.get("occurrences_30d")) or 0
        if as_str(th.get("sentiment")) == "pos" and n >= 3 and (best is None or n > best[1]):
            best = (human_label(th.get("theme")), int(n), as_str(th.get("theme")))
    return best


def negative_theme(ctx: Ctx) -> Optional[tuple]:
    best = None
    for th in as_list(ctx.merchant.get("review_themes")):
        th = as_dict(th)
        n = as_num(th.get("occurrences_30d")) or 0
        if as_str(th.get("sentiment")) == "neg" and n >= 1 and (best is None or n > best[1]):
            best = (human_label(th.get("theme")), int(n), as_str(th.get("theme")))
    return best


def where(ctx: Ctx) -> str:
    return f"{ctx.biz}, {ctx.locality}" if ctx.locality else ctx.biz


# ----------------------------------------------------------------------------
# which artifact did the merchant say yes to?
# ----------------------------------------------------------------------------

FAMILY_RULES = [
    ("review_reply", r"\breply to (those|the|your) reviews?\b|\breviews? ka\b.*\breply\b|\bone-line fix note\b"),
    ("wa_supply", r"\breplacement steps\b|\bnote for those customers\b"),
    ("wa_review", r"\b(?:quick|honest) review\b|\breview ke liye\b|\basking for a (quick )?review\b"),
    ("wa_status", r"\bwhatsapp status\b|\bstatus draft\b|\bdelivery-first\b"),
    ("wa_retention", r"\bretention push\b|\battendance challenge\b|\bengaged\b"),
    ("wa_winback", r"\bwe miss you\b|\bwin[- ]?back\b|\bregulars?\b|\bwhatsapp\b"),
    ("checklist", r"\bchecklist\b"),
    ("delivery_setup", r"\bsteps to (?:add|set up) delivery\b|\bdelivery (?:set up|add) karne ke steps\b"),
    ("verify", r"\bverif(y|ying|ication)\b"),
    ("renewal", r"\brenewal\b|\brenew\b"),
    ("plan", r"\bfestival-window\b|\bwindow (ke liye )?(ek )?(simple )?plan\b|\bsimple plan\b"),
    ("summary", r"\bsummary of what it covers\b|\bwhat it covers\b"),
    ("note", r"\bnote\b|\bsummary\b|\bshareable\b"),
    ("post", r"\bpost\b"),
]


def family(topic: Topic) -> str:
    p = topic.plan
    if p.draft:
        return "planning"
    ask = (p.ask or "").lower()
    for name, pat in FAMILY_RULES:
        if re.search(pat, ask):
            return name
    if p.cta == "open_ended" and ask.endswith("?") and not re.search(r"\b(draft|post|note|whatsapp|checklist)\b", ask):
        return "question"
    return "post"


def action_phrase(topic: Topic) -> str:
    """'Want me to draft a Google post that leads with that?' -> 'draft a Google post that leads with that' ('' if not that shape)."""
    m = re.match(r"^(?:want me to|shall i|should i|do you want me to)\s+(.+?)\?", topic.plan.ask.strip(), re.I)
    if m:
        return m.group(1).strip()
    m = re.match(r"^reply yes for (.+?)\.$", topic.plan.ask.strip(), re.I)
    return f"share {m.group(1)}" if m else ""


KIND_LABEL = {
    "research_digest": "that research note", "regulation_change": "that compliance update", "cde_opportunity": "that CDE session",
    "competitor_opened": "that new-competitor plan", "perf_dip": "your listing's dip", "perf_spike": "the recent jump",
    "seasonal_perf_dip": "the seasonal-dip plan", "milestone_reached": "that milestone", "review_theme_emerged": "the review pattern",
    "dormant_with_vera": "your listing", "winback_eligible": "your renewal", "renewal_due": "your renewal",
    "curious_ask_due": "my question", "festival_upcoming": "the festival plan", "category_seasonal": "the seasonal checklist",
    "supply_alert": "the supply alert", "gbp_unverified": "the profile-verification fix", "ipl_match_today": "tonight's match plan",
    "active_planning_intent": "the draft",
}


def topic_label(topic: Topic) -> str:
    return KIND_LABEL.get(topic.ctx.kind, "what I sent earlier")


# ----------------------------------------------------------------------------
# key points (the facts we already quoted) -> "send me the details"
# ----------------------------------------------------------------------------


def key_points(topic: Topic, limit: int = 3) -> list:
    ctx, p = topic.ctx, topic.plan
    out: list = []
    for k in [p.lead_key] + list(p.support_keys):
        t = ctx.facts.text(k) if k else ""
        t = re.sub(r"^Suggestion \(from the category catalog, not the merchant's offer\):\s*", "Idea from the category catalog: ", t)
        t = re.sub(r"\s+", " ", t).strip()
        if t and t not in out:
            out.append(t)
    if not out:
        for f in ctx.facts.facts[:limit]:
            if f.text and f.text not in out:
                out.append(f.text.strip())
    return out[:limit]


# ----------------------------------------------------------------------------
# artifacts
# ----------------------------------------------------------------------------


def _post(topic: Topic) -> str:
    ctx = topic.ctx
    offs = offers(ctx)
    if topic.plan.action_subject:
        subject = topic.plan.action_subject
        if topic.plan.action_channel == "call":
            return f"Call {where(ctx)} to ask about {subject}."
        return f"Curious about {subject}? Message {where(ctx)} to ask about options."
    if offs:
        _fact(topic, "draft_offer", f"Active offer: {offs[0]}.", "merchant.offers")
        head = f"{where(ctx)} — {offs[0]}."
    elif proposal := suggested_offer(ctx):
        head = f"Offer idea to approve before posting: {proposal}."
    else:
        head = {"dentists": f"Book your check-up at {where(ctx)}.", "salons": f"Book your slot at {where(ctx)}.",
                "gyms": f"Come train with us at {where(ctx)}.", "restaurants": f"Come visit us at {where(ctx)}.",
                "pharmacies": f"Visit us at {where(ctx)}."}.get(ctx.slug, f"Visit us at {where(ctx)}.")
    lines = [head]
    th = positive_theme(ctx)
    if th:
        _fact(topic, "draft_theme", f"{th[1]} reviews in 30 days praise {th[0]}.", "merchant.review_themes")
        lines.append(f"Customers praise {th[0]} — {th[1]} mentions in the last 30 days.")
    lines.append("Call or WhatsApp us to book." if ctx.slug in ("dentists", "salons", "gyms") else "Call or WhatsApp us for details.")
    return "\n".join(lines)


def _wa_status(topic: Topic) -> str:
    ctx = topic.ctx
    return f"Watching the match tonight? Order from {where(ctx)} — message us on WhatsApp."


def _wa_retention(topic: Topic) -> str:
    ctx = topic.ctx
    offs = offers(ctx)
    lines = [f"Hi [Name], {ctx.biz} here" + (f" ({ctx.locality})." if ctx.locality else ".") + " Thanks for being with us!"]
    if offs:
        _fact(topic, "draft_offer", f"Active offer: {offs[0]}.", "merchant.offers")
        lines.append(f"Right now: {offs[0]}.")
    lines.append("Reply YES and we'll set up your next visit.")
    return "\n".join(lines)


def _wa_winback(topic: Topic) -> str:
    ctx = topic.ctx
    offs = offers(ctx)
    lines = [f"Hi [Name], {ctx.biz} here" + (f" ({ctx.locality})." if ctx.locality else ".")]
    lines.append("It's been a while — we'd love to see you again.")
    if offs:
        _fact(topic, "draft_offer", f"Active offer: {offs[0]}.", "merchant.offers")
        lines.append(f"This month: {offs[0]}.")
    lines.append("Reply YES and we'll share the open slots.")
    return "\n".join(lines)


def _wa_review(topic: Topic) -> str:
    ctx = topic.ctx
    return (f"Hi [Name], thank you for visiting {ctx.biz}! If you enjoyed it, a quick Google review would really help us. "
            f"Just search for {ctx.biz} on Google and tap 'Write a review'.")


def _wa_supply(topic: Topic) -> str:
    ctx = topic.ctx
    recall = ctx.facts.text("recall")
    if not recall:
        return _wa_winback(topic)
    src = re.sub(r"^Source:\s*", "", ctx.facts.text("recall_src")).rstrip(".")
    tail = f" ({src})" if src else ""
    return (f"Hi [Name], an important update from {ctx.biz}: {recall.rstrip('.')}{tail}. "
            f"If you were given either of these, please get in touch and we'll help you with the replacement.")


def _review_reply(topic: Topic) -> str:
    neg = negative_theme(topic.ctx)
    if neg:
        _fact(topic, "draft_neg_theme", f"{neg[1]} reviews in 30 days mention {neg[0]}.", "merchant.review_themes")
        return (f"Thank you for the honest feedback about {neg[0]}. We're sorry it wasn't the experience you expected, "
                f"and we'd love another chance to make it right.")
    return f"Thank you for your kind words — the whole team at {topic.ctx.biz} really appreciates it. Hope to see you again soon."


def _note(topic: Topic) -> str:
    ctx = topic.ctx
    f = ctx.facts
    if f.has("digest_title"):
        finding = f.text("digest_finding")
        src = re.sub(r"^Source:\s*", "", f.text("digest_source")).rstrip(".")
        body = finding or f.text("digest_title")
        tail = f" (Source: {src}.)" if src else ""
        return f"Hi [Name], a quick update from {ctx.biz}: {body.rstrip('.')}.{tail} Just reply here if you'd like to know what it means for you."
    if f.has("cde_title"):
        parts = [f.text(k) for k in ("cde_title", "cde_when", "cde_credits", "cde_fee") if f.text(k)]
        return " ".join(parts)
    pts = key_points(topic, 2)
    return f"A quick update from {ctx.biz}: " + " ".join(pts) if pts else f"A quick update from {ctx.biz}."


def _checklist(topic: Topic) -> str:
    ctx, f = topic.ctx, topic.ctx.facts
    lines: list = []
    if f.has("rule_title"):
        lines.append("• Read the update: " + f.text("rule_title").rstrip("."))
        if f.has("rule_source"):
            lines.append("• " + f.text("rule_source").rstrip("."))
        s = f.text("rule_summary")
        if s:
            lines.append("• What it says: " + SENT_RE.split(s.strip())[0].rstrip("."))
        if f.has("rule_deadline"):
            lines.append("• " + f.text("rule_deadline").rstrip("."))
        lines.append("• Check your own records against it and tick off each point")
    elif f.has("season_action"):
        lines.append("• " + f.text("season_action").rstrip("."))
        for fa in f.facts:
            if fa.key.startswith("trend_"):
                lines.append("• " + _cap1(fa.text.rstrip(".")))
        lines.append("• Brief your staff and place it where customers see it first")
    else:
        for pt in key_points(topic, 3):
            lines.append("• " + pt.rstrip("."))
    return "\n".join(lines[:6])


def _cap1(t: str) -> str:
    return t[:1].upper() + t[1:] if t else t


def _summary(topic: Topic) -> str:
    f = topic.ctx.facts
    when = re.sub(r"\s*\(\d{1,2} \w{3} \d{4}\)", "", f.text("cde_when")).strip()
    parts = [f.text("cde_title"), f.text("cde_summary"), when, f.text("cde_credits"), f.text("cde_fee")]
    return "\n".join("• " + p.rstrip(".") for p in parts if p) or "\n".join("• " + p.rstrip(".") for p in key_points(topic))


def _verify(topic: Topic) -> str:
    return ("• Open your Google Business Profile and tap 'Get verified'\n"
            "• Choose the method Google offers you (video, phone, email or postcard)\n"
            "• Finish the on-screen steps; Google confirms once it is done")


def _plan(topic: Topic) -> str:
    ctx, f = topic.ctx, topic.ctx.facts
    lines: list = []
    fest = f.text("festival")
    if fest and not re.search(r"payload|trigger fired|no festival", fest, re.I):
        lines.append("• Occasion: " + fest.rstrip("."))
    offs = offers(ctx)
    if offs:
        _fact(topic, "draft_offer", f"Active offer: {offs[0]}.", "merchant.offers")
        lines.append(f"• Offer to run: {offs[0]}")
    elif suggested_offer(ctx):
        lines.append(f"• Offer to try: {suggested_offer(ctx)} (an idea, not a live offer)")
    if not offs and not suggested_offer(ctx):
        lines.append("• Pick one simple service-plus-price offer to run in that window")
    lines.append("• Post it on your Google profile and WhatsApp it to regulars a few days before")
    return "\n".join(lines)


def _renewal(topic: Topic) -> str:
    f = topic.ctx.facts
    lines = [f.text(k).rstrip(".") for k in ("renewal", "expiry") if f.text(k)]
    lines.append("Check your subscription for the current price and term, then use the renewal option if those terms suit you.")
    return "\n".join("• " + x for x in lines[:3])


def _delivery_setup(topic: Topic) -> str:
    return ("• Check whether your listing has a delivery option.\n"
            "• Add the delivery area and minimum order only if you have confirmed them.\n"
            "• Preview the listing before you publish the change.")


BUILDERS = {"post": _post, "wa_status": _wa_status, "wa_retention": _wa_retention, "summary": _summary, "wa_winback": _wa_winback, "wa_review": _wa_review, "wa_supply": _wa_supply, "review_reply": _review_reply,
            "note": _note, "checklist": _checklist, "verify": _verify, "plan": _plan, "renewal": _renewal,
            "delivery_setup": _delivery_setup}

INTRO = {  # what we call it in the sentence before the draft: (en, hinglish)
    "post": ("a first draft of the Google post (edit freely)", "Google post ka pehla draft ye raha (jo chahein edit kar lijiye)"),
    "wa_winback": ("the WhatsApp message for those customers (edit freely)", "un customers ke liye WhatsApp message ye raha (edit kar sakte hain)"),
    "wa_status": ("a WhatsApp status line (edit freely)", "WhatsApp status ki line ye rahi (edit kar sakte hain)"),
    "wa_retention": ("the WhatsApp message for your members (edit freely)", "members ke liye WhatsApp message ye raha (edit kar sakte hain)"),
    "summary": ("the summary", "summary ye rahi"),
    "wa_review": ("the review-request message (edit freely)", "review maangne wala message ye raha (edit kar sakte hain)"),
    "wa_supply": ("the customer note (edit freely)", "customers ke liye note ye raha (edit kar sakte hain)"),
    "review_reply": ("a reply you can post under those reviews", "reviews ke neeche post karne layak reply ye raha"),
    "note": ("the short note (edit freely)", "chhota note ye raha (edit kar sakte hain)"),
    "checklist": ("the checklist", "checklist ye rahi"),
    "verify": ("the steps", "steps ye rahe"),
    "delivery_setup": ("the delivery listing checklist", "delivery listing ki checklist ye rahi"),
    "plan": ("a simple plan", "ek simple plan ye raha"),
    "renewal": ("where your plan stands", "aapka plan abhi kahan hai"),
}


def artifact(topic: Topic, fam: Optional[str] = None) -> tuple:
    """-> (family, draft text). The draft block is exactly what the validator strips before counting words."""
    if topic.plan.draft:
        return "planning", topic.plan.draft.strip()
    fam = fam or family(topic)
    if fam == "question":
        fam = "post"
    build = BUILDERS.get(fam, _post)
    text = build(topic).strip()
    return fam, text


# ----------------------------------------------------------------------------
# factual questions
# ----------------------------------------------------------------------------

SOURCE_PHRASE = [
    ("merchant.performance", "your own magicpin listing numbers"), ("merchant.signals", "your own magicpin listing numbers"),
    ("merchant.offers", "the offers on your magicpin profile"), ("merchant.review_themes", "your customer reviews"),
    ("merchant.customer_aggregate", "your customer records on magicpin"), ("merchant.subscription", "your magicpin subscription record"),
    ("merchant.conversation_history", "our earlier chat"), ("merchant.", "your magicpin profile"),
    ("category.digest", "magicpin's digest for your category"), ("category.", "magicpin's data for your category"),
    ("trigger.payload", "the update that prompted this message"), ("trigger.", "the update that prompted this message"),
    ("arithmetic", "simple arithmetic on your own numbers"),
]


def source_of(topic: Topic) -> str:
    """Where the facts in our message came from, in plain words: 'a, b and c' (empty if we cannot tell)."""
    keys = [topic.plan.lead_key] + list(topic.plan.support_keys)
    phrases: list = []
    for k in keys:
        for f in topic.ctx.facts.facts:
            if f.key == k:
                for pref, phrase in SOURCE_PHRASE:
                    if f.source.startswith(pref) or pref in f.source:
                        if phrase not in phrases:
                            phrases.append(phrase)
                        break
    if not phrases:
        return ""
    return phrases[0] if len(phrases) == 1 else ", ".join(phrases[:-1]) + " and " + phrases[-1]


def lookup(topic: Topic, topics: list, hl: bool = False, msg: str = "") -> Optional[str]:
    """Answer a factual question from the merchant's own record; None when we do not have it. Registers the facts used."""
    m, ctx = topic.merchant, topic.ctx
    low = (msg or "").lower()
    parts: list = []
    if "perf" in topics:
        pf = as_dict(m.get("performance"))
        w, v, c, d = as_num(pf.get("window_days")), as_num(pf.get("views")), as_num(pf.get("calls")), as_num(pf.get("directions"))
        want_v, want_c, want_d = (bool(re.search(p_, low)) for p_ in (r"\b(views?|impressions?|traffic|searches)\b", r"\bcalls?\b|\bphone\b", r"\bdirections?\b"))
        if any((want_v, want_c, want_d)):               # answer only what was asked
            v, c, d = (v if want_v else None), (c if want_c else None), (d if want_d else None)
        if w and (v is not None or c is not None or d is not None):
            bits_en, bits_hl = [], []
            for val, en, hi in ((v, "views", "views"), (c, "calls", "calls"), (d, "direction requests", "direction requests")):
                if val is not None:
                    bits_en.append(f"{count(val)} {en}")
                    bits_hl.append(f"{count(val)} {hi}")
            txt_en = f"In the last {count(w)} days your listing got " + ", ".join(bits_en[:-1]) + (" and " if len(bits_en) > 1 else "") + bits_en[-1] + "."
            txt_hl = f"Pichhle {count(w)} din mein aapki listing ko " + ", ".join(bits_hl[:-1]) + (" aur " if len(bits_hl) > 1 else "") + bits_hl[-1] + " mile."
            _fact(topic, "q_perf", txt_en, "merchant.performance")
            parts.append(txt_hl if hl else txt_en)
    if "offer" in topics:
        offs = offers(ctx)
        if offs:
            joined = "; ".join(offs[:3])
            txt = f"Your live offers right now: {joined}."
            _fact(topic, "q_offers", txt, "merchant.offers")
            parts.append(f"Abhi aapke live offers: {joined}." if hl else txt)
        elif isinstance(m.get("offers"), list):
            parts.append("Abhi aapki profile pe koi live offer nahi dikh raha." if hl else "I don't see any live offers on your profile right now.")
    if "review" in topics:
        pos, neg = positive_theme(ctx), negative_theme(ctx)
        bits = []
        if pos:
            bits.append(f"{pos[1]} mentions of {pos[0]}")
        if neg:
            bits.append(f"{neg[1]} of {neg[0]} (a complaint)")
        if bits:
            txt = "In the last 30 days your reviews show " + " and ".join(bits) + "."
            _fact(topic, "q_reviews", txt, "merchant.review_themes")
            parts.append(("Pichhle 30 din ke reviews mein " + " aur ".join(bits) + " dikhte hain.") if hl else txt)
    if "customers" in topics:
        ag = as_dict(m.get("customer_aggregate"))
        rows = [("total_unique_ytd", False, "{} unique customers this year", "is saal {} unique customers"),
                ("total_active_members", False, "{} active members", "{} active members"),
                ("lapsed_90d_plus", False, "{} not seen in 90+ days", "{} pichhle 90+ din se nahi aaye"),
                ("lapsed_180d_plus", False, "{} not seen in 180+ days", "{} pichhle 180+ din se nahi aaye"),
                ("repeat_customer_pct", True, "{} are repeat customers", "{} repeat customers hain"),
                ("retention_3mo_pct", True, "{} came back within 3 months", "{} 3 mahine ke andar wapas aaye"),
                ("retention_6mo_pct", True, "{} came back within 6 months", "{} 6 mahine ke andar wapas aaye"),
                ("monthly_churn_pct", True, "{} monthly churn", "{} monthly churn")]
        bits_en, bits_hl = [], []
        no_lapsed = bool(re.search(r"\blapsed\b|\bnahi aaye\b|\bnot (come|came|seen)\b|\bchhod\b", low)) and not (as_num(ag.get("lapsed_90d_plus")) or as_num(ag.get("lapsed_180d_plus")))
        for key, is_pct, en, hi in rows:
            val = as_num(ag.get(key))
            if val:
                shown = pct(val, already_percent=val > 1) if is_pct else count(val)
                bits_en.append(en.format(shown))
                bits_hl.append(hi.format(shown))
        if bits_en or no_lapsed:
            lead_en = "I don't have a lapsed-customer count on your record. What I do have: " if no_lapsed else "From your records: "
            lead_hl = "Lapsed customers ka count aapke record mein nahi hai. Jo hai wo ye: " if no_lapsed else "Aapke records ke hisaab se: "
            txt = lead_en + (", ".join(bits_en[:4]) if bits_en else "nothing else on customers") + "."
            _fact(topic, "q_customers", txt, "merchant.customer_aggregate")
            parts.append((lead_hl + (", ".join(bits_hl[:4]) if bits_hl else "customers ka aur kuch nahi") + ".") if hl else txt)
    if "plan" in topics:
        sub = as_dict(m.get("subscription"))
        days, plan, status = as_num(sub.get("days_remaining")), as_str(sub.get("plan")), as_str(sub.get("status"))
        if plan or days is not None:
            txt = f"Your {plan + ' ' if plan else ''}plan is {status or 'on record'}" + (f", with {count(days)} days remaining." if days is not None else ".")
            _fact(topic, "q_plan", txt, "merchant.subscription")
            parts.append(txt if not hl else (f"Aapka {plan + ' ' if plan else ''}plan {status or 'record mein hai'}" + (f", {count(days)} din baaki hain." if days is not None else ".")))
    if "source" in topics:
        src = source_of(topic)
        if src:
            txt = f"That comes from {src}."
            parts.append(f"Ye {src} se liya gaya hai." if hl else txt)
    return " ".join(parts) if parts else None


def offers_for_customer(topic: Topic, hl: bool = False) -> str:
    """What we can say to a customer about price: only the merchant's live offers, in 'we' voice."""
    offs = offers(topic.ctx)
    if not offs:
        return ""
    joined = "; ".join(offs[:3])
    _fact(topic, "q_offers_c", f"Right now we have: {joined}.", "merchant.offers")
    return f"Abhi hamare paas ye chal raha hai: {joined}." if hl else f"Right now we have: {joined}."
