"""Playbooks for merchant-facing triggers (send_as = 'vera').

Each function reads the resolved Ctx, adds facts (with sources) to ctx.facts and returns a Plan:
which fact leads, which two support it, which lever, which CTA. Wording is built here from the facts,
so every number in the text is a number in the fact sheet.
"""
from __future__ import annotations

import re
from typing import Optional

from .context import Ctx, Plan
from .evidence import (active_offers, catalog_entry, grade_perf, offer_allowed_on, offer_day_text, offer_days,
                       offer_price, text_has_foreign_city)
from .levers import (Lever, beat_months, pending_thread, best_digest, compute_levers, digest_items, find_digest_item, first_sentence,
                     resolve_trigger_item, strengths, suggest_offer)
from .normalize import (as_dict, as_list, as_num, as_str, count, dm, dmy, g, human_label, inr, number_tokens, pct, pct1,
                        stable_int, time12, units, kaunsa, weekday_name, parse_dt)

# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------


def fact(ctx: Ctx, key: str, text: str, source: str, derived: bool = False) -> str:
    ctx.facts.add(key, text, source, derived)
    return text


def add_lever_facts(ctx: Ctx, lv: Lever) -> None:
    for f in lv.facts:
        ctx.facts.add(f[0], f[1], f[2], f[3] if len(f) > 3 else False)


def cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def lower_first(s: str) -> str:
    # keep acronyms / proper nouns ("JIDA", "DCI", "IPL") intact
    first = s.split(" ")[0]
    keep = (len(s) > 1 and s[1].isupper()) or first.isupper() or re.match(r"^I(['’]\w+)?[,.]?$", first)
    return s if keep else s[:1].lower() + s[1:]


_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")


def prettify_dates(text: str) -> str:
    return _ISO.sub(lambda m: dmy(m.group(0)), text)


def opener(ctx: Ctx, en: tuple = ("",), hl: tuple = ("",)) -> str:
    """Optional light Hinglish touch at the start. Never for the clinical dentist voice."""
    out = ctx.pick(list(hl), "op") if (ctx.hl and "clinical" not in ctx.tone) else ctx.pick(list(en), "op")
    return out[:1].lower() + out[1:]


WINDOW_TEXT = {"7d": "this week", "30d": "over the last 30 days", "1d": "yesterday", "24h": "yesterday"}


def window_text(w: str) -> str:
    return WINDOW_TEXT.get((w or "").lower(), f"over {w}" if w else "this week")


def ask_for(ctx: Ctx, key: str, cta: str = "binary_yes_no", suggest: str = "", subject: str = "") -> tuple:
    """(final ask sentence, plain description of the ask) for a generic ask_key."""
    n = ctx.cust_noun
    if key == "offer_post":
        active = ctx.active_offers()
        if active:
            title = as_str(active[0].get("title"))
            fact(ctx, "live_offer", f"Active offer: {title}.", "merchant.offers")
            return yes_to(ctx, f"a Google post featuring your live {title} offer",
                          f"{title} par post chahiye toh"), "post using the live offer"
        sug = suggest or ""
        if not sug:
            s = suggest_offer(ctx)
            sug = as_str(s.get("title")) if s else ""
        if sug:
            fact(ctx, "suggested_offer", f"Suggestion (from the category catalog, not the merchant's offer): {sug}.",
                 "category.offer_catalog", True)
            return yes_to(ctx, f"a Google post draft proposing {sug}",
                          f"{sug} ka draft chahiye toh"), "post proposing a catalog example"
        else:
            return yes_to(ctx, "a Google post that gives customers a clear reason to call",
                          "calls badhane ke liye Google post ka draft chahiye toh"), "call-focused post"
    elif key == "conversion_post":
        q_en = "Want me to draft a Google post that pairs your best offer with a clear call-now line?"
        q_hl = "Chahein toh best offer aur ek clear call-now line ke saath Google post draft kar doon?"
    elif key == "trend_post":
        if subject:
            return yes_to(ctx, f"a Google post idea based on those {subject} searches",
                          f"{subject} par Google post ka idea chahiye toh"), "post idea for the search topic"
        q_en = "Want a Google post idea based on what people are searching for?"
        q_hl = "Log jo search kar rahe hain, uske liye ek Google post idea chahiye?"
    elif key == "post_draft":
        q_en = "Want me to draft this week's Google post for you?"
        q_hl = "Chahein toh is hafte ka Google post draft kar doon?"
    elif key == "verify_gbp":
        return yes_to(ctx, "the steps to verify your Google listing", "Google listing verify karne ke steps ke liye"), "verification steps"
    elif key == "winback_note":
        q_en = f"Want me to draft a short 'we miss you' WhatsApp for those {n}?"
        q_hl = f"Chahein toh un {n} ke liye ek chhota 'we miss you' WhatsApp draft kar doon?"
    elif key == "review_reply":
        q_en = "Want me to draft a short reply to those reviews?"
        q_hl = "Chahein toh un reviews ka ek chhota reply draft kar doon?"
    elif key == "delivery_setup":
        return yes_to(ctx, "the steps to add delivery to your listing", "listing pe delivery add karne ke steps ke liye"), "delivery setup steps"
    elif key == "retention_plan":
        q_en = f"Want me to draft a simple retention push for your {n}?"
        q_hl = f"Chahein toh aapke {n} ke liye ek simple retention push draft kar doon?"
    elif key == "renewal":
        return yes_to(ctx, "the steps to renew your plan", "plan renewal ke steps ke liye"), "renewal steps"
    else:
        q_en = "Want me to draft something for this?"
        q_hl = "Chahein toh iska ek draft bana doon?"
    return ctx.finish_ask(q_en, q_hl, cta), q_en


def yes_to(ctx: Ctx, english: str, hinglish: str) -> str:
    if ctx.hl and "clinical" not in ctx.tone:
        return f"{cap(hinglish)} YES likhiye."
    return f"Reply YES for {english}."


def bare_plan(ctx: Ctx, angle: str) -> Plan:
    return Plan(angle=angle, evidence="unverifiable", no_message="no verifiable actionable opportunity",
                notes=["The trigger and merchant data did not provide a grounded opportunity."])


def plan_from_levers(ctx: Ctx, angle: str, lead_prefix: str = "", exclude: tuple = (), include_plan: bool = False,
                     n_support: int = 1, note: str = "") -> Plan:
    """Generic: strongest verifiable lever leads, 1-2 more support it, the ask follows the most actionable one."""
    levers = [l for l in compute_levers(ctx, include_plan=include_plan) if l.key not in exclude]
    if not levers:
        return bare_plan(ctx, angle)
    if include_plan:                       # an expired plan is the biggest fact about this merchant: it leads, the numbers support it
        lapsed = next((l for l in levers if l.key == "plan_lapsed"), None)
        if lapsed is not None:
            levers = [lapsed] + [l for l in levers if l is not lapsed]
    lead = levers[0]
    if lead.key == "reach_gap":
        levers = [l for l in levers if l.key not in ("views_up_calls_down", "views_gap", "ctr_gap", "views_down")]
    sups = [l for l in levers[1:] if l.key != lead.key][:n_support]
    # the ask solves the problem the lead names; only a generic lead ("draft a post") borrows the more specific support's ask
    ask_lv = lead if lead.ask_key not in ("post_draft", "trend_post") else (sups[-1] if sups else lead)
    if ask_lv.ask_key == "offer_post" and not ctx.active_offers() and n_support >= 2:
        nolv = next((l for l in levers if l.key == "no_active_offer" and l not in sups and l is not lead), None)
        if nolv:
            sups = sups[:1] + [nolv]
            ask_lv = nolv
    p = Plan(angle=angle, cta="binary_yes_no", lever="specificity + " + ("loss aversion" if lead.key in
             ("calls_down", "views_down", "views_up_calls_down", "lapsed_customers", "plan_lapsed", "no_active_offer") else "curiosity"),
             evidence="confirmed" if lead.key.endswith(("down", "calls_down")) else "n/a")
    add_lever_facts(ctx, lead)
    p.lead_key = lead.facts[0][0] if lead.facts else lead.key
    p.lead_numbers = lead.lead_numbers
    pre = lead_prefix or opener(ctx, ("",), ("ek quick baat — ", "ek cheez dikhi: "))
    p.lead = ctx.hello(pre + lead.lead)
    for s in sups:
        add_lever_facts(ctx, s)
        p.supports.append(s.support or cap(s.lead))
        p.support_keys.append(s.facts[0][0] if s.facts else s.key)
    p.ask, _ = ask_for(ctx, ask_lv.ask_key, p.cta, ask_lv.suggest, ask_lv.subject)
    p.action_subject = ask_lv.subject
    p.notes.append(note or f"Lead is the strongest verifiable signal in the merchant's own data ({lead.why}).")
    return p


# ----------------------------------------------------------------------------
# research / regulation / CDE  (digest-driven)
# ----------------------------------------------------------------------------


def _tie_to_merchant(ctx: Ctx, item: dict) -> Optional[str]:
    """Connect a digest item to the merchant's own cohort, using only data we have."""
    seg = as_str(item.get("patient_segment")).lower().replace("-", "_")
    if seg:
        stem = lambda w: w[:-1] if w.endswith("s") and len(w) > 3 else w
        seg_t = {stem(w) for w in seg.split("_") if w}
        for k, v in ctx.aggregate().items():
            kt = {stem(w) for w in k.lower().split("_") if w not in ("count", "pct")}
            n = as_num(v)
            if n and len(seg_t & kt) >= 2:
                phrase = " ".join(w for w in k.lower().split("_") if w != "count").replace("high risk", "high-risk")
                return fact(ctx, "merchant_tie", f"{count(n)} {phrase} {ctx.cust_noun} on the roster.",
                            f"merchant.customer_aggregate.{k}") and f"You have {count(n)} {phrase} {ctx.cust_noun} on your roster."
        for sg in ctx.signals():
            if len(seg_t & {stem(w) for w in sg.lower().split("_")}) >= 2:
                fact(ctx, "merchant_tie", f"The merchant has a {seg.replace('_', ' ')} cohort (signal {sg}).", "merchant.signals")
                return f"This matches the {seg.replace('_', ' ').replace('high risk', 'high-risk')} cohort in your practice."
    return None


