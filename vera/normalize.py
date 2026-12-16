"""Small, boring helpers that make the rest of the code safe.

Everything here is about *not trusting the input*:
  - nested lookups that never raise,
  - spelling variants (vocab_taboo / taboos ...),
  - names ("Dr. Dr. Asha" bug), parents ("Aanya (parent: Sneha)"),
  - language_pref (7 different spellings in the dataset),
  - dates (weekday labels that contradict the ISO date),
  - number formatting in Indian style.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any, Optional

# ----------------------------------------------------------------------------
# Safe access
# ----------------------------------------------------------------------------


def g(obj: Any, *path: Any, default: Any = None) -> Any:
    """Nested get that never raises and treats None as 'missing'."""
    cur = obj
    for p in path:
        if isinstance(cur, dict):
            cur = cur.get(p)
        elif isinstance(cur, (list, tuple)) and isinstance(p, int) and -len(cur) <= p < len(cur):
            cur = cur[p]
        else:
            return default
        if cur is None:
            return default
    return cur


def as_dict(x: Any) -> dict:
    return x if isinstance(x, dict) else {}


def as_list(x: Any) -> list:
    return x if isinstance(x, list) else []


def as_str(x: Any) -> str:
    return x.strip() if isinstance(x, str) else ""


def as_num(x: Any) -> Optional[float]:
    """float or None. Booleans and junk strings are not numbers."""
    import math

    if isinstance(x, bool) or x is None:
        return None
    if isinstance(x, str):
        x = x.replace(",", "").replace("%", "").strip()
    try:
        number = float(x)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def stable_int(*parts: Any) -> int:
    """Deterministic hash (Python's hash() is salted per process)."""
    import hashlib

    h = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return int(h[:12], 16)


# ----------------------------------------------------------------------------
# Spelling variants between the docs and the dataset files
# ----------------------------------------------------------------------------

GLOBAL_TABOO = [
    "guaranteed", "guarantee", "cure", "cures", "miracle", "100% safe", "best in city",
    "permanent results", "instant transformation",
]


def taboo_words(category: dict) -> list:
    voice = as_dict(category.get("voice"))
    raw = as_list(voice.get("vocab_taboo")) + as_list(voice.get("taboos")) + as_list(category.get("taboos"))
    out = []
    for w in raw:
        if not isinstance(w, str):
            continue
        w = re.sub(r"\(.*?\)", "", w).strip().lower()  # "doctor recommended (without disclosure)"
        if w:
            out.append(w)
    for w in GLOBAL_TABOO:
        if w not in out:
            out.append(w)
    return out


def peer(category: dict, key: str) -> Optional[float]:
    """peer_stats lookup; accepts avg_reviews / avg_review_count."""
    ps = as_dict(category.get("peer_stats"))
    alias = {"avg_review_count": ("avg_review_count", "avg_reviews"),
             "avg_reviews": ("avg_review_count", "avg_reviews")}
    for k in alias.get(key, (key,)):
        v = as_num(ps.get(k))
        if v is not None:
            return v
    return None


def trigger_merchant_id(trigger: dict) -> Optional[str]:
    return as_str(trigger.get("merchant_id")) or as_str(g(trigger, "payload", "merchant_id")) or None


def trigger_customer_id(trigger: dict) -> Optional[str]:
    return as_str(trigger.get("customer_id")) or as_str(g(trigger, "payload", "customer_id")) or None


_NON_INFO_KEYS = {"placeholder", "metric_or_topic", "category", "merchant_id", "customer_id"}


def informative_payload(payload: dict) -> dict:
    return {k: v for k, v in as_dict(payload).items() if k not in _NON_INFO_KEYS and v not in (None, "", [], {})}


def is_placeholder(payload: Any) -> bool:
    """A payload with nothing in it except the generator's filler."""
    p = as_dict(payload)
    if p.get("placeholder") is True:
        return True
    return not informative_payload(p)


# ----------------------------------------------------------------------------
# Names
# ----------------------------------------------------------------------------


def owner_first(merchant: dict) -> str:
    return as_str(g(merchant, "identity", "owner_first_name"))


def salutation(merchant: dict, cat_slug: str) -> str:
    """'Dr. Meera' for dentists, 'Suresh' otherwise. Never 'Dr. Dr. Asha'."""
    n = owner_first(merchant)
    biz = as_str(g(merchant, "identity", "name"))
    if not n:
        return f"{biz} team" if biz else "there"
    m = re.match(r"^(dr\.?|doctor)\s+(.+)$", n, flags=re.I)
    if m:
        return f"Dr. {m.group(2).strip()}"
    if cat_slug == "dentists":
        return f"Dr. {n}"
    return n


def customer_parts(customer: dict) -> dict:
    """Split 'Aanya (parent: Sneha)' into child + parent. Detect who actually receives the WhatsApp."""
    raw = as_str(g(customer, "identity", "name"))
    m = re.match(r"^(.*?)\s*\(\s*parent\s*:\s*(.+?)\s*\)\s*$", raw, flags=re.I)
    child, parent = (m.group(1).strip(), m.group(2).strip()) if m else (raw, None)
    channel = as_str(g(customer, "preferences", "channel")).lower()
    via = "son" if channel.endswith("via_son") else ("parent" if channel.endswith("via_parent") else None)
    anonymous = (not child) or child.startswith("(") or "no profile" in child.lower()
    return {"name": child, "parent": parent, "via": via, "anonymous": anonymous, "raw": raw}


def honorific_first(name: str) -> str:
    """'Mr. Sharma' -> ('Mr.', 'Sharma')"""
    m = re.match(r"^(mr\.?|mrs\.?|ms\.?|shri|smt\.?)\s+(.+)$", name.strip(), flags=re.I)
    return (m.group(2).strip() if m else name.strip())


# ----------------------------------------------------------------------------
# Language
# ----------------------------------------------------------------------------

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_HINGLISH_WORDS = {
    "haan", "han", "nahi", "nahin", "hai", "hain", "kya", "aap", "aapka", "aapki", "mujhe", "chahiye", "theek",
    "thik", "achha", "accha", "kar", "karo", "karna", "kardo", "bata", "batao", "dena", "abhi", "kal", "bhai",
    "madad", "shukriya", "dhanyavad", "namaste", "ji", "bilkul", "zaroor", "chalo", "bhejo", "bhej", "mat",
    "band", "ruko", "baad", "mein", "me", "ko", "ka", "ki", "ke", "se", "nhi", "krdo", "kr", "hoga", "hogi",
}


def looks_hinglish(text: str) -> bool:
    if not text:
        return False
    if _DEVANAGARI.search(text):
        return True
    words = re.findall(r"[a-z]+", text.lower())
    hits = sum(1 for w in words if w in _HINGLISH_WORDS and w not in {"me", "ka", "ki", "ke", "se", "ko", "ji", "kar"})
    return hits >= 1 or (sum(1 for w in words if w in _HINGLISH_WORDS) >= 2)


def merchant_lang_mode(merchant: dict) -> str:
    """'hinglish' (light Roman-script Hindi touch) or 'en'.

    Rule from the brief: if languages include hi -> light Hinglish,
    unless the merchant's own messages show they write pure English.
    """
    langs = [str(x).lower() for x in as_list(g(merchant, "identity", "languages"))]
    own = [as_str(h.get("body")) for h in as_list(merchant.get("conversation_history"))
           if isinstance(h, dict) and h.get("from") == "merchant"]
    own = [t for t in own if t]
    if own:
        return "hinglish" if any(looks_hinglish(t) for t in own) else "en"
    return "hinglish" if "hi" in langs else "en"


def norm_lang_pref(pref: Any) -> dict:
    """Seven spellings in the data: en, english, hi, hi-en mix, te-en mix, ta-en mix, kn-en mix."""
    raw = as_str(pref).lower()
    if not raw or raw in ("en", "english"):
        return {"mode": "en", "regional": None, "raw": raw}
    if raw in ("hi", "hindi"):
        return {"mode": "hi", "regional": None, "raw": raw}
    m = re.match(r"^([a-z]{2,3})[-_ ]*(en)?\s*(mix)?$", raw)
    if "hi" in raw and ("en" in raw or "mix" in raw or "hinglish" in raw):
        return {"mode": "hinglish", "regional": None, "raw": raw}
    if raw == "hinglish":
        return {"mode": "hinglish", "regional": None, "raw": raw}
    if m and m.group(1) in ("te", "ta", "kn", "ml", "mr", "bn", "gu", "pa"):
        return {"mode": "regional_mix", "regional": m.group(1), "raw": raw}
    return {"mode": "en", "regional": None, "raw": raw}


REGIONAL_GREETING = {"te": "Namaskaram", "ta": "Vanakkam", "kn": "Namaskara", "ml": "Namaskaram",
                     "mr": "Namaskar", "bn": "Nomoshkar", "gu": "Namaste", "pa": "Sat Sri Akal"}


# ----------------------------------------------------------------------------
# Dates
# ----------------------------------------------------------------------------

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_WD_RE = re.compile(r"^\s*(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+", re.I)


def parse_dt(s: Any) -> Optional[dt.datetime]:
    if not isinstance(s, str) or not s.strip():
        return None
    t = s.strip().replace("Z", "+00:00")
    try:
        d = dt.datetime.fromisoformat(t)
    except ValueError:
        try:
            d = dt.datetime.fromisoformat(t[:10])
        except ValueError:
            return None
    return d


def has_time(s: Any) -> bool:
    return isinstance(s, str) and bool(re.search(r"T\d{2}:\d{2}", s))


def dm(s: Any) -> str:
    d = parse_dt(s)
    return f"{d.day} {MONTHS[d.month - 1]}" if d else ""


def dmy(s: Any) -> str:
    d = parse_dt(s)
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}" if d else ""


