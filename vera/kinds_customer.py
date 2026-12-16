"""Playbooks for customer-facing triggers (send_as = 'merchant_on_behalf').

The bot speaks AS the business. No medical claims, no invented times/medicines/offers.
Language follows the customer's language_pref exactly. 'light' mode (consent is only for promotions)
means: short, non-clinical, no 'due/overdue' language, always an easy opt-out.
"""
from __future__ import annotations

import re
from datetime import timedelta, timezone
from typing import Optional

from .context import Ctx, Plan
from .evidence import catalog_entry, kind_fits
from .kinds_merchant import cap, fact, lower_first
from .normalize import (as_dict, as_list, as_num, as_str, count, dm, dmy, g, honorific_first, human_label,
                        parse_dt, slot_text, units, weekday_name, time12)

LAPSE_KINDS = ("customer_lapsed_soft", "customer_lapsed_hard", "recall_due", "wedding_package_followup", "trial_followup")


def recipient(ctx: Ctx) -> dict:
    """Who receives the WhatsApp, and who is it about."""
    info = ctx.customer_info()
    ctx.facts.allow_name(info["name"], info.get("parent") or "", honorific_first(info["name"]) if info["name"] else "")
    subject = info["name"]
    to = ""
    if info["parent"]:
        to = info["parent"]          # 'Aanya (parent: Sneha)' -> write to Sneha about Aanya
    elif info["via"] == "son":
        to = ""                      # goes to a relative whose name we do not have
        subject = honorific_first(info["name"])
    elif not info["anonymous"]:
        to = info["name"]
    return {"to": to, "subject": subject, "info": info}


def subject_label(ctx: Ctx, r: dict) -> str:
    """'Sharma ji' (Hindi) / 'Mr. Sharma' (English) when a relative receives it."""
    if r["info"]["via"] == "son":
        base = honorific_first(r["info"]["name"])
        return f"{base} ji" if ctx.lang in ("hi", "hinglish") else f"Mr. {base}"
    return r["subject"]


def greeting(ctx: Ctx, r: dict) -> str:
    emoji = {"dentists": " 🦷", "gyms": " 💪"}.get(ctx.slug, "") if getattr(ctx, "cmode", "full") == "full" else ""
    to, biz = r["to"], ctx.biz
    if ctx.lang == "hi":
        g_ = f"Namaste {to}, {biz} se" if to else f"Namaste — {biz} se"
    elif ctx.lang == "regional_mix" and ctx.regional_greeting():
        g_ = f"{ctx.regional_greeting()} {to}, {biz} here" if to else f"{ctx.regional_greeting()} — {biz} here"
    else:
        g_ = f"Hi {to}, {biz} here" if to else f"Hello, {biz} here"
    return g_ + emoji + "."


def optout(ctx: Ctx) -> str:
    return ctx.T("(Reply STOP to opt out.)", "(Band karne ke liye STOP likhein.)", "(Updates band karne ke liye STOP likh dijiye.)")


def customer_offers(ctx: Ctx, kind: str) -> list:
    """Active merchant offers that suit this customer (catalog audience: senior / new_user)."""
    out = []
    cust = ctx.customer or {}
    senior = bool(g(cust, "identity", "senior_citizen"))
    visits = as_num(g(cust, "relationship", "visits_total")) or 0
    for o in ctx.active_offers():
        title = as_str(o.get("title"))
        cat = catalog_entry(title, ctx.category)
        aud = as_str(cat.get("audience")) if cat else ""
        if aud == "senior" and not senior:
            continue
        if aud == "new_user" and kind not in LAPSE_KINDS and visits >= 2 and not (kind == "chronic_refill_due" and "deliver" in title.lower()):
            continue            # a first-visit discount is not for a returning customer; delivery on a refill is for everyone
        out.append((title, cat))
    return out


def finish(ctx: Ctx, p: Plan, lead: str, supports: list, ask: str, cta: str) -> Plan:
    r = getattr(p, "_r", None)
    p.lead = lead
    p.supports = [s for s in supports if s]
    p.ask = ask
    p.cta = cta
    p.mode = getattr(ctx, "cmode", "full")
    if p.mode == "light":
        p.optout = optout(ctx)
    return p


def service_phrase(svc: str) -> str:
    m = re.match(r"^(\d+)_month_(.+)$", as_str(svc))
    if m:
        return f"{m.group(1)}-month {m.group(2).replace('_', ' ')}"
    return as_str(svc).replace("_", " ")


def last_visit(ctx: Ctx) -> str:
    return as_str(g(ctx.customer, "relationship", "last_visit"))


# ----------------------------------------------------------------------------
# generic check-in (used for lapsed customers, placeholders and kind/category mismatches)
# ----------------------------------------------------------------------------


