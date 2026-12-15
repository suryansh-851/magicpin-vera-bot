# PLAN.md — Vera bot for the magicpin AI Challenge

Status: **proposal, nothing is built yet.** I read all 9 documents + the whole dataset, ran the generator, and checked every item in your section 5 against the real files. Please approve (or change) this before I write code.

---

## 0. TL;DR (Hinglish)

- Tumhari list **sahi hai** — maine har point code se verify kiya. Koi bhi point galat nahi nikla. Kuch points me aur gehrai mili (neeche §2), aur **12 naye problems** mile (§2.3).
- Sabse badi baat: 99/100 triggers real clock ke hisaab se expired hain, 75/100 placeholder hain, aur placeholder perf triggers ka data se **ulta** nikalta hai. Isliye bot ko "trigger ka naam" nahi, **data** pe bharosa karna hai.
- Architecture: tumhara hybrid hi sahi hai (code decide karta hai → LLM sirf likhta hai → code check karta hai → fail ho to fallback). Main 5 chhote changes suggest karta hoon (§3.3), kuch bhi bada nahi badal raha.
- Fallback composer pehle banega, LLM baad me. Matlab bina LLM key ke bhi submission 30/30 valid milega.
- Build karne se pehle mujhe **4 cheezein chahiye** (§11): LLM key kaunsi hai, metadata ka naam/email, hosting budget, aur 3 policy choices pe tumhari haan.

---

## 1. What the judge actually rewards

| Source | What it tells us |
|---|---|
| `challenge-brief.md` §8 | 5 dimensions × 10: Specificity, Category fit, Merchant fit, Trigger relevance (= "Decision quality" in the simulator), Engagement compulsion. |
| `challenge-testing-brief.md` §4 Phase 3 | After submission the judge pushes **new digest items, new perf numbers, new triggers, new customers**. "Bots that hallucinate score lowest." |
| Phase 4 | Top 10 only: auto-reply hell, "let's do it", abuse + off-topic. |
| §10 + `api-call-examples.md` F.4/F.5 | Penalties: malformed −2, empty body −2, repeated body −2, **URL −3**, timeout −1, 3 healthz failures −10. |
| `case-studies.md` end | Cap of 5/dimension for any fabrication or repetition. Similarity check against the 10 case studies. |

So: **correctness and honesty are a floor, not a bonus.** One invented number caps a message at 5 per dimension. That is why the validator is the most important component after the decision engine.

---

## 2. Your section 5 checked against the real files

### 2.1 Data traps — all confirmed

