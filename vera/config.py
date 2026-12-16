"""All settings come from environment variables (see .env.example). Nothing secret is ever written to disk or logs."""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from typing import Optional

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
        value = float(os.environ.get(name, default))
        return value if math.isfinite(value) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, default)))
    except (TypeError, ValueError, OverflowError):
        return default


def _b(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _opportunity_weights() -> dict:
    try:
        values = json.loads(os.environ.get("VERA_OPPORTUNITY_WEIGHTS", "{}"))
    except ValueError:
        return {}
    return values if isinstance(values, dict) else {}


@dataclass
class Config:
    # --- LLM: primary provider (+ optional backup). Providers: gemini | groq | openai_compat | anthropic ---
    llm_provider: str = "anthropic"
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = ""                 # e.g. gemini-3.5-flash-lite (set in env; never hard-code a retired name)
    llm_base_url: str = ""              # OpenAI-compatible providers only (gemini / groq have built-in defaults)
    llm_temperature: Optional[float] = 0.0   # sent only to OpenAI-compatible providers; dropped once if the API rejects it
    llm_effort: str = "low"             # reasoning effort (thinking depth); dropped once if the API rejects it
    llm_timeout_s: float = 6.0          # total budget of one LLM call, including any 429 wait and the backup attempt
    llm_max_retries: int = 1            # SDK-level retries (Anthropic only)
    llm_concurrency: int = 8            # parallel LLM calls (a tick may compose 20 messages)
    llm_max_tokens: int = 3000          # leaves room for thinking tokens as well as the JSON answer
    llm_structured: bool = True         # ask for JSON mode / structured output
    llm_rpm: float = 0.0                # pacing: max requests per minute for the primary (0 = unpaced)
    llm_rpd: int = 0                    # soft daily cap for the primary (0 = none); the provider's own 429 is the real limit
    llm_429_wait_s: float = 90.0        # longest single wait on a 429 (still inside the call's total budget)
    llm_candidates: int = 1             # candidates per message (offline tools use 3; the live server keeps 1)
    # backup provider, used when the primary is rate-limited / down
    backup_provider: str = ""
    backup_api_key: str = field(default="", repr=False)
    backup_model: str = ""
    backup_base_url: str = ""
    backup_rpm: float = 0.0
    # persistent cache of LLM answers: offline tools only. The live server never writes it (nothing may survive teardown).
    llm_cache_path: str = ""
    verifier_base_url: str = ""
    verifier_model: str = ""
    verifier_timeout_s: float = 2.5
    # --- server ---
    tick_deadline_s: float = 8.0        # hard deadline for /v1/tick (after it, fallback text is used)
    reply_deadline_s: float = 8.0
    precompose: bool = True             # compose in the background when a trigger arrives
    replay_expired_fixtures: bool = False  # opt-in for the organizer's old wall-clock simulator fixtures
    cache_size: int = 4000
    max_actions: int = 20
    min_gap_minutes: float = 30.0       # min judge-minutes between two proactive messages to a merchant
    gap_bypass_urgency: int = 4
    max_unanswered: int = 3
    max_body_bytes: int = 500_000
    opportunity_weights: dict = field(default_factory=dict)
    # --- identity (/v1/metadata) ---
    team_name: str = "Vera Bot"
    team_members: list = field(default_factory=list)
    contact_email: str = ""
    bot_version: str = "0.4.0"
    approach: str = ("hybrid: code decision engine + fact sheet -> LLM wording -> validator -> deterministic fallback")

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key and self.llm_model)


# Verified against the providers' own docs (Dec 2026). Models stay overridable: LLM_MODEL / LLM_BACKUP_MODEL.
PROVIDERS = {
    "gemini": {"base": "https://generativelanguage.googleapis.com/v1beta/openai/", "model": "gemini-3.5-flash-lite",
               "key_env": "GEMINI_API_KEY", "rpm": 10.0, "prefix": "gemini"},
    "groq": {"base": "https://api.groq.com/openai/v1", "model": "openai/gpt-oss-120b",
             "key_env": "GROQ_API_KEY", "rpm": 4.0, "prefix": ""},      # free tier is token-limited (~8K TPM), so few requests
}


def _provider_setup(name: str, model_env: str, base_env: str, rpm_env: str, explicit_key: str = "") -> dict:
    d = PROVIDERS.get(name, {})
    model = os.environ.get(model_env, "").strip()
    if name == "groq" and model.lower().startswith("gemini"):
        model = ""                                  # a Gemini model name makes no sense on Groq
    if name == "gemini" and model and not model.lower().startswith("gemini"):
        model = ""
    return {"provider": name,
            "key": os.environ.get(d.get("key_env", ""), "") or explicit_key,
            "model": model or d.get("model", ""),
            "base": os.environ.get(base_env, "") or d.get("base", ""),
            "rpm": _f(rpm_env, d.get("rpm", 0.0))}