def plan_checkin(ctx: Ctx, why: str = "", adapted: bool = False) -> Plan:
    r = recipient(ctx)
    lv = last_visit(ctx)
    p = Plan(angle="customer_checkin", lever="warmth + a single easy yes", evidence="unverifiable", adapted=adapted)
    p.greeting = greeting(ctx, r)
    has_lv = bool(parse_dt(lv))
    # "it's been a while" only when the trigger itself says the customer lapsed and the record does not say the customer is active
    lapsed = ctx.kind in ("customer_lapsed_soft", "customer_lapsed_hard") and as_str(g(ctx.customer, "state")).lower() != "active"
    if has_lv:
        fact(ctx, "last_visit", f"The customer's last visit was on {dmy(lv)}.", "customer.relationship.last_visit")
    p.lead_key = "last_visit" if has_lv else ""
    visits, first = as_num(g(ctx.customer, "relationship", "visits_total")), as_str(g(ctx.customer, "relationship", "first_visit"))
    # facts from the record only; "it's been a while" only for a lapsed trigger; never a duration, a due date or an interval
    if visits and visits >= 2 and parse_dt(first):
        since_txt = parse_dt(first).strftime("%b %Y")
        fact(ctx, "visit_history", f"The customer has visited {count(visits)} times since {since_txt}.", "customer.relationship.visits_total")
        if has_lv and lapsed:
            fact(ctx, "lapsed", f"The trigger says this customer has lapsed (customer state: {as_str(g(ctx.customer, 'state'))}).", "trigger.kind + customer.state")
            lead = ctx.T(f"it's been a while since your last visit on {dm(lv)}, after {count(visits)} visits with us since {since_txt}.",
                         f"aapki aakhri visit {dm(lv)} ko thi, kaafi time ho gaya — {since_txt} se {count(visits)} baar aa chuke hain.",
                         f"last visit {dm(lv)} ko thi, kaafi time ho gaya — {since_txt} se {count(visits)} baar aa chuke hain.")
        elif has_lv:
            lead = ctx.T(ctx.pick([f"you've visited us {count(visits)} times since {since_txt}, most recently on {dm(lv)}.",
                                   f"that's {count(visits)} visits with us since {since_txt}, the latest on {dm(lv)}."], "ck_lead"),
                         f"aap {since_txt} se {count(visits)} baar aa chuke hain, aakhri baar {dm(lv)} ko.",
                         f"aap {since_txt} se {count(visits)} baar aa chuke hain, last visit {dm(lv)} ko thi.")
        else:
            lead = ctx.T(f"you've visited us {count(visits)} times since {since_txt}.",
                         f"aap {since_txt} se {count(visits)} baar aa chuke hain.", f"aap {since_txt} se {count(visits)} baar aa chuke hain.")
    elif has_lv:
        if lapsed:
            fact(ctx, "lapsed", f"The trigger says this customer has lapsed (customer state: {as_str(g(ctx.customer, 'state'))}).", "trigger.kind + customer.state")
            lead = ctx.T(f"it's been a while since your last visit on {dm(lv)}.", f"aapki aakhri visit {dm(lv)} ko thi, kaafi time ho gaya.",
                         f"last visit {dm(lv)} ko thi, kaafi time ho gaya.")
        else:
            lead = ctx.T(f"your last visit with us was on {dm(lv)}.", f"aapki aakhri visit {dm(lv)} ko thi.", f"aapki last visit {dm(lv)} ko thi.")
    else:
        lead = ctx.T("we'd love to see you again.", "hum aapko dobara dekhna chahenge.", "hum aapko dobara dekhna chahenge.")
    sup = []
    offers = [t for t, cat in customer_offers(ctx, "customer_lapsed_soft") if (as_str(cat.get("audience")) if cat else "all") in ("all", "repeat_user", "")]
    if offers:
        fact(ctx, "live_offer", f"Active offer: {offers[0]}.", "merchant.offers")
        sup.append(ctx.T(f"{offers[0]} is on at the moment.", f"{offers[0]} abhi chal raha hai.", f"{offers[0]} abhi chal raha hai."))
    # one tiny reply instead of a generic YES; nothing in the asks claims a due date, a recall interval or a stock fact
    week = {"dentists": ("If you'd like to book a check-up, reply 1 for this week or 2 for next week and we'll share the open slots.",
                         "Check-up book karna chahein to is hafte ke liye 1 ya agle hafte ke liye 2 likhiye, hum open slots bhej denge.",
                         "Check-up book karna ho to is week ke liye 1 ya next week ke liye 2 likh dijiye, hum open slots bhej denge."),
            "salons": ("If you'd like a refresh, reply 1 for this week or 2 for next week and we'll share the open slots.",
                       "Aana chahein to is hafte ke liye 1 ya agle hafte ke liye 2 likhiye, hum open slots bhej denge.",
                       "Aana chahein to is week ke liye 1 ya next week ke liye 2 likh dijiye, hum open slots bhej denge."),
            "gyms": ("We'd love to see you back — reply 1 for this week or 2 for next week and we'll send the class timings.",
                     "Hum aapko wapas dekhna chahte hain — is hafte ke liye 1 ya agle hafte ke liye 2 likhiye, hum class timings bhej denge.",
                     "Hum aapko wapas dekhna chahenge — is week ke liye 1 ya next week ke liye 2 likh dijiye, hum class timings bhej denge.")}
    other = {"restaurants": ("Reply YES and we'll send you our menu and what's on right now.",
                             "YES likhiye, hum menu aur abhi kya chal raha hai bhej denge.",
                             "YES likh dijiye, hum menu aur abhi kya chal raha hai bhej denge.")}
    cta = "binary_yes_no"
    if ctx.slug in week:
        en, hi, mix = week[ctx.slug]
        if offers and ctx.slug == "gyms":
            en = "Reply 1 to come in this week or 2 for next week and we'll send the class timings."
            hi = "Is hafte aane ke liye 1 ya agle hafte ke liye 2 likhiye, hum class timings bhej denge."
            mix = "Is week aane ke liye 1 ya next week ke liye 2 likh dijiye, hum class timings bhej denge."
        cta, p.options, p.option_kind = "multi_choice_slot", ["this week", "next week"], "week"
        alt_en = {"dentists": "For a routine check-up, reply 1 for this week or 2 for next week and we'll send the open slots.",
                  "salons": "Whenever you fancy a refresh, reply 1 for this week or 2 for next week and we'll send the open slots."}.get(ctx.slug)
        if alt_en and ctx.lang not in ("hi", "hinglish") and not offers:
            en = ctx.pick([en, alt_en], "ck_invite")
    elif ctx.slug == "pharmacies":
        en = "Tell us the medicine name or send a photo of the strip, and we'll check it for you."
        hi = "Jo medicine chahiye, uska naam batayiye ya strip ki photo bhej dijiye, hum check kar denge."
        mix = "Jo medicine chahiye, uska naam bata dijiye ya strip ki photo bhej dijiye, hum check kar lenge."
        cta = "open_ended"
        if visits and visits >= 2 and parse_dt(first):
            since_txt = parse_dt(first).strftime("%b %Y")
            if has_lv:
                lead = ctx.T(f"thank you for choosing us — {count(visits)} visits since {since_txt}, the latest on {dm(lv)}.",
                             f"{since_txt} se {count(visits)} baar aane ke liye shukriya — aakhri baar {dm(lv)} ko.",
                             f"{since_txt} se {count(visits)} baar aane ke liye shukriya — last visit {dm(lv)} ko thi.")
            else:
                lead = ctx.T(f"thank you for choosing us — {count(visits)} visits since {since_txt}.",
                             f"{since_txt} se {count(visits)} baar aane ke liye shukriya.",
                             f"{since_txt} se {count(visits)} baar aane ke liye shukriya.")
            p.lead_key = "visit_history"
    else:
        en, hi, mix = other.get(ctx.slug, ("Reply YES and we'll share what's available.", "YES likhiye, hum details bhej denge.", "YES likh dijiye, hum details bhej denge."))
    ask = ctx.T(en, hi, mix)
    if adapted:
        p.tick_skip = None            # set by the caller when the mismatch makes a live send pointless (see plan_refill)
    p.notes.append(why or "Customer check-in: the only fact asserted is the last visit date from the record; no duration, state or service is claimed.")
    if getattr(ctx, "cmode", "full") == "light":
        p.notes.append("Consent is for promotional offers only, so the message is light and non-clinical, with an opt-out line.")
    return finish(ctx, p, lead, sup, ask, cta)