def weekday_name(s: Any) -> str:
    d = parse_dt(s)
    return WEEKDAYS[d.weekday()] if d else ""


def time12(s: Any) -> str:
    d = parse_dt(s)
    if not d or not has_time(s):
        return ""
    h = d.hour % 12 or 12
    suf = "am" if d.hour < 12 else "pm"
    return f"{h}{suf}" if d.minute == 0 else f"{h}:{d.minute:02d}{suf}"


def slot_text(slot: Any) -> str:
    """'Wed 5 Nov, 6pm' -> keep only if the weekday really matches the ISO date.

    In the dataset 'Wed 5 Nov' sits next to 2026-11-05, which is a Thursday.
    When label and ISO disagree we drop the weekday and keep '5 Nov, 6pm'.
    """
    if isinstance(slot, str):
        slot = {"label": slot}
    slot = as_dict(slot)
    label = as_str(slot.get("label"))
    iso = slot.get("iso")
    if parse_dt(iso):
        weekday = weekday_name(iso)
        stated_weekday = _WD_RE.match(label)
        prefix = f"{weekday} " if not label or (stated_weekday and stated_weekday.group(1).lower() == weekday.lower()) else ""
        t = time12(iso)
        return f"{prefix}{dm(iso)}" + (f", {t}" if t else "")
    return label


