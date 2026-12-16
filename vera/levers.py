"""Verifiable 'reasons to talk' built only from the merchant's own numbers, the category peer averages,
the digest and the catalog. This is what fills the gap when a trigger payload is a placeholder.

Each lever = one lead sentence (follows the greeting, so it starts lowercase), an optional
stand-alone support sentence, the facts behind them (with source paths) and a suggested ask.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .context import Ctx
from .evidence import catalog_entry, offer_price, perf, text_has_foreign_city, trend_applies
from .normalize import (as_dict, as_list, as_num, as_str, count, g, human_label, inr, parse_dt, pct, pct1, units)

_STOP = set("the a an and or of for to in on at with your you our is are was were be this that these those from by as it its "
            "into per all any more most new now over than then about after before while which who what when how not".split())


@dataclass
class Lever:
    key: str
    strength: int
    lead: str
    support: str = ""
    facts: list = field(default_factory=list)   # (key, text, source)
    ask_key: str = "offer_post"
    why: str = ""
    lead_numbers: list = field(default_factory=list)
    suggest: str = ""   # catalog offer proposed (labelled as a suggestion, never as the merchant's offer)
    subject: str = ""   # a verified service, search topic or review theme


# ----------------------------------------------------------------------------
# Digest selection
# ----------------------------------------------------------------------------


def _tokens(text: str) -> set:
    return {w for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in _STOP}


def merchant_profile_tokens(ctx: Ctx) -> set:
    bits = [ctx.biz] + ctx.signals()
    for offer in ctx.active_offers():
        bits.append(as_str(offer.get("title")))
    for t in as_list(ctx.merchant.get("review_themes")):
        t = as_dict(t)
        bits += [as_str(t.get("theme")), as_str(t.get("common_quote"))]
    bits += list(ctx.aggregate().keys())
    return _tokens(" ".join(b.replace("_", " ") for b in bits))


def digest_items(ctx: Ctx) -> list:
    return [d for d in as_list(ctx.category.get("digest")) if isinstance(d, dict)]


def find_digest_item(ctx: Ctx, item_id: Optional[str]) -> Optional[dict]:
    if not item_id:
        return None
    for d in digest_items(ctx):
        if d.get("id") == item_id:
            return d
    return None


_MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def beat_months(month_range: str) -> set:
    """'Oct-Dec' -> {10, 11, 12}; 'Nov-Feb' wraps the year; 'Jan' -> {1}; 'Feb 14' -> {2}. Unparseable -> every month."""
    names = [_MONTHS[w[:3]] for w in re.findall(r"[A-Za-z]{3,}", month_range.lower()) if w[:3] in _MONTHS]
    if not names:
        return set(range(1, 13))
    if len(names) == 1:
        return {names[0]}
    a, b = names[0], names[1]
    return set(range(a, b + 1)) if a <= b else set(range(a, 13)) | set(range(1, b + 1))


def resolve_trigger_item(ctx: Ctx) -> Optional[dict]:
    """top_item_id | alert_id | digest_item_id (look up) | inline top_item."""
    p = ctx.payload
    for k in ("top_item_id", "alert_id", "digest_item_id", "item_id"):
        it = find_digest_item(ctx, as_str(p.get(k)))
        if it:
            return it
    inline = p.get("top_item") or p.get("item")
    if isinstance(inline, dict):
        updated = find_digest_item(ctx, as_str(inline.get("id")))
        if updated or as_str(inline.get("title")):
            return updated or inline
    return None


def best_digest(ctx: Ctx, prefer_kinds: tuple = ()) -> Optional[dict]:
    prof = merchant_profile_tokens(ctx)
    best, best_s = None, -99.0
    for i, d in enumerate(digest_items(ctx)):
        text = " ".join(as_str(d.get(k)) for k in ("title", "summary", "actionable", "patient_segment"))
        s = 2.0 * len(_tokens(text.replace("_", " ")) & prof)
        kind = as_str(d.get("kind"))
        if not as_str(d.get("title")) or (prefer_kinds and kind not in prefer_kinds):
            continue
        if kind in prefer_kinds:
            s += 6 - prefer_kinds.index(kind)
        date = parse_dt(as_str(d.get("published_at") or d.get("date")))
        if date and ctx.ref_date:
            age = (ctx.ref_date.date() - date.date()).days
            if kind == "cde" and age > 0:
                continue
            if 0 <= age <= 14:
                s += 3
        if text_has_foreign_city(text + " " + as_str(d.get("source")), ctx.merchant):
            s -= 4
        if kind in ("alert", "compliance") and not prefer_kinds:
            s -= 1  # do not nag with compliance when nothing asked for it
        s -= i * 0.01  # stable tie-break
        if s > best_s:
            best, best_s = d, s
    return best


def first_sentence(text: str, limit: int = 170) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    m = re.match(r"^(.+?[.!?])(\s|$)", t)
    s = m.group(1) if m else t
    return s if len(s) <= limit else s[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "."


# ----------------------------------------------------------------------------
# Offer suggestions (always labelled as suggestions, never as the merchant's offer)
# ----------------------------------------------------------------------------


def suggest_offer(ctx: Ctx, exclude_percent: bool = True, theme: str = "") -> Optional[dict]:
    """A catalog offer to PROPOSE (never the merchant's own). A real match with this merchant (its name, offers, review
    themes) or with the gap being discussed (`theme`) beats the generic type score, so a pizza place is not offered a thali."""
    existing = {as_str(as_dict(o).get("title")).lower() for o in as_list(ctx.merchant.get("offers"))}
    prof = merchant_profile_tokens(ctx)
    requested = _tokens(theme)
    cands = []
    for i, e in enumerate(as_list(ctx.category.get("offer_catalog"))):
        e = as_dict(e)
        title = as_str(e.get("title"))
        if not title or title.lower() in existing:
            continue
        if as_str(e.get("audience")) not in ("new_user", "all", ""):
            continue
        typ = as_str(e.get("type"))
        if exclude_percent and typ == "percentage_discount" and not theme:
            continue
        s = {"service_at_price": 3, "free_service": 2, "free_trial": 2, "bogo": 2, "free_addon": 1}.get(typ, 0)
        overlap = len(_tokens(title) & prof)
        topical = len(_tokens(title) & requested)
        if requested and not topical:
            continue
        if not (requested or overlap):
            continue
        s += 2 * overlap + 20 * topical
        cands.append((s, overlap, -i, e))
    if not cands:
        return None
    cands.sort(key=lambda x: (x[0], x[2]), reverse=True)
    return cands[0][3]


# ----------------------------------------------------------------------------
# Levers
# ----------------------------------------------------------------------------


def compute_levers(ctx: Ctx, include_plan: bool = False, *, performance: dict | None = None,
                   benchmarks: dict | None = None) -> list:
    pf = performance if performance is not None else perf(ctx.merchant)
    noun = ctx.noun
    L: list = []
    P = "merchant.performance."

    lookup = benchmarks.get if benchmarks is not None else ctx.peer
    calls_peer, views_peer, ctr_peer = lookup("avg_calls_30d"), lookup("avg_views_30d"), lookup("avg_ctr")
    if pf["window"] not in (None, 30):
        calls_peer = views_peer = ctr_peer = None
    v7, c7 = pf["v7"], pf["c7"]

    # 1. views up, calls down  (people look but do not call)
    if v7 is not None and c7 is not None and v7 >= 0.08 and c7 <= -0.10:
        L.append(Lever(
            "views_up_calls_down", 9,
            f"views are up {pct(v7)} this week but calls are down {pct(c7)} — people are looking and not calling.",
            facts=[("views_7d", f"Views are up {pct(v7)} in the last 7 days.", P + "delta_7d.views_pct"),
                   ("calls_7d", f"Calls are down {pct(c7)} in the last 7 days.", P + "delta_7d.calls_pct")],
            ask_key="conversion_post", why="views rise while calls fall",
            lead_numbers=[pct(v7).rstrip('%'), pct(c7).rstrip('%')]))
    # 2. calls down / views down
    elif c7 is not None and c7 <= -0.10:
        L.append(Lever("calls_down", 8, f"calls fell {pct(c7)} this week.",
                       facts=[("calls_7d", f"Calls are down {pct(c7)} in the last 7 days.", P + "delta_7d.calls_pct")],
                       ask_key="offer_post", why="calls down week on week", lead_numbers=[pct(c7).rstrip('%')]))
    elif v7 is not None and v7 <= -0.10:
        L.append(Lever("views_down", 7, f"views dropped {pct(v7)} this week.",
                       facts=[("views_7d", f"Views are down {pct(v7)} in the last 7 days.", P + "delta_7d.views_pct")],
                       ask_key="offer_post", why="views down week on week", lead_numbers=[pct(v7).rstrip('%')]))

    # 3. peer gaps (30-day totals vs category averages)
    if pf["calls"] is not None and calls_peer and pf["calls"] <= 0.75 * calls_peer:
        L.append(Lever(
            "calls_gap", 7,
            f"you got {units(pf['calls'], 'call')} in the last 30 days against a {noun} average of {count(calls_peer)}.",
            support=f"Over 30 days you got {units(pf['calls'], 'call')}, against a {noun} average of {count(calls_peer)}.",
            facts=[("calls_30d", f"Calls in the last 30 days: {count(pf['calls'])}.", P + "calls"),
                   ("calls_peer", f"Peer average calls in 30 days for a {noun}: {count(calls_peer)}.", "category.peer_stats.avg_calls_30d")],
            ask_key="offer_post", why="calls well below peer average",
            lead_numbers=[count(pf["calls"]), count(calls_peer)]))
    if (pf["views"] is not None and views_peer and pf["views"] <= 0.6 * views_peer
            and pf["ctr"] is not None and ctr_peer and pf["ctr"] >= 1.15 * ctr_peer):
        sug_r = suggest_offer(ctx)
        L.append(Lever(
            "reach_gap", 9.2,
            f"your click rate is {pct1(pf['ctr'])} against a {noun} average of {pct1(ctr_peer)}, but your listing got only {units(pf['views'], 'view')} "
            f"in 30 days against an average of {count(views_peer)} — people who find you click, so reach is the gap.",
            facts=[("ctr", f"Click rate (CTR) over 30 days: {pct1(pf['ctr'])}.", P + "ctr"),
                   ("ctr_peer", f"Peer average CTR for a {noun}: {pct1(ctr_peer)}.", "category.peer_stats.avg_ctr"),
                   ("views_30d", f"Views in the last 30 days: {count(pf['views'])}.", P + "views"),
                   ("views_peer", f"Peer average views in 30 days for a {noun}: {count(views_peer)}.", "category.peer_stats.avg_views_30d")],
            ask_key="offer_post", why="strong click rate but very low reach", suggest=as_str(sug_r.get("title")) if sug_r else "",
            lead_numbers=[pct1(pf["ctr"]).rstrip('%'), pct1(ctr_peer).rstrip('%'), count(pf["views"]), count(views_peer)]))
    if pf["views"] is not None and views_peer and pf["views"] <= 0.6 * views_peer:
        L.append(Lever(
            "views_gap", 6,
            f"your listing got {units(pf['views'], 'view')} in the last 30 days against a {noun} average of {count(views_peer)}.",
            facts=[("views_30d", f"Views in the last 30 days: {count(pf['views'])}.", P + "views"),
                   ("views_peer", f"Peer average views in 30 days for a {noun}: {count(views_peer)}.", "category.peer_stats.avg_views_30d")],
            ask_key="post_draft", why="views well below peer average",
            lead_numbers=[count(pf["views"]), count(views_peer)]))
    if pf["ctr"] is not None and ctr_peer and pf["ctr"] <= 0.9 * ctr_peer:
        L.append(Lever(
            "ctr_gap", 6,
            f"your listing's click rate is {pct1(pf['ctr'])} against a {noun} average of {pct1(ctr_peer)}.",
            facts=[("ctr", f"Click rate (CTR) over 30 days: {pct1(pf['ctr'])}.", P + "ctr"),
                   ("ctr_peer", f"Peer average CTR for a {noun}: {pct1(ctr_peer)}.", "category.peer_stats.avg_ctr")],
            ask_key="post_draft", why="CTR below peer average", lead_numbers=[pct1(pf["ctr"]).rstrip('%'), pct1(ctr_peer).rstrip('%')]))

    # 4. no active offer (with a catalog suggestion)
    if isinstance(ctx.merchant.get("offers"), list) and not ctx.active_offers():
        s = suggest_offer(ctx)
        sug = as_str(s.get("title")) if s else ""
        L.append(Lever(
            "no_active_offer", 6, "you have no active offer on your profile right now.",
            facts=[("no_offer", "The merchant has no active offer right now.", "merchant.offers")]
                  + ([("suggested_offer", f"Suggestion (from the category catalog, not the merchant's offer): {sug}.", "category.offer_catalog", True)] if sug else []),
            ask_key="offer_post", why="no active offer", suggest=sug))

    # 5. stale posts
    for sg in ctx.signals():
        m = re.match(r"^stale_posts:(\d+)d$", sg)
        if m:
            L.append(Lever("stale_posts", 5, f"your last Google post was {m.group(1)} days ago.",
                           facts=[("stale_posts", f"Last Google post was {m.group(1)} days ago.", "merchant.signals")],
                           ask_key="post_draft", why="stale Google posts", lead_numbers=[m.group(1)]))
            break
        if sg == "no_recent_post":
            L.append(Lever("no_recent_post", 4, "you haven't posted on Google recently.",
                           facts=[("no_post", "No recent Google post.", "merchant.signals")],
                           ask_key="post_draft", why="no recent post"))
            break

    # 6. unverified listing
    if g(ctx.merchant, "identity", "verified") is False:
        L.append(Lever("unverified", 6, "your Google listing isn't verified yet.",
                       facts=[("unverified", "The Google listing is not verified.", "merchant.identity.verified")],
                       ask_key="verify_gbp", why="unverified listing"))

    # 7. lapsed customers
    agg = ctx.aggregate()
    for k, v in agg.items():
        m = re.match(r"^lapsed_(\d+)d_plus$", k)
        n = as_num(v)
        if m and n:
            L.append(Lever(
                "lapsed_customers", 7,
                f"{count(n)} {ctx.cust_noun} haven't been back in {m.group(1)}+ days.",
                facts=[(f"lapsed_{m.group(1)}", f"{count(n)} {ctx.cust_noun} have not returned in {m.group(1)}+ days.",
                        f"merchant.customer_aggregate.{k}")],
                ask_key="winback_note", why="large lapsed base",
                lead_numbers=[count(n)]))
            break

    # 8. retention vs peer
    for key, pk in (("retention_6mo_pct", "retention_6mo_pct"), ("retention_3mo_pct", "retention_3mo_pct")):
        mine, theirs = as_num(agg.get(key)), ctx.peer(pk)
        if mine is not None and theirs and mine < theirs - 0.03:
            months = key.split("_")[1].replace("mo", "")
            L.append(Lever(
                "retention_gap", 6,
                f"{months}-month retention is {pct(mine)} against a {noun} average of {pct(theirs)}.",
                facts=[(key, f"{months}-month retention is {pct(mine)}.", f"merchant.customer_aggregate.{key}"),
                       (key + "_peer", f"Peer average {months}-month retention: {pct(theirs)}.", f"category.peer_stats.{pk}")],
                ask_key="winback_note", why="retention below peers", lead_numbers=[months, pct(mine).rstrip('%'), pct(theirs).rstrip('%')]))
            break
    churn, churn_peer = as_num(agg.get("monthly_churn_pct")), ctx.peer("monthly_churn_pct")
    if churn is not None and churn_peer and churn > churn_peer + 0.01:
        L.append(Lever("churn_above_peer", 6, f"monthly churn is {pct(churn)} against a {noun} average of {pct(churn_peer)}.",
                       facts=[("churn", f"Monthly churn is {pct(churn)}.", "merchant.customer_aggregate.monthly_churn_pct"),
                              ("churn_peer", f"Peer average monthly churn: {pct(churn_peer)}.", "category.peer_stats.monthly_churn_pct")],
                       ask_key="retention_plan", why="churn above peers", lead_numbers=[pct(churn).rstrip('%'), pct(churn_peer).rstrip('%')]))

    # 9. review themes
    themes = [as_dict(t) for t in as_list(ctx.merchant.get("review_themes"))]
    neg = sorted([t for t in themes if as_str(t.get("sentiment")) == "neg" and (as_num(t.get("occurrences_30d")) or 0) >= 2],
                 key=lambda t: -(as_num(t.get("occurrences_30d")) or 0))
    if neg:
        t = neg[0]
        n, lab = count(t.get("occurrences_30d")), human_label(t.get("theme"))
        q = as_str(t.get("common_quote"))
        L.append(Lever("neg_theme", 6, f"{n} reviews in the last 30 days mention {lab}" + (f" (\"{q}\")." if q else "."),
                       facts=[("neg_theme", f"{n} reviews in 30 days mention {lab}." + (f" Common quote: \"{q}\"." if q else ""), "merchant.review_themes")],
                       ask_key="review_reply", why="negative review theme", lead_numbers=[n]))
    pos = sorted([t for t in themes if as_str(t.get("sentiment")) == "pos" and (as_num(t.get("occurrences_30d")) or 0) >= 3],
                 key=lambda t: -(as_num(t.get("occurrences_30d")) or 0))
    if pos:
        t = pos[0]
        n, lab = count(t.get("occurrences_30d")), human_label(t.get("theme"))
        q = as_str(t.get("common_quote"))
        L.append(Lever("pos_theme", 4, f"{n} reviews this month praise {lab}" + (f" (\"{q}\")." if q else "."),
                       facts=[("pos_theme", f"{n} reviews in 30 days praise {lab}." + (f" Common quote: \"{q}\"." if q else ""), "merchant.review_themes")],
                       ask_key="post_draft", why="positive review theme", lead_numbers=[n]))

    # 10. delivery gap + trend
    if any(s == "delivery_not_set_up" for s in ctx.signals()):
        for tr in as_list(ctx.category.get("trend_signals")):
            tr = as_dict(tr)
            q = as_str(tr.get("query"))
            d = as_num(tr.get("delta_yoy"))
            if "deliver" in q.lower() and d is not None and d >= .15 and trend_applies(q, ctx.merchant):
                L.append(Lever(
                    "delivery_gap", 8,
                    f"'{q}' searches are up {pct(d)} year on year, and your listing has no delivery set up.",
                    facts=[("delivery_trend", f"Searches for '{q}' are up {pct(d)} year on year.", "category.trend_signals"),
                           ("delivery_missing", "Delivery is not set up on the listing.", "merchant.signals")],
                    ask_key="delivery_setup", why="delivery demand rising, not set up", lead_numbers=[pct(d).rstrip('%')]))
                break

    # 11. category trend that fits this merchant (city-safe)
    prof = merchant_profile_tokens(ctx)
    best_tr, best_s = None, -1.0
    for tr in as_list(ctx.category.get("trend_signals")):
        tr = as_dict(tr)
        q, d = as_str(tr.get("query")), as_num(tr.get("delta_yoy"))
        if not q or d is None or d < 0.15 or not trend_applies(q, ctx.merchant):
            continue
        s = d + 0.3 * len(_tokens(q) & prof)
        if s > best_s:
            best_tr, best_s = tr, s
    if best_tr:
        q, d = as_str(best_tr.get("query")), as_num(best_tr.get("delta_yoy"))
        L.append(Lever("trend", 5, f"'{q}' searches are up {pct(d)} year on year.",
                       facts=[("trend", f"Searches for '{q}' are up {pct(d)} year on year.", "category.trend_signals")],
                       ask_key="trend_post", why="rising search trend", lead_numbers=[pct(d).rstrip('%')],
                       subject=re.sub(r"\s+near me$", "", q, flags=re.I)))

    if include_plan and as_str(g(ctx.merchant, "subscription", "status")).lower() == "expired":
        d = as_num(g(ctx.merchant, "subscription", "days_since_expiry"))
        txt = f"your plan lapsed {units(d, 'day')} ago." if d else "your plan has lapsed."
        L.append(Lever("plan_lapsed", 7, txt,
                       facts=[("plan_lapsed", (f"The subscription expired {units(d, 'day')} ago." if d else "The subscription has expired."), "merchant.subscription")],
                       ask_key="renewal", why="subscription expired", lead_numbers=[count(d)] if d else []))
    L.sort(key=lambda l: (-l.strength, l.key))
    return L


def strengths(ctx: Ctx) -> list:
    """What this merchant is genuinely good at (for competitor / reassurance messages)."""
    pf = perf(ctx.merchant)
    noun = ctx.noun
    out = []
    themes = [as_dict(t) for t in as_list(ctx.merchant.get("review_themes"))]
    for t in sorted([t for t in themes if as_str(t.get("sentiment")) == "pos"], key=lambda t: -(as_num(t.get("occurrences_30d")) or 0)):
        n = as_num(t.get("occurrences_30d")) or 0
        if n >= 3:
            q = as_str(t.get("common_quote"))
            lab = human_label(t.get("theme"))
            out.append((10 + n / 100, "pos_theme",
                        f"{units(n, 'review')} in the past 30 days praise {lab}" + (f" (\"{q}\")" if q else ""),
                        ("strength_theme", f"{units(n, 'review')} in 30 days praise {lab}." + (f" Quote: \"{q}\"." if q else ""), "merchant.review_themes"),
                        [count(n)]))
    for label, mine, theirs, key, src in (
        ("views", pf["views"], ctx.peer("avg_views_30d"), "views", "avg_views_30d"),
        ("calls", pf["calls"], ctx.peer("avg_calls_30d"), "calls", "avg_calls_30d"),
    ):
        if pf["window"] in (None, 30) and mine and theirs and mine >= 1.2 * theirs:
            out.append((8, f"{label}_above", f"{count(mine)} {label} in 30 days against a {noun} average of {count(theirs)}",
                        (f"strength_{label}", f"{count(mine)} {label} in 30 days vs a peer average of {count(theirs)}.", f"merchant.performance.{key} vs category.peer_stats.{src}"),
                        [count(mine), count(theirs)]))
    if pf["window"] in (None, 30) and pf["ctr"] and ctx.peer("avg_ctr") and pf["ctr"] >= 1.15 * ctx.peer("avg_ctr"):
        out.append((7, "ctr_above", f"a click rate of {pct1(pf['ctr'])} against a {noun} average of {pct1(ctx.peer('avg_ctr'))}",
                    ("strength_ctr", f"CTR {pct1(pf['ctr'])} vs peer average {pct1(ctx.peer('avg_ctr'))}.", "merchant.performance.ctr vs category.peer_stats.avg_ctr"),
                    [pct1(pf["ctr"]).rstrip('%'), pct1(ctx.peer("avg_ctr")).rstrip('%')]))
    agg = ctx.aggregate()
    t2p, t2p_peer = as_num(agg.get("trial_to_paid_pct")), ctx.peer("trial_to_paid_pct")
    if t2p and t2p_peer and t2p >= t2p_peer + 0.05:
        out.append((9, "trial_to_paid", f"a trial-to-paid conversion of {pct(t2p)} against a {noun} average of {pct(t2p_peer)}",
                    ("strength_t2p", f"Trial-to-paid conversion {pct(t2p)} vs peer average {pct(t2p_peer)}.", "merchant.customer_aggregate.trial_to_paid_pct"),
                    [pct(t2p).rstrip('%'), pct(t2p_peer).rstrip('%')]))
    for key in ("retention_6mo_pct", "retention_3mo_pct"):
        mine, theirs = as_num(agg.get(key)), ctx.peer(key)
        if mine and theirs and mine >= theirs + 0.03:
            months = key.split("_")[1].replace("mo", "")
            out.append((7, "retention_above", f"{months}-month retention of {pct(mine)} against a {noun} average of {pct(theirs)}",
                        ("strength_retention", f"{months}-month retention {pct(mine)} vs peer average {pct(theirs)}.", f"merchant.customer_aggregate.{key}"),
                        [months, pct(mine).rstrip('%'), pct(theirs).rstrip('%')]))
    act = ctx.active_offers()
    if act:
        out.append((4, "offers", f"your active offer ({as_str(act[0].get('title'))})",
                    ("strength_offer", f"Active offer: {as_str(act[0].get('title'))}.", "merchant.offers"), []))
    out.sort(key=lambda x: -x[0])
    return out


def pending_thread(ctx: Ctx) -> Optional[dict]:
    """The merchant's last message is still unanswered by us: they replied to Vera (interested / asked something) and
    nothing from Vera followed. Returns {'proposal', 'merchant_said', 'vera_said'} or None. Auto-replies never count."""
    hist = [as_dict(h) for h in as_list(ctx.merchant.get("conversation_history"))]
    if not hist:
        return None
    last = hist[-1]
    if as_str(last.get("from")) != "merchant":
        return None
    said = as_str(last.get("body")).strip()
    eng = as_str(last.get("engagement")).lower()
    if not said or "auto" in eng or "no_reply" in eng or "not_interested" in eng or "stop" in eng:
        return None
    if not ("?" in said or "intent" in eng or re.search(r"\b(yes|haan|ha|ok|okay|sure|go ahead|kar do|chalega)\b", said, re.I)):
        return None
    vera = next((as_str(h.get("body")) for h in reversed(hist[:-1]) if as_str(h.get("from")) == "vera"), "")
    prop = ""
    m = re.search(r"(?:want me to|shall i|should i|can i)\s+(.{6,120}?)\?", vera, re.I)
    if m:
        prop = m.group(1).strip()
    return {"proposal": prop, "merchant_said": said[:160], "vera_said": vera[:200]}