# ----------------------------------------------------------------------------
# recall
# ----------------------------------------------------------------------------


def _slot_pref_line(ctx: Ctx, slots: list) -> str:
    pref = as_str(g(ctx.customer, "preferences", "preferred_slots")).lower()
    if "weekday" not in pref or "evening" not in pref:
        return ""
    for s in slots:
        d = parse_dt(as_dict(s).get("iso"))
        if not d or d.weekday() > 4 or d.hour < 17:
            return ""
    return ctx.T("both slots are weekday evenings, as you prefer", "dono slots weekday evening ke hain, jaisa aapko pasand hai",
                 "dono slots weekday evening ke hain, jaisa aapko pasand hai")


def slot_ask(ctx: Ctx, slots: list) -> tuple:
    texts = []
    for slot in slots:
        when = parse_dt(as_str(as_dict(slot).get("iso")))
        now = ctx._now
        if when and now and when.replace(tzinfo=when.tzinfo or timezone.utc) <= now.replace(tzinfo=now.tzinfo or timezone.utc):
            continue
        label = slot_text(slot) if when or not now else ""
        if label and label not in texts:
            texts.append(label)
    if len(texts) >= 2:
        a, b = texts[0], texts[1]
        for i, t in enumerate(texts[:2], 1):
            fact(ctx, f"slot_{i}", f"Open slot {i}: {t}.", "trigger.payload.available_slots")
        return ctx.T(f"Reply 1 for {a} or 2 for {b}.", f"1 likhiye {a} ke liye ya 2 {b} ke liye.",
                     f"Reply 1 for {a} ya 2 for {b}."), "multi_choice_slot", texts[:2]
    if len(texts) == 1:
        fact(ctx, "slot_1", f"Open slot: {texts[0]}.", "trigger.payload")
        return ctx.T(f"Shall we hold {texts[0]} for you? Reply YES.", f"{texts[0]} ke liye slot hold kar dein? YES likhiye.",
                     f"{texts[0]} ke liye slot hold kar dein? Reply YES."), "binary_yes_no", texts
    return ctx.T("Reply with a day and time that suits you and we'll confirm.", "Apne liye suitable din aur time bata dijiye, hum confirm kar denge.",
                 "Apna suitable din aur time bata dijiye, hum confirm kar denge."), "open_ended", []


