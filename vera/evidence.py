"""Evidence rules: does the trigger agree with the merchant's own numbers?
Which offers really belong to the merchant? May we message this customer, and how?
"""
from __future__ import annotations

import re
from typing import Optional

from .normalize import (WEEKDAYS, as_dict, as_list, as_num, as_str, g, informative_payload, parse_dt,
                        weekday_name)

# ----------------------------------------------------------------------------
# Performance vs trigger direction
# ----------------------------------------------------------------------------

DIRECTION = {"perf_dip": "down", "seasonal_perf_dip": "down", "perf_spike": "up"}
BIG = 0.10  # a move smaller than 10% is not a dip / spike


def perf(merchant: dict) -> dict:
    p = as_dict(merchant.get("performance"))
    d7 = as_dict(p.get("delta_7d"))
    return {
        "views": as_num(p.get("views")), "calls": as_num(p.get("calls")), "ctr": as_num(p.get("ctr")),
        "directions": as_num(p.get("directions")), "leads": as_num(p.get("leads")),
        "v7": as_num(d7.get("views_pct")), "c7": as_num(d7.get("calls_pct")), "ctr7": as_num(d7.get("ctr_pct")),
        "window": as_num(p.get("window_days")),
    }


def grade_perf(kind: str, merchant: dict, payload: dict) -> dict:
    """grade in {confirmed, weak, contradicted, unverifiable}.

    Real payload (metric + delta_pct): trust it, but cross-check with delta_7d.
    Placeholder payload: the merchant's own delta_7d decides what, if anything, happened.
    """
    want = DIRECTION.get(kind, "down")
    pf = perf(merchant)
    metric = as_str(payload.get("metric")).lower() or None
    delta = as_num(payload.get("delta_pct"))
    window = as_str(payload.get("window")) or "7d"
    if metric and delta is not None:
        own = pf.get({"views": "v7", "calls": "c7", "ctr": "ctr7"}.get(metric, ""), None) if metric in ("views", "calls", "ctr") else None
        right_way = (delta < 0) == (want == "down")
        grade = "confirmed" if right_way and abs(delta) >= BIG else ("weak" if right_way else "contradicted")
        note = ""
        if own is not None and (own < 0) != (delta < 0) and abs(own) >= 0.05:
            grade = "weak"
            note = "payload and merchant delta_7d disagree"
        return {"grade": grade, "metric": metric, "delta": delta, "window": window, "pf": pf,
                "source": "trigger.payload", "note": note}
    # placeholder or partial payload -> use the merchant's own numbers
    cands = [(m, pf[k]) for m, k in (("views", "v7"), ("calls", "c7")) if pf[k] is not None]
    if not cands:
        return {"grade": "unverifiable", "metric": None, "delta": None, "window": "7d", "pf": pf,
                "source": "merchant.performance.delta_7d", "note": "no delta_7d on the merchant"}
    best = min(cands, key=lambda x: x[1]) if want == "down" else max(cands, key=lambda x: x[1])
    right_way = (best[1] < 0) if want == "down" else (best[1] > 0)
    grade = "confirmed" if right_way and abs(best[1]) >= BIG else ("weak" if right_way else "contradicted")
    return {"grade": grade, "metric": best[0], "delta": best[1], "window": "7d", "pf": pf,
            "source": "merchant.performance.delta_7d", "note": ""}


# ----------------------------------------------------------------------------
# Offers
# ----------------------------------------------------------------------------


def active_offers(merchant: dict) -> list:
    out = []
    for o in as_list(merchant.get("offers")):
        if isinstance(o, dict) and as_str(o.get("status")).lower() == "active" and as_str(o.get("title")):
            out.append(o)
    return out


def _norm_title(t: str) -> str:
    return re.sub(r"\s+", " ", t.strip().lower())


def catalog_entry(title: str, category: dict) -> Optional[dict]:
    for e in as_list(category.get("offer_catalog")):
        if isinstance(e, dict) and _norm_title(as_str(e.get("title"))) == _norm_title(title):
            return e
    return None


def offer_price(title: str) -> Optional[int]:
    m = re.search(r"₹\s*([\d,]+)", title)
    return int(m.group(1).replace(",", "")) if m else None


_DAY_IDX = {d.lower(): i for i, d in enumerate(WEEKDAYS)}