def plan_research_digest(ctx: Ctx) -> Plan:
    item = resolve_trigger_item(ctx) or best_digest(ctx, ("research", "trend", "tech"))
    if not item:
        return plan_from_levers(ctx, "research_digest.no_item", note="No digest item available; fell back to the merchant's own data.")
    title = prettify_dates(as_str(item.get("title"))).rstrip(".")
    source = as_str(item.get("source"))
    finding = prettify_dates(first_sentence(as_str(item.get("summary")), 190))
    fact(ctx, "digest_title", f"{title}.", f"category.digest[{item.get('id')}].title")
    fact(ctx, "digest_source", f"Source: {source}.", f"category.digest[{item.get('id')}].source")
    if finding:
        fact(ctx, "digest_finding", finding, f"category.digest[{item.get('id')}].summary")
    n = as_num(item.get("trial_n"))
    if n:
        fact(ctx, "trial_n", f"Trial size: {count(n)} patients.", f"category.digest[{item.get('id')}].trial_n")
    tie = _tie_to_merchant(ctx, item)
    p = Plan(angle="research_digest", cta="binary_yes_no", lever="specificity + reciprocity + curiosity", evidence="confirmed")
    p.lead_key = "digest_title"
    p.lead_numbers = [count(n)] if n else []
    p.lead = ctx.hello(f"{source}: {title}." if source else f"{title}.")
    if finding:
        p.supports.append(finding + (f" (n={count(n)})" if n else ""))
        p.support_keys.append("digest_finding")
    if tie:
        p.supports.append(tie)
        p.support_keys.append("merchant_tie")
    elif item.get("actionable"):
        a = prettify_dates(as_str(item.get("actionable"))).rstrip(".")
        fact(ctx, "digest_action", a + ".", f"category.digest[{item.get('id')}].actionable")
        p.supports.append(f"Suggested move: {lower_first(a)}.")
        p.support_keys.append("digest_action")
    q_en = "Want me to draft a short patient-friendly note on this that you can share?" if ctx.slug == "dentists" else \
        "Want me to turn this into a short note you can share with your customers?"
    q_hl = "Chahein toh isko ek chhote shareable note mein draft kar doon?"
    p.ask = ctx.finish_ask(q_en, q_hl, p.cta)
    p.notes.append(f"Digest item {item.get('id') or '(inline)'} chosen as the lead; {'tied to the merchant cohort' if tie else 'no matching cohort number, so the digest action is the support'}.")
    if ctx.placeholder:
        p.notes.append("Trigger payload named no item, so the best-fitting digest item was selected by overlap with the merchant profile.")
    return p


def plan_regulation_change(ctx: Ctx) -> Plan:
    item = resolve_trigger_item(ctx) or best_digest(ctx, ("compliance", "alert"))
    if not item:
        return plan_from_levers(ctx, "regulation_change.no_item", note="No regulation item available; used merchant data.")
    title = prettify_dates(as_str(item.get("title"))).rstrip(".")
    source = as_str(item.get("source"))
    summary = prettify_dates(as_str(item.get("summary")))
    deadline = as_str(ctx.payload.get("deadline_iso") or ctx.payload.get("deadline") or item.get("date"))
    fact(ctx, "rule_title", f"{title}.", f"category.digest[{item.get('id')}].title")
    fact(ctx, "rule_source", f"Source: {source}.", f"category.digest[{item.get('id')}].source")
    fact(ctx, "rule_summary", summary, f"category.digest[{item.get('id')}].summary")
    if deadline and parse_dt(deadline):
        fact(ctx, "rule_deadline", f"Deadline / effective date: {dmy(deadline)}.", "trigger.payload.deadline_iso")
    p = Plan(angle="regulation_change", cta="binary_yes_no", lever="specificity + loss aversion + effort externalisation")
    p.lead_key = "rule_title"
    p.lead = ctx.hello(f"{title} ({source}).")
    if summary:
        p.supports.append(summary if len(summary) <= 230 else first_sentence(summary, 230))
        p.support_keys.append("rule_summary")
    when = f"before {dm(deadline)}" if deadline and parse_dt(deadline) else "in time"
    q_en = f"Want me to turn this into a one-page checklist you can finish {when}?"
    q_hl = f"Chahein toh isko ek one-page checklist bana doon jo aap {when} khatam kar sakein?"
    p.ask = ctx.finish_ask(q_en, q_hl, "binary_yes_no")
    p.notes.append("Compliance item with a hard date: lead is the rule itself with its source; ask is a concrete checklist.")
    p.notes.append("No countdown computed: the date is quoted as given in the circular/payload.")
    return p


def plan_cde(ctx: Ctx) -> Plan:
    item = resolve_trigger_item(ctx) or best_digest(ctx, ("cde",))
    if not item:
        return plan_from_levers(ctx, "cde.no_item", note="No CDE item available; used merchant data.")
    title = as_str(item.get("title")).rstrip(".")
    source = as_str(item.get("source"))
    date = as_str(item.get("date"))
    when = ""
    if parse_dt(date):
        when = f"{weekday_name(date)} {dm(date)}" + (f", {time12(date)}" if time12(date) else "")
    credits = as_num(ctx.payload.get("credits") or item.get("credits"))
    fee = prettify_dates(as_str(item.get("actionable"))).rstrip(".")
    fact(ctx, "cde_title", f"{title}.", f"category.digest[{item.get('id')}].title")
    if when:
        fact(ctx, "cde_when", f"The session is on {when} ({dmy(date)}).", f"category.digest[{item.get('id')}].date")
    if credits:
        fact(ctx, "cde_credits", f"The session carries {count(credits)} CDE credits.", "trigger.payload.credits")
    if fee:
        fact(ctx, "cde_fee", fee + ".", f"category.digest[{item.get('id')}].actionable")
    summ = as_str(item.get("summary"))
    if summ:
        fact(ctx, "cde_summary", summ, f"category.digest[{item.get('id')}].summary")
    p = Plan(angle="cde_opportunity", cta="binary_yes_no", lever="specificity + reciprocity")
    p.lead_key = "cde_title"
    p.lead = ctx.hello(f"\"{title}\"" + (f" is on {when}" if when else "") + (f", per the {source}." if source else "."))
    if credits and fee:
        sent = f"It carries {count(credits)} CDE credits; {lower_first(fee).replace('; ', ', ')}."
    elif credits:
        sent = f"It carries {count(credits)} CDE credits."
    else:
        sent = cap(fee) + "." if fee else ""
    if sent:
        p.supports.append(sent.replace("..", "."))
        p.support_keys.append("cde_fee")
    p.ask = ctx.finish_ask("Want me to draft a short summary of what it covers so you can decide quickly?",
                           "Chahein toh ek chhota summary bana doon ki session mein kya cover hoga?", "binary_yes_no")
    p.notes.append("Event with a date, credits and fee all taken from the digest item; weekday computed from the ISO date.")
    return p


# ----------------------------------------------------------------------------
# competitor
# ----------------------------------------------------------------------------


def plan_competitor(ctx: Ctx) -> Plan:
    pl = ctx.payload
    def first(*keys):
        return next((pl.get(k) for k in keys if pl.get(k) not in (None, "", [], {})), None)
    name, dist, theirs, opened = as_str(first("competitor_name", "name", "competitor")), as_num(first("distance_km", "distance")), \
        as_str(first("their_offer", "offer")), as_str(first("opened_date", "opened", "opened_on"))
    sts = strengths(ctx)
    p = Plan(angle="competitor_opened", cta="binary_yes_no", lever="reciprocity + specificity (own strength, no price war)")
    if name:
        where = f" {dist:g} km away" if dist is not None and dist >= 0 else ""
        when = f" on {dm(opened)}" if parse_dt(opened) else ""
        offer = f" with {theirs}" if theirs else ""
        lead = f"{name} opened{where}{when}{offer}."
        fact(ctx, "competitor", f"{name} opened{where}{when}" + (f" with the offer: {theirs}" if theirs else "") + ".", "trigger.payload")
        p.lead_key = "competitor"
        p.lead = ctx.hello(lead)
    elif sts:
        _, _, text, fct, nums = sts[0]
        ctx.facts.add(*fct)
        p.lead_key, p.lead_numbers = fct[0], nums
        p.lead = ctx.hello(cap(text) + ".")
        p.evidence = "unverifiable"
        p.notes.append("The competitor alert has no verifiable opening. Use the strongest merchant evidence to decide what to feature.")
        p.tick_skip = "unverified_competitor_event"
    else:
        return bare_plan(ctx, "competitor.no_evidence")
    if name and sts:
        _, _, text, fct, nums = sts[0]
        ctx.facts.add(*fct)
        p.supports.append(cap(text) + ".")
        p.support_keys.append(fct[0])
        p.lead_numbers = p.lead_numbers or nums
    if name and theirs:
        p.supports.append("I would make that strength visible before changing your prices." if sts else
                          "I'd check what customers value about your service before changing prices.")
    if not name and ctx.active_offers():
        live = as_str(ctx.active_offers()[0].get("title"))
        fact(ctx, "live_offer", f"Active offer: {live}.", "merchant.offers")
        p.ask = yes_to(ctx, f"a Google post pairing that strength with {live}",
                       f"{live} ko highlight karne wala Google post chahiye toh")
    elif sts and sts[0][1] == "pos_theme":
        subject = "what patients value about your care" if ctx.slug == "dentists" else "what customers praise in their reviews"
        p.ask = yes_to(ctx, f"a Google post showing {subject}",
                       "reviews mein jo pasand aa raha hai, us par ek Google post chahiye toh")
    else:
        p.ask = yes_to(ctx, "a Google post that gives profile visitors a reason to call",
                       "listing dekhne walon ko call ka reason dene wala post chahiye toh")
    p.notes.append("Compete by giving customers a concrete reason to choose this business.")
    return p