def plan_recall(ctx: Ctx) -> Plan:
    if not kind_fits("recall_due", ctx.slug):
        return plan_checkin(ctx, f"recall_due fired for a {ctx.slug[:-1] if ctx.slug.endswith('s') else ctx.slug} merchant, where a recall is not a thing; "
                                 "sent a light check-in instead (no clinical or recall language).", adapted=True)
    pl = ctx.payload
    r = recipient(ctx)
    svc = service_phrase(pl.get("service_due"))
    last, due = as_str(pl.get("last_service_date")) or last_visit(ctx), as_str(pl.get("due_date"))
    slots = as_list(pl.get("available_slots"))
    if not svc and not slots and not parse_dt(due):          # a recall with nothing in it: say only what the record says, with the 1/2 week reply
        return plan_checkin(ctx, "recall_due with a placeholder payload: no service, due date or slots were given, so only the visit record is used and no interval is claimed.")
    p = Plan(angle="recall_due", lever="specificity + effort externalisation (slots ready)", evidence="confirmed")
    p.greeting = greeting(ctx, r)
    if svc:
        fact(ctx, "service", f"The recall is for a {svc}.", "trigger.payload.service_due")
    if parse_dt(last):
        fact(ctx, "last_service", f"Last service date: {dmy(last)}.", "trigger.payload.last_service_date")
    if parse_dt(due):
        fact(ctx, "due", f"Due date: {dmy(due)}.", "trigger.payload.due_date")
    p.lead_key = "due" if parse_dt(due) else "last_service"
    p.lead_numbers = [str(parse_dt(due).day)] if parse_dt(due) else []
    light = getattr(ctx, "cmode", "full") == "light"
    if light:
        lead = ctx.T(f"your last visit with us was on {dm(last)}." if parse_dt(last) else "we'd love to see you again.",
                     f"aapki aakhri visit {dm(last)} ko thi." if parse_dt(last) else "hum aapko dobara dekhna chahenge.",
                     f"aapki last visit {dm(last)} ko thi." if parse_dt(last) else "hum aapko dobara dekhna chahenge.")
    elif svc and parse_dt(due):
        lead = ctx.T(f"it's time for your {svc} — you last came on {dm(last)} and it's due on {dm(due)}." if parse_dt(last) else f"it's time for your {svc}, due on {dm(due)}.",
                     f"aapki {svc} ka samay ho gaya hai — last visit {dm(last)} ko thi, due date {dm(due)} hai." if parse_dt(last) else f"aapki {svc} {dm(due)} ko due hai.",
                     f"aapki {svc} ka time ho gaya hai — last visit {dm(last)} ko thi, due date {dm(due)} hai." if parse_dt(last) else f"aapki {svc} {dm(due)} ko due hai.")
    else:
        lead = ctx.T(f"it's time for your {svc or 'check-in'}.", f"aapki {svc or 'check-in'} ka samay ho gaya hai.", f"aapki {svc or 'check-in'} ka time ho gaya hai.")
    sup = []
    toks = set(re.findall(r"[a-z]{4,}", svc.lower()))
    match = [t for t, cat in customer_offers(ctx, "recall_due") if toks & set(re.findall(r"[a-z]{4,}", t.lower()))]
    pref = _slot_pref_line(ctx, slots)
    if match:
        fact(ctx, "live_offer", f"Active offer: {match[0]}.", "merchant.offers")
        sent = ctx.T(f"{match[0]} is on right now", f"{match[0]} abhi chal raha hai", f"{match[0]} abhi chal raha hai")
        sup.append(sent + (ctx.T(f", and {pref}.", f", aur {pref}.", f", aur {pref}.") if pref else "."))
    elif pref:
        sup.append(cap(pref) + ".")
    ask, cta, texts = slot_ask(ctx, slots)
    p.slots = list(texts)
    p.notes.append("Recall with the payload's real dates and slots; the offer shown is the merchant's own active offer for that service."
                   + (" Weekday names were dropped from slot labels because they disagree with the ISO dates." if any(
                       slot_text(s) != as_str(as_dict(s).get("label")) for s in slots if as_str(as_dict(s).get("label"))) else ""))
    if light:
        p.notes.append("Consent is promotional-only, so recall wording is softened and an opt-out line is added.")
    return finish(ctx, p, lead, sup, ask, cta)


