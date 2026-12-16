"""Evidence rules: does the trigger agree with the merchant's own numbers?
Which offers really belong to the merchant? May we message this customer, and how?
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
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

    Prefer the current merchant snapshot when the trigger and snapshot cover the same interval.
    Placeholder payload: the merchant's own delta_7d decides what, if anything, happened.
    """
    want = DIRECTION.get(kind, "down")
    pf = perf(merchant)
    metric = as_str(payload.get("metric")).lower() or None
    delta = as_num(payload.get("delta_pct"))
    window = as_str(payload.get("window")) or "7d"
    fields = {"views": "v7", "calls": "c7", "ctr": "ctr7"}
    if metric in (*fields, "leads", "directions") and delta is not None:
        source = "trigger.payload"
        note = ""
        own = pf.get(fields.get(metric)) if window.lower() in ("7d", "7 days", "week", "weekly", "wow") else None
        if own is not None and abs(own - delta) >= 0.01:
            delta, window = own, "7d"
            source = f"merchant.performance.delta_7d.{metric}_pct"
            note = "the current snapshot differs from the trigger for the same metric and window"
        grade = _grade(delta, want)
        return {"grade": grade, "metric": metric, "delta": delta, "window": window, "pf": pf,
                "source": source, "note": note}
    # placeholder or partial payload -> use the merchant's own numbers
    cands = [(m, pf[k]) for m, k in (("views", "v7"), ("calls", "c7")) if pf[k] is not None]
    if not cands:
        return {"grade": "unverifiable", "metric": None, "delta": None, "window": "7d", "pf": pf,
                "source": "merchant.performance.delta_7d", "note": "no delta_7d on the merchant"}
    best = min(cands, key=lambda x: x[1]) if want == "down" else max(cands, key=lambda x: x[1])
    return {"grade": _grade(best[1], want), "metric": best[0], "delta": best[1], "window": "7d", "pf": pf,
            "source": "merchant.performance.delta_7d", "note": ""}


def _grade(delta: float, wanted: str) -> str:
    if delta == 0:
        return "weak"
    if (delta < 0) != (wanted == "down"):
        return "contradicted"
    return "confirmed" if abs(delta) >= BIG else "weak"


# ----------------------------------------------------------------------------
# Offers
# ----------------------------------------------------------------------------


def active_offers(merchant: dict, now: Optional[datetime] = None) -> list:
    return [o for o in as_list(merchant.get("offers")) if isinstance(o, dict) and as_str(o.get("title"))
            and as_str(o.get("status")).lower() == "active" and _offer_in_window(o, now)]


def _offer_in_window(offer: dict, now: Optional[datetime]) -> bool:
    start = next((offer.get(k) for k in ("starts_at", "valid_from", "started") if offer.get(k)), None)
    end = next((offer.get(k) for k in ("expires_at", "ends_at", "valid_until", "ended") if offer.get(k)), None)
    for value, is_start in ((start, True), (end, False)):
        if value is None:
            continue
        parsed = parse_dt(value)
        if parsed is None:
            return False
        if now is None:
            # A validity deadline needs a clock. An explicit end also makes the offer ineligible.
            if not is_start:
                return False
            continue
        if len(value.strip()) == 10:
            outside = now.date() < parsed.date() if is_start else now.date() > parsed.date()
        else:
            comparable = now.replace(tzinfo=now.tzinfo or timezone.utc)
            parsed = parsed.replace(tzinfo=parsed.tzinfo or comparable.tzinfo)
            outside = comparable < parsed if is_start else comparable >= parsed
        if outside:
            return False
    return True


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
    "recall_due": {"dentists", "salons", "gyms"},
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

# A win-back is a promotional offer, so a recorded promotional scope covers it.
_WINBACK = frozenset({"winback_offers", "winback_reminders", "renewal_reminders", "promotional_offers"})
# Kinds that are plain reminders: an explicit reminder_opt_in=True preference covers them even when the scope list is promo-only.
_REMINDER_KINDS = frozenset({"recall_due", "appointment_tomorrow", "chronic_refill_due"})
CONSENT_FOR = {
    "recall_due": frozenset({"recall_reminders", "recall_alerts"}),
    "appointment_tomorrow": frozenset({"appointment_reminders"}),
    "chronic_refill_due": frozenset({"refill_reminders", "refill_alerts"}),
    "customer_lapsed_soft": _WINBACK,
    "customer_lapsed_hard": _WINBACK,
    "wedding_package_followup": frozenset({"bridal_package_followup", "wedding_package_followup"}),
    "trial_followup": frozenset({"program_updates", "kids_program_updates", "trial_followup"}),
}


def consent_mode(customer: dict, kind: str) -> tuple:
    """A recorded topic-specific scope is needed for proactive customer outreach."""
    prefs = as_dict(customer.get("preferences"))
    consent = as_dict(customer.get("consent"))
    if prefs.get("reminder_opt_in") is False or consent.get("opted_out") is True or consent.get("revoked_at"):
        return "none", "customer has withdrawn reminder consent"
    scope = {re.sub(r"[\s-]+", "_", x.strip().lower()) for x in as_list(consent.get("scope")) if isinstance(x, str) and x.strip()}
    if not scope:
        return "none", "customer has no consent on record"
    if scope.intersection(CONSENT_FOR.get(kind, ())):
        return "full", "consent scope covers this reminder"
    if kind in _REMINDER_KINDS and prefs.get("reminder_opt_in") is True:
        return "full", "the customer explicitly opted in to reminders"
    return "none", "customer consent scope does not cover this trigger"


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
