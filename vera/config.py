"""All settings come from environment variables (see .env.example). Nothing secret is ever written to disk or logs."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_dotenv(path: str) -> None:
    """Tiny .env reader (no dependency). Real environment variables always win; the file is git-ignored."""
    if os.environ.get("VERA_DISABLE_DOTENV") == "1":
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _b(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    # --- LLM (Anthropic) ---
    llm_api_key: str = ""
    llm_model: str = ""                 # e.g. claude-haiku-5-5 (set in env; never hard-code a retired name)
    llm_effort: str = "low"             # low | medium | high ... (thinking depth / spend)
    llm_timeout_s: float = 6.0          # per request
    llm_max_retries: int = 1            # SDK-level retries (429/5xx); keep small, we have a deadline
    llm_concurrency: int = 8            # parallel LLM calls (a tick may compose 20 messages)
    llm_max_tokens: int = 500
    llm_structured: bool = True         # use output_config.format (JSON schema)
    # --- server ---
    tick_deadline_s: float = 8.0        # hard deadline for /v1/tick (after it, fallback text is used)
    reply_deadline_s: float = 8.0
    precompose: bool = True             # compose in the background when a trigger arrives
    cache_size: int = 4000
    max_actions: int = 20
    min_gap_minutes: float = 30.0       # min judge-minutes between two proactive messages to a merchant
    gap_bypass_urgency: int = 4
    max_unanswered: int = 3
    max_body_bytes: int = 600_000
    # --- identity (/v1/metadata) ---
    team_name: str = "Vera Bot"
    team_members: list = field(default_factory=list)
    contact_email: str = ""
    bot_version: str = "0.3.0"
    approach: str = ("hybrid: code decision engine + fact sheet -> LLM wording -> validator -> deterministic fallback")

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key and self.llm_model)


def load() -> Config:
    _load_dotenv(os.path.join(_ROOT, ".env"))
    members = [m.strip() for m in os.environ.get("TEAM_MEMBERS", "").split(",") if m.strip()]
    return Config(
        llm_api_key=os.environ.get("LLM_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", ""),
        llm_model=os.environ.get("LLM_MODEL", ""),
        llm_effort=os.environ.get("LLM_EFFORT", "low"),
        llm_timeout_s=_f("LLM_TIMEOUT_S", 6.0),
        llm_max_retries=_i("LLM_MAX_RETRIES", 1),
        llm_concurrency=max(1, _i("LLM_CONCURRENCY", 8)),
        llm_max_tokens=_i("LLM_MAX_TOKENS", 500),
        llm_structured=_b("LLM_STRUCTURED", True),
        tick_deadline_s=_f("TICK_DEADLINE_S", 8.0),
        reply_deadline_s=_f("REPLY_DEADLINE_S", 8.0),
        precompose=_b("PRECOMPOSE", True),
        cache_size=_i("CACHE_SIZE", 4000),
        min_gap_minutes=_f("MIN_GAP_MINUTES", 30.0),
        gap_bypass_urgency=_i("GAP_BYPASS_URGENCY", 4),
        max_unanswered=_i("MAX_UNANSWERED", 3),
        team_name=os.environ.get("TEAM_NAME", "Vera Bot"),
        team_members=members,
        contact_email=os.environ.get("CONTACT_EMAIL", ""),
        bot_version=os.environ.get("BOT_VERSION", "0.3.0"),
    )