# ----------------------------------------------------------------------------
# performance
# ----------------------------------------------------------------------------


def _other_metric_line(ctx: Ctx, gr: dict, want: str) -> Optional[str]:
    pf = gr["pf"]
    other = {"views": "c7", "calls": "v7"}.get(gr["metric"] or "")
    val = pf.get(other) if other else None
    if val is None or abs(val) < 0.08:
        return None
    name = "calls" if other == "c7" else "views"
    moving_up = val > 0
    if want == "down" and moving_up:
        fact(ctx, "other_metric", f"{cap(name)} are up {pct(val)} in the last 7 days.", "merchant.performance.delta_7d")
        return f"{cap(name)} are still up {pct(val)} in that same week."
    return None


def _performance_levers(ctx: Ctx) -> list:
    """Supports for a performance message must connect to performance (offers, reach, conversion, posts). A subscription
    lapse is used only when nothing performance-related is left, so the message never jumps from good numbers to 'renew'."""
    skip = ("calls_down", "views_down", "views_up_calls_down")
    allv = [l for l in compute_levers(ctx, include_plan=True) if l.key not in skip]
    perf_only = [l for l in allv if l.key != "plan_lapsed"]
    if perf_only and perf_only[0].key == "no_active_offer":
        demand = next((lever for lever in perf_only if lever.key == "trend"), None)
        if demand:
            return [demand]
    return (perf_only or allv)[:1]


def plan_perf_dip(ctx: Ctx) -> Plan:
    gr = grade_perf(ctx.kind, ctx.merchant, ctx.payload)
    pf = gr["pf"]
    P = "merchant.performance.delta_7d"
    if gr["grade"] == "confirmed":
        m, d = gr["metric"], gr["delta"]
        w = window_text(gr["window"])
        lead_t = f"{m} fell {pct(d)} {w}."
        fact(ctx, "dip", f"{cap(m)} are down {pct(d)} ({gr['window']}).", gr["source"])
        p = Plan(angle="perf_dip.confirmed", cta="binary_yes_no", lever="loss aversion + specificity + effort externalisation",
                 evidence="confirmed")
        p.lead_key = "dip"
        p.lead_numbers = [pct(d).rstrip("%")]
        p.lead = ctx.hello(opener(ctx, ("",), ("ek zaroori baat — ",)) + lead_t)
        other = _other_metric_line(ctx, gr, "down")
        levers = [l for l in compute_levers(ctx) if l.key not in ("calls_down", "views_down", "views_up_calls_down")]
        pref = ["calls_gap", "views_gap"] if m == "calls" else ["views_gap", "ctr_gap", "stale_posts"]
        levers.sort(key=lambda l: (0 if l.key in pref else 1, -l.strength, l.key))
        sup_levers = levers[:0 if other else 1]
        if other:
            p.supports.append(other)
            p.support_keys.append("other_metric")
        for lv in sup_levers:
            add_lever_facts(ctx, lv)
            p.supports.append(lv.support or cap(lv.lead))
            p.support_keys.append(lv.facts[0][0] if lv.facts else lv.key)
        ask_key = "offer_post" if (not ctx.active_offers() or m == "calls") else "post_draft"
        if m == "calls" and abs(d) >= 0.35 and g(ctx.merchant, "identity", "verified") is False:
            fact(ctx, "unverified_listing", "The Google listing is unverified.", "merchant.identity.verified")
            p.supports.append("Verify your Google listing first, then use a post that invites patients to call." if ctx.slug == "dentists" else
                              "Verify your Google listing first, then use a post that invites customers to call.")
            p.support_keys.append("unverified_listing")
            ask_key = "post_draft"
        sug = next((l.suggest for l in sup_levers if l.suggest), "")
        p.ask, _ = ask_for(ctx, ask_key, "binary_yes_no", sug)
        p.notes.append(f"The {gr['source']} shows {m} down {pct(d)} over {gr['window']}. {gr['note']}".strip())
        return p
    # not confirmed -> tell the truth, pivot to the real gap
    ups = []
    if pf["v7"] is not None:
        ups.append(f"views are {'up' if pf['v7'] >= 0 else 'down'} {pct(pf['v7'])}")
        fact(ctx, "views_7d", f"Views are {'up' if pf['v7'] >= 0 else 'down'} {pct(pf['v7'])} in the last 7 days.", P + ".views_pct")
    if pf["c7"] is not None:
        ups.append(f"calls {'up' if pf['c7'] >= 0 else 'down'} {pct(pf['c7'])}")
        fact(ctx, "calls_7d", f"Calls are {'up' if pf['c7'] >= 0 else 'down'} {pct(pf['c7'])} in the last 7 days.", P + ".calls_pct")
    ev = "contradicted" if gr["grade"] == "contradicted" else gr["grade"]
    p = plan_from_levers(ctx, f"perf_dip.{ev}", exclude=("calls_down", "views_down", "views_up_calls_down"), n_support=2,
                         lead_prefix="", note="")
    if ups and gr["grade"] in ("contradicted", "weak"):
        lead_dip = f"{' and '.join(ups)} this week."
        p.lead = ctx.hello("the latest numbers don't match the performance alert. " + cap(lead_dip)
                           if ev == "contradicted" else lead_dip)
        p.lead_key = "views_7d" if pf["v7"] is not None else "calls_7d"
        p.lead_numbers = [pct(x).rstrip("%") for x in (pf["v7"], pf["c7"]) if x is not None]
        p.evidence = ev
        p.tick_skip = "trigger_contradicted_by_data" if gr["grade"] == "contradicted" else None
        p.lever = "reciprocity (good news first) + specificity (the real gap)"
        lv = _performance_levers(ctx)
        for l in lv:
            add_lever_facts(ctx, l)
        if lv:
            p.supports = [l.support or cap(l.lead) for l in lv]
            p.support_keys = [l.facts[0][0] if l.facts else l.key for l in lv]
            p.ask, _ = ask_for(ctx, lv[0].ask_key, p.cta, lv[0].suggest, lv[0].subject)
            p.action_subject = lv[0].subject
        p.notes = [f"Trigger said perf_dip but merchant delta_7d says {' and '.join(ups)}: {ev}. The message does not repeat the false alarm; it leads with the real numbers and pivots to the real gap ({p.support_keys[0] if p.support_keys else 'merchant data'})."]
    return p


def plan_perf_spike(ctx: Ctx) -> Plan:
    gr = grade_perf(ctx.kind, ctx.merchant, ctx.payload)
    P = "merchant.performance.delta_7d"
    if gr["grade"] == "confirmed":
        m, d = gr["metric"], gr["delta"]
        w = window_text(gr["window"])
        driver = human_label(ctx.payload.get("likely_driver"))
        fact(ctx, "spike", f"{cap(m)} are up {pct(d)} ({gr['window']}).", gr["source"])
        if driver:
            ctx.facts.add("possible_driver", f"Likely driver: {driver}.", "trigger.payload.likely_driver",
                          kind="hypothesis", parents=("spike",))
        p = Plan(angle="perf_spike.confirmed", cta="binary_yes_no", lever="specificity + effort externalisation (ride the momentum)",
                 evidence="confirmed")
        p.lead_key = "spike"
        p.lead_numbers = [pct(d).rstrip("%")]
        why = f" — likely thanks to your {driver}" if driver else ""
        p.lead = ctx.hello(opener(ctx, ("",), ("Achhi khabar — ",)) + f"{m} are up {pct(d)} {w}{why}.")
        if driver:
            p.protected_claims.append(f"likely thanks to your {driver}")
        sts = [s for s in strengths(ctx) if s[1] not in ("offers",)][:1]
        for score, key, text, fct, nums in sts:
            ctx.facts.add(fct[0], fct[1], fct[2])
            p.supports.append(cap(text) + ".")
            p.support_keys.append(fct[0])
        subject = re.sub(r"\s+post$", "", driver, flags=re.I)
        p.action_subject = subject
        p.ask = yes_to(ctx, f"a follow-up Google post about {subject}" if subject else "a follow-up Google post",
                       f"{subject} par agle Google post ke liye" if subject else "agle Google post ke liye")
        p.notes.append(f"Spike confirmed ({m} {pct(d)} up, {gr['window']}); the lead says what likely drove it, support is a proven strength, ask is one follow-up post.")
        return p
    pf = gr["pf"]
    ev = gr["grade"]
    small = []
    if pf["c7"] is not None and pf["c7"] > 0:
        small.append(f"calls are up {pct(pf['c7'])}")
        fact(ctx, "calls_7d", f"Calls are up {pct(pf['c7'])} in the last 7 days.", P + ".calls_pct")
    if pf["v7"] is not None and pf["v7"] > 0:
        small.append(f"views up {pct(pf['v7'])}")
        fact(ctx, "views_7d", f"Views are up {pct(pf['v7'])} in the last 7 days.", P + ".views_pct")
    p = plan_from_levers(ctx, f"perf_spike.{ev}", exclude=("calls_down", "views_down", "views_up_calls_down"), n_support=2)
    if small:
        # the merchant's real week leads (never the word "spike"); the strongest verifiable levers support it
        lv = _performance_levers(ctx)
        for l in lv:
            add_lever_facts(ctx, l)
        p.lead = ctx.hello(f"{' and '.join(small)} this week.")
        p.lead_key = "calls_7d" if pf["c7"] else "views_7d"
        p.lead_numbers = [pct(x).rstrip("%") for x in (pf["c7"], pf["v7"]) if x is not None and x > 0]
        if lv:
            p.supports = [l.support or cap(l.lead) for l in lv]
            p.support_keys = [l.facts[0][0] if l.facts else l.key for l in lv]
            p.ask, _ = ask_for(ctx, lv[0].ask_key, p.cta, lv[0].suggest, lv[0].subject)
            p.action_subject = lv[0].subject
    p.evidence = ev
    p.tick_skip = "trigger_contradicted_by_data" if ev == "contradicted" else None
    p.notes = [f"Trigger said perf_spike but the merchant's own delta_7d is {ev}; the message states the real week and does not oversell it, then leads into the strongest verifiable lever ({p.support_keys[0] if p.support_keys else 'merchant data'})."]
    return p


