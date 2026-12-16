"""Everything the running bot remembers. One process, in memory, wiped by /v1/teardown.

  store           versioned contexts (category / merchant / customer / trigger)
  merchants       per-merchant conversation state (opt-out, waits, auto-reply counter, last proactive time)
  conversations   every conversation we started (needed by /v1/reply)
  used_keys       (merchant, customer, suppression_key) already sent: never reused
  acted_triggers  trigger ids already turned into a message
  inflight        background pre-compose tasks, keyed by cache key
"""
from __future__ import annotations

import asyncio
import datetime as dt
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from .config import Config
from .engine import Engine
from .evidence import active_offers
from .store import ContextStore


def parse_now(value: Any) -> Optional[dt.datetime]:
    """The judge's clock ('now', 'received_at'). Always timezone-aware UTC, or None when it is not a timestamp."""
    if not isinstance(value, str) or not value.strip():
        return None
    t = value.strip().replace("Z", "+00:00")
    try:
        d = dt.datetime.fromisoformat(t)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


@dataclass
class MerchantState:
    last_proactive_at: Optional[dt.datetime] = None
    unanswered: int = 0                       # our proactive messages since the merchant last replied
    opt_out_until: Optional[dt.datetime] = None
    wait_until: Optional[dt.datetime] = None
    auto_reply_count: int = 0                 # canned replies in a row, across ALL conversations of this merchant
    last_auto_text: str = ""
    last_auto_at: Optional[dt.datetime] = None
    language: str = ""                        # "en" | "hinglish": what the merchant last wrote in
    recent_texts: list = field(default_factory=list)    # normalised merchant messages (to spot the same canned text again)
    recent_bodies: list = field(default_factory=list)   # bodies we sent as replies (never send one twice)


@dataclass
class Conversation:
    id: str
    merchant_id: str
    customer_id: Optional[str]
    trigger_id: str
    kind: str
    send_as: str
    cta: str
    plan: Any = None                          # the Plan that produced the opening message
    history: list = field(default_factory=list)   # [{"from": "vera"|"merchant"|"customer", "body": str, "ts": str}]
    turn: int = 1
    ended: bool = False
    closed_by: str = ""                       # stop | hostile | auto | decline | wrap  (decides what may reopen it)
    pending: dict = field(default_factory=dict)   # {"slots": ["Wed, 5 Nov, 6pm", ...], "draft": "...", "family": "post"}
    merchant_state: Any = None                # set by the server before respond() is called
    decision: Any = None                      # the Decision behind our opening message (facts, plan, ctx)
    topic: Any = None                         # drafts.Topic built from it (or a synthetic one), cached
    stage: str = "opened"                     # opened | delivered (draft shown, waiting for CONFIRM) | done | closed
    source: str = ""                          # who wrote the opening message: llm | fallback | cache
    source_reason: str = ""                   # why it is a fallback (empty for llm / cache)
    other_count: int = 0                      # replies we could not classify
    auto_count: int = 0                       # canned replies in this thread (customer threads)
    inbound_texts: list = field(default_factory=list)     # customer-thread-only auto-reply memory
    reply_receipts: dict = field(default_factory=dict)    # latest numbered turns for retries
    reply_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    topic_versions: Optional[tuple] = None
    bot: Any = None                           # BotState, set by the server


class BotState:
    def __init__(self, cfg: Config, engine: Optional[Engine] = None) -> None:
        self.cfg = cfg
        self.engine = engine if engine is not None else Engine(replace(cfg, llm_cache_path=""))
        self.store = ContextStore()
        self.merchants: dict = {}
        self.conversations: dict = {}
        self.used_keys: set = set()
        self.recent_openings: dict = {}             # recipient -> bounded (message fingerprint, sent time) history
        self.sent_sources: dict = {}                 # counters only: {"llm": n, "fallback": n, "cache": n, "fallback_reasons": {...}}
        self.acted_triggers: set = set()
        self.delivered_intents: set = set()
        self.customer_optouts: set = set()      # (merchant_id, customer_id) who said STOP
        self.customer_waits: dict = {}          # same ownership key, with the next eligible time
        self.inflight: dict = {}
        self.last_tick_seq = 0
        self.clock: Optional[dt.datetime] = None   # latest judge timestamp seen
        self.generation = 0                         # changes on teardown while async callers are waiting

    def merchant(self, merchant_id: str) -> MerchantState:
        ms = self.merchants.get(merchant_id)
        if ms is None:
            ms = self.merchants[merchant_id] = MerchantState()
        return ms

    def observe_clock(self, d: Optional[dt.datetime]) -> None:
        if d and (self.clock is None or d > self.clock):
            self.clock = d

    def topic_revision(self, conv: Conversation, now: Optional[dt.datetime] = None) -> tuple:
        merchant = self.store.get("merchant", conv.merchant_id) or {}
        reference = None if self.cfg.replay_expired_fixtures else now or self.clock
        offers = tuple(offer["title"] for offer in active_offers(merchant, reference))
        return (self.store.seq("merchant", conv.merchant_id), self.store.seq("category", merchant.get("category_slug")),
                self.store.seq("trigger", conv.trigger_id), self.store.seq("customer", conv.customer_id), offers)

    def reset(self) -> None:
        """/v1/teardown: nothing may survive."""
        self.generation += 1
        for t in self.inflight.values():
            t.cancel()
        self.inflight.clear()
        self.store.clear()
        self.merchants.clear()
        self.conversations.clear()
        self.used_keys.clear()
        self.recent_openings.clear()
        self.sent_sources.clear()
        self.acted_triggers.clear()
        self.delivered_intents.clear()
        self.customer_optouts.clear()
        self.customer_waits.clear()
        self.engine.invalidate()
        self.last_tick_seq = 0
        self.clock = None