| # | Your claim | Verdict | Evidence I found |
|---|---|---|---|
| D1 | 13/30 pairs, 75/100 triggers are `{"placeholder": true}` | ✅ exact | Pairs: T03 T04 T08 T10 T12 T14 T15 T17 T19 T23 T25 T27 T29. Placeholder payload is only `{"placeholder": true, "metric_or_topic": "<kind name>"}`, so it carries zero information. |
| D2 | Placeholders contradict the data (T25) | ✅ and worse | T25: `views +8%, calls +2%`. Across the 10 placeholder `perf_dip`/`perf_spike` triggers in the 100: **3 are directly contradicted** (e.g. a `perf_spike` where views −24% and calls −14%), 2 are too small to be a "spike", 5 hold on at least one metric. Only 1 is clean. T25's merchant also has `subscription.status = expired`. |
| D3 | Kind/category mismatches (T08, T29) | ✅ | **12 of 100 triggers look doubtful** under my mapping (recall → dentists, refill → pharmacies, trial → gyms): recall_due on gyms/pharmacies/salons, chronic_refill_due on gyms/restaurants/dentists, trial_followup on pharmacies. In the 30 pairs: T08 and T29 (the clear ones). |
| D4 | "Dr. Dr. Asha" | ✅ | 8 dentists have `owner_first_name` = "Dr. Rajan" (×2), "Dr. Asha" (×2), "Dr. Karthik", "Dr. Sameer", "Dr. Neha", "Dr. Priya". Seeds use "Meera" / "Bharat" (no prefix). |
| D5 | 13/30 pairs have no active offer; "(Tue-Thu)" | ✅ | 43 of 50 merchants have no active offer. `Buy 1 Pizza Get 1 Free (Tue-Thu)` is the only day-limited offer. Also: category offers have an `audience` (`new_user`, `repeat_user`, `senior`) — we should not pitch a `new_user` offer to a returning customer. |
| D6 | Triggers past `expires_at`; days must come from payload | ✅ | **99 of 100** are expired against today's clock (only `trg_002` DCI, deadline 2026-12-15, is alive). Rule: ignore `expires_at` for send/skip; never compute countdowns from any clock. |
| D7 | Customer rules | ✅ | 32/200 customers have `reminder_opt_in: false`; 1 has empty consent; **186/200 consent only to `promotional_offers`** (6 of the 9 customer pairs: T03 T04 T08 T14 T15 T29). Parent patterns: `"Aanya (parent: Sneha)"`, `"Karthik (parent: Sumitra)"`. Channels: `whatsapp_via_son`, `whatsapp_via_parent`. |
| D8 | Spelling variants | ✅ | Files use `vocab_taboo`, `avg_review_count`, top-level `merchant_id`, `top_item_id` / `alert_id` / `digest_item_id`. Docs show `taboos`, `avg_reviews`, `payload.merchant_id`, inline `top_item`. Only **4 of 100** triggers reference a digest item by id; the 5 placeholder `research_digest` triggers give no item at all, so the bot must choose the best item itself. |
| D9 | City-specific trends | ✅ | `"clear aligners delhi"` (dentists), `"men's haircut delhi"` (salons) would be wrong for a Mumbai/Pune merchant. |
| D10 | Averages called "median" | ✅ | `peer_stats.avg_*` everywhere; merchant signal is literally `ctr_below_peer_median`. We will say "peer average". |
| D11 | Case studies use facts not in data | ✅ + more | Not in dataset: Embassy Tech / RMZ Eco / Sigma Soft, "22 of your chronic-Rx customers", ₹1,420 / ₹240, phone 9876543210, Tue/Thu 6:30pm HIIT, **"-25 to -35%" and "2x conversion" (case 7)**, **"₹2,499 = 4 sessions + kit" (case 3)**. Case 5 pitches a Tue-Thu offer on a non-weeknight. |
| D12 | 30 pairs stop at `regulation_change` | ✅ | The 8 missing kinds are exactly the ones you listed. Plus `supply_alert` etc. have real payloads that the 30 pairs never exercise. |

### 2.2 `judge_simulator.py` traps — all confirmed

| # | Claim | Verdict |
|---|---|---|
| S1 | Constants inside the file | ✅ `BOT_URL` is line 24, `os.environ` is never read. |
| S2 | `all` scores nothing | ✅ `_all()` = warmup + 3 reply tests; none calls `_score_and_display`. Only `full_evaluation` / `phase2_short` score. |
| S3 | Default model names retired | ✅ consistent with what I know (`claude-3-5-sonnet-20241022`, `gemini-1.5-flash`, `llama-3.1-70b-versatile`). I will confirm against the provider's docs once you pick one. |
| S4 | Never pushes customers; replies on unknown conversations | ✅ |
| S5 | One merchant reused | ✅ `list(merchants)[0]` for all 3 reply tests. |
| S6 | Judge doesn't see digest/peers; silent fallback score | ✅ And the fallback is `min(10, 3 + 2×(number of numeric tokens))` for specificity and a flat 5 for the rest, so a number-heavy message gets a high fake score. |
| S7 | Restart between runs | ✅ |

### 2.3 NEW problems I found (not in your list)

