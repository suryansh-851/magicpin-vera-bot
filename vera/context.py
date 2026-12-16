"""Ctx = everything resolved once (category, merchant, trigger, customer) + tiny helpers.
Plan = what the decision engine decided to say (before any wording).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta, timezone
from typing import Optional

from .evidence import active_offers
from .facts import FactSheet
from .normalize import (REGIONAL_GREETING, as_dict, as_list, as_num, as_str, customer_parts, g, is_placeholder, parse_dt,
                        merchant_lang_mode, norm_lang_pref, peer, salutation, stable_int, taboo_words,
                        trigger_customer_id, trigger_merchant_id)

PEER_NOUN = {"dentists": "solo practice", "salons": "salon", "restaurants": "restaurant",
             "gyms": "gym", "pharmacies": "pharmacy"}
CUSTOMER_NOUN = {"dentists": "patients", "salons": "customers", "restaurants": "customers",
                 "gyms": "members", "pharmacies": "customers"}


@dataclass
class Plan:
    angle: str = ""                 # e.g. "perf_dip.confirmed" (used by tests + rationale)
    cta: str = "open_ended"         # open_ended | binary_yes_no | binary_confirm_cancel | multi_choice_slot | none
    lever: str = ""                 # persuasion lever(s), plain words
    greeting: str = ""              # customer-facing opener ("Hi Priya, X clinic here")
    lead: str = ""                  # first sentence (merchant-facing: already includes the salutation)
    supports: list = field(default_factory=list)
    draft: str = ""                 # inline draft block (planning intents, intent replies)
    ask: str = ""                   # last sentence = the one CTA
    optout: str = ""                # light-mode opt-out tail
    evidence: str = "n/a"           # confirmed | weak | contradicted | unverifiable | n/a
    notes: list = field(default_factory=list)  # decision notes -> rationale
    lead_key: str = ""
    support_keys: list = field(default_factory=list)
    lead_numbers: list = field(default_factory=list)  # numbers the body must contain
    protected_claims: list = field(default_factory=list)  # wording whose comparison, timing or terms must stay intact
    action_subject: str = ""                           # topic promised in the ask, retained for the reply
    action_channel: str = ""                           # how the customer is invited to follow up in the draft
    intent_key: Optional[int] = None                   # same accepted conversation request across trigger kinds
    tick_skip: Optional[str] = None   # skip in /tick, offline compose still answers
    no_message: Optional[str] = None  # cannot send at all (no consent, no customer ...)
    mode: str = "normal"              # normal | light
    adapted: bool = False
    slots: list = field(default_factory=list)   # slot texts offered ("Wed, 5 Nov, 6pm") so a reply "1"/"2" can be matched
    options: list = field(default_factory=list)  # non-slot choices behind "Reply 1 / 2": ["confirm", "reschedule"] or ["this week", "next week"]
    option_kind: str = ""                        # "appt" | "week"


class Ctx:
    @property
    def ref_date(self):
        """Best guess of 'today' for season logic: the tick's clock, else the trigger's own date minus days_until,
        else the newest timestamp in the merchant's conversation history, else None (then no sentence may say 'now')."""
        if self._now is not None:
            return self._now
        d, days = parse_dt(as_str(self.payload.get("date"))), as_num(self.payload.get("days_until"))
        if d is not None and days is not None:
            try:
                return d - timedelta(days=int(days))
            except OverflowError:
                pass
        hist = [parse_dt(as_str(as_dict(h).get("ts"))) for h in as_list(self.merchant.get("conversation_history"))]
        hist = [h for h in hist if h is not None]
        return max(hist, key=lambda stamp: stamp.replace(tzinfo=stamp.tzinfo or timezone.utc), default=None)

    def __init__(self, category: dict, merchant: dict, trigger: dict, customer: Optional[dict] = None, now=None) -> None:
        self._now = now
        self.category = as_dict(category)
        self.merchant = as_dict(merchant)
        self.trigger = as_dict(trigger)
        self.customer = as_dict(customer) if customer else None
        self.kind = as_str(self.trigger.get("kind")) or "unknown"
        self.payload = as_dict(self.trigger.get("payload"))
        self.placeholder = is_placeholder(self.payload)
        self.slug = as_str(self.merchant.get("category_slug")) or as_str(self.category.get("slug"))
        self.mid = trigger_merchant_id(self.trigger) or as_str(self.merchant.get("merchant_id"))
        self.tid = as_str(self.trigger.get("id"))
        self.cid = (as_str(self.customer.get("customer_id")) if self.customer else "") or trigger_customer_id(self.trigger) or ""
        self.scope = as_str(self.trigger.get("scope")) or ("customer" if self.cid else "merchant")
        ident = as_dict(self.merchant.get("identity"))
        self.biz = as_str(ident.get("name")) or "the business"
        self.city = as_str(ident.get("city"))
        self.locality = as_str(ident.get("locality"))
        self.sal = salutation(self.merchant, self.slug)
        self.owner = as_str(ident.get("owner_first_name"))
        self.taboo = taboo_words(self.category)
        self.tone = as_str(g(self.category, "voice", "tone"))
        self.noun = PEER_NOUN.get(self.slug, "business")
        self.cust_noun = CUSTOMER_NOUN.get(self.slug, "customers")
        self.facts = FactSheet()
        self.facts.allow_name(self.biz, self.owner, self.sal, self.city, self.locality)
        self.seed = stable_int(self.mid, self.tid, self.cid, self.kind)
        # language
        if self.customer:
            lp = norm_lang_pref(g(self.customer, "identity", "language_pref"))
            self.lang, self.regional = lp["mode"], lp["regional"]
        else:
            self.lang, self.regional = merchant_lang_mode(self.merchant), None
        self.history = [h for h in as_list(self.merchant.get("conversation_history")) if isinstance(h, dict)]

    # -- tiny helpers ----------------------------------------------------
    def pick(self, options: list, salt: str = "") -> str:
        return options[stable_int(self.seed, salt) % len(options)]

    def T(self, en: str, hi: Optional[str] = None, mix: Optional[str] = None) -> str:
        """Choose the wording for the customer's language (merchant-facing uses en / mix)."""
        if self.lang == "hi":
            return hi or mix or en
        if self.lang == "hinglish":
            return mix or hi or en
        return en

    @property
    def hl(self) -> bool:
        return self.lang == "hinglish"

    def hello(self, text: str) -> str:
        """Merchant-facing opener: 'Dr. Meera, <text>'. `text` starts right after the comma."""
        if self.slug in ("dentists", "pharmacies") or "clinical" in self.tone or "precise" in self.tone:
            return f"{self.sal}, {text}"
        style = self.pick(["hi", "plain"], "hello")
        return f"Hi {self.sal}, {text}" if style == "hi" else f"{self.sal}, {text}"

    def peer(self, key: str) -> Optional[float]:
        return peer(self.category, key)

    def active_offers(self) -> list:
        return active_offers(self.merchant, self.ref_date)

    def aggregate(self) -> dict:
        return as_dict(self.merchant.get("customer_aggregate"))

    def signals(self) -> list:
        return [str(s) for s in as_list(self.merchant.get("signals"))]

    def regional_greeting(self) -> str:
        return REGIONAL_GREETING.get(self.regional or "", "")

    def customer_info(self) -> dict:
        return customer_parts(self.customer or {})

    # -- the one CTA, in the last sentence --------------------------------
    def finish_ask(self, q_en: str, q_hl: Optional[str], cta: str) -> str:
        q = q_hl if (self.hl and q_hl and "clinical" not in self.tone) else q_en
        if cta == "binary_yes_no":
            return f"{q} " + self.pick(["Reply YES.", "Just reply YES.", "Reply YES to go ahead."], "yes")
        if cta == "binary_confirm_cancel":
            return f"{q} Reply CONFIRM to go ahead."
        return q