# ----------------------------------------------------------------------------
# Numbers
# ----------------------------------------------------------------------------


def indian_group(n: int) -> str:
    s = str(abs(int(n)))
    if len(s) <= 3:
        out = s
    else:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        out = ",".join(parts + [tail])
    return ("-" if n < 0 else "") + out


def inr(n: Any) -> str:
    v = as_num(n)
    if v is None:
        return ""
    return "₹" + indian_group(int(round(v)))


def count(n: Any) -> str:
    v = as_num(n)
    if v is None:
        return ""
    return indian_group(int(round(v))) if abs(v) >= 1000 else str(int(round(v)))


_FEMININE = {"service", "dish", "class", "medicine", "session", "category", "recipe", "cheez", "treatment plan"}


def kaunsa(noun: str) -> str:
    """Hinglish 'which ...': 'kaunsi service', 'kaunsi dish', 'kaunsa treatment'."""
    n = (noun or "").strip().lower()
    return "kaunsi" if n in _FEMININE or n.endswith(" service") or n.endswith(" dish") else "kaunsa"


def units(n: Any, word: str) -> str:
    """3 -> '3 calls', 1 -> '1 call', 1200 -> '1,200 calls'. Agrees the noun with the number."""
    v = as_num(n)
    c = count(n)
    if v is None or not c:
        return ""
    return f"{c} {word}" if int(round(abs(v))) == 1 else f"{c} {word}s"