| # | Finding | How I will handle it |
|---|---|---|
| N1 | **Weekday labels contradict ISO dates.** `trg_003` says "Wed 5 Nov" but `2026-11-05` is a Thursday ("Thu 6 Nov" is a Friday). `trg_017` says "Sat 3 May" but `2026-05-03` is a Sunday. The IPL date `2026-04-26` (case study: "Saturday") is a **Sunday**. | Compute the weekday from the ISO; if the label disagrees, **drop the weekday and keep "5 Nov, 6pm"**. Never print "Saturday" for the IPL match; say "not a weeknight" (that is what the payload says). |
| N2 | **The simulator loads only the seed files** (10 merchants, 25 triggers, 15 customers). It never touches `expanded/`, so even `full_evaluation` never sees the 30 canonical pairs or the placeholders. | I build `tools/run_pairs.py` that pushes everything (including customers) and produces `submission.jsonl`. Simulator = smoke test only. |
| N3 | The simulator's auto-reply test uses a **different conversation id every turn** (`conv_auto_1…4`) with the same text and the same merchant. Its intent check fails any reply containing "would you / do you / can you tell / what if / how about". | Auto-reply detection is per-merchant, not per-conversation. Action replies avoid those phrases (they are also bad style: they are qualifying questions). |
| N4 | **Generated customers are contradictory.** All generated ones have `first_visit 2025-09-01`, `last_visit 2026-04-01`, empty `services_received`, and a random `state`: T14 is a `customer_lapsed_soft` trigger on a `churned` customer; T15 on an `active` customer with 12 visits; T08 on a `new` customer with 5 visits. | Trust the **trigger kind** for "why now", never assert the customer's state or a duration. Only quote the `last_visit` date. |
| N5 | `language_pref` has 7 spellings: `en`, `english`, `hi`, `hi-en mix`, `te-en mix`, `ta-en mix`, `kn-en mix`. | One normaliser → `{base, mix}`. |
| N6 | **All 50 merchants list `hi`** in `languages`, but the 4 seed merchants who ever wrote to Vera (m_001, m_006, m_008, m_009) wrote pure English. | By your rule they stay English; the Hinglish touch applies to the other 46. |
| N7 | Generated merchants are thin: `offers`, `signals`, `review_themes`, `conversation_history` all empty, `customer_aggregate` has one number, `days_since_expiry` can be `null`, expired merchants still say `plan: Pro`. | Every field access is None-safe; messages for thin merchants lean on perf numbers vs peer averages and the category digest. |
| N8 | The atorvastatin recall has **3 versions of the manufacturer**: digest "manufacturer X", trigger "MfrZ", merchant history "X/Y by Mfr Z". Also `m_009` already told Vera "yes send me the list" on Apr 24, a promise we cannot keep (no dispensing records in the context). | Trigger payload wins. The message must be honest: "I can't see which of your customers got these batches; filter your billing by these two batch numbers; here's the customer note". |
| N9 | **Timeline is inconsistent.** Most triggers are late April 2026; T28's slots are November 2026; digest ids say `W17` but the source says "JIDA Oct 2026"; Priya's last visit (12 May) is after the Apr 24 conversation; `Diwali = 2026-10-31`, `days_until = 188`. | We never compute elapsed time, and never "correct" a date from memory. Payload values are quoted as given. |
| N10 | `perf_dip.vs_baseline: 12` has no unit, and Bharat's 30-day calls = 4 (so −50% vs 12 does not reconcile). | Quote only `delta_pct`; use `peer_stats.avg_calls_30d` (also 12) for the peer comparison, clearly labelled as a peer average. |
| N11 | Docs disagree on several contract points: re-posting the same version ("no-op" in §2.1 vs **409** in Example 1.5); first auto-reply (`wait 14400` in Ex 2.5 vs "send one nudge" in Ex 4.1); URLs ("allowed" vs −3); `cta` vocabulary (brief: YES/STOP; examples: 5 values); latency (30/15/10/5/2 s). | 409 on same version; your auto-reply policy; no URLs; the 5 `cta` values from the examples; target <5 s, hard 8 s. |
| N12 | A `customer`-scoped trigger arrives for a customer that was never pushed (always true in the simulator). | Skip (no action) and log the reason. We never invent a customer. |

---

## 3. Architecture

### 3.1 Picture

