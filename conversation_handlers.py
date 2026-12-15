"""respond(state, merchant_message) -> {"action": "send"|"wait"|"end", ...}

The brief names this file and signature, so it stays the single, small entry point for "a message came in".
The real work lives in vera/replies.py (classifier in vera/intents.py, drafts/lookups in vera/drafts.py):

  * `state` is the Conversation (it carries the merchant's state, the topic we opened with, pending slots/draft)
  * the answer is deterministic: it never needs an LLM, and it never raises (a bad input becomes a safe `wait`)
  * the HTTP server calls vera.replies.handle(), which is this same logic plus the optional LLM opening-line polish
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Optional

from vera import replies
from vera.state import BotState, Conversation

_SAFE_WAIT = {"action": "wait", "wait_seconds": 1800, "rationale": "Could not interpret the message; backing off for 30 minutes rather than guessing."}


def respond(state: Conversation, merchant_message: str, now: Optional[dt.datetime] = None, *, bot: Optional[BotState] = None,
            from_role: str = "merchant", turn_number: Optional[int] = None) -> dict:
    try:
        bot = bot or getattr(state, "bot", None)
        if bot is None:
            return dict(_SAFE_WAIT)
        bot.conversations.setdefault(state.id, state)
        req = replies.Req(conversation_id=state.id, merchant_id=state.merchant_id, customer_id=state.customer_id,
                          from_role="customer" if from_role == "customer" else "merchant", message=merchant_message or "",
                          now=now or bot.clock or dt.datetime.now(dt.timezone.utc), turn_number=turn_number)
        return replies.respond_core(bot, req)
    except Exception:
        return dict(_SAFE_WAIT)