def offer_days(title: str) -> Optional[set]:
    """'(Tue-Thu)' -> {1,2,3}. None means no day limit."""
    m = re.search(r"\(\s*(mon|tue|wed|thu|fri|sat|sun)[a-z]*\s*(?:-|–|to)\s*(mon|tue|wed|thu|fri|sat|sun)[a-z]*\s*\)", title, re.I)
    if not m:
        return None
    a, b = _DAY_IDX[m.group(1).lower()], _DAY_IDX[m.group(2).lower()]
    out, i = {a}, a
    while i != b:
        i = (i + 1) % 7
        out.add(i)
    return out


def offer_allowed_on(title: str, iso: Optional[str]) -> Optional[bool]:
    """True/False if we can tell, None if no day limit or no date."""
    days = offer_days(title)
    if days is None:
        return None
    d = parse_dt(iso)
    if d is None:
        return None
    return d.weekday() in days


def offer_day_text(title: str) -> str:
    m = re.search(r"\((\s*(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\s*(?:-|–|to)\s*(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\s*)\)", title, re.I)
    return m.group(1).strip().replace("–", "-") if m else ""


# ----------------------------------------------------------------------------
# Kind <-> category sanity (12 of the 100 generated triggers are mismatched)
# ----------------------------------------------------------------------------

KIND_FITS = {
    "chronic_refill_due": {"pharmacies"},
    "recall_due": {"dentists", "salons"},
    "trial_followup": {"gyms", "salons"},
    "wedding_package_followup": {"salons"},
}


def kind_fits(kind: str, cat_slug: str) -> bool:
    fits = KIND_FITS.get(kind)
    if fits is None or not cat_slug:
        return True
    if cat_slug not in {"dentists", "salons", "gyms", "restaurants", "pharmacies"}:
        return True  # a category we have never seen: do not second-guess
    return cat_slug in fits


# ----------------------------------------------------------------------------
# Customer consent
# ----------------------------------------------------------------------------

CONSENT_FOR = {
    "recall_due": ("recall", "appointment"),
    "appointment_tomorrow": ("appointment",),
    "chronic_refill_due": ("refill", "recall", "delivery"),
    "customer_lapsed_soft": ("winback", "recall", "renewal", "program"),
    "customer_lapsed_hard": ("winback", "recall", "renewal", "program"),
    "wedding_package_followup": ("bridal", "appointment"),
    "trial_followup": ("program", "trial", "kids"),
}


def consent_mode(customer: dict, kind: str) -> tuple:
    """('full' | 'light' | 'none', reason).

    none  : opted out, or consent scope empty
    full  : the scope covers this kind of message
    light : consent exists but only for promotions / something else -> short, non-clinical, easy opt-out
    """
    prefs = as_dict(customer.get("preferences"))
    if prefs.get("reminder_opt_in") is False:
        return "none", "customer has reminder_opt_in = false"
    scope = [as_str(x).lower() for x in as_list(g(customer, "consent", "scope")) if as_str(x)]
    if not scope:
        return "none", "customer has no consent on record"
    wanted = CONSENT_FOR.get(kind)
    if wanted and any(any(w in s for w in wanted) for s in scope):
        return "full", "consent scope covers this reminder"
    if any("promo" in s for s in scope):
        return "light", "consent is for promotional offers only -> light, non-clinical message with opt-out"
    return "light", "consent scope does not name this reminder -> light message with opt-out"


# ----------------------------------------------------------------------------
# Trend queries tied to a city
# ----------------------------------------------------------------------------

CITY_NAMES = ["delhi", "mumbai", "bangalore", "bengaluru", "hyderabad", "chennai", "pune", "kolkata", "chandigarh",
              "jaipur", "lucknow", "ahmedabad", "gurgaon", "gurugram", "noida", "surat", "indore", "bhopal", "kochi",
              "patna", "nagpur", "thane", "mohali", "panchkula"]


def trend_applies(query: str, merchant: dict) -> bool:
    """'clear aligners delhi' only applies to a Delhi merchant."""
    q = query.lower()
    city = as_str(g(merchant, "identity", "city")).lower()
    named = [c for c in CITY_NAMES if re.search(rf"\b{c}\b", q)]
    if not named:
        return True
    return any(city == c or (c in ("bangalore", "bengaluru") and city in ("bangalore", "bengaluru")) for c in named)


def text_has_foreign_city(text: str, merchant: dict) -> bool:
    t = text.lower()
    city = as_str(g(merchant, "identity", "city")).lower()
    for c in CITY_NAMES:
        if re.search(rf"\b{c}\b", t) and c != city and not (c in ("bangalore", "bengaluru") and city in ("bangalore", "bengaluru")):
            return True
    return False


def real_payload(payload: dict) -> dict:
    return informative_payload(payload)