```
POST /v1/context ─► Context Store (versioned, atomic, in memory)
                         │  (trigger arrives → background pre-compose)
POST /v1/tick ──────────►│
  available_triggers     ▼
        ┌──────── Decision Engine (plain code, no LLM) ───────────┐
        │ resolve (cat, merchant, trigger, customer, digest item) │
        │ gates: opt-out, wait, suppression, consent, mismatch    │
        │ evidence check (trigger vs merchant numbers)            │
        │ pick lead + ≤2 support facts, lever, CTA, language,     │
        │ sender  →  Decision + FactSheet (each fact has a source)│
        └───────────────┬─────────────────────────────────────────┘
                        ▼
              Writer (LLM, temp 0)  ── sees ONLY fact sheet + voice + playbook
                        ▼ strict JSON {body, cta}
              Validator (code): numbers/dates/names ⊂ fact sheet, no URL,
                        no taboo, one CTA, language, not a repeat
                 pass ─►│◄─ fail: 1 retry with the errors, then ▼
                        │                              Fallback Composer (code)
                        ▼                                       │
              rationale built from Decision (never from LLM) ◄──┘
                        ▼
              Cache (key = hash of context versions) ─► action

POST /v1/reply ─► Classifier (regex/rules) ─► state machine ─► (LLM only for wording) ─► validator
```

### 3.2 Files

```
bot.py                    compose(category, merchant, trigger, customer=None) -> {body,cta,send_as,suppression_key,rationale}
                          (+ lazy `app` so `uvicorn bot:app` works)
server.py                 FastAPI: 5 endpoints + teardown, 400-not-422, deadlines, background pre-compose
conversation_handlers.py  respond(state, merchant_message)  (thin public wrapper over vera/replies.py)
vera/store.py             versioned store, healthz counts, teardown
vera/normalize.py         spelling variants, None-safety, owner salutation, language_pref, weekday-safe dates
vera/evidence.py          trigger-vs-data checks, offer/consent/customer rules, city-scoped trends
vera/playbooks.py         per-trigger-kind policy TABLE (data, not 26 if-branches)
vera/decide.py            Decision + FactSheet
vera/writer.py, llm.py    prompt + strict JSON; provider adapter from env vars; concurrency limit
vera/validator.py         every check listed in §5
vera/fallback.py          deterministic composer, per kind + generic
vera/replies.py           classifier + state machine
tools/run_pairs.py        push dataset → /v1/tick → submission.jsonl
tools/grade.py            strict grader that sees the FULL context
tools/stress.py, tools/load_test.py
tests/                    pytest (see §8)
```

### 3.3 Where I refine your blueprint (and why)

1. **Playbooks are a table, not code.** One dict per trigger kind: what the lead is, which fields are required, what to do if the payload is a placeholder, which lever, which CTA, which anti-pattern. Easier to explain in an interview and easier to extend for kinds we have never seen.
2. **The Decision carries `must_include` (the lead fact) and `must_not_say`.** The validator then checks that the lead is really in the body. This is what makes the rationale truthful: the rationale is *printed from the Decision*, and the validator proves the body follows the Decision.
3. **Evidence grading** (`confirmed / weak / contradicted / unverifiable`) for every trigger-vs-data pair. It drives both "send or skip" and "which story to tell" (T25 → "your numbers are actually fine, here is the real gap").
4. **One judge clock.** Timestamps come only from `now` / `received_at` / `delivered_at` (needed for 24 h waits and the 30-day opt-out). Never `datetime.now()`. In the real harness these are simulated time; in the simulator they are real time. Both work.
5. **Fallback first.** I write `fallback.py` before `writer.py`. The LLM is then an upgrade, and I can *measure* how much it adds.

**Alternatives I considered and rejected**

| Design | Why not |
|---|---|
| One big prompt with the raw 4 contexts | Best raw fluency but invents numbers, unstable across runs, useless when the API is down. |
| Pure templates | Safe but reads like a template (a named rejection reason in the FAQ). Kept only as the fallback. |
| Agent with tool calls | Latency and rate-limit risk with 20 actions per tick; no accuracy gain over a pre-built fact sheet. |

---

## 4. Decision policy (how the bot thinks)