# ----------------------------------------------------------------------------
# appointment tomorrow
# ----------------------------------------------------------------------------


def plan_appointment(ctx: Ctx) -> Plan:
    pl = ctx.payload
    r = recipient(ctx)
    iso = as_str(pl.get("appointment_iso") or pl.get("appointment_time") or pl.get("time") or pl.get("slot_iso"))
    svc = as_str(pl.get("service") or pl.get("service_name"))
    booking = parse_dt(iso)
    if not booking:
        # The trigger kind itself says the booking is tomorrow, but the payload has no date or time, so say only that.
        p = Plan(angle="appointment_tomorrow", lever="single binary commitment", evidence="weak")
        p.greeting = greeting(ctx, r)
        fact(ctx, "appt_tomorrow", "The customer has an appointment tomorrow.", "trigger.kind")
        p.lead_key = "appt_tomorrow"
        noun = {"restaurants": "table booking", "gyms": "booking"}.get(ctx.slug, "appointment")
        poss_hi = "aapka appointment" if noun == "appointment" else f"aapki {noun}"
        lead = ctx.T(f"this is a reminder that your {noun} with us is tomorrow.",
                     f"yaad dilana tha ki kal {poss_hi} hai.",
                     f"yaad dilana tha ki kal {poss_hi} hai.")
        ask = ctx.T("Reply 1 to confirm, or 2 if you need a different time.",
                    "Confirm karne ke liye 1 likhiye, ya time badalna ho to 2 likhiye.",
                    "Confirm karne ke liye 1 likh dijiye, ya time badalna ho to 2 likh dijiye.")
        p.options, p.option_kind = ["confirm", "reschedule"], "appt"
        p.notes.append("The payload has no appointment date or time, so the reminder says only that it is tomorrow, as the trigger kind states.")
        return finish(ctx, p, lead, [], ask, "binary_confirm_cancel")
    if ctx._now:
        local_now = ctx._now.astimezone(booking.tzinfo) if booking.tzinfo else ctx._now
        if booking.date() != local_now.date() + timedelta(days=1):
            return Plan(angle="appointment_tomorrow", evidence="contradicted", no_message="appointment is not tomorrow")
    t = time12(iso)
    p = Plan(angle="appointment_tomorrow", lever="single binary commitment", evidence="confirmed")
    p.greeting = greeting(ctx, r)
    when = f" at {t}" if t else ""
    what = f" for {svc}" if svc else ""
    if t:
        fact(ctx, "appt_time", f"The appointment is at {t}.", "trigger.payload")
        p.lead_numbers = [t.rstrip("apm").split(":")[0]]
    fact(ctx, "appt_date", f"The appointment is on {dmy(iso)}.", "trigger.payload.appointment_iso")
    if svc:
        fact(ctx, "appt_service", f"The appointment is for {svc}.", "trigger.payload")
    p.lead_key = "appt_date"
    place = {"dentists": "clinic", "salons": "salon", "gyms": "gym", "pharmacies": "pharmacy", "restaurants": "restaurant"}.get(ctx.slug, "")
    loc = ctx.locality
    where_en = f" at our {loc} {place}" if (loc and place) else ""
    where_hi = f" {loc} {place} mein" if (loc and place) else ""
    if loc:
        fact(ctx, "appt_place", f"The business is in {loc}.", "merchant.identity.locality")
    noun = {"restaurants": "table booking", "gyms": "booking"}.get(ctx.slug, "appointment")      # the word this category uses
    poss_hi = "aapka appointment" if noun == "appointment" else f"aapki {noun}"
    lead = ctx.T(f"your {noun} is on {dm(iso)}{when}{what}{where_en}.",
                 f"{dm(iso)} ko{where_hi} {poss_hi} hai{when}{what}.",
                 f"{dm(iso)} ko{where_hi} {poss_hi} hai{when}{what}.")
    ask = ctx.T("Reply 1 to confirm, or 2 if you need a different time.",
                "Confirm karne ke liye 1 likhiye, ya time badalna ho to 2 likhiye.",
                "Confirm karne ke liye 1 likh dijiye, ya time badalna ho to 2 likh dijiye.")
    p.options, p.option_kind = ["confirm", "reschedule"], "appt"
    p.notes.append("Appointment date and time come from the booking. Reply 1 to confirm or 2 to request a change.")
    return finish(ctx, p, lead, [], ask, "binary_confirm_cancel")