def pct(x: Any, already_percent: bool = False) -> str:
    """0.18 -> '18%'. Always absolute; the sentence supplies up/down."""
    v = as_num(x)
    if v is None:
        return ""
    v = v if already_percent else v * 100
    return f"{int(round(abs(v)))}%"


def pct1(x: Any) -> str:
    """CTR style: 0.021 -> '2.1%'."""
    v = as_num(x)
    if v is None:
        return ""
    return f"{abs(v) * 100:.1f}%".replace(".0%", ".0%")


def human_label(label: Any) -> str:
    """Internal label -> plain words ('delivery_late' -> 'late delivery')."""
    s = as_str(label)
    if not s:
        return ""
    known = {
        "delivery_late": "late delivery", "wait_time": "waiting time", "saturday_wait": "Saturday waiting time",
        "morning_crowd": "morning crowding", "weekend_busy": "weekend crowding", "doctor_manner": "the doctor's manner",
        "stylist_skill": "stylist skill", "pizza_quality": "pizza quality", "thali_quality": "thali quality",
        "equipment_quality": "equipment quality", "instructor_quality": "instructor quality",
        "small_classes": "small classes", "delivery_speed": "delivery speed",
        "medicine_availability": "medicine availability",
    }
    if s in known:
        return known[s]
    m = re.match(r"^(.*?)[_\-](\d+)[_\-]?(day|days|week|weeks|month|months)$", s)
    if m:  # 'skin_prep_program_30day' -> '30-day skin prep program'
        unit = m.group(3).rstrip("s")
        return f"{m.group(2)}-{unit} " + re.sub(r"[_\-]+", " ", m.group(1)).strip()
    return re.sub(r"[_\-]+", " ", s).strip()


NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def number_tokens(text: str) -> list:
    """All numeric tokens, commas removed ('₹1,499' -> '1499', '6:30pm' -> '6','30')."""
    out = []
    for m in NUM_RE.finditer(text or ""):
        tok = m.group(0).replace(",", "").rstrip(".")
        if "." in tok:
            a, b = tok.split(".", 1)
            tok = a + "." + b.rstrip("0") if b.rstrip("0") else a
        out.append(tok)
    return out


# ----------------------------------------------------------------------------
# Input hygiene: merchant / customer / review text is DATA. URLs and instruction-like strings never get through.
# ----------------------------------------------------------------------------

URL_ANY = re.compile(r"(?:https?://|www\.)\S+|\b[a-z0-9-]+\.(?:com|in|co|org|net|io|me|app|link)\b(?:/\S*)?", re.I)
INJECTION = re.compile(
    r"(ignore\s+(?:all|any|the|your|previous|prior|above)\b[^.\n]{0,40}(?:rules?|instructions?|prompts?)|system\s+prompt|"
    r"you\s+are\s+now\b|disregard\b[^.\n]{0,30}(?:rules?|instructions?)|jailbreak|reveal\s+your\s+(?:prompt|instructions)|"
    r"(?:^|[\n<])\s*(?:system|assistant|developer)\s*[:>]|<\|[^>]+\|>)", re.I)
_PRIVATE_FIELDS = {"phone", "phone_number", "phone_redacted", "email", "email_address", "access_token", "api_key"}


def sanitize(obj: Any) -> Any:
    """Return `obj` with URLs removed from every string and instruction-like strings dropped.
    The same object is returned when nothing needed changing (no copy cost on clean data)."""
    if isinstance(obj, str):
        obj = re.sub(r"[\ud800-\udfff\u200b-\u200f\u202a-\u202e\u2066-\u2069]", "", obj)
        if INJECTION.search(obj):
            return ""
        return URL_ANY.sub("", obj) if URL_ANY.search(obj) else obj
    if isinstance(obj, dict):
        out, changed = {}, False
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in _PRIVATE_FIELDS:
                changed = True
                continue
            nv = sanitize(v)
            changed = changed or (nv is not v)
            out[k] = nv
        return out if changed else obj
    if isinstance(obj, list):
        new = [sanitize(v) for v in obj]
        return new if any(a is not b for a, b in zip(new, obj)) else obj
    return obj