### 4.1 Resolve (never crash on missing data)
`trigger.merchant_id` ‖ `trigger.payload.merchant_id`; category by `merchant.category_slug`; digest item by `top_item_id` | `alert_id` | `digest_item_id` | inline `top_item`; `taboos` ‖ `vocab_taboo`; `avg_reviews` ‖ `avg_review_count`. Unknown category → neutral collegial voice. Every `None`/missing value is "not available", never "0".

Salutation: dentists → "Dr. X" (if `owner_first_name` already starts with "Dr", use as is); others → first name; none → business name/"team".

### 4.2 Gates (send / skip) — checked in this order
1. Merchant opted out (STOP / not interested) within 30 judge-days → skip.
2. Merchant in a `wait` window → skip.
3. `suppression_key` already used → skip. (Also dedupes the same trigger listed in many ticks.)
4. Customer trigger: customer unknown → skip; `reminder_opt_in == false` or consent empty → skip.
5. Kind unusable for this category and no safe adaptation (e.g. refill for a dentist) → skip in `/tick`. (Offline `compose()` still returns the safe adaptation, see 4.5.)
6. 3 unanswered nudges in a row (history + ours) and urgency < 5 → skip.
7. Evidence `contradicted` and no better lead exists → skip.
8. Per-merchant cooldown: max 1 merchant-facing message per tick, and a minimum gap between proactive messages (default 30 judge-minutes, env-tunable, bypassed by urgency ≥ 4).

`expires_at` is **not** a gate (D6). `available_triggers` is trusted.

### 4.3 Evidence check
- `perf_dip`: confirmed if the worst of `views_pct` / `calls_pct` ≤ −10%; contradicted if both ≥ 0. `perf_spike`: mirror. When confirmed on one metric only, we name that metric.
- Real payload `delta_pct` is quoted as given but also compared with `delta_7d`; if they disagree, quote the payload number and *do not* add the other.
- `renewal_due` vs `subscription.status`: expired → treat as winback; trial → trial-ending.
- Offer claims: only `status == "active"`. Catalog items may be proposed, labelled "suggestion", never "your offer". Day limits like "(Tue-Thu)" are respected.
- Trend queries containing a city name are used only if it matches the merchant's city.

### 4.4 Lead signal, supports, lever
Exactly one lead = the strongest *verifiable* reason to message now; at most two supports. The lead is chosen by the playbook, with evidence grade as a tiebreaker. Lever (one per message): specificity · loss aversion · effort externalisation · curiosity · reciprocity · asking the merchant · single binary commitment. Social proof ("3 dentists nearby…") is **banned** unless the number is in the context.

### 4.5 Playbook table (one line per kind; all 26 seen + generic)

| Kind | Lead | Placeholder handling | Judgement / anti-pattern | CTA |
|---|---|---|---|---|
| research_digest | digest item (+n, source) tied to merchant's own cohort | pick best item by overlap with signals/offers/themes; research > others | cite source exactly | open_ended |
| regulation_change | rule + effective date + what to check | n/a (needs item) | no countdown from a clock | binary_yes_no |
| cde_opportunity | event + date + credits + fee | n/a | weekday computed from ISO | binary_yes_no |
| competitor_opened | **merchant's own strength** (rating/reviews/themes/offers) | no name/offer/distance invented | **never a price war**; competitor facts only if in payload | open_ended |
| perf_dip | the drop, verified | evidence grade decides | if contradicted: "your numbers are fine/up", pivot to the real gap | binary_yes_no |
| perf_spike | the rise + `likely_driver` if given | same | do not oversell +2% | open_ended |
| seasonal_perf_dip | "this dip is normal" + shift to retention | uses digest/seasonal_beats | no ad spend; **no invented "-25 to -35%"** | binary_yes_no |
| milestone_reached | milestone + gap (arithmetic) | no metric → use the largest verifiable merchant number instead, say so in rationale | effort externalisation (draft the review ask) | binary_yes_no |
| review_theme_emerged | theme + count + quote | use `merchant.review_themes`; none → skip | negative theme → fix, not defence | binary_yes_no |
| dormant_with_vera | one fresh concrete fact | same | no guilt-trip about silence | open_ended |
| winback_eligible | expiry + dip + lapsed customers | numbers only if present | no price unless given | binary_yes_no |
| renewal_due | days left + plan (+ amount if given) | read from `subscription` | status-aware (see 4.3) | binary_yes_no |
| curious_ask_due | a *sharp* question with a guess from the merchant's own offers/themes | same | "asking the merchant" lever | open_ended |
| festival_upcoming | festival + days_until from payload | no festival → use category seasonal beat, never name one | early (188 d) → plan-ahead, not a promo push | open_ended |
| category_seasonal | the trend numbers from payload + shelf action | use digest | | binary_yes_no |
| supply_alert | batches + molecule + manufacturer (trigger) + source | n/a | **no invented affected-customer count**; honest about the customer list | binary_yes_no |
| gbp_unverified | verification path + estimated uplift (from payload) | | we cannot verify for them | binary_yes_no |
| ipl_match_today | match + **not a weeknight** + digest (−12% / +18%) | | **advise against a match-night promo**; BOGO is Tue-Thu so not today | open_ended |
| active_planning_intent | **the draft itself, now** | topic from payload; prices only from active offers (+ labelled suggestions) | no qualifying questions; no invented places | binary_confirm_cancel |
| recall_due / customer_lapsed_* / trial_followup / wedding_package_followup / appointment_tomorrow / chronic_refill_due | customer-facing, see 4.6 | no appointment time/medicine/festival invented | | slot → multi_choice_slot; else binary_yes_no |
| *unknown kind* | generic: strongest merchant fact + best digest item | | never claims an event | open_ended |