# ----------------------------------------------------------------------------
# chronic refill
# ----------------------------------------------------------------------------


def _join(ctx: Ctx, items: list) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    word = ctx.T("and", "aur", "aur")
    return ", ".join(items[:-1]) + f" {word} " + items[-1]


def plan_refill(ctx: Ctx) -> Plan:
    if not kind_fits("chronic_refill_due", ctx.slug):
        p = plan_checkin(ctx, f"chronic_refill_due fired for a {ctx.slug.rstrip('s')} merchant: no medicines or refill cycle exist there, so a "
                              "neutral follow-up is composed (offline) and no medicine is mentioned; a live /v1/tick skips it.", adapted=True)
        p.tick_skip = "medicine_trigger_on_non_pharmacy"
        return p
    pl = ctx.payload
    r = recipient(ctx)
    mols = [as_str(m) for m in as_list(pl.get("molecule_list")) if as_str(m)]
    runs, last = as_str(pl.get("stock_runs_out_iso")), as_str(pl.get("last_refill"))
    if not mols:
        return Plan(angle="chronic_refill_due", evidence="unverifiable", no_message="refill details are missing")
    sub = subject_label(ctx, r)
    p = Plan(angle="chronic_refill_due", lever="specificity + effort externalisation + respect (family-addressed)", evidence="confirmed")
    p.greeting = greeting(ctx, r)
    ml = _join(ctx, mols)
    fact(ctx, "refill", f"The monthly medicines ({', '.join(mols)}) run out on {dmy(runs)}." if parse_dt(runs) else f"Refill due for {', '.join(mols)}.", "trigger.payload")
    if parse_dt(last):
        fact(ctx, "last_refill", f"Last refill: {dmy(last)}.", "trigger.payload.last_refill")
    p.lead_key = "refill"
    p.lead_numbers = [str(parse_dt(runs).day)] if parse_dt(runs) else []
    lastp = ctx.T(f" (last refill {dm(last)})", f" (last refill {dm(last)})", f" (last refill {dm(last)})") if parse_dt(last) else ""
    if parse_dt(runs):
        lead = ctx.T(f"{sub}'s {ml} will run out on {dm(runs)}{lastp}.", f"{sub} ki {ml} {dm(runs)} ko khatam ho rahi hain{lastp}.",
                     f"{sub} ki {ml} {dm(runs)} ko khatam ho rahi hain{lastp}.")
    else:
        lead = ctx.T(f"{sub}'s {ml} refill is due.", f"{sub} ki {ml} ka refill due hai.", f"{sub} ki {ml} ka refill due hai.")
    sup = []
    offs = customer_offers(ctx, "chronic_refill_due")
    senior = [t for t, c in offs if c and as_str(c.get("audience")) == "senior"]
    deliv = [t for t, c in offs if "deliver" in t.lower()]
    named = (senior + deliv)[:2]
    if named:
        for i, t in enumerate(named):
            fact(ctx, f"live_offer_{i}", f"Active offer: {t}.", "merchant.offers")
        both = _join(ctx, named)
        addr = bool(pl.get("delivery_address_saved"))
        sup.append(ctx.T(f"We currently have {both}" + (", and delivery would go to the saved address." if addr else "."),
                         f"Hamare paas abhi {both} chal raha hai" + (", aur delivery saved address pe hogi." if addr else "."),
                         f"Hamare paas abhi {both} chal raha hai" + (", aur delivery saved address pe hogi." if addr else ".")))
    ask = ctx.T("If the dose has changed, tell us first; otherwise reply CONFIRM and we'll arrange the refill.",
                "Agar dose mein koi badlav hua ho to pehle bata dijiye; warna refill ke liye CONFIRM likh dijiye.",
                "Agar dose mein koi badlav hua ho to pehle bata dijiye; warna refill ke liye CONFIRM likh dijiye.")
    p.notes.append("Refill reminder addressed to the family contact; medicines, dates and offers are from the payload and the merchant's active offers; no price total is stated because none is in the data.")
    return finish(ctx, p, lead, sup, ask, "binary_confirm_cancel")


# ----------------------------------------------------------------------------
# lapsed customers
# ----------------------------------------------------------------------------