def _season_beat(ctx: Ctx, hint: str = "") -> Optional[dict]:
    hint_t = set(re.findall(r"[a-z]{3,}", hint.lower().replace("_", " ")))
    best, bs = None, -1
    reference = ctx._now
    for b in as_list(ctx.category.get("seasonal_beats")):
        b = as_dict(b)
        months, note = as_str(b.get("month_range")), as_str(b.get("note"))
        if not re.search(r"\b(?:slow\w*|lowest|quiet\w*|off.season|dip|downturn)\b", note, re.I):
            continue
        if reference and reference.month not in beat_months(months):
            continue
        t = set(re.findall(r"[a-z]{3,}", (months + " " + note).lower()))
        s = len(hint_t & t)
        if not s and not reference:
            continue
        if s > bs:
            best, bs = b, s
    return best


def plan_seasonal_dip(ctx: Ctx) -> Plan:
    gr = grade_perf("seasonal_perf_dip", ctx.merchant, ctx.payload)
    m, d = gr["metric"], gr["delta"]
    note_lbl = as_str(ctx.payload.get("season_note"))
    beat = _season_beat(ctx, note_lbl)
    dig = best_digest(ctx, ("seasonal",))
    p = Plan(angle="seasonal_perf_dip", cta="binary_yes_no", lever="reframe (anxiety pre-emption) + effort externalisation",
             evidence=gr["grade"])
    if m is None or d is None or gr["grade"] != "confirmed":
        return plan_perf_dip(ctx)
    fact(ctx, "season_dip", f"{cap(m)} are down {pct(d)} ({gr['window']}).", gr["source"])
    p.lead_key = "season_dip"
    p.lead_numbers = [pct(d).rstrip("%")]
    expected = ctx.payload.get("is_expected_seasonal") is not False
    if beat and expected:
        fact(ctx, "season_beat", f"{as_str(beat.get('month_range'))}: {as_str(beat.get('note'))}.", "category.seasonal_beats")
        note = as_str(beat.get("note")).split(" — ")[0]
        movement = f"{m} are down {pct(d)} {window_text(gr['window'])}"
        months = as_str(beat.get("month_range"))
        if ctx.payload.get("is_expected_seasonal") is True:
            p.lead = ctx.hello(f"{movement}, but that's the expected {months} pattern — {lower_first(note)}.")
        else:
            p.lead = ctx.hello(f"{movement}. {months} is typically your category's {lower_first(note)}.")
    else:
        p.lead = ctx.hello(f"{m} are down {pct(d)} {window_text(gr['window'])}.")
    act = ""
    if beat and expected and dig and dig.get("actionable"):
        act = as_str(dig.get("actionable")).rstrip(".")
        fact(ctx, "season_action", act + ".", f"category.digest[{dig.get('id')}].actionable")
        p.supports.append(f"The move that goes with it: {lower_first(act)}.")
        p.support_keys.append("season_action")
    agg = ctx.aggregate()
    members = as_num(agg.get("total_active_members"))
    churn, cpeer = as_num(agg.get("monthly_churn_pct")), ctx.peer("monthly_churn_pct")
    if churn is not None and cpeer is not None and churn > cpeer:
        fact(ctx, "churn", f"Monthly churn is {pct(churn)} against a peer average of {pct(cpeer)}.", "merchant.customer_aggregate.monthly_churn_pct")
        p.supports.append(f"Your monthly churn is {pct(churn)} against a {ctx.noun} average of {pct(cpeer)}, so keeping existing members matters most right now.")
        p.support_keys.append("churn")
    if members:
        fact(ctx, "members", f"{count(members)} active members.", "merchant.customer_aggregate.total_active_members")
    who = f"your {count(members)} members" if members else f"your {ctx.cust_noun}"
    p.supports = p.supports[:2]
    p.ask = ctx.finish_ask(f"Want me to draft a simple attendance challenge to keep {who} engaged through the dip?" if ctx.slug == "gyms"
                           else f"Want me to draft a retention push for {who} while new enquiries are slow?",
                           f"Chahein toh {who.replace('your', 'aapke', 1)} ko engaged rakhne ke liye ek simple retention push draft kar doon?", "binary_yes_no")
    p.notes.append("The category supports a seasonal interpretation." if beat and expected else
                   "The latest record shows a decline. The timing does not establish a seasonal cause.")
    return p