### 4.6 Customer-facing rules
- `send_as = merchant_on_behalf`, speaks as the business, **no medical claims**, no "guaranteed/cure".
- Recipient: `"X (parent: Y)"` → write to **Y** about X. `whatsapp_via_son` / `via_parent` → address the relative ("Namaste, Sharma ji ki…").
- Consent: scope covers the purpose → normal; scope is only `promotional_offers` → **light mode**: short, non-clinical, no "overdue/due" language, always an easy opt-out line ("Reply STOP to opt out"). Tradeoff goes in the README.
- Language = `language_pref` exactly (`hi` → Roman Hindi; `xx-en mix` → English with that language's greeting and a few safe words; `en`/`english` → English only).
- Offers: only `active` merchant offers whose catalog `audience` fits (no `new_user` offer to a returning customer).
- Slots: only `available_slots` from the trigger; `multi_choice_slot` with "Reply 1 or 2".
- Mismatch adaptations (offline compose only): `chronic_refill_due` on a dentist → light check-in since the last visit date; `recall_due` on a gym → light "we haven't seen you since …" using an `audience: all` offer if one is active. **Never a medicine, never a clinical word.**

### 4.7 Tick ranking
`score = 10·urgency + 8·(real payload) + 4·(evidence confirmed) + 5·(new since last tick or version > 1) − 6·(weak) − 10·(contradicted)`; ties broken by trigger id so the output is deterministic. Take the best trigger per merchant, then the top 20 overall.

---

## 5. Validator and fallback

**Validator (code), runs on LLM output *and* on fallback output (as a test):**
1. Every digit sequence (₹ amounts, %, counts, dates, times, batch numbers) ∈ fact-sheet numbers or the engine's *derived* numbers (simple arithmetic, each with provenance, e.g. `150 − 145 = 5`).
2. Proper nouns / capitalised tokens ∈ fact-sheet text ∪ a small allow-list (WhatsApp, Google, Vera, YES, STOP, CONFIRM…).
3. No URL, no `www`, no `.com`.
4. No taboo word (category `vocab_taboo`) and no global taboos (guaranteed, cure, miracle, 100% safe…).
5. Exactly one CTA, in the last sentence, matching the declared `cta` type.
6. Language check against the normalised `language_pref` / merchant mode.
7. Length 2–5 sentences for first messages.
8. Lead fact present. No "re-introduction" after message 1. Not identical to any earlier body for this conversation/merchant.
9. No claim of an action we cannot do ("sent", "published", "booked", "attached" in past tense).
10. Similarity to the 10 case-study bodies below a threshold (character 5-gram Jaccard).

On failure: one retry with the error list, then the fallback.

**Fallback composer:** builds sentences from the fact sheet with phrase pools per category voice and per language mode, rotating by a stable hash of (merchant, trigger) so two merchants never get the same sentence skeleton. Target: it should read like a person, not a mail-merge. This is the thing that is submitted if there is no LLM.

---

## 6. Reply policy (deterministic classifier first, LLM only for wording)

State kept per conversation **and** per merchant (auto-reply count, last bodies, opt-out-until, language, pending action + draft, turn count).

| Input | Detection | Response |
|---|---|---|
| Auto-reply | canned EN/HI phrases ("thank you for contacting", "our team will respond", "aapki jaankari ke liye shukriya", "main ek automated assistant hoon"…) **or the same long text again from this merchant, even in another conversation** | 1st: `send` one short line for the owner + yes/no. 2nd: `wait` 86400. 3rd: `end`. A real message resets the count. Short texts like "ok" / "yes" are never treated as auto-reply. |
| STOP / not interested | words incl. Hinglish ("band karo", "nahi chahiye") | `end`; no proactive send for 30 judge-days. A later clear positive intent lifts it. |
| Abuse, no stop request | profanity list EN/HI | `send` one calm line, back on topic, offer STOP. |
| Commit ("ok let's do it", "haan kar do", "go ahead", "chalo") | intent patterns | `send` the **draft inline** + one CONFIRM ask. No qualifying question, none of the simulator's red-flag phrases. |
| Off-topic (GST, tax, loans…) | topic list | one-line decline + return to the original topic. |
| Question about our facts | fact-lookup against the stored contexts | answer from context, or "I don't have that". |
| Later / busy | "abhi busy", "kal baat karte", "later" | `wait`. |
| Customer "1" / "2" | digit + pending slots | confirm exactly that slot (merchant-on-behalf wording; no "booked" claim beyond what the merchant's team will do — phrased as "we'll hold it"). |
| Language switch | script/word detection per turn | mirror it. |
| Turn ≥ 5 | | graceful wrap-up. |

Unknown `conversation_id` / missing `merchant_id`: resolve by merchant message history; if still unknown, use a safe generic handler. Never 422/500.

---

## 7. API and operations

- **Contract:** exactly as your section 4. `422 → 400` via an exception handler. `healthz` counts distinct context ids per scope and is all zero at start (nothing preloaded).
- **Latency:** compose all actions concurrently; per-LLM-call timeout 6 s; a global 8 s deadline per request after which every unfinished action uses the fallback. Pre-compose in the background when a trigger arrives so `/tick` is mostly cache hits.
- **Cache:** key = hash(category v, merchant v, trigger v, customer v, composer version). Any new version → miss. Same inputs → same bytes (temperature 0 + cache).
- **Rate limit:** 20 actions in one tick = up to 20 LLM calls. A semaphore (default 8 in flight) + 429 backoff + fallback. I will read your provider's real limit before choosing the number.
- **Privacy:** the only outbound traffic is to the LLM provider. Teardown wipes store, cache, conversations, suppression and opt-out state.
- **Metadata:** `team_name`, `team_members`, `contact_email`, `model`, `version` from env vars.
- **Single process, single worker.** In-memory state.

---

## 8. Test plan (pytest, plus tools)

| File | Covers |
|---|---|
| `test_api_contract.py` | zero healthz at start; 200 / 409 (same & lower version) / 400 (bad scope, bad JSON, missing fields — never 422); atomic replace; teardown wipes everything; tick ≤ 20, all fields present, new `conversation_id`; reply with/without `merchant_id`; unknown `conversation_id`; metadata from env. |
| `test_traps_data.py` | one test per row D1–D12 and N1–N12 (placeholder never invents; T25 contradiction; T08/T29 adaptation; "Dr. Dr."; inactive offer never claimed; Tue-Thu; expired trigger still sent; countdown from payload; parent/via_son; opt-out; empty consent; spelling variants; city-specific trend; avg vs median; case-study facts absent; 8 untested kinds; weekday mismatch). |
| `test_validator.py` | each check has a pass and a fail case, including injected URL, invented number, taboo word, two CTAs, wrong language. |
| `test_fallback.py` | with **no LLM at all**: all 30 pairs + all 100 triggers pass the validator; no two bodies near-identical. |
| `test_replies.py` | every scenario in `api-call-examples.md` (2.4–2.7, 4.1–4.3) + Phase 4 of the testing brief + the simulator's own sequences; **Hindi and Hinglish variants** of auto-reply, stop, commit, busy, abuse, off-topic; state resets; merchant-level auto-reply count across conversations. |
| `test_determinism.py` | same input → same bytes; new version invalidates cache; replays don't resend. |
| `test_unseen.py` | invented merchants/digests/kinds, missing fields, `None`s, giant payloads, unicode: no crash, no invented fact. |
| `test_similarity.py` | below threshold against the 10 case studies. |
| Tools | `run_pairs.py` → `submission.jsonl` (30 lines); `grade.py` strict full-context grader (LLM if we have a key, else me, with the criteria written down first); `load_test.py` = 20 triggers per tick at 10 req/s; simulator `full_evaluation` against local and public URL. |

I will only report scores that I actually ran, and I will show raw messages next to every number.

---

## 9. Deployment (decision needed before Phase 7)

Requirements: always on for weeks, one instance, not serverless, no cold start. A free tier that sleeps will fail healthz. Options I will price against current provider pages **before** recommending one:

| Option | Rough cost | Note |
|---|---|---|
| Small VPS (Hetzner / DigitalOcean / Lightsail) + Docker | ~$4–6/month (≈ ₹350–500) | most control; I'd add Caddy for HTTPS |
| Render "Starter" web service | ~$7/month | always on, easy deploy; no sleep on paid tier |
| Fly.io one small machine (min 1, no auto-stop) | ~$2–5/month | needs `auto_stop_machines = false` |

The number above is from memory and **will be re-verified**; I'll give you the exact figure and the total for ~4 weeks before spending anything. Your laptop + a tunnel is not acceptable (must stay up for weeks).

---

## 10. Phases (I stop after each one and show real output)

| Phase | Deliverable | What you will see |
|---|---|---|
| 1 | this plan | ← you are here |
| 2 | store + normalise + evidence + decision engine + **fallback composer**; `bot.compose()` | all 30 pairs rendered with **no LLM**, plus the decision/rationale next to each |
| 3 | validator + LLM writer + cache; API server | same 30 pairs with LLM; diff vs fallback; validator report |
| 4 | reply state machine + `conversation_handlers.py` | transcripts for all Phase-4 scenarios, EN/Hindi/Hinglish |
| 5 | pytest suite, stress, load test | green output + the stress cases I invented |
| 6 | grading + rewrite loop; `submission.jsonl` | per-message grades with reasons, the weakest ones rewritten |
| 7 | deploy + smoke tests on the public URL | base URL |
| 8 | README (1 page), DESIGN_NOTES.md (Hinglish, with interview Q&A), `.env.example`, `Dockerfile` | |

`DESIGN_NOTES.md` is written progressively: after each phase I add the decisions of that phase in simple Hinglish, so you learn as we go.

---

## 11. What I need from you

1. **LLM:** which provider's API key do you have (Anthropic / OpenAI / Gemini / Groq / DeepSeek / OpenRouter), free or paid tier? I will pick the model from that provider's current docs and check its rate limit against 20 concurrent actions. The key goes only in your local `.env` and in the host's secret store, never in git or in a file I print.
2. **`/v1/metadata`:** team name, member name(s), contact email (env vars).
3. **Hosting budget:** are ~₹350–600 / month for ~4 weeks acceptable?
4. **Three policy choices I made that you may want to flip:**
   a. 30-judge-minute minimum gap between proactive messages to the same merchant (bypass for urgency ≥ 4). Fewer but better messages.
   b. In `/tick`, mismatched kinds (refill for a dentist) and unknown customers are **skipped**, while offline `compose()` still returns a safe adapted message for `submission.jsonl`.
   c. A later clear "yes" from a merchant who said STOP lifts the 30-day block; a neutral message does not.