def plan_lapsed(ctx: Ctx) -> Plan:
    pl = ctx.payload
    days = as_num(pl.get("days_since_last_visit"))
    if as_str(g(ctx.customer, "state")).lower() == "active":
        return Plan(angle=ctx.kind, evidence="contradicted", no_message="the latest customer record is active")
    if days is None:
        return plan_checkin(ctx, f"{ctx.kind} with a placeholder payload: asserting how long ago or why would be a guess, so only the last visit date from the record is used.")
    r = recipient(ctx)
    p = Plan(angle=ctx.kind, lever="warmth (no shame) + single easy yes", evidence="confirmed")
    p.greeting = greeting(ctx, r)
    weeks = int(round(days / 7))
    fact(ctx, "days_since", f"{units(days, 'day')} since the last visit.", "trigger.payload.days_since_last_visit")
    fact(ctx, "weeks", f"{count(days)} days is about {weeks} weeks ({count(days)} / 7).", "arithmetic", True)
    when_en = f"about {weeks} weeks" if weeks >= 2 else units(days, "day")
    when_hi = f"lagbhag {weeks} hafte" if weeks >= 2 else f"{count(days)} din"
    p.lead_key = "days_since"
    p.lead_numbers = [str(weeks)] if weeks >= 2 else [count(days)]
    lead = ctx.T(f"it's been {when_en} since your last visit.",
                 f"aapko aaye {when_hi} ho gaye.",
                 f"aapki last visit ko {when_hi} ho gaye.")
    sup = []
    offs = customer_offers(ctx, ctx.kind)
    if offs:
        t = offs[0][0]
        fact(ctx, "live_offer", f"Active offer: {t}.", "merchant.offers")
        sup.append(ctx.T(f"Our {t} offer is on, if you'd like to ease back in.", f"Hamara {t} offer abhi chal raha hai, wapas shuru karna ho to.",
                         f"Hamara {t} offer abhi on hai, wapas shuru karna ho to."))
    if "weekday" in as_str(g(ctx.customer, "preferences", "preferred_slots")) and "evening" in as_str(g(ctx.customer, "preferences", "preferred_slots")):
        fact(ctx, "preferred_time", "The customer prefers weekday evenings.", "customer.preferences.preferred_slots")
        ask = ctx.T("Reply YES if you'd like to see weekday evening times.", "Weekday shaam ke times chahiye to YES likhiye.",
                     "Weekday evening times chahiye to YES likh dijiye.")
    else:
        ask = ctx.T("Reply YES if you'd like to see available times.", "Available times chahiye to YES likhiye.", "Times chahiye to YES likh dijiye.")
    p.notes.append("Use the real time since the last visit and the merchant's active offer. Ask if the customer wants times that fit their recorded preference.")
    return finish(ctx, p, lead, sup[:2], ask, "binary_yes_no")


# ----------------------------------------------------------------------------
# trial follow-up and bridal follow-up
# ----------------------------------------------------------------------------


def plan_trial_followup(ctx: Ctx) -> Plan:
    if not kind_fits("trial_followup", ctx.slug):
        return plan_checkin(ctx, f"trial_followup fired for a {ctx.slug.rstrip('s')} merchant, where there is no trial; sent a light check-in instead.", adapted=True)
    pl = ctx.payload
    r = recipient(ctx)
    trial = as_str(pl.get("trial_date"))
    opts = as_list(pl.get("next_session_options"))
    child = r["info"]["name"] if r["info"]["parent"] else ""
    who = child or ctx.T("you", "aap", "aap")
    p = Plan(angle="trial_followup", lever="specificity + single binary commitment", evidence="confirmed" if parse_dt(trial) else "unverifiable")
    p.greeting = greeting(ctx, r)
    svc = ""
    for s in as_list(g(ctx.customer, "relationship", "services_received")):
        if "trial" in as_str(s):
            svc = as_str(s).replace("_", " ")
    when = f" on {dm(trial)}" if parse_dt(trial) else ""
    if parse_dt(trial):
        fact(ctx, "trial", f"The trial was on {dmy(trial)}.", "trigger.payload.trial_date")
    p.lead_key = "trial" if parse_dt(trial) else ""
    p.lead_numbers = [str(parse_dt(trial).day)] if parse_dt(trial) else []
    thing = svc or "trial"
    if child:
        lead = ctx.T(f"{child} did the {thing}{when} — hope it went well.", f"{child} ne {thing}{when} kiya — umeed hai achha laga.", f"{child} ne {thing}{when} kiya — hope it went well.")
    else:
        lead = ctx.T(f"thanks for coming for the {thing}{when} — hope it went well.", f"{thing}{when} ke liye aane ka shukriya — umeed hai achha laga.", f"{thing}{when} ke liye aane ka shukriya — hope it went well.")
    ask, cta, texts = slot_ask(ctx, opts)
    if len(texts) == 1:
        ask = ctx.T(f"Shall we keep a spot for {child or 'you'} on {texts[0]}? Reply YES.",
                    f"{texts[0]} ke liye {child or 'aapke'} liye spot rakh dein? YES likhiye.",
                    f"{texts[0]} ke liye {child or 'aapke'} liye spot rakh dein? Reply YES.")
    p.slots = list(texts)
    p.notes.append("Trial follow-up addressed to the parent about the child; the next session is the payload's own (weekday dropped when it disagreed with the ISO date).")
    return finish(ctx, p, lead, [], ask, cta)