def plan_milestone(ctx: Ctx) -> Plan:
    pl = ctx.payload
    metric, now_v, goal = as_str(pl.get("metric")), as_num(pl.get("value_now")), as_num(pl.get("milestone_value"))
    if ctx.placeholder or now_v is None or goal is None:
        total = as_num(ctx.aggregate().get("total_unique_ytd"))
        if total and total >= 100 and total.is_integer():
            checkpoint = (int(total) // 100 + 1) * 100
            gap = checkpoint - int(total)
            if gap <= 25:
                p = Plan(angle="milestone.proposed_checkpoint", cta="binary_yes_no",
                         lever="specificity + a concrete next goal", evidence="weak")
                p.lead_key = "customer_checkpoint"
                p.lead_numbers = [count(total), count(gap), count(checkpoint)]
                fact(ctx, "customer_checkpoint", f"{count(total)} distinct customers so far this year.",
                     "merchant.customer_aggregate.total_unique_ytd")
                ctx.facts.add("checkpoint_gap", f"A proposed goal of {count(checkpoint)} is {count(gap)} more customers away.",
                              "merchant.customer_aggregate.total_unique_ytd", True, kind="proposal",
                              parents=("customer_checkpoint",))
                p.lead = ctx.hello(f"you've had {count(total)} distinct customers this year. {count(gap)} more would take you to {count(checkpoint)}.")
                p.ask = yes_to(ctx, "a Google post to introduce your business to new customers",
                               "naye customers ko bulane ke liye post chahiye toh")
                p.notes.append("The alert did not name a milestone. The next customer checkpoint is a proposal calculated from the merchant's year-to-date count.")
                return p
        p = plan_from_levers(ctx, "milestone.placeholder", n_support=1, exclude=("calls_down", "views_down", "views_up_calls_down"),
                             note="The milestone trigger carried no metric or value, so I did not invent one; the lead is the strongest verifiable number on the merchant's own profile.")
        p.evidence = "unverifiable"
        return p
    label = {"review_count": "reviews", "reviews": "reviews"}.get(metric, human_label(metric) or "reviews")
    gap = goal - now_v
    p = Plan(angle="milestone_reached", cta="binary_yes_no", lever="specificity + effort externalisation", evidence="confirmed")
    if gap > 0:
        fact(ctx, "milestone", f"The merchant has {count(now_v)} {label}, {count(gap)} short of {count(goal)}.", "trigger.payload")
        fact(ctx, "milestone_gap", f"{count(goal)} - {count(now_v)} = {count(gap)}", "arithmetic", True)
        p.lead = ctx.hello(opener(ctx, ("",), ("ek chhoti si baat — ",)) + f"you're at {count(now_v)} {label}, just {count(gap)} short of {count(goal)}.")
        p.lead_numbers = [count(now_v), count(gap), count(goal)]
        ask_q = "a WhatsApp draft asking your regulars for an honest review"
        ask_h = "regular customers ko review ke liye ek WhatsApp draft ke liye"
    else:
        fact(ctx, "milestone", f"The merchant has reached {count(goal)} {label} (now {count(now_v)}).", "trigger.payload")
        p.lead = ctx.hello(f"you've crossed {count(goal)} {label} (now {count(now_v)}).")
        p.lead_numbers = [count(goal), count(now_v)]
        ask_q = "a thank-you Google post for your customers"
        ask_h = "customers ke liye ek thank-you Google post draft ke liye"
    p.lead_key = "milestone"
    pos = [s for s in strengths(ctx) if s[1] == "pos_theme"][:1]
    for score, key, text, fct, nums in pos:
        ctx.facts.add(fct[0], fct[1], fct[2])
        p.supports.append(cap(text) + ".")
        p.support_keys.append(fct[0])
    p.ask = yes_to(ctx, ask_q, ask_h)
    p.notes.append("Milestone with real numbers: gap is simple arithmetic; the ask removes effort (a ready review request).")
    return p


def plan_review_theme(ctx: Ctx) -> Plan:
    pl = ctx.payload
    theme, occ, trend, quote = as_str(pl.get("theme")), as_num(pl.get("occurrences_30d")), as_str(pl.get("trend")), as_str(pl.get("common_quote"))
    if not theme:
        neg = [as_dict(t) for t in as_list(ctx.merchant.get("review_themes")) if as_str(as_dict(t).get("sentiment")) == "neg"]
        if not neg:
            p = plan_from_levers(ctx, "review_theme.no_data", note="Trigger had no theme and the merchant has no negative review theme on record; used the merchant's own numbers.")
            p.tick_skip = "no_review_theme_data"
            return p
        t = max(neg, key=lambda x: as_num(x.get("occurrences_30d")) or 0)
        theme, occ, quote = as_str(t.get("theme")), as_num(t.get("occurrences_30d")), as_str(t.get("common_quote"))
    lab = human_label(theme)
    txt = f"{count(occ)} reviews in the last 30 days mention {lab}" if occ else f"reviews are starting to mention {lab}"
    fact(ctx, "theme", txt + (f" (trend: {trend})" if trend else "") + (f"; quote: \"{quote}\"" if quote else "") + ".",
         "trigger.payload" if not ctx.placeholder else "merchant.review_themes")
    p = Plan(angle="review_theme_emerged", cta="binary_yes_no", lever="specificity + effort externalisation", evidence="confirmed")
    p.lead_key = "theme"
    p.lead_numbers = [count(occ)] if occ else []
    p.lead = ctx.hello(opener(ctx, ("",), ("ek pattern dikha — ",)) + txt + (f" and it's {trend}" if trend else "") + (f": \"{quote}\"." if quote else "."))
    pos = [s for s in strengths(ctx) if s[1] == "pos_theme"][:1]
    for score, key, text, fct, nums in pos:
        ctx.facts.add(fct[0], fct[1], fct[2])
        p.supports.append(cap(text) + ". The replies can acknowledge the service issue directly.")
        p.support_keys.append(fct[0])
    agg = ctx.aggregate()
    d, di = as_num(agg.get("delivery_orders_30d")), as_num(agg.get("dine_in_orders_30d"))
    if "deliver" in theme.lower() and d and di:
        fact(ctx, "orders_mix", f"{count(d)} delivery orders and {count(di)} dine-in orders in the last 30 days.", "merchant.customer_aggregate")
        p.supports.append(f"With {count(d)} delivery orders against {count(di)} dine-in last month, delivery speed is what most of your customers feel.")
        p.support_keys.append("orders_mix")
    p.supports = p.supports[:1]
    p.ask = ctx.finish_ask("Want me to draft a short reply to those reviews plus a one-line fix note for your team?",
                           "Chahein toh un reviews ka ek chhota reply aur team ke liye ek one-line fix note draft kar doon?", "binary_yes_no")
    p.notes.append("Review theme turned into a fixable-problem message: states the count and the quote, reassures with a verified positive, offers a reply draft.")
    return p


# ----------------------------------------------------------------------------
# relationship / lifecycle
# ----------------------------------------------------------------------------


def plan_dormant(ctx: Ctx) -> Plan:
    days = as_num(ctx.payload.get("days_since_last_merchant_message"))
    pre = opener(ctx, ("quick update — ",), ("ek quick update — ",))
    p = plan_from_levers(ctx, "dormant_with_vera", lead_prefix=pre, include_plan=True, n_support=1,
                         note="Merchant has been quiet, so I lead with one fresh, concrete number from their own profile instead of a guilt-trip about the silence.")
    if days:
        fact(ctx, "dormant_days", f"{units(days, 'day')} since the merchant last replied.", "trigger.payload.days_since_last_merchant_message")
    p.lever = "reciprocity (a fresh fact) + specificity"
    return p


def plan_winback(ctx: Ctx) -> Plan:
    pl = ctx.payload
    d = as_num(pl.get("days_since_expiry")) or as_num(g(ctx.merchant, "subscription", "days_since_expiry"))
    dip = as_num(pl.get("perf_dip_pct"))
    lapsed = as_num(pl.get("lapsed_customers_added_since_expiry"))
    if d is None and dip is None and lapsed is None:
        return plan_from_levers(ctx, "winback.no_data", include_plan=True, note="Trigger gave no winback numbers; used the merchant's own data.")
    bits = []
    lead = f"your plan lapsed {units(d, 'day')} ago" if d else "your plan has lapsed"
    fact(ctx, "expiry", f"The subscription expired {units(d, 'day')} ago." if d else "The subscription has expired.", "trigger.payload.days_since_expiry")
    nums = [count(d)] if d else []
    if dip:
        fact(ctx, "winback_dip", f"Performance is down {pct(dip)} since expiry.", "trigger.payload.perf_dip_pct")
        bits.append(f"performance is down {pct(dip)}")
        nums.append(pct(dip).rstrip("%"))
    if lapsed:
        fact(ctx, "winback_lapsed", f"{count(lapsed)} more customers have lapsed since expiry.", "trigger.payload.lapsed_customers_added_since_expiry")
        bits.append(f"{count(lapsed)} more customers have gone quiet")
        nums.append(count(lapsed))
    p = Plan(angle="winback_eligible", cta="binary_yes_no", lever="loss aversion + specificity", evidence="confirmed")
    p.lead_key = "expiry"
    p.lead_numbers = nums
    p.lead = ctx.hello(lead + (f". Since then, {' and '.join(bits)}." if bits else "."))
    for lv in [l for l in compute_levers(ctx) if l.key in ("no_active_offer", "lapsed_customers", "retention_gap")][:1]:
        add_lever_facts(ctx, lv)
        p.supports.append(lv.support or cap(lv.lead))
        p.support_keys.append(lv.facts[0][0])
    p.ask, _ = ask_for(ctx, "renewal", "binary_yes_no")
    p.notes.append("Winback: lead is the cost of staying lapsed (numbers from the trigger), ask is one step to restart; no price quoted because none was given.")
    return p


def plan_renewal(ctx: Ctx) -> Plan:
    sub = as_dict(ctx.merchant.get("subscription"))
    status = as_str(sub.get("status")).lower()
    if status == "expired":
        p = plan_winback(ctx)
        p.notes.insert(0, "Trigger says renewal_due but the subscription is already expired, so this is treated as a winback.")
        p.angle = "renewal_due.expired->winback"
        return p
    days = as_num(ctx.payload.get("days_remaining"))
    if days is None:
        days = as_num(sub.get("days_remaining"))
    plan_name = as_str(ctx.payload.get("plan")) or as_str(sub.get("plan"))
    amt = as_num(ctx.payload.get("renewal_amount"))
    if days is None:
        return plan_from_levers(ctx, "renewal.no_days", include_plan=True, note="No days_remaining available; used the merchant's own data.")
    kind_word = "trial ends" if status == "trial" else f"{plan_name} plan runs out" if plan_name else "plan runs out"
    shown_name = "" if (not plan_name or plan_name.strip().lower() in ("trial", "free trial")) and status == "trial" else (plan_name + " " if plan_name else "")
    fact(ctx, "renewal", f"The {shown_name}{'trial' if status == 'trial' else 'plan'} ends in {units(days, 'day')}."
         + (f" Renewal amount: {inr(amt)}." if amt else ""), "trigger.payload" if not ctx.placeholder else "merchant.subscription")
    p = Plan(angle="renewal_due", cta="binary_yes_no", lever="loss aversion + specificity", evidence="confirmed")
    p.lead_key = "renewal"
    p.lead_numbers = [count(days)] + ([count(amt)] if amt else [])
    p.lead = ctx.hello(opener(ctx, ("",), ("ek reminder — ",)) + f"your {kind_word} in {units(days, 'day')}" + (f" (renewal {inr(amt)})." if amt else "."))
    pf = ctx.merchant.get("performance")
    v, c = as_num(g(pf, "views")), as_num(g(pf, "calls"))
    if v is not None and c is not None:
        fact(ctx, "last30", f"In the last 30 days the listing got {units(v, 'view')} and {units(c, 'call')}.", "merchant.performance")
        p.supports.append(f"Your listing recorded {units(v, 'view')} and {units(c, 'call')} in the last 30 days.")
        p.support_keys.append("last30")
    lv = next((l for l in compute_levers(ctx) if l.key in ("calls_gap", "ctr_gap", "no_active_offer", "calls_down")), None)
    if lv and len(p.supports) < 2:
        add_lever_facts(ctx, lv)
        p.supports.append(lv.support or cap(lv.lead))
        p.support_keys.append(lv.facts[0][0])
    p.ask, _ = ask_for(ctx, "renewal", "binary_yes_no")
    p.notes.append("Renewal: lead is the time left (and the amount if the payload has it); support is what the listing delivered in 30 days.")
    return p


def plan_curious(ctx: Ctx) -> Plan:
    noun = {"dentists": "treatment", "salons": "service", "restaurants": "dish", "gyms": "class",
            "pharmacies": "product"}.get(ctx.slug, "service")
    themes = sorted([as_dict(t) for t in as_list(ctx.merchant.get("review_themes")) if as_str(as_dict(t).get("sentiment")) == "pos"
                     and (as_num(as_dict(t).get("occurrences_30d")) or 0) >= 3 and as_str(as_dict(t).get("common_quote"))],
                    key=lambda t: -(as_num(t.get("occurrences_30d")) or 0))
    offers = ctx.active_offers()
    p = Plan(angle="curious_ask_due", cta="open_ended", lever="asking the merchant + reciprocity (I'll turn your answer into content)", evidence="n/a")
    if themes:
        t = themes[0]
        n, q = count(t.get("occurrences_30d")), as_str(t.get("common_quote"))
        theme = human_label(t.get("theme"))
        guess = f"{n} reviews in the past 30 days praise {theme}, including \"{q}\"."
        fact(ctx, "guess", guess, "merchant.review_themes")
        p.lead_numbers = [n]
    else:
        guess = ""
        tr = next((l for l in compute_levers(ctx) if l.key == "trend"), None)      # a real search trend is the best hook for "what are they asking?"
        if tr:
            add_lever_facts(ctx, tr)
            guess = cap(tr.lead)
            p.lead_numbers = list(tr.lead_numbers)
        elif len(offers) >= 2:
            a, b = as_str(offers[0].get("title")), as_str(offers[1].get("title"))
            fact(ctx, "guess", f"Active offers: {a}; {b}.", "merchant.offers")
            guess = f"Your live offers are {a} and {b}."
        elif offers:
            a = as_str(offers[0].get("title"))
            fact(ctx, "guess", f"Active offer: {a}.", "merchant.offers")
            guess = f"Your live offer is {a}."
        else:                                                                      # never a bare question: anchor it on the merchant's own best number
            sts = [x for x in strengths(ctx) if x[1] not in ("offers",)][:1]
            for score, key, text, fct, nums in sts:
                ctx.facts.add(fct[0], fct[1], fct[2])
                guess = cap(text) + "."
                p.lead_numbers = [str(n) for n in nums][:2]
    p.lead_key = "guess" if guess else ""
    th = pending_thread(ctx)
    if th:
        said = th["merchant_said"].replace("?", "").strip()
        prop = th["proposal"].replace("?", "").strip()
        if prop and re.search(r"\b(?:draft|add|write|prepare|make|try|create)\b", prop, re.I) and re.search(
                r"\b(?:yes|haan|sure|go ahead|what would it look like|kar do)\b", said, re.I):
            topic = re.sub(r"^(?:draft|add|write|prepare|make|try|create)\s+(?:an?\s+)?", "", prop, flags=re.I)
            return plan_planning(ctx, topic_override=topic)
        fact(ctx, "thread", f"The merchant's last message was \"{said}\"" + (f", in reply to Vera's offer to {prop}." if prop else ".") + " Vera has not answered yet.",
             "merchant.conversation_history")
        p.lead_key = "thread"
        p.lead_numbers = []                        # the thread lead quotes words, not the guess numbers above
        lead_t = (f"you asked \"{said}\" about my offer to {prop} — I owe you that answer." if prop
                  else f"you last wrote \"{said}\" — I owe you a reply.")
        p.lead = ctx.hello(opener(ctx, ("",), ("ek baat pending hai — ",)) + lead_t)
        p.supports = []
        p.support_keys = []
        if offers:
            a = as_str(offers[0].get("title"))
            fact(ctx, "base_offer", f"Active offer: {a}.", "merchant.offers")
            p.supports.append(f"I'd build it on your live offer, {a}.")
            p.support_keys.append("base_offer")
        p.ask = ctx.finish_ask("Reply with the one thing you want it to include and I'll send you the draft.",
                               "Bas ek cheez bata dijiye jo usme honi chahiye, main draft bhej dunga.", "open_ended")
        p.lever = "continuity (an unanswered yes) + effort externalisation"
        p.evidence = "confirmed"
        p.notes.append("The merchant's last message in the conversation history is unanswered, so this follow-up pays that off instead of starting a new topic.")
        return p
    promise = ctx.pick(["I'll turn your answer into a ready-to-post Google update you can use this week.",
                        "I'll turn your answer into a Google post you can publish as it is."], "pr")
    q_en = f"Which {noun} are customers asking about most this week?"
    q_hl = f"Is hafte customers sabse zyada {kaunsa(noun)} {noun} pooch rahe hain?"
    if not guess:
        return bare_plan(ctx, "curious_ask.no_anchor")
    p.lead = ctx.hello(guess)
    p.supports.append(promise)
    p.protected_claims.append(promise)
    p.ask = ctx.finish_ask(q_en, q_hl, "open_ended")
    p.notes.append("Asking-the-merchant message made specific with a data-based guess (reviews/offers) and an up-front payoff.")
    return p


def plan_festival(ctx: Ctx) -> Plan:
    pl = ctx.payload
    fest, date, days = as_str(pl.get("festival")), as_str(pl.get("date")), as_num(pl.get("days_until"))
    rel = [as_str(x) for x in as_list(pl.get("category_relevance"))]
    beat = None
    when = parse_dt(date)
    for b in as_list(ctx.category.get("seasonal_beats")):
        b = as_dict(b)
        if not re.search(r"festival|wedding|bridal|diwali|holiday", as_str(b.get("note")), re.I):
            continue
        if when is not None and when.month not in beat_months(as_str(b.get("month_range"))):
            continue                                    # "Oct-Dec wedding season" says nothing about a festival in May
        beat = b
        break
    p = Plan(angle="festival_upcoming", cta="open_ended", lever="specificity + planning ahead (no promo push)")
    offers = ctx.active_offers()
    plan_window = ""
    live_window = ""
    if fest and days is not None:
        fact(ctx, "festival", f"{fest} falls on {dmy(date) if parse_dt(date) else date}, {units(days, 'day')} from now.", "trigger.payload")
        p.lead_key = "festival"
        p.lead_numbers = [count(days)]
        if parse_dt(date):
            p.lead_numbers.append(str(parse_dt(date).day))
        lead = f"{fest} ({dm(date)}) is {units(days, 'day')} away."
        if rel and ctx.slug and ctx.slug not in rel:
            p.tick_skip = "festival_not_relevant_to_category"
            p.notes.append(f"Payload lists relevant categories {rel}, which do not include '{ctx.slug}'.")
        if days > 120:
            p.tick_skip = p.tick_skip or "too_early_for_a_festival_push"
            p.notes.append("Festival is more than 120 days away: held back in /tick, kept for offline compose.")
        p.lead = ctx.hello(opener(ctx, ("",), ("ek advance heads-up — ",)) + lead)
    else:
        low = next((as_dict(b) for b in as_list(ctx.category.get("seasonal_beats"))
                    if re.search(r"lowest|slowdown|slow|dip|retention", as_str(as_dict(b).get("note")), re.I)), None)
        fact(ctx, "festival", "A festival-season trigger fired, but the payload names no festival or date.", "trigger.kind")
        p.lead_key = "festival"
        p.evidence = "unverifiable"
        if beat and low:
            fact(ctx, "beat_low", f"{as_str(low.get('month_range'))}: {as_str(low.get('note'))}.", "category.seasonal_beats")
            fact(ctx, "beat", f"{as_str(beat.get('month_range'))}: {as_str(beat.get('note'))}.", "category.seasonal_beats")
            clause = lambda b: as_str(b.get("note")).split(" — ")[0].strip()
            p.lead = ctx.hello(f"for a {ctx.noun}, {as_str(low.get('month_range'))} is the {clause(low)}, so retention comes first, "
                               f"and {as_str(beat.get('month_range'))} is the {clause(beat)}.")
            p.support_keys.append("beat_low")
            p.notes.append("Placeholder: the trigger names no festival, so none is stated and no festive promo is pushed; the lead is the category's own seasonal map (retention window vs festive window).")
            plan_window = as_str(beat.get("month_range"))
            beat = None                                    # already in the lead; do not repeat it as a support
        else:
            p.lead = ctx.hello("a festival-season alert came in, but it names no festival or date." if not beat else
                               f"for a {ctx.noun}, {as_str(beat.get('month_range'))} is {lower_first(as_str(beat.get('note')))}.")
            p.notes.append("Placeholder: no festival name or date in the payload, so none is stated.")
            if beat:
                fact(ctx, "beat", f"{as_str(beat.get('month_range'))}: {as_str(beat.get('note'))}.", "category.seasonal_beats")
                p.support_keys.append("beat")
            plan_window = as_str(beat.get("month_range")) if beat else ""
            beat = None                                    # already in the lead
    if fest and days is not None and days > 60 and ctx.ref_date is not None:
        cur = next((as_dict(b) for b in as_list(ctx.category.get("seasonal_beats"))
                    if re.search(r"festival|wedding|bridal", as_str(as_dict(b).get("note")), re.I)
                    and ctx.ref_date.month in beat_months(as_str(as_dict(b).get("month_range")))), None)
        if cur:
            fact(ctx, "beat_now", f"{as_str(cur.get('month_range'))}: {as_str(cur.get('note'))}.", "category.seasonal_beats")
            p.supports.append(f"{as_str(cur.get('month_range'))} brings {lower_first(as_str(cur.get('note'))).replace(' + ', ' and ')}.")
            p.support_keys.append("beat_now")
            live_window = as_str(cur.get("month_range"))
            p.notes.append("The reference date (the trigger's date minus days_until) falls inside a live festive/bridal window: the festival stays the lead (that is the trigger), and the live window is the first support.")
            beat = None
    if beat:
        fact(ctx, "beat", f"{as_str(beat.get('month_range'))}: {as_str(beat.get('note'))}.", "category.seasonal_beats")
        p.supports.append(f"In your category, {as_str(beat.get('month_range'))} is {lower_first(as_str(beat.get('note')))}.")
        p.support_keys.append("beat")
    if offers:
        titles = ", ".join(as_str(o.get("title")) for o in offers[:2])
        fact(ctx, "live_offers", f"Active offers: {titles}.", "merchant.offers")
        if not live_window:
            p.supports.append(f"You already have {titles} running.")
            p.support_keys.append("live_offers")
    elif not fest and plan_window:
        st = [x for x in strengths(ctx) if x[1] in ("views_above", "calls_above")][:1]       # a real strength to build the plan on
        for score, key, text, fct, nums in st:
            ctx.facts.add(fct[0], fct[1], fct[2])
            p.supports.append(f"A strength to build the plan on: {text}.")
            p.support_keys.append(fct[0])
    else:
        ytd = as_num(ctx.aggregate().get("total_unique_ytd"))
        if ytd and ytd >= 20:
            fact(ctx, "ytd_customers", f"{count(ytd)} unique customers so far this year.", "merchant.customer_aggregate.total_unique_ytd")
            p.supports.append(f"You've already served {count(ytd)} unique customers this year, which is the audience a festival-window plan would go to first.")
            p.support_keys.append("ytd_customers")
    p.supports = p.supports[:2]
    if fest and live_window and offers:
        featured = as_str(offers[0].get("title"))
        p.ask = yes_to(ctx, f"a post for {live_window} featuring {featured}",
                       f"{live_window} mein {featured} par post chahiye toh")
        p.cta = "binary_yes_no"
        return p
    if plan_window and not fest:
        ytd2 = as_num(ctx.aggregate().get("total_unique_ytd"))
        if ytd2 and ytd2 >= 20:
            fact(ctx, "ytd_customers", f"{count(ytd2)} unique customers so far this year.", "merchant.customer_aggregate.total_unique_ytd")
            p.supports = [f"You've already served {count(ytd2)} distinct customers this year."]
            p.support_keys = ["ytd_customers"]
        p.ask = ctx.finish_ask("Want a short message inviting past customers back for a class?" if ctx.slug == "gyms" else
                               "Want a short message inviting past customers back?",
                               "Chahein toh purane customers ko wapas bulane ke liye ek message draft kar doon?", "binary_yes_no")
        p.cta = "binary_yes_no"
        return p
    p.ask = ctx.finish_ask("Want me to sketch a simple festival-window plan around what you already offer?" if offers
                           else "Want me to sketch a simple festival-window plan with one offer you can run?",
                           "Chahein toh festival window ke liye ek simple plan sketch kar doon?", "open_ended")
    return p


def _parse_trends(trends: list) -> list:
    out = []
    for t in trends:
        m = re.match(r"^(.*?)_demand_([+-]?\d+)$", as_str(t))
        if m:
            out.append((m.group(1).replace("_", " "), int(m.group(2))))
    return out


def plan_category_seasonal(ctx: Ctx) -> Plan:
    pl = ctx.payload
    tr = _parse_trends(as_list(pl.get("trends")))
    dig = best_digest(ctx, ("seasonal",))
    if not tr:
        return plan_from_levers(ctx, "category_seasonal.no_trends", note="No parsable trend numbers in the payload; used merchant data.")
    ups = [(n, v) for n, v in tr if v > 0][:3]
    downs = [(n, v) for n, v in tr if v < 0][:1]
    for n, v in tr:
        fact(ctx, f"trend_{n}", f"{n} demand {'+' if v > 0 else '-'}{abs(v)}%.", "trigger.payload.trends")
    trends = [f"{n} up {v}%" for n, v in ups] + [f"{n} down {abs(v)}%" for n, v in downs]
    if not trends:
        return plan_from_levers(ctx, "category_seasonal.no_change", note="The seasonal snapshot does not report a change in demand.")
    season = as_str(pl.get('season')).replace('_', ' ') or 'seasonal'
    fact(ctx, "trend_season", f"Period covered by the trends: {season}.", "trigger.payload.season")
    trend_text = ", ".join(trends[:-1]) + f" and {trends[-1]}" if len(trends) > 1 else trends[0]
    lead = f"{cap(season)} demand data shows {trend_text}."
    p = Plan(angle="category_seasonal", cta="binary_yes_no", lever="specificity + effort externalisation")
    p.lead_key = f"trend_{ups[0][0]}" if ups else ""
    p.lead_numbers = [str(abs(v)) for _, v in ups + downs]
    p.lead = ctx.hello(opener(ctx, ("",), ("Season shift ka signal — ",)) + lead)
    if dig:
        src = as_str(dig.get("source"))
        act = as_str(dig.get("actionable")).rstrip(".")
        fact(ctx, "season_src", f"Source: {src}.", f"category.digest[{dig.get('id')}].source")
        if act:
            fact(ctx, "season_action", act + ".", f"category.digest[{dig.get('id')}].actionable")
            p.supports.append(cap(act.replace(" + ", " and ").replace(" to counter visibility", " to the counter")) +
                              (f" ({src})." if src else "."))
            p.support_keys.append("season_action")
            if src:
                p.protected_claims.append(src)
    p.ask = yes_to(ctx, "a one-page shelf checklist for your staff", "staff ki shelf checklist chahiye toh")
    p.notes.append("Seasonal shift: numbers come straight from the trigger payload; the digest supplies the source and the shelf action.")
    return p


def plan_supply_alert(ctx: Ctx) -> Plan:
    pl = ctx.payload
    item = resolve_trigger_item(ctx)
    mol, mfr = as_str(pl.get("molecule")), as_str(pl.get("manufacturer"))
    if item is None:
        item = best_digest(ctx, ("alert", "compliance"))
        # a guessed digest item may be about a different medicine: using its summary would pair this molecule with that one's facts
        if item and mol and mol.lower() not in " ".join(as_str(item.get(k)) for k in ("title", "summary", "source")).lower():
            item = None
    batches = [as_str(b) for b in (as_list(pl.get("affected_batches")) or as_list(pl.get("batches"))) if as_str(b)]
    src = as_str(item.get("source")) if item else ""
    summ = as_str(item.get("summary")) if item else ""
    if not mol or not batches:
        title = as_str(item.get("title")) if item else ""
        if not title or not src or not re.search(r"\brecall\b", f"{title} {summ}", re.I):
            return bare_plan(ctx, "supply_alert.no_verified_notice")
        fact(ctx, "recall_notice", f"{src} reports {title}.", f"category.digest[{item.get('id')}]")
        p = Plan(angle="supply_alert.check_records", cta="binary_yes_no", lever="specific source + an inventory check",
                 lead_key="recall_notice", evidence="unverifiable", tick_skip="recall_has_no_verified_batches")
        p.lead = ctx.hello(f"{src} lists the notice “{title.rstrip('.')}”.")
        p.supports = ["Check the notice against your stock and dispensing records before contacting customers."]
        p.ask = yes_to(ctx, "a checklist for checking the notice against your records",
                       "notice ko apne records se check karne ki checklist chahiye toh")
        p.notes.append("The source confirms a recall notice. The trigger does not establish the affected batches or the merchant's stock.")
        return p
    fact(ctx, "recall", f"Voluntary recall of {mol or 'a medicine'}" + (f" batches {' and '.join(batches)}" if batches else "") + (f" by {mfr}" if mfr else "") + ".", "trigger.payload")
    if src:
        fact(ctx, "recall_src", f"Source: {src}.", f"category.digest[{item.get('id')}].source")
    if summ:
        fact(ctx, "recall_summary", summ, f"category.digest[{item.get('id')}].summary")
    p = Plan(angle="supply_alert", cta="binary_yes_no", lever="urgency + specificity + effort externalisation", evidence="confirmed")
    p.lead_key = "recall"
    p.lead_numbers = batches
    why = re.search(r"flagged for ([^.;]+)", summ)
    reason = why.group(1).strip() if why else as_str(pl.get("reason")).strip().rstrip(".")
    lead = f"urgent — {src + ': ' if src else ''}voluntary recall of {mol or 'one of your medicines'}" + \
        (f", batches {' and '.join(batches)}" if batches else "") + (f" ({mfr})" if mfr else "") + \
        (f", flagged for {reason}." if reason else ".")
    p.lead = ctx.hello(lead)
    safety = re.search(r"No safety risk[^.]*\.", summ)
    if safety:
        p.supports.append(safety.group(0))
        p.support_keys.append("recall_summary")
    elif summ and not reason:
        p.supports.append(first_sentence(summ, 200))
        p.support_keys.append("recall_summary")
    chronic = as_num(ctx.aggregate().get("chronic_rx_count"))
    if chronic:
        fact(ctx, "chronic", f"{count(chronic)} chronic-Rx customers on record.", "merchant.customer_aggregate.chronic_rx_count")
    prior = any("list" in as_str(h.get("body")).lower() for h in ctx.history if h.get("from") == "merchant")
    affected = f"which of your {count(chronic)} chronic-Rx customers" if chronic else "who"
    honest = (f"I can't tell {affected} got these batches. Check batch numbers in your dispensing records before contacting customers.")
    p.supports.append(honest)
    p.support_keys.append("chronic")
    p.supports = p.supports[:2]
    p.ask = ctx.finish_ask("Want me to draft the WhatsApp note for those customers, with the replacement steps?",
                           "Chahein toh un customers ke liye replacement steps ke saath WhatsApp note draft kar doon?", "binary_yes_no")
    p.notes.append("Safety alert: batch numbers, manufacturer and source come from the trigger/digest. Said plainly that the bot cannot see who was dispensed these batches"
                   + (" (the merchant had asked for that list earlier)." if prior else "."))
    return p


def plan_gbp_unverified(ctx: Ctx) -> Plan:
    pl = ctx.payload
    if g(ctx.merchant, "identity", "verified") is True:
        return Plan(angle="gbp_unverified", evidence="contradicted", no_message="the latest listing is already verified")
    path = as_str(pl.get("verification_path")).replace("_", " ")
    uplift = as_num(pl.get("estimated_uplift_pct"))
    fact(ctx, "unverified", "The Google listing is not verified." + (f" Verification path: {path}." if path else ""), "trigger.payload")
    p = Plan(angle="gbp_unverified", cta="binary_yes_no", lever="loss aversion + specificity + effort externalisation", evidence="confirmed")
    p.lead_key = "unverified"
    p.lead = ctx.hello("your Google listing still isn't verified" + (f", and you can verify it by {path}." if path else "."))
    if uplift:
        fact(ctx, "uplift", f"Estimated uplift from verification: {pct(uplift)}.", "trigger.payload.estimated_uplift_pct")
        comparison = f"Verification could improve visibility by about {pct(uplift)}."
        p.supports.append(comparison)
        p.protected_claims.append(comparison)
        p.support_keys.append("uplift")
        p.lead_numbers = [pct(uplift).rstrip("%")]
    p.ask, _ = ask_for(ctx, "verify_gbp", "binary_yes_no")
    p.notes.append("Verification gap with the payload's own uplift estimate (labelled as an estimate); the bot cannot verify for the merchant, so the ask is a walkthrough.")
    return p


def plan_ipl(ctx: Ctx) -> Plan:
    pl = ctx.payload
    match, venue, iso = as_str(pl.get("match")), as_str(pl.get("venue")), as_str(pl.get("match_time_iso"))
    match_date = parse_dt(iso)
    if not match or not match_date:
        return bare_plan(ctx, "ipl.no_match_details")
    weeknight = match_date.weekday() < 5
    item = None
    for d in digest_items(ctx):
        if re.search(r"\bIPL\b", as_str(d.get("title")) + " " + as_str(d.get("summary"))):
            item = d
            break
    t = time12(iso)
    fact(ctx, "match", f"{match} at {venue}" + (f", {t}" if t else "") + (f" ({dmy(iso)})" if parse_dt(iso) else "") + (f". Weeknight match: {'yes' if weeknight else 'no'}." if weeknight is not None else "."), "trigger.payload")
    p = Plan(angle="ipl_match_today", cta="binary_yes_no", lever="loss aversion (a contrarian call that saves a bad promo) + specificity")
    p.lead_key = "match"
    if parse_dt(iso) and t:
        p.lead_numbers = [t.rstrip("apm").split(":")[0]]
    head = f"tonight's {match}" + (f" at {venue}" if venue else "") + (f" ({t})" if t else "")
    sums = ""
    if item:
        src = as_str(item.get("source"))
        sents = [x for x in re.split(r"(?<=[.!?])\s+", as_str(item.get("summary"))) if x.strip()]
        about_weeknight = [x for x in sents if re.search(r"weeknight", x, re.I)]
        others = [x for x in sents if x not in about_weeknight]
        weekdays = "Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"
        match_day = match_date.strftime("%A")
        same_day = [x for x in others if number_tokens(x)
                    and (not re.search(weekdays, x, re.I) or re.search(match_day, x, re.I))]
        pick = about_weeknight if weeknight else same_day
        sums = pick[0].strip() if pick else ""
        fact(ctx, "ipl_digest", f"{src}: {sums}", f"category.digest[{item.get('id')}].summary")
    if weeknight is False:
        p.lead = ctx.hello(f"{head} isn't a weeknight match, so I'd skip a match-night promo today.")
        if sums:
            p.supports.append(f"{as_str(item.get('source'))}: {sums}")
            p.support_keys.append("ipl_digest")
        limited = [o for o in ctx.active_offers() if offer_days(as_str(o.get("title")))]
        agg = ctx.aggregate()
        d, di = as_num(agg.get("delivery_orders_30d")), as_num(agg.get("dine_in_orders_30d"))
        if limited:
            o = as_str(limited[0].get("title"))
            fact(ctx, "bogo", f"Active offer {o} is limited to {offer_day_text(o)}.", "merchant.offers")
        if d and di:
            fact(ctx, "orders_mix", f"{count(d)} delivery orders vs {count(di)} dine-in orders in the last 30 days.", "merchant.customer_aggregate")
            p.supports.append(f"In the past 30 days you had {count(d)} delivery orders and {count(di)} dine-in orders.")
            p.support_keys.append("orders_mix")
        p.ask = yes_to(ctx, "a WhatsApp status for tonight's deliveries", "aaj raat ki delivery ke liye WhatsApp status chahiye toh")
        p.notes.append("Judgement call: the match is not on a weeknight, the digest shows weak covers on such nights, so the advice is NOT to run a match promo; "
                       "the day-limited offer is deliberately not pushed today, and a delivery-first status is suggested instead.")
    else:
        p.lead = ctx.hello(f"{head} is on a weeknight, which is the slot that works for match-night offers.")
        if sums:
            p.supports.append(f"{as_str(item.get('source'))}: {sums}")
            p.support_keys.append("ipl_digest")
        usable = [o for o in ctx.active_offers() if offer_allowed_on(as_str(o.get("title")), iso) is not False]
        if usable:
            o = as_str(usable[0].get("title"))
            fact(ctx, "live_offer", f"Active offer: {o}.", "merchant.offers")
            p.supports.append(f"Your {o} is live, so lead with it.")
            p.support_keys.append("live_offer")
            q = "Want me to draft the match-night post and a WhatsApp status around it?"
        else:
            sg = next((as_str(e.get("title")) for e in as_list(ctx.category.get("offer_catalog")) if "match" in as_str(e.get("title")).lower()), "")
            if sg:
                fact(ctx, "suggested_offer", f"Suggestion (from the category catalog, not the merchant's offer): {sg}.", "category.offer_catalog", True)
                p.supports.append(f"A {sg} would fit; it is a suggestion, not something you have live.")
            q = "Want me to draft a match-night post for you?"
        p.supports = p.supports[:2]
        p.ask = ctx.finish_ask(q, "Chahein toh match-night ka post draft kar doon?", "binary_yes_no")
        p.notes.append("Weeknight match: promo is justified; only offers whose day limit allows it are pushed.")
    p.supports = p.supports[:2]
    return p


def _round5(x: float) -> int:
    return int(5 * round(x / 5.0))


def extract_proposal(ctx: Ctx) -> str:
    """The concrete proposal Vera made earlier in this thread (sentence with >=2 numbers)."""
    for h in reversed(ctx.history):
        if h.get("from") != "vera":
            continue
        for s in re.split(r"(?<=[.!?])\s+", as_str(h.get("body"))):
            nums = re.findall(r"\d[\d,]*", s)
            if len(nums) >= 2 and "?" not in s:
                s = re.sub(r"^(suggest|try|offer|propose|how about)\s+", "", s.strip(), flags=re.I).rstrip(".")
                return s
    return ""


def plan_planning(ctx: Ctx, topic_override: str = "") -> Plan:
    """Merchant asked 'what would it look like?' -> deliver the draft NOW (no qualifying question)."""
    topic = topic_override or human_label(ctx.payload.get("intent_topic")) or ""
    if not topic:
        return bare_plan(ctx, "active_planning_intent.no_topic")
    prop = extract_proposal(ctx)
    p = Plan(angle="active_planning_intent", cta="binary_confirm_cancel", lever="effort externalisation (the draft is already done)", evidence="confirmed")
    if pending_thread(ctx) and ctx.history:
        last = ctx.history[-1]
        p.intent_key = stable_int(last.get("ts"), last.get("body"))
    lines = [f"{cap(topic)} — {ctx.biz}" + (f", {ctx.locality}" if ctx.locality else "")]
    base = next((o for o in ctx.active_offers() if offer_price(as_str(o.get("title")))), None)
    bulk = re.search(r"bulk|corporate|group|bundle|package|combo", topic, re.I)
    sug_note = ""
    if prop:
        fact(ctx, "proposal", f"Earlier proposal in this thread: {prop}.", "merchant.conversation_history")
        lines.append(prop)
        sug_note = "the structure we sketched earlier"
    elif base and bulk:
        title = as_str(base.get("title"))
        price = offer_price(title)
        unit = re.sub(r"[^A-Za-z]", "", title.split("@")[0].split()[-1]).lower() if "@" in title else "item"
        unit_pl = unit + ("s" if not unit.endswith("s") else "")
        t1, t2 = _round5(price * 0.90), _round5(price * 0.85)
        fact(ctx, "base_offer", f"Active offer: {title}.", "merchant.offers")
        fact(ctx, "tier_note", f"Suggested bulk tiers (our suggestion, not an existing offer): 10+ {unit_pl} at {inr(t1)} (about 10% below {inr(price)}), 25+ {unit_pl} at {inr(t2)} (about 15% below).",
             "arithmetic on merchant.offers", True)
        lines.append(f"10+ {unit_pl}: {inr(t1)} each")
        lines.append(f"25+ {unit_pl}: {inr(t2)} each")
        sug_note = f"suggested prices pegged to your {inr(price)} {unit}"
        p.protected_claims.append("suggested prices")
    elif base:
        fact(ctx, "base_offer", f"Active offer: {as_str(base.get('title'))}.", "merchant.offers")
        lines.append(f"Built around your {as_str(base.get('title'))}")
        sug_note = "built around your live offer"
    pos = [as_dict(t) for t in as_list(ctx.merchant.get("review_themes")) if as_str(as_dict(t).get("sentiment")) == "pos" and (as_num(as_dict(t).get("occurrences_30d")) or 0) >= 3]
    claims = []
    for t in pos[:2]:
        lab = human_label(t.get("theme"))
        if lab in ("small classes",):
            claims.append("Small classes")
        elif lab in ("instructor quality",):
            claims.append("instructors our members rate highly")
        fact(ctx, "draft_theme_" + as_str(t.get("theme")), f"{count(t.get('occurrences_30d'))} reviews in 30 days praise {lab}.", "merchant.review_themes")
    if claims:
        claims.sort(key=lambda c: 0 if c.startswith("Small") else 1)
        joined = " and ".join(c if i == 0 else c[:1].lower() + c[1:] for i, c in enumerate(claims))
        lines.append(joined + ".")
    lines.append("Message us on WhatsApp to book.")
    p.draft = "\n".join(lines)
    ctx.facts.add("draft_lines", p.draft, "built from the facts above", True)
    p.lead_key = "proposal" if prop else "base_offer"
    p.lead = ctx.hello(opener(ctx, ("",), ("ye lijiye — ",)) + f"here's the first draft for your {topic}" + (f" ({sug_note}); edit freely:" if sug_note else "; edit freely:"))
    p.ask = ctx.finish_ask("Happy with it as a starting point?", None, "binary_confirm_cancel").replace("Happy with it as a starting point? Reply CONFIRM to go ahead.",
            "Reply CONFIRM and I'll turn this into a ready-to-send WhatsApp message and Google post.")
    p.notes.append("Merchant asked what it would look like, so the draft is delivered immediately with one CONFIRM ask (no qualifying question). Numbers marked 'suggested' are arithmetic on the merchant's own price.")
    return p


def plan_generic(ctx: Ctx) -> Plan:
    """Unknown trigger kind: never claim an event; use any readable text in the payload, else the merchant's own data."""
    texts = []
    for k in ("headline", "title", "summary", "message", "description", "note", "topic", "event"):
        v = ctx.payload.get(k)
        if isinstance(v, str) and len(v.split()) >= 3 and len(v.strip()) >= 15:      # a bare keyword like "heatwave" is not a sentence
            texts.append((k, v.strip()))
    item = resolve_trigger_item(ctx)
    if item:
        return plan_research_digest(ctx)
    p = plan_from_levers(ctx, f"generic.{ctx.kind}", n_support=1,
                         note=f"Unknown trigger kind '{ctx.kind}': I do not claim an event, I lead with the strongest verifiable merchant number.")
    if texts:
        k, v = texts[0]
        fact(ctx, "payload_text", prettify_dates(v), f"trigger.payload.{k}")
        p.supports.insert(0, cap(prettify_dates(v).rstrip(".")) + ".")
        p.support_keys.insert(0, "payload_text")
        p.supports = p.supports[:2]
        p.notes.append(f"The trigger payload carried a readable line ({k}); included as a support.")
    return p