def load() -> Config:
    _load_dotenv(os.path.join(_ROOT, ".env"))
    members = [m.strip() for m in os.environ.get("TEAM_MEMBERS", "").split(",") if m.strip()]
    legacy_key = os.environ.get("LLM_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", "")
    explicit = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if explicit:
        primary = explicit
    elif os.environ.get("GEMINI_API_KEY"):
        primary = "gemini"
    elif os.environ.get("GROQ_API_KEY"):
        primary = "groq"
    else:
        primary = "anthropic"
    if primary in PROVIDERS:
        pr = _provider_setup(primary, "LLM_MODEL", "LLM_BASE_URL", "LLM_RPM", explicit_key=legacy_key if explicit else "")
    else:                                           # anthropic or a generic OpenAI-compatible endpoint
        pr = {"provider": primary, "key": legacy_key, "model": os.environ.get("LLM_MODEL", ""),
              "base": os.environ.get("LLM_BASE_URL", ""), "rpm": _f("LLM_RPM", 0.0)}
    backup = os.environ.get("LLM_BACKUP_PROVIDER", "").strip().lower()
    if not backup:
        other = {"gemini": "groq", "groq": "gemini"}.get(primary, "")
        if other and os.environ.get(PROVIDERS[other]["key_env"]):
            backup = other
    bk = _provider_setup(backup, "LLM_BACKUP_MODEL", "LLM_BACKUP_BASE_URL", "LLM_BACKUP_RPM") if backup in PROVIDERS else \
        {"provider": "", "key": "", "model": "", "base": "", "rpm": 0.0}
    temp_raw = os.environ.get("LLM_TEMPERATURE", "0").strip().lower()
    return Config(
        llm_provider=pr["provider"],
        llm_api_key=pr["key"],
        llm_model=pr["model"],
        llm_base_url=pr["base"],
        llm_temperature=None if temp_raw in ("", "none", "off") else _f("LLM_TEMPERATURE", 0.0),
        llm_effort=os.environ.get("LLM_EFFORT", "low"),
        llm_timeout_s=min(25.0, max(0.5, _f("LLM_TIMEOUT_S", 6.0))),
        llm_max_retries=_i("LLM_MAX_RETRIES", 1),
        llm_concurrency=max(1, _i("LLM_CONCURRENCY", 8)),
        llm_max_tokens=_i("LLM_MAX_TOKENS", 3000),
        llm_structured=_b("LLM_STRUCTURED", True),
        llm_rpm=pr["rpm"],
        llm_rpd=_i("LLM_RPD", 0),
        llm_429_wait_s=_f("LLM_429_WAIT_S", 90.0),
        llm_candidates=max(1, _i("LLM_CANDIDATES", 1)),
        backup_provider=bk["provider"], backup_api_key=bk["key"], backup_model=bk["model"],
        backup_base_url=bk["base"], backup_rpm=bk["rpm"],
        llm_cache_path=os.environ.get("LLM_CACHE_PATH", ""),
        verifier_base_url=os.environ.get("VERA_VERIFIER_BASE_URL", "").strip(),
        verifier_model=os.environ.get("VERA_VERIFIER_MODEL", "").strip(),
        verifier_timeout_s=min(8.0, max(0.2, _f("VERA_VERIFIER_TIMEOUT_S", 2.5))),
        tick_deadline_s=min(8.0, max(0.5, _f("TICK_DEADLINE_S", 8.0))),
        reply_deadline_s=min(25.0, max(0.5, _f("REPLY_DEADLINE_S", 8.0))),
        precompose=_b("PRECOMPOSE", True),
        replay_expired_fixtures=_b("VERA_REPLAY_EXPIRED_FIXTURES", False),
        cache_size=_i("CACHE_SIZE", 4000),
        min_gap_minutes=_f("MIN_GAP_MINUTES", 30.0),
        gap_bypass_urgency=_i("GAP_BYPASS_URGENCY", 4),
        max_unanswered=_i("MAX_UNANSWERED", 3),
        opportunity_weights=_opportunity_weights(),
        team_name=os.environ.get("TEAM_NAME", "Vera Bot"),
        team_members=members,
        contact_email=os.environ.get("CONTACT_EMAIL", ""),
        bot_version=os.environ.get("BOT_VERSION", "0.4.0"),
    )