def plan_wedding(ctx: Ctx) -> Plan:
    if not kind_fits("wedding_package_followup", ctx.slug):
        return plan_checkin(ctx, f"wedding_package_followup fired for a {ctx.slug.rstrip('s')} merchant; sent a light check-in instead.", adapted=True)
    pl = ctx.payload
    r = recipient(ctx)
    wd, days, trial = as_str(pl.get("wedding_date")), as_num(pl.get("days_to_wedding")), as_str(pl.get("trial_completed"))
    nxt = human_label(pl.get("next_step_window_open"))
    if not nxt:
        date = wd if parse_dt(wd) else as_str(g(ctx.customer, "preferences", "wedding_date"))
        wedding = parse_dt(date)
        if not wedding or (ctx.ref_date and wedding.date() < ctx.ref_date.date()):
            return Plan(angle="wedding_package_followup", evidence="unverifiable", no_message="no upcoming wedding date on record")
        p = Plan(angle="wedding_package_followup", evidence="confirmed", lead_key="wedding", lead_numbers=[str(wedding.day)],
                 lever="specific event + one optional next step")
        p.greeting = greeting(ctx, r)
        source = "trigger.payload.wedding_date" if date == wd else "customer.preferences.wedding_date"
        fact(ctx, "wedding", f"The wedding is on {dmy(date)}.", source)
        lead = ctx.T(f"your wedding date is {dm(date)}.", f"aapki shaadi {dm(date)} ko hai.", f"aapki shaadi {dm(date)} ko hai.")
        ask = ctx.T("Reply YES if you'd like to discuss bridal appointment times.",
                    "Bridal appointment ke times poochne ke liye YES likhiye.",
                    "Bridal appointment times chahiye toh YES likhiye.")
        p.notes.append("The recorded wedding date supports an optional appointment discussion.")
        return finish(ctx, p, lead, [], ask, "binary_yes_no")
    p = Plan(angle="wedding_package_followup", lever="specificity (days to the wedding) + effort externalisation", evidence="confirmed")
    p.greeting = f"Hi {r['to']}, {ctx.owner or ctx.biz} from {ctx.biz} here." if r["to"] and ctx.owner and ctx.lang == "en" else greeting(ctx, r)
    if parse_dt(wd):
        fact(ctx, "wedding", f"The wedding is on {dmy(wd)}.", "trigger.payload.wedding_date")
    if days is not None:
        fact(ctx, "days_to_wedding", f"{units(days, 'day')} to the wedding.", "trigger.payload.days_to_wedding")
    if parse_dt(trial):
        fact(ctx, "trial_done", f"The bridal trial was completed on {dmy(trial)}.", "trigger.payload.trial_completed")
    if nxt:
        fact(ctx, "next_step", f"The next step now open: {nxt}.", "trigger.payload.next_step_window_open")
    p.lead_key = "days_to_wedding" if days is not None else "wedding"
    p.lead_numbers = ([count(days)] if days is not None else []) + ([str(parse_dt(wd).day)] if parse_dt(wd) else [])
    ds = f"{units(days, 'day')} to go until your wedding" + (f" on {dm(wd)}" if parse_dt(wd) else "") if days is not None else "your wedding is getting closer"
    lead = ctx.T(f"{ds} — a good window to start the {nxt or 'skin-prep programme'}" + (f", building on your bridal trial on {dm(trial)}." if parse_dt(trial) else "."),
                 f"shaadi mein {count(days)} din bache hain" + (f" ({dm(wd)})" if parse_dt(wd) else "") + f" — {nxt or 'skin-prep programme'} shuru karne ka sahi time" + (f", {dm(trial)} ke bridal trial ke baad." if parse_dt(trial) else "."),
                 f"shaadi mein {count(days)} din bache hain" + (f" ({dm(wd)})" if parse_dt(wd) else "") + f" — {nxt or 'skin-prep programme'} shuru karne ka sahi time" + (f", {dm(trial)} ke bridal trial ke baad." if parse_dt(trial) else "."))
    pref = as_str(g(ctx.customer, "preferences", "preferred_slots")).replace("_", " ")
    ask_slot = f" {pref.title()}" if pref in ("saturday", "sunday") else ""
    ask = ctx.T(f"Shall we pencil in a{ask_slot} slot for your first session? Reply YES." if not ask_slot else f"Shall we pencil in a {pref.title()} slot for your first session? Reply YES.",
                f"Pehle session ke liye{ask_slot} slot pencil kar dein? YES likhiye.",
                f"Pehle session ke liye{ask_slot} slot pencil kar dein? Reply YES.")
    p.notes.append("Bridal follow-up: days to the wedding and the trial date come from the payload; the programme is named without a price because none is in the data; the day preference is the customer's own.")
    return finish(ctx, p, lead, [], ask, "binary_yes_no")
