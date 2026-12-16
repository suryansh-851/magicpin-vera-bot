"""Reply classifier: what did the merchant (or customer) just say?

Pure functions, no state, no LLM. Every category is a list of small regexes so each one can be read, tested and
explained. Order matters and is the order in `classify`:

  empty -> stop -> hostile -> auto_reply -> commit(+asks) -> later -> decline -> off_topic -> identity ->
  slot / confirm / reschedule -> question -> thanks -> other

Why this order: an explicit "stop" beats everything; an auto-reply ("thank you for contacting us") must be caught
BEFORE we look for "yes"-like words; a short "ok" is never an auto-reply.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .normalize import looks_hinglish

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B50\u2705]")


@dataclass
class Intent:
    kind: str
    lang: str = "en"                      # "en" | "hinglish"   (what the writer just used)
    detail: dict = field(default_factory=dict)


# Devanagari -> the Roman spellings the regexes know (longest first). Only words that decide an intent.
DEVA = [("कौन हो", "kaun ho"), ("कौन हैं", "kaun hain"), ("मुझे", "mujhe"), ("बंद कर दो", "band kar do"), ("बंद करो", "band karo"), ("मत भेजो", "mat bhejo"), ("मैसेज मत", "message mat"), ("नहीं चाहिए", "nahi chahiye"),
        ("रुचि नहीं", "interest nahi"), ("कर दो", "kar do"), ("कर दीजिए", "kar dijiye"), ("करो", "karo"), ("भेज दो", "bhej do"), ("भेजो", "bhejo"),
        ("बना दो", "bana do"), ("शुरू करो", "shuru karo"), ("चलो", "chalo"), ("ठीक है", "theek hai"), ("हाँ", "haan"), ("हां", "haan"), ("जी हाँ", "ji haan"),
        ("बिल्कुल", "bilkul"), ("जरूर", "zaroor"), ("नहीं", "nahi"), ("अभी नहीं", "abhi nahi"), ("बाद में", "baad mein"), ("कल", "kal"), ("रुको", "ruko"),
        ("व्यस्त", "busy"), ("धन्यवाद", "dhanyavaad"), ("शुक्रिया", "shukriya"), ("बकवास", "bakwaas"), ("परेशान", "pareshan"), ("कौन", "kaun"),
        ("क्या", "kya"), ("कितने", "kitne"), ("कितना", "kitna"), ("आपका", "aapka"), ("आप", "aap"), ("है", "hai"), ("हैं", "hain")]


def normalize(text: str) -> str:
    t = text or ""
    if _DEVANAGARI.search(t):
        for deva, roman in DEVA:
            t = t.replace(deva, f" {roman} ")
    t = t.lower()
    t = t.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    t = re.sub(r"(.)\1{2,}", r"\1\1", t)            # "okkkk" -> "okk", "plsss" -> "plss"
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _any(patterns: list, t: str) -> Optional[re.Match]:
    for p in patterns:
        m = re.search(p, t)
        if m:
            return m
    return None


# ----------------------------------------------------------------------------
# stop / hostile
# ----------------------------------------------------------------------------

STOP = [
    r"\bunsubscribe\b", r"\bopt[- ]?out\b", r"\bremove (me|my number|this number)\b", r"\bleave me alone\b",
    r"\bnot interested\b", r"\bno interest\b", r"\bnot (at all )?interested\b",
    r"\b(do ?n'?t|do not|never|please don'?t|pls don'?t|plz don'?t)\s+(ever\s+)?(message|msg|text|contact|call|send|disturb|ping|whatsapp)\b",
    r"\bstop\s+(it|this|that|these|those|all|now|please|pls|plz|sending|messaging|texting|calling|bothering|spamming|contacting|whatsapp)",
    r"\b(please|pls|plz)\s+stop\b", r"^\s*stop\b[.! ]*$", r"\bstop\b.{0,15}\b(messages?|msgs?|texts?|calls?)\b",
    r"\bstop (this )?(spam|nonsense)\b",
    r"\bband (kar|karo|kardo|kr)\b", r"\bbandh (kar|karo|kardo)\b", r"\bmat (bhejo|bhejna|karo|karna|kijiye)\b",
    r"\b(message|msg|whatsapp|call) mat\b", r"\bdobara (message|msg|mat)\b", r"\bphir se (message|msg) mat\b",
    r"\bdisturb mat\b", r"\btang mat\b", r"\bpareshan mat\b",
    r"\bmujhe (interest|dilchaspi) nahi\b", r"\bmujhe nahi (chahiye|chahie|karna)\b", r"\bnahi (chahiye|chahiye)\b.{0,25}\b(message|msg|spam)\b",
    r"\bsend(ing)? (me )?(these|this|such) (messages?|msgs?)\b.{0,12}\b(stop|no more)\b",
    r"\bno more (messages?|msgs?|texts?|calls?)\b", r"\bblock(ing)? (you|this number)\b",
]

HOSTILE = [
    r"\b(fuck|fucking|shit|bullshit|bastard|bitch|asshole|dumb|stupid|idiot|moron|crap|damn)\b",
    r"\b(useless|worthless|waste of (my )?time|nonsense|rubbish|garbage|scam|fraud|cheat(ers)?|spam(mer|ming)?|harass(ing|ment)?)\b",
    r"\b(annoying|irritating|bothering me|bother me|why are you (bothering|messaging|texting|disturbing|pinging))\b",
    r"\b(who gave you my (number|contact)|how did you get my number|report you|legal action|complaint)\b",
    r"\b(bakwas|bakwaas|bekaar|bekar|faltu|ghatiya|chutiy\w*|harami\w*|gandu|madarchod|behenchod|bhenchod|bsdk|kamin[ae]|saala|saale|ullu|pagal|chor|dhokha)\b",
    r"\b(pareshan kar|pareshan ho gaya|tang aa gaya|irritate)\b", r"\bmc\b", r"\bbc\b",
]

# ----------------------------------------------------------------------------
# auto-reply (WhatsApp Business canned text), English + Hinglish + Hindi
# ----------------------------------------------------------------------------

AUTO = [
    r"\bthank(s| you) (you )?for (contacting|reaching out|getting in touch|your (message|query|enquiry|inquiry|interest)|writing|messaging)",
    r"\b(we|our team) (have|has|will|shall|'ll) (received|get back|respond|reply|revert|contact|call|be in touch|be with you|assist)",
    r"\b(will|shall) (get back|respond|reply|revert|contact you|call you|be in touch|assist you)( to you)? (shortly|soon|as soon|within|at the earliest|in)",
    r"\b(get|getting) back to you (shortly|soon|as soon as|at the earliest|within)",
    r"\bour team will\b", r"\bone of our (team|executives?|agents?|representatives?)\b",
    r"\b(this is an? )?(automated|auto|automatic)[- ]?(reply|response|message|assistant|greeting|answer|msg)\b", r"\bauto[- ]?reply\b",
    r"\bout of (the )?office\b", r"\b(we are|we're|i am|i'm) (currently |right now |presently )?(closed|unavailable|away|not available|offline|busy)\b",
    r"\b(business|working|office|opening|store|clinic) hours?\b", r"\boutside (of )?(our )?(business|working|office)\b",
    r"\bplease (leave|drop|send) (us )?(a|your) (message|msg|details|query)\b", r"\bleave (us )?a message\b",
    r"\bwe will (contact|call|respond|reply|get back)\b", r"\bkindly (wait|hold|bear)\b",
    r"\b(press|reply with|reply) [1-9]\b.{0,40}\b(for|to)\b", r"\bwelcome to\b.{0,80}\b(please|choose|select|how can we help)\b",
    r"\bhow (may|can) i (help|assist) you today\b",
    r"\b(aapke|aapki|aapka) (message|sandesh|sampark|jaankari|query|enquiry)\b.{0,40}\b(shukriya|dhanyavaad|dhanyawad|dhanyabad)\b",
    r"\b(shukriya|dhanyavaad|dhanyawad|dhanyabad)\b.{0,50}\b(sampark|contact|jaldi|jald)\b",
    r"\bhum (jald|jaldi)( hi)? (aapse )?(sampark|contact|reply|jawab|baat)\b", r"\b(jald|jaldi) hi (aapse )?(sampark|contact|reply|jawab)\b",
    r"\bmain ek automated\b", r"\bautomated assistant\b", r"\bye ek automatic\b", r"\bautomatic (reply|jawab|message)\b",
    r"\b(abhi|filhal) (hum |main )?(available|uplabdh) nahi\b", r"\bkripya (prateeksha|intezaar|wait)\b",
    r"\bnamaste.{0,60}(sampark|contact) karne ke liye\b",
]

# ----------------------------------------------------------------------------
# intent words
# ----------------------------------------------------------------------------

COMMIT_STRONG = [
    r"\blet'?s (do|go|start|begin|proceed|try)( it| this| that)?\b", r"\blets (do|go|start|begin|proceed|try)\b", r"\blet us (do|go|start|proceed)\b",
    r"\bgo ahead\b", r"\bgo for it\b", r"\bdo it\b", r"\bplease do\b", r"\bproceed\b", r"\bsend it\b", r"\bsend (it )?(across|over|now)\b",
    r"\bsounds good\b", r"\bwhat'?s next\b", r"\bwhats next\b", r"\bnext step\b", r"\bwhat now\b", r"\bi'?m in\b", r"\bcount me in\b",
    r"\bmake it happen\b", r"\bget (it|this) (done|started)\b", r"\bstart (it|now)\b", r"\bdo the needful\b",
    r"\b(kar|karo|kardo|kr|krdo|kar do|kar dijiye|kijiye|kar dena|karna shuru)\b.{0,12}$", r"\bkar\s?do\b", r"\bkar dijiye\b", r"\bkr do\b",
    r"\b(chalo|chalte hain|chalein|chaliye)\b", r"\bshuru (karo|kijiye|karte|kar do)\b", r"\bbhej\s?do\b", r"\bbhejo\b", r"\bbhej dijiye\b",
    r"\bbana\s?do\b", r"\bbanao\b", r"\bbana dijiye\b", r"\bdraft (kar|karo|bana)\b", r"\baage badh", r"\bkaise karna hai\b", r"\bnext kya\b",
    r"\bkya karna hai\b", r"\bkaro na\b", r"\bconfirm\b", r"\bconfirmed\b", r"\bokay? let'?s\b",
]
YES = [
    r"^(yes|yeah|yep|yup|ya|yea|y|sure|ok|okay|okk|k|kk|fine|alright|absolutely|definitely|of course|please|pls|plz|"
    r"haan|han|haa|ha|haanji|haan ji|ji haan|ji|bilkul|zaroor|theek hai|thik hai|theek|thik|accha|achha|sahi|sahi hai|thik h|theek h|ok ji|okk ji)\b",
    r"\b(yes|haan|han|sure|ok|okay)\b.{0,25}\b(please|pls|plz|send|share|draft|go|do|kar|karo|bhej|bhejo|bana)\b",
    r"\b(please|pls|plz) (send|share|draft|do|go|make|write|prepare)\b",
]
ASK_SUMMARY = [r"\b(abstract|summary|summar|details?|full (text|study|paper|report)|more (info|information|details)|source|study|paper|journal|"
               r"read (it|more)|explain|jankari|jaankari|vistar se|detail me|detail mein|samjhao|batao)\b"]
ASK_DRAFT = [r"\b(draft|write|compose|template|wording|text it|message|whatsapp|post|caption|reply|likh|likho|likh do|bana|banao|bana do)\b"]
ASK_SEND = [r"\b(send|share|forward|bhej|bhejo|schedule|publish|post it|post kar|upload)\b"]

LATER = [
    r"\b(later|not now|not right now|some other time|another time|another day|maybe later|not today)\b",
    r"\b(busy|bad time|in a meeting|in meeting|driving|at lunch|at dinner|with a customer|with customers|with a patient|with patients|rush)\b",
    r"\b(call|talk|speak|message|msg|text|ping|revert|reply|check|get back)( to)? (me|you)?.{0,10}\b(later|tomorrow|tmrw|tomorow|tonight|evening|morning|next week|monday)\b",
    r"\b(tomorrow|tmrw|tomorow|tonight|next week|next month|this evening|after (lunch|dinner|work))\b",
    r"\b(abhi nahi|abhi nhi|abhi busy|abhi time nahi|abhi free nahi|baad (me|mein)|baad main|thodi der|thoda (ruko|wait)|ruko|rukiye)\b",
    r"\b(kal|parso|shaam ko|raat ko|subah|agle hafte|next hafte)\b.{0,25}\b(baat|karte|karenge|karungi|karunga|bhejna|bhejo|bhej|dena|dijiye|do|dekhte|dekhenge|batata|batati|batayenge|call|message)\b",
    r"\b(let me (think|check|see|discuss|ask)|i'?ll (think|check|let you know|get back|revert|see)|will (think|check|let you know|revert|see)|"
    r"sochta|sochti|sochte|sochenge|dekhta|dekhti|dekhte|dekhenge|dekhunga|dekhungi|batata hoon|bataunga|bataungi|batayenge|pooch (ke|kar) batata)\b",
    r"\bgive me (some )?(time|a (minute|while|day|bit))\b", r"\bone (minute|sec|second|moment)\b", r"\bek minute\b", r"\bthodi der\b",
]
DEFERRAL = [r"\b(later|baad (me|mein|main)|kal|parso|tomorrow|tmrw|tomorow|next week|agle hafte|evening|shaam|tonight|raat ko|next month)\b"]
NOW_WORD = re.compile(r"\b(now|right now|abhi|immediately|today|aaj|asap)\b")
DECLINE = [
    r"^(no|nope|nah|na|naa|nahi|nahin|nai|nhi|no thanks|no thank you|not required|not needed|no need|nahi chahiye|nhi chahiye|rehne do|rahne do|"
    r"abhi nahi chahiye|skip|pass)\b[.! ]*$",
    r"^(no|nope|nah|nahi|nhi|nahin)\b[,. ]+(thanks|thank you|thx|dhanyavaad|shukriya|rehne do|rahne do|not now|i'?m good|we'?re good|all good)",
    r"\b(no|nahi) (need|thanks|thank you)\b", r"\b(rehne|rahne) do\b", r"\bnot required\b", r"\bnot needed\b", r"\bno need\b", r"\bdon'?t need\b",
    r"\bdon'?t want\b", r"\bnahi chahiye\b", r"\bnhi chahiye\b",
]

# topic -> (regex, who the merchant should ask instead)
OFF_TOPIC = [
    ("gst", r"\b(gst|gstin|gstr|itr|income tax|tax(es)?|tds|accounting|accountant|bookkeep\w*|audit|balance sheet|invoice|invoicing|e-?way)\b", "your CA"),
    ("loan", r"\b(loan|emi|mortgage|credit card|overdraft|insurance|mutual fund|invest(ment|ing)?|stock market|share market|crypto|bitcoin|fd|fixed deposit|sip)\b", "your bank or advisor"),
    ("legal", r"\b(lawyer|advocate|court|legal|lawsuit|police|fir|notice period|contract dispute|consumer court|trademark|licen[cs]e renewal)\b", "a lawyer"),
    ("hiring", r"\b(hire|hiring|recruit|salary|payroll|staff (salary|leave)|interview (a )?candidate|job (post|opening))\b", "your own network"),
    ("tech", r"\b(wifi|wi-fi|router|printer|laptop|computer|website (down|bug|code)|app (crash|bug)|software install|password reset|excel|tally|fix my phone)\b", "an IT person"),
    ("chat", r"\b(weather|cricket score|ipl score|who (won|will win)|election|politic\w*|movie|film|song|recipe|joke|poem|horoscope|astrolog\w*|news|sensex|nifty|petrol price|gold rate|"
            r"meaning of life|tell me a story|sing|capital of|translate this|homework|essay)\b", "someone better placed"),
    ("personal", r"\b(my (wife|husband|son|daughter|mother|father|health|knee|back pain|diet)|marriage|divorce|girlfriend|boyfriend|astro)\b", "the right person"),
]
IDENTITY = [
    r"\b(who|what) (are|r) (you|u)\b", r"\bare (you|u) (a |an )?(bot|robot|human|real|ai|person|machine|automated|chatbot)\b", r"\b(is this|am i talking to) (a |an )?(bot|robot|human|real person|ai)\b",
    r"\b(kaun|kon) (ho|hai|hain) (aap|tum|ap)\b", r"\b(aap|tum|ap) (kaun|kon) ho\b", r"\bbot (ho|hai|hain)\b", r"\b(kya|ye) (aap|tum) (bot|robot|insaan)\b",
    r"\bwho is (this|vera)\b", r"\bwho'?s this\b", r"\bwhat is vera\b", r"\bvera kaun\b", r"\bkaun bol raha\b", r"\bwhich company\b", r"\bkis company\b",
]
THANKS = [r"^(thanks|thank you|thankyou|thx|ty|tysm|many thanks|great|nice|awesome|perfect|cool|good|got it|noted|understood|ok thanks|okay thanks|shukriya|dhanyavaad|dhanyawad|"
          r"thank u|thanku|badhiya|badiya|mast|ok great|great thanks|thanks a lot|bahut accha|bahut badhiya|samajh gaya|samajh gayi|theek hai shukriya)\b[.! ]*"]
CONFIRM_W = [r"\bconfirm(ed)?\b", r"\bi'?ll (be there|come)\b", r"\bwill (be there|come|reach)\b", r"^(yes|haan|ok|okay|ji|sure)\b"]
RESCHEDULE = [r"\b(re-?schedule|change (the )?(time|date|slot|day)|(some )?(another|other) (time|slot|day)|different (time|slot|day)|kisi aur (din|time)|postpone|can'?t make it|cannot make it|won'?t be able|baad me aa|kal nahi|doosre din|alag (time|din))\b"]
CANCEL = [r"\bcancel(l?ed|l?ing)?\b"]
RESTART = [r"^(hi|hello|hey|hii+|namaste|hello ji|hi vera|hello vera|hey vera|vera|start|restart|resume|subscribe)\b[.! ]*(vera)?[.! ]*$"]

QUESTION_START = (r"^(what|why|how|which|when|where|who|whom|whose|can|could|will|would|do|does|did|is|are|am|was|were|should|shall|"
                  r"kya|kaise|kaisa|kaisi|kitna|kitne|kitni|kab|kyun|kyu|kyon|kaun|kon|kahan|kaha|konsa|kaunsa|kaunse|batao|bataiye|bataye|bata do|btao)\b")

QTOPIC = {
    "source": [r"\b(source|where (did|do) you (get|find)|kahan se|kaha se|reference|proof|evidence|journal|paper|study|how do you know|kaise pata)\b"],
    "perf": [r"\b(views?|calls?|ctr|click|leads?|directions?|impressions?|traffic|footfall|searches|performance|numbers?|stats?|analytics|growth|insights?)\b"],
    "offer": [r"\b(offers?|price|prices|pricing|rate|rates|cost|discount|deal|package|plan price|kitna|kitne ka|charges?|fees?)\b"],
    "review": [r"\b(reviews?|ratings?|stars?|feedback|google rating)\b"],
    "customers": [r"\b(customers?|patients?|members?|clients?|lapsed|retention|repeat|regulars?|footfall|ग्राहक)\b"],
    "plan": [r"\b(subscription|renewal|renew|my plan|plan expire|days left|validity|expiry|expire|magicpin plan)\b"],
    "how": [r"\b(how (does|do|will|would|can) (it|this|that|you)|how long|how much time|kitna time|kaise kaam|what happens|what will you|process)\b"],
    "cost": [r"\b(how much (does|will|is|would)|kitna (lagega|padega|charge)|free|paid|charges for you|your fee)\b"],
}
NEGOTIATE = re.compile(r"\b(cheaper|lower (?:the )?(?:price|cost|rate)|better (?:price|rate|deal)|different price|price down|kam (?:karo|kar|kar sakte)|"
                       r"discount (?:instead|possible)|(?:yes|haan|sure|okay|ok)\s*[,—-]?\s*only if|only if you|(?:can|could|would) (?:we|you) do it for)\b", re.I)
OBJECT = re.compile(r"\b(too (?:expensive|pricey|much work)|over (?:my|our) budget|already (?:have|did|tried|run)|"
                    r"won't (?:work|help)|didn't work|not sure (?:it|this)|what if (?:it|this)|bahut (?:mehenga|mahinga)|"
                    r"budget se bahar|pehle (?:kar|try))\b", re.I)
NEGATED_ACTION = re.compile(r"\b(?:don't|do not|never)\s+(?:confirm|publish|post|send (?:that|the draft)|"
                            r"go ahead|renew)|\b(?:confirm|publish|post|renew)\s+mat\b", re.I)


def detect_lang(text: str) -> str:
    return "hinglish" if looks_hinglish(text) else "en"


def _wait_seconds(t: str) -> int:
    if re.search(r"\b(next week|agle hafte|next hafte|monday|somvar)\b", t):
        return 7 * 86400
    if re.search(r"\b(tomorrow|tmrw|tomorow|kal|parso|next day)\b", t):
        return 86400
    if re.search(r"\b(evening|shaam|tonight|raat|after (lunch|dinner|work)|this evening)\b", t):
        return 4 * 3600
    if re.search(r"\b(let me (think|check|see|discuss)|sochta|sochti|sochte|sochenge|dekhta|dekhti|dekhte|dekhenge|revert|let you know|batata|bataunga|bataungi|batayenge)\b", t):
        return 86400
    return 7200


def _asks(t: str) -> list:
    out = []
    if _any(ASK_SUMMARY, t):
        out.append("summary")
    if _any(ASK_DRAFT, t):
        out.append("draft")
    if _any(ASK_SEND, t) and "draft" not in out and "summary" not in out:
        out.append("send")
    return out


def slot_choice(t: str, n_slots: int) -> Optional[int]:
    """1-based slot number from '1', 'option 2', '2 works', 'first one', 'haan pehla wala theek hai' ... or None.
    Only short messages count, and commit phrases ('let's do it', 'kar do') are never read as a slot."""
    if len(t) > 60:
        return None
    nums = re.findall(r"(?<![\d:/.,-])\d{1,2}(?![\d:/.,-])", t)
    if len(t) <= 32 and len(nums) == 1 and 1 <= int(nums[0]) <= max(n_slots, 0):
        return int(nums[0])
    first = re.search(r"\b(first|pehla|pehli|pahla|pahli|1st)\b", t)
    second = re.search(r"\b(second|dusra|doosra|dusri|doosri|2nd)\b", t)
    if bool(first) != bool(second):
        k = 1 if first else 2
        return k if k <= n_slots else None
    return None


def classify(text: str, *, n_slots: int = 0, last_cta: str = "", awaiting_confirm: bool = False) -> Intent:
    """`last_cta` is the CTA type of the last message WE sent in this conversation (decides what a bare 'ok' means)."""
    raw = text or ""
    t = normalize(raw)
    lang = "hinglish" if _DEVANAGARI.search(raw) or looks_hinglish(t) else "en"
    stripped = re.sub(r"[\W_]+", "", t)
    if not stripped:
        if _EMOJI.search(raw) and re.search("[\U0001F44D\U0001F44C\u2705\U0001F64F\U0001F60A\U0001F600\U0001F642\u2764]", raw):
            return Intent("thanks", lang, {"emoji": True})
        return Intent("empty", lang)

    # 1. an explicit stop request beats everything (hostile or not)
    m = _any(STOP, t)
    if m and not (NEGATED_ACTION.search(t) and re.search(r"\b(?:that|the draft)\b", m.group(0) + t)):
        return Intent("stop", lang, {"hostile": bool(_any(HOSTILE, t)), "match": m.group(0)})
    # 2. abuse without a stop request
    m = _any(HOSTILE, t)
    if m:
        return Intent("hostile", lang, {"match": m.group(0)})
    if NEGATED_ACTION.search(t):
        return Intent("decline", lang)
    if NEGOTIATE.search(t):
        return Intent("negotiation", lang)
    if OBJECT.search(t):
        return Intent("objection", lang)
    # 3. WhatsApp-Business canned replies
    m = _any(AUTO, t)
    if m and len(t) >= 24 and not re.match(r"^(yes|haan|ok|okay)\b", t):
        return Intent("auto_reply", lang, {"match": m.group(0)})

    asks = _asks(t)
    # 4. slot pick / confirm words for customers come early: "2", "1 please", "CONFIRM"
    if n_slots:
        k = slot_choice(t, n_slots)
        if k:
            return Intent("slot", lang, {"slot": k})
    if _any(RESCHEDULE, t):
        return Intent("reschedule", lang)
    if _any(CANCEL, t) and not _any(COMMIT_STRONG[:-2], t):
        return Intent("cancel", lang)

    strong = _any([p for p in COMMIT_STRONG if "confirm" not in p], t)
    deferral = _any(DEFERRAL, t)
    confirm_word = bool(re.fullmatch(r"(?:yes[,]?\s+|haan[,]?\s+|please\s+)?confirm(?:ed)?[.! ]*", t)
                        or (awaiting_confirm and re.fullmatch(r"confirm (?:it|this|the draft)[.! ]*", t)))
    yes = _any(YES, t)
    later = _any(LATER, t)
    # 5. "later / busy" unless the merchant also says do-it-now
    if later and ((not strong and not (yes and asks)) or (deferral and not NOW_WORD.search(t))):
        return Intent("later", lang, {"wait": _wait_seconds(t)})
    if _any(THANKS, t) and not asks and not strong and not _is_question(t) and len(t) <= 40:
        return Intent("thanks", lang)
    # 6. explicit commitment / engaged asks
    if strong or confirm_word or (yes and (asks or len(t) <= 60)) or (asks and not _is_question(t)):
        return Intent("commit", lang, {"asks": asks, "confirm": confirm_word, "strong": bool(strong), "yes": bool(yes)})
    # 7. soft no
    if _any(DECLINE, t):
        return Intent("decline", lang)
    # 8. off-topic asks, identity, restart
    for name, pat, who in OFF_TOPIC:
        if re.search(pat, t):
            return Intent("off_topic", lang, {"topic": name, "who": who})
    if _any(IDENTITY, t):
        return Intent("identity", lang)
    if _any(RESTART, t):
        return Intent("restart", lang)
    # 9. questions
    if _is_question(t):
        topics = [k for k, pats in QTOPIC.items() if _any(pats, t)]
        return Intent("question", lang, {"topics": topics})
    if _any(THANKS, t):
        return Intent("thanks", lang)
    if later:
        return Intent("later", lang, {"wait": _wait_seconds(t)})
    if len(t) <= 4 and last_cta in ("binary_yes_no", "binary_confirm_cancel", "open_ended") and re.match(r"^(k|ok|oky|okk|han|haa|ya|yea)$", t):
        return Intent("commit", lang, {"asks": [], "yes": True, "bare": True})
    return Intent("other", lang)


def _is_question(t: str) -> bool:
    return "?" in t or bool(re.search(QUESTION_START, t))


def same_text(a: str, b: str) -> bool:
    na, nb = re.sub(r"\W+", " ", normalize(a)).strip(), re.sub(r"\W+", " ", normalize(b)).strip()
    return bool(na) and na == nb
