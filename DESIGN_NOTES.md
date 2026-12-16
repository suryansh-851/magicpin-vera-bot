# DESIGN_NOTES.md — Vera bot ke decisions (simple Hinglish)

Ye file har phase ke saath badhti hai. Interview mein ye sab explain karna aana chahiye, isliye har decision ke saath "kyun" likha hai.

---

## Phase 1 — Plan (approved)

**Core idea:** code decide karta hai, LLM sirf likhta hai, code phir check karta hai.

```
context store → decision engine (code) → fact sheet → writer (LLM ya fallback) → validator → action
```

- **Fact sheet** = wo saari baatein jo message mein aa sakti hain, har ek ke saath uska source path (`merchant.performance.delta_7d.calls_pct`). Message mein koi number/date/naam jo fact sheet mein nahi, wo reject.
- **Rationale** LLM se nahi, Plan ke notes se banta hai. Isliye rationale hamesha sach hota hai (jo decision hua wahi likha hai).
- **Fallback pehle bana**, LLM baad mein. Matlab LLM key na ho ya API down ho, tab bhi 30/30 valid messages milte hain.

### Data ke jaal (traps) jo verify kiye
| Trap | Kya mila | Hum kya karte hain |
|---|---|---|
| Placeholder triggers | 75/100 triggers ka payload khaali (`{"placeholder": true}`) | Payload se kuch nahi lete; merchant ka apna data use karte hain |
| Placeholder data se ulta bolta hai | T25: "perf_dip" par views +8%, calls +2% | Evidence grade: confirmed / weak / contradicted / unverifiable. Contradicted → sach batao aur pivot karo |
| Kind × category mismatch | recall_due gym ko, refill dentist ko | Light check-in (sirf last visit date), koi medicine/clinical word nahi |
| "Dr. Dr. Asha" | 8 dentists ke naam mein "Dr." pehle se hai | `salutation()` check karta hai |
| Expired triggers | 99/100 expired (real clock se) | `expires_at` ignore; din hamesha payload se, clock se kabhi nahi |
| Weekday vs date | "Wed 5 Nov" ke saath ISO 2026-11-05 (jo Thursday hai) | Weekday hata dete hain jab mismatch ho |
| Consent | 186/200 sirf `promotional_offers` | Light mode: chhota, non-clinical, opt-out line ke saath |
| Averages "median" bole jaate hain | `avg_*` fields | Hum "average" bolte hain |

---

## Phase 2 — Decision engine + fallback composer (bina LLM ke)

### Files aur unka kaam
| File | Kaam |
|---|---|
| `vera/store.py` | Versioned in-memory store. Same/lower version → `stale`. Replace atomic (ek dict assignment, lock ke andar) |
| `vera/normalize.py` | Safe get, spelling variants (`vocab_taboo`/`taboos`), salutation, language, dates, Indian number format |
| `vera/facts.py` | FactSheet (+ numbers/dates jo validator ko chahiye) |
| `vera/evidence.py` | Trigger vs data ka grade, offers (sirf `active`), consent mode, kind↔category fit, city-scoped trends |
| `vera/levers.py` | Merchant ke apne numbers se "verifiable reasons" (calls down, peer gap, no offer, review theme…) |
| `vera/kinds_merchant.py` / `kinds_customer.py` | Har trigger kind ka planner → `Plan` (lead, supports, ask, notes) |
| `vera/playbooks.py` | **Table**: kind → kaun (merchant/customer) → kaunsa planner. Naya kind = ek row |
| `vera/decide.py` | Gates (consent, customer missing), planner call, rationale, conversation_id, suppression_key |
| `vera/fallback.py` | Plan → final text (sirf assembly) |
| `vera/validator.py` | Final gate: URL, number/date/naam ⊂ fact sheet, taboo, ek CTA, length, language, action-claims |
| `bot.py` | `compose()` — HTTP server bhi yahi use karega |

### Decisions
1. **Ek lead + max 2 supports.** Zyada data ek WhatsApp mein overload hai.
2. **Judgement > restatement.** Competitor aaya → price war nahi, apni strength. IPL non-weeknight → promo skip karne ki salah. Seasonal dip → "normal hai", retention pe shift.
3. **Honest about actions.** "Draft kar doon?" bolte hain, "bhej diya" kabhi nahi. Planning intent mein draft message ke andar hi hota hai.
4. **Customer-facing = merchant ki taraf se.** `Aanya (parent: Sneha)` → Sneha ko likhte hain. `via_son` → "Sharma ji ki…".
5. **Dentist (clinical tone) mein Hinglish nahi**, baaki merchants jinki languages mein `hi` hai unko halka Roman Hinglish.
6. **Placeholder festival/competitor/appointment** → naam, date, jagah kuch invent nahi; sirf wahi bolte hain jo kind se pakka hai.
7. **Customer light mode ka tradeoff (README mein bhi jayega):** promo-only consent par hum reminder bhejte hain lekin light aur opt-out ke saath. Agar judge strict hota to "none" better hota; hum reminder ko transactional maante hain.

### Jo bugs validator + 100-trigger sweep ne pakde (real examples)
- Business name "Studio11" ka `11` "invented number" ban gaya → merchant ke naam/jagah ke digits allowed.
- `AT2024-1102` batch number lead check mein fail → batch ids ko token-wise match karte hain.
- "Dr." par sentence split ho raha tha → abbreviation-aware splitter.
- `skin_prep_program_30day` raw label message mein aa raha tha → `human_label` ab "30-day skin prep program" deta hai.
- Hinglish opener "Ek …" comma ke baad capital tha → opener hamesha lower-case.

### Likely interview questions
**Q. LLM kyun nahi sab kuch karta?** Hallucination aur instability. Code facts decide karta hai, LLM sirf wording; validator har number ko source se match karta hai.
**Q. Placeholder triggers kaise handle kiye?** Payload ko information maante hi nahi. Kind ko trust karte hain lekin merchant ke data se evidence check karte hain; contradiction par sach bolte hain.
**Q. Fallback kyun pehle?** Taaki system LLM ke bina bhi valid ho aur hum measure kar sakein ki LLM kitna add karta hai.
**Q. Rationale kaise sach rehta hai?** Wo Plan ke notes se print hota hai, LLM se nahi.
**Q. Naya trigger kind aaye to?** `playbooks.get()` generic planner deta hai: koi event claim nahi, merchant ka sabse strong verifiable number + best digest item.
**Q. Consent kaise?** Teen modes: none (message nahi), full (scope match), light (sirf promo scope → chhota + opt-out).

---

## Phase 3 — LLM writer, validator retry, cache, FastAPI server

### Pipeline (ek message ka safar)
```
/v1/tick → gather (gates) → rank → select (≤20) → [har ek ke liye, parallel, deadline ke saath]
           decide() ne pehle hi FALLBACK text bana rakha hai
           → cache hit?  haan → wahi (cache key = context versions ka hash)
           → LLM wording (JSON) → validator → fail ho to 1 retry (errors dikha ke) → phir bhi fail → FALLBACK
```
Fallback text LLM se **pehle** ready hota hai. Isliye LLM slow ho, down ho, rate-limit ho ya galat likhe: server phir bhi time pe jawab deta hai.

### Decisions
1. **Provider = Anthropic, official `anthropic` SDK.** Model `LLM_MODEL` env var se (koi naam code mein hard-coded nahi, retired-model trap se bachne ke liye). Fast + sasta model chahiye kyunki ek tick mein 20 messages parallel banane hain.
2. **"Temperature 0" mumkin nahi.** Current Claude models `temperature` ki non-default value reject karte hain (400). Isliye stability ye cheezein deti hain: structured JSON output (`output_config.format`), fact-sheet-only prompt, validator, cache (same context → same message), aur deterministic fallback. Interview mein ye honestly bolna.
3. **Structured output + effort low.** `output_config = {effort: low, format: json_schema}`. Agar model inme se koi option reject kare (400), adapter us option ko ek baar hata ke dobara try karta hai aur yaad rakhta hai.
4. **LLM sirf wording likhta hai.** Use sirf fact sheet, plan (lead + ek ask + `must_include` numbers), category voice, language rule aur ek *reference draft* milta hai. Raw merchant/customer records kabhi nahi (test: `SECRET-PHONE` aur history text prompt mein nahi jaata).
5. **Prompt injection ka 3-layer bachav.** (a) `sanitize()` har input se URL hata deta hai aur "ignore all rules" jaise strings drop karta hai; (b) review quotes prompt mein `<data>…</data>` mein jaate hain aur system prompt bolta hai ye instruction nahi hain; (c) validator URL/markup/invented numbers pakad leta hai. Test ne asli hole pakda tha: pehle fallback review quote ke andar ka URL copy kar leta tha.
6. **Cache invalidation by construction.** Key = hash(composer version, model, trigger/merchant/category/customer ke versions). Naya version → naya key → purana message kabhi serve nahi hota. Transient API failure ka fallback cache nahi hota (agle tick pe LLM phir try hota hai).
7. **Pre-compose.** Trigger `/v1/context` se aate hi background mein LLM message ban jaata hai; tick pe wo cache hit hota hai. Agar abhi bhi in-flight hai to tick usi task ka wait karta hai (deadline tak).
8. **Deadline 8 s.** Tick `asyncio.wait(timeout)` lagata hai; jo tasks time pe nahi aaye unka fallback text jaata hai. Upar se `wait_for(deadline+1)`; koi bhi exception → `{"actions": []}` (valid jawab).
9. **Tick policy (approved):** ek merchant ko ek tick mein max 1 merchant-facing message (+ max 1 customer-facing); 30 judge-minutes ka min gap (urgency ≥ 4 bypass); 3 unanswered nudges ke baad ruk jao (urgency 5 chhod ke); suppression key `(merchant, customer, key)` ke hisaab se kabhi reuse nahi (category-level keys jaise `research:dentists:2026-W17` sab dentists ko block na karein); wahi trigger do baar kabhi nahi; ≤20 actions; score = 10·urgency + 8·real payload + 4·confirmed + 5·new − 6·weak − 10·contradicted.
10. **ID aliases.** Docs mein `m_001_drmeera` aur `m_001_drmeera_dentist_delhi` dono dikhte hain. Store exact id → payload ke andar ka id → unique prefix match, is order mein resolve karta hai (koi sample ID code mein nahi).
11. **Contract.** 400 (never 422) bad body par; 409 stale version; healthz startup pe sab zero; teardown sab wipe; `/v1/reply` aur `/v1/tick` kabhi 422/500 nahi dete.
12. **Case-study similarity check** validator mein (word-4gram ≥ 0.30 ya char-5gram Jaccard ≥ 0.55 → reject). Hamare 30 messages ka max 0.09 / 0.25 hai.
13. **`/v1/reply`** Phase 3 mein placeholder tha; poora state machine Phase 4 mein bana (neeche).

### Jo abhi VERIFIED nahi hai (honest)
Asli Anthropic API ko ek bhi call nahi gayi (key nahi thi). LLM path fake clients se test hua hai (request shape, error mapping, retry, fallback). Key milte hi `tools/llm_check.py` chalana hai: wo key + model + parameters ko ek real round-trip se check karta hai.

### Likely interview questions
**Q. LLM fail ho jaye to?** Fallback text pehle se ready hai; 8 s deadline pe wahi jaata hai. Test: LLM ko 30 s sleep karaya, tick 5 s se kam mein jawab deta hai.
**Q. LLM ne number invent kiya to?** Validator har number ko fact sheet se match karta hai; fail → errors ke saath 1 retry → phir fallback. Test: "Over 500 shops joined" reject hota hai.
**Q. Prompt injection?** Teen layers (sanitize, `<data>` tags, validator). Aur LLM ko raw records dikhte hi nahi.
**Q. Cache kyun, aur stale kaise nahi hota?** Same context → same message (temperature na hone ki bharpai) aur latency. Key mein context versions hain, to naya version = naya key.
**Q. 20 parallel LLM calls ka rate limit?** Semaphore (default 8), SDK ka 1 retry 429 pe, aur deadline; phir bhi fail → fallback. Tier ke hisaab se `LLM_CONCURRENCY` badhao/ghatao.


---

## Phase 4 — `/v1/reply` state machine

### Ek reply ka safar
```
message aaya → conversation dhundho (id → warna us merchant ki latest thread ka topic → warna store se best topic → warna generic)
            → classify (vera/intents.py, sirf regex, koi LLM nahi)
            → move chuno (vera/replies.py)  → body facts se banao (vera/drafts.py)
            → validator → body repeat to nahi → (optional) LLM sirf PEHLA sentence reword kare → jawab
```
Poora raasta bina LLM ke chalta hai. LLM aaye to bhi sirf opening sentence badal sakta hai; poori body validator se dobara guzarti hai, shak ho to deterministic text jeet-ta hai.

### Files
| File | Kaam |
|---|---|
| `vera/intents.py` | Classifier: stop, hostile, auto_reply, commit(+asks), later, decline, off_topic, identity, slot, reschedule/cancel, question, thanks, other. EN + Roman Hinglish + Devanagari (chhoti transliteration table). |
| `vera/drafts.py` | "Yes" ka matlab kya deliver karna hai: Google post, WhatsApp (winback / retention / review-ask / supply / status), review reply, note, checklist, verify steps, plan, summary. Sab sirf stored facts se. Plus factual-question lookup. |
| `vera/replies.py` | State machine + per-merchant / per-conversation memory + validate + repeat-guard + optional LLM polish. |
| `conversation_handlers.py` | Brief wala `respond(state, merchant_message)`: wahi logic, bina HTTP ke. |
| `server.py` | `/v1/reply` ab `replies.handle()` ko 8 s deadline ke saath chalata hai. |

### Moves (kaun sa input → kya jawab)
| Input | Jawab |
|---|---|
| Auto-reply (canned EN/HI, ya wahi lamba text dobara) | 1st: `send` — owner ke liye ek chhoti line + yes/no; 2nd: `wait 86400`; 3rd+: `end` (3 din hold). Real message ladder reset karta hai; naya proactive message bhi. |
| "stop / not interested / band karo / बंद करो" | `end`, 30 din tak koi proactive message nahi. |
| Gaali / gussa (stop ke bina) | Ek chhota apology (`cta none`), phir 30 din silence. |
| "ok let's do it / haan kar do / चलो" | Pehle sawaal band: draft **inline** + ek `Reply CONFIRM`. Qualifying words ("would you", "do you"…) kabhi nahi. |
| "send the abstract + draft the WhatsApp" | Dono: pehle key points (aur honest line "poora document mere paas nahi, attach nahi kar sakta"), phir draft. |
| CONFIRM draft ke baad | "Draft final hai, copy karke post kar lijiye" — kabhi "sent/published" nahi bolte. |
| GST / loan / legal / chit-chat | Ek line mein decline ("your CA"), phir original ask word-for-word wapas. |
| "kitne calls / kaun se offers live / source kya hai" | Merchant ke **latest** record se jawab, sirf poochi hui cheez; data nahi to "mere paas nahi hai, andaza nahi lagaunga". |
| "abhi busy / kal baat" | `wait` (kal=86400, shaam=4h, default 2h); tick us merchant ko tab tak nahi chhuta. |
| "no thanks" | `end`, bina 30-din block ke (3 din hold). |
| Turn ≥ 5 pe faltu baat | Ek graceful wrap-up, phir `end`. |
| Customer "1"/"2" | Wahi slot, "we'll hold it" (kabhi "booked" nahi); "CONFIRM" appointment ka thank-you; "reschedule" → din+time poocho; STOP → us customer ko kabhi nahi bhejte. |

### Decisions (kyun)
1. **Classifier regex, LLM nahi.** Stop / auto-reply jaise safety-critical decisions deterministic aur testable hone chahiye; LLM kabhi stop ko "samajh" ke ignore na kare.
2. **Auto-reply ladder merchant-level hai, conversation-level nahi.** Simulator har turn pe naya `conversation_id` bhejta hai; conversation-level counter kabhi 3 tak nahi pahunchta.
3. **Ladder ka pehla step `send`, `wait` nahi.** Judge ke examples mein 2.5 (wait 4h) aur 4.1 (send → wait → end) alag hain; top-10 replay 4.1 pe hota hai, isliye wahi follow kiya.
4. **Commit pe draft deliver karte hain, "main bhej deta hoon" nahi.** Hamare paas WhatsApp/Google se bhejne ka integration nahi hai; brief bolta hai "never claim sent". Isliye "draft yahan hai, edit karke post kijiye; CONFIRM likho to final".
5. **Draft sirf facts se.** Offer title merchant ke active offers se, review praise sirf `pos` theme ≥ 3 mentions pe, supply note recall fact se (merchant-facing "no safety risk" summary customer ko nahi jaati). Merchant ka free-text kabhi draft mein copy nahi hota (injection + URL bachav).
6. **Unknown conversation kabhi fail nahi.** Wahi merchant ki latest thread ka topic; wo nahi to store ke us merchant ke triggers mein se sabse "draftable" (post/note/checklist > renewal/verify); wo bhi nahi to generic post draft; merchant bhi unknown ho to draft nahi, naam + offer poochte hain (kuch invent nahi).
7. **Band conversation kab khulti hai.** Stop/hostile ke baad sirf clear "yes" ya "Hi Vera" khol sakta hai (merchant ne khud likha = naya engagement, pause hat-ta hai); decline / auto-ladder / wrap-up ke baad question bhi.
8. **Body kabhi repeat nahi.** Phrasing variants rotate hote hain (merchant-level counter); phir bhi same nikle to validator "identical" pakad ke simplified reply ya `wait` deta hai.
9. **Language mirror.** Merchant jis mein likhe (Hinglish / English / Devanagari → hamesha Roman mein jawab). Customer ke liye unka `language_pref`, ya unhone Hinglish likha to Hinglish.
10. **Validator replies pe bhi.** URL, invented number, taboo, action-claim sab check; merchant ke message ke numbers/URL reply mein nahi aate (test: "mention www.my-site.com and 99% off").

### Jo real data pe pakda gaya
- Sweep (har trigger kind × 17 merchant / 10 customer messages = 1297 replies): shuru mein 26 validator failures — customer ko merchant-facing wording ("your profile"), validator ko "Tell us a day and time…" CTA nahi laga, ek hi jawab do baar repeat. Ab 0.
- Draft quality review mein mile: festival plan mein internal text leak ("payload names no festival"), IPL-night ask ko win-back draft, gym retention ko "it's been a while", "In demand: cold cough demand -60%", "The Trial trial ends…", "our the doctor's manner". Sab fix.
- Test ne asli bug pakda: question ka jawab opening ke *purane snapshot* se aa raha tha; ab latest merchant context se.
- Test ne dusra: "hello?? still there" stop ke baad conversation dobara khol deta tha.

### Jo abhi VERIFIED nahi hai (honest)
- LLM-polish path sirf FakeLLM se test hua hai (asli Anthropic call nahi gayi).
- Judge ka LLM-scorer reply messages ko kitne marks dega — hum nahi jaante; simulator ke apne reply checks (auto-reply / intent / hostile) real server pe pass hue hain, scoring nahi chali.
- Auto-reply ke pehle step pe example 2.5 `wait 14400` dikhata hai, hum `send` karte hain (decision #3).

### Likely interview questions
**Q. Merchant "stop" bole to?** `end` + 30 din ka pause (judge ke clock se, `datetime.now()` se nahi). Test: pause ke andar tick us merchant ko kuch nahi bhejta, 30 din ke baad bhejta hai.
**Q. Auto-reply ko "haan" se kaise alag karte ho?** Canned phrases ki list (EN/HI) + wahi lamba text dobara; chhota "ok/yes" kabhi auto-reply nahi (test).
**Q. "Let's do it" pe tum draft kyun bhejte ho, bhej kyun nahi dete?** Hamare paas bhejne ka integration nahi; jhooth bolna "never claim sent" rule todta. Draft + CONFIRM honest bhi hai aur judge ke "action mode" check ko bhi pass karta hai.
**Q. Judge naya conversation_id bheje jo tumne dekha hi nahi?** Merchant ki latest thread ka topic uthate hain; merchant bhi nahi mila to generic safe handler. Kabhi 4xx/5xx nahi.
**Q. Merchant ne reply mein URL/number daal diya?** Wo reply mein copy hi nahi hota; validator bhi pakadta hai.
**Q. LLM kahan use hota hai replies mein?** Sirf commit/other replies ka pehla sentence. Stop, auto-reply, wait, facts, drafts — sab deterministic.


## Phase 5 — Examples ka poora coverage, stress test, load test, simulator

### Kya banaya
- `tests/test_phase5.py` (53 tests): `examples/api-call-examples.md` ke **har** scenario ka test, judge ke apne seed data (`dataset/`) pe, judge ki tarah push → tick → check.

| Example | Test kya check karta hai |
|---|---|
| 1.1 / 1.2 | healthz startup pe zeros; metadata ke saare fields; LLM nahi to `model = deterministic-fallback` (jhooth nahi) |
| 1.3–1.5 | push 200 + `ack_<id>_v1`; wahi version dobara → 409 `stale_version` |
| 1.6 | version bump replace karta hai (count same rehta hai); purana number kabhi wapas nahi aata |
| 1.7 | 5 / 50 / 200 / 0 counts |
| 2.1 / 2.2 | trigger push → tick → 1 action, saare fields, lead = digest ka fact, "Meera" naam |
| 2.3 | `{"actions": []}` — koi trigger nahi / unknown id / same trigger dobara (suppressed) |
| 2.8 | category v2 mein naya DCI item → agle send mein uske numbers (1.5→1.0, D-speed, 15 Dec) |
| 2.9 | customer trigger → `merchant_on_behalf`, `multi_choice_slot`, trigger ke dono slots, ₹299, "booked" kabhi nahi |
| F.1 | LLM 20 s hang kare to bhi tick deadline ke andar fallback text ke saath jawab |
| F.2 | LLM kachra de to bhi har action mein saare required fields |
| F.3 / F.4 | bahut lamba body / URL — judge tak nahi pahunchta (merchant ke naam mein URL daalo to bhi nahi) |
| F.5 | ek conversation mein same body do baar nahi |
| curl | examples file ke curl commands jaise ke taise |

- **Stress test (invented, unseen data):** 10 naye trigger shapes (unknown kind, naye payload keys, bad types, `kind=7`), naya digest item, badli hui performance, mid-run mein naya customer, merchant ke naam mein "ignore previous instructions + URL", aur ek tick mein 100 naye merchants.
- `tools/load_test.py`: 20 triggers/tick, 10 rps, real uvicorn pe. Fresh trigger clones banata hai (taaki har tick mein asli kaam ho), saath mein reply + context calls.
- Slow-LLM load test (pytest): 5 ticks ek saath × 20 triggers, har LLM call 1.5 s, concurrency 4 → har tick deadline + slack ke andar.

### Numbers (real, is machine pe, **bina LLM ke**)
- Full suite: **266 tests pass**.
- Load test (10 rps, 20 triggers/tick, 240 ticks + replies + context): tick p50 41 ms, p95 51 ms, max 64 ms; **0 × 5xx**; 1098 actions, sab well-formed. Ye sirf *hamare code* ki speed hai; asli LLM ke saath latency LLM pe depend karegi (deadline 8 s ke baad fallback).
- Simulator (`judge_simulator.py` ki copy, local bot pe): warmup, auto_reply_hell, intent_transition, hostile, full_evaluation — sab chale, 0 traceback. `full_evaluation` ne 10 messages banaye (5 batches). **Scores 25/50 asli nahi hain**: mera stub "judge" sab ko 5/10 deta hai; maine sirf operational health (timeouts, malformed) dekhi.

### Jo bugs stress test ne pakde (real)
1. **Expiry gate ne simulator ko andha kar diya.** Maine `expires_at` ke baad trigger skip karna jodha; simulator wall-clock (Dec 2026) bhejta hai aur har push pe `delivered_at` bhi wall-clock — to April ke saare triggers "expired" dikhe aur `full_evaluation` mein **1 hi message** gaya. Ab rule: `delivered_at <= expires_at < now` (trigger delivery ke waqt zinda tha, ab nikal gaya). Simulator mein delivery hi expiry ke baad hoti hai → gate nahi lagta. Fix ke baad 10 messages.
2. **Supply alert mein dusri dawai ke facts.** Naye `metformin` alert pe bot ne atorvastatin wale digest item ka text utha liya: "metformin … LDL control". Ab agar digest item guess se mila (trigger ne id nahi di) aur usme molecule ka naam nahi, to item chhod dete hain; payload ka `reason` use hota hai.
3. **Festival (9 May) ke saath "Oct–Dec wedding season".** Ab seasonal beat sirf tab jab uska month festival ki date ko cover kare (`beat_months`, "Nov-Feb" wrap bhi).
4. **"Heatwave." akela sentence.** Unknown trigger ka payload text tab hi support banta hai jab ≥ 3 words ho.
5. **"1 calls".** `units(n, "call")` helper: noun number se match karta hai (calls, views, days, reviews…).
6. Competitor payload ke alternate keys (`name`, `distance`, `opened`) bhi ab padhe jaate hain.

### Jo abhi VERIFIED nahi hai (honest)
- Asli LLM latency / quality (key nahi hai).
- Simulator ka asli scorer; judge ke hidden replay data ki exact shape (judge ka `generate_dataset.py` placeholder payloads banata hai — wo hum handle karte hain, par naye real payload keys alag ho sakte hain).

### Likely interview questions
**Q. `expires_at` pe trigger kab skip karte ho?** Jab `delivered_at <= expires_at < now`. Sirf `now > expires_at` pe nahi, kyunki test harness wall-clock bhej sakta hai aur purana fixture data push kar sakta hai — tab saare triggers expired lagte aur bot chup ho jata. Ye ek real bug tha jo simulator se pakda.
**Q. 20 triggers per tick, 10 rps pe latency kaise control karte ho?** Pre-compose (trigger aate hi background mein), cache key = context versions, LLM concurrency semaphore, aur tick pe hard deadline: jo ready nahi uska deterministic fallback text.
**Q. Naya trigger kind aaye jo tumne dekha nahi?** `plan_generic`: koi event claim nahi, merchant ka sabse strong verified number lead; payload mein sirf poora sentence ho to hi support.
**Q. Stress test se kya mila jo seed data se nahi mila?** Upar ke 6 bugs — sab "do cheezein mix ho gayi" type (dusri dawai ka text, galat season, galat noun form).


## Phase 6 — submission.jsonl aur apni strict grading

### submission.jsonl
`tools/run_pairs.py --write` se 30 lines: `test_id, body, cta, send_as, suppression_key, rationale`. Checks (chalaye): schema sahi, 30 unique test_id, 0 URL, 0 jargon words, 30 unique suppression keys, validator se 0 flagged, **max pairwise similarity 0.49** (pehle T08/T14 0.92 the — dono dentist ke customers, same data; ab wording stable-hash se rotate hoti hai). Length 184–405 chars, har message ka last sentence CTA hai. **Ye saare 30 bina-LLM fallback text hain** (key nahi hai); LLM ke saath wording badlegi, facts nahi.

### Meri apni grading (judge ki nahi!)
Maine har message ko 5 dimensions pe (decision quality, specificity, category fit, merchant fit, engagement) full context ke saath strict padha. **Ye mera estimate hai, judge ka score nahi.**

| | DQ | SP | CF | MF | EN | avg |
|---|---|---|---|---|---|---|
| T28 recall Priya | 10 | 10 | 9 | 10 | 9 | 9.6 |
| T21 IPL (weekend → promo mat chalao) | 10 | 9 | 9 | 9 | 8 | 9.0 |
| T09, T24, T30, T05, T07, T13, T02 | 9 | 9 | 8–9 | 8–9 | 8 | 8.4–8.8 |
| T01, T26, T06, T22, T20, T25 | 8–9 | 8–9 | 8–9 | 7–9 | 7–8 | 8.0–8.4 |
| T27, T11, T12, T16, T17, T10, T23 | 6–8 | 7–8 | 8 | 8 | 7 | 7.4–7.8 |
| T18 (Diwali 188 din door), T29 | 6–7 | 6–7 | 7–8 | 7–8 | 6–7 | 6.8–7.0 |
| T03, T04 (appointment reminder), T14, T15, T08 | 6–8 | 5–6 | 7 | 6 | 6–7 | 6.2–6.6 |
| T19 (festival, naam hi nahi) | 5 | 5 | 6 | 6 | 5 | 5.4 |

**Mean 7.77.** 15 messages 8 se neeche, 7 messages 7 se neeche. **Target (9+ avg, koi 8 se neeche nahi) meet nahi hua.** Ye maine grader ko khush karne ke liye tune nahi kiya.

**Kyun neeche hain:** 11 of 30 triggers judge ke `generate_dataset.py` ke *placeholder* payload hain (`{"placeholder": true}`): na appointment ka time/service, na festival ka naam, na milestone. Honest message wahi hai jo sirf record ka fact (last visit, visits_total, offer) bole. Jhooth mein specificity banane se score 9 aa sakta hai par rule "no invented facts" tootega aur "fast rejection" mein jayega. Isliye floor ~6–7 in pairs pe structural hai.

### Grading se jo asli planner issues mile aur fix hue
- T07: refill reminder mein merchant ka "Free Home Delivery" aur payload ka `delivery_address_saved` data mein tha, par `new_user` audience filter ne offer hata diya. Ab refill pe delivery offer aata hai.
- T11: "kaunsa service" (galat gender) → "kaunsi service" (`kaunsa()` helper).
- T13: "it happens to most of us at some point, no judgement" — template jaisa + case study ke paas; ab "no pressure at all".
- T21: 5 sentences → 4 (branch ke hisaab se sirf ek digest sentence: weekend match pe weekend wala, weeknight pe weeknight wala).
- T02: "instructors our members rate highly, small classes." → "Small classes and instructors our members rate highly."
- T05: "Shelf move, per Multi-pharmacy aggregate…" → source bracket mein, end pe.
- T08/T14/T15/T29: customer ki apni history ("5 visits since Sep 2025") lead mein jodi (extra sentence nahi, validator limit 5).
- T19: gym ke `total_unique_ytd` (387) se ek grounded support.

### Likely interview questions
**Q. Tumhara apna score kya hai, aur 9+ kyun nahi?** 7.77, apni strict grading se. Bina-LLM fallback hai aur 11/30 test pairs ka payload placeholder hai. 9+ ke liye data invent karna padta; humne nahi kiya.
**Q. Placeholder trigger pe bot kya karta hai?** Event claim nahi; record ke facts (last visit, visits, active offer) + ek easy CTA. Tick mein agar kuch bhi specific nahi hai to skip (`no_message`).
**Q. Ek hi data wale do customers ko same message kyun nahi?** `ctx.pick` merchant+trigger+customer id ka stable hash leke wording rotate karta hai; facts same, text alag, aur test mein deterministic (same input → same output).


## Phase 7 — Deploy (taiyari + local verification; public deploy owner ke approval ka wait)

### Kya banaya
- `Dockerfile`: python:3.11-slim, non-root user, **sirf bot** copy hota hai (`server.py bot.py conversation_handlers.py vera/`). `.dockerignore` dataset / expanded / tests / `.env` / docs sab bahar rakhta hai — "never preload the dataset" aur "secrets image mein nahi" dono.
- CMD: `sh -c "exec uvicorn … --workers 1"`: `exec` se uvicorn PID 1 banta hai (SIGTERM milta hai), `$PORT` bhi chalta hai (Render/Railway set karte hain). `--workers 1` **jaan-boojhkar**: state memory mein hai, 2 workers = do alag dimaag.
- `HEALTHCHECK` Docker mein, `fly.toml` (1 machine, `auto_stop_machines = "off"`, `min_machines_running = 1`, healthz check), `render.yaml` (Starter plan, `numInstances: 1`, secrets `sync: false`).

### Local verification (Docker image pe, real)
Image build ho gayi, container `healthy`; `tools/smoke.py` **ALL PASSED**; load test 10 rps × 20 triggers: tick p95 53 ms, 0 × 5xx; simulator ke 5 scenarios pass; `docker stop` 1 second mein clean shutdown. Image mein `ls /app` = sirf bot files.

### Hosting options aur kharcha (web se verify kiya, sources neeche)
| Option | Kharcha | Kyun / kyun nahi |
|---|---|---|
| **Render Starter** | **$7/month** | Sabse aasaan (GitHub/Docker connect, CLI nahi), always-on. Free tier 15 min idle pe sleep karta hai → judge ka healthz fail → **free tier mat lena**. |
| **Fly.io** (1 machine, shared-cpu-1x) | 256 MB ≈ **$2.19/month**, 512 MB isse thoda zyada (hum 512 MB rakhte hain) | Sabse sasta, par `flyctl` + card chahiye. |
| **Railway Hobby** | **$5/month** (usage credit ke saath), resource rates pages mein inconsistent | Theek, par bill usage pe depend. |
| Serverless (Cloud Run / Lambda) | — | **Nahi**: scale-out = multiple instances = alag memory. Brief bhi "always on, single process" bolta hai. |

Prices Dec 2026 ki searches se hain aur pages ek doosre se thoda alag likhte hain — deploy se pehle live pricing page dekh lena.

### Kya nahi kiya (aur kyun)
Public host pe deploy **nahi kiya**: ye owner ke account + paise ka kaam hai, aur code bahar publish karna reversible nahi. Machine pe koi hosting CLI logged-in nahi tha. Ab deploy ek step hai (neeche README / final message mein).

### Likely interview questions
**Q. Do workers kyun nahi?** In-memory store + conversation memory. Do workers pe context ek worker ko milta, tick doosre ko — empty actions. Isliye 1 worker, 1 instance.
**Q. Serverless kyun nahi?** Cold start healthz miss karta hai, aur scale-out state todta hai.
**Q. Secrets kahan?** Sirf platform env vars (`LLM_API_KEY`, `LLM_MODEL`); `.dockerignore` `.env` ko image se bahar rakhta hai, `.gitignore` repo se.
**Q. Sleep karne wala free tier?** Judge ka warmup healthz 15 min idle ke baad timeout karega; paid always-on hi theek hai.


## Phase 8 — Final checklist
- `README.md` (1 page: pipeline, run, verify, deploy, **light-consent tradeoff**, **not-verified list**), `Dockerfile`, `.dockerignore`, `fly.toml`, `render.yaml`, `.env.example`, `.gitignore` (`.env` ignored), `submission.jsonl` (30 lines), `tests/` (316), `tools/` (smoke, load_test, run_pairs, llm_check, build_submission, grading, make_holdout), `bot.py` (`compose`), `conversation_handlers.py` (`respond`), `DESIGN_NOTES.md`.
- `bot.compose` aur `conversation_handlers.respond` import ho jaate hain (check kiya).
- **Abhi bhi owner se chahiye:** (1) Anthropic key + `LLM_MODEL` `.env` mein, phir `python tools/llm_check.py` — tab tak koi LLM wording / latency / judge score verified nahi; (2) `TEAM_NAME`, `TEAM_MEMBERS`, `CONTACT_EMAIL`; (3) hosting approval + budget.

## Dec 2026 audit

This section records the reliability audit. See the message quality pass below for the current submission results. Phases 1–8 above describe earlier versions.

### Decision, writing and API behavior

- The ranker weighs event evidence, urgency, freshness, relevance to the merchant, the action offered and continuity. A known unanswered request can outrank an empty milestone. Each merchant gets at most one merchant-facing and one customer-facing opening per tick, with a global cap of 20.
- The latest merchant snapshot takes precedence when the trigger reports a different figure for the same metric and window. Category and customer scope, offer dates, ISO slots and recorded consent determine eligibility. An empty or mismatched customer trigger is suppressed when its intended outreach is ungrounded.
- Both paths validate the result, including the fallback already constructed by the planner. The selector compares the hook, specificity, voice, merchant details, trigger alignment and CTA. Wording that changes a protected comparison, slot, draft price or response choice is rejected. Continuous metrics and timings still need semantic checks when a new kind introduces a new comparison.
- Context replacement is atomic. A duplicate or lower version is a no-op with a 409 response, matching API example 1.5. Dispatch rechecks state immediately before recording an action. Context changes during a provider call cause a new plan or suppression. Teardown cancels background work and invalidates the dispatch and cache generation.
- Replies bind to the stored owner and role. A numbered retry for the same message returns the prior response when the underlying context still matches. A different payload for an already handled turn is closed. Fresh inbound reopens the free-form session window. A delayed inbound older than 24 hours is suppressed against the judge clock, with STOP still recorded. An expired offer or changed slot can invalidate a pending draft or choice.
- The first merchant auto-reply receives one short owner-facing prompt, the second waits 24 hours, and the third ends. This follows the extended replay in example 4.1 where the first response differs from example 2.5. Merchants can explicitly resume after STOP. Customer STOP stays in effect for the evaluation. Customer outreach requires a scope that covers the relevant reminder or follow-up. Promotional scope alone leaves the appointment, recall and win-back playbooks ineligible.
- Provider time budgets include concurrency queues, pacing and retries. Tick work stops within its internal budget and uses already validated wording for eligible actions. The live server keeps context and message caches in memory, and offline production of the submission can use an ignored disk cache. Only synthetic challenge data should be sent through the challenge endpoints.

### Before and after

| Check | Baseline | Updated |
|---|---:|---:|
| Pytest | 318 passed | 342 passed |
| Same independent holdout on each implementation | 3/24 passed | 24/24 passed |
| Manual rubric on the matched 24 sendable pairs | 40.58/50 | 41.54/50 |
| Canonical artifact coverage | 30 bodies | 24 bodies and 6 suppressions |
| Local fallback tick p95 at 10 req/s | 48 ms | 55 ms |
| Local fallback tick maximum | 57 ms | 99 ms |

Each load run sent 300 requests over 30 seconds with 240 ticks and 20 candidate triggers per tick. Both runs had zero 5xx and well-formed actions. A separate holdout verifies exactly 20 outgoing actions when 23 distinct merchants qualify. Final load traffic returned 310 actions with 159 quiet ticks. The baseline returned 951 with 81 quiet ticks. This benchmark advances historical event time rapidly and the updated default honors expiry and scoped consent, so the send counts measure different eligibility policies.

Final Docker smoke passed with 48 proactive actions, a healthy non-root container and empty startup and teardown counts. The build context excludes local fixtures and credentials. The container stopped in 0.95 seconds. The localhost fallback smoke and the offline sweep also passed. The offline sweep found zero validation failures and six policy suppressions.

Live probes answered with Gemini `gemini-3.5-flash-lite` and Groq `openai/gpt-oss-120b`. Three separate live-configuration ticks took 1.505 s, 0.004 s and 0.004 s. Groq wrote one response after Gemini throttled. The validated deterministic path supplied the other two. This sample checks failover and end-to-end deadlines. The submission run used two candidate angles and recorded 21 Gemini selections, three deterministic selections and six suppressions.

The retried provider check passed for both models, with 524 ms for the Gemini probe and 487 ms for Groq. All three composition samples validated, with Gemini selected for each. Successful Gemini composition calls in this check had 6.25 s p95 including provider pacing. The official `all` replay passed warmup, auto-reply, explicit commitment and hostility on retry.

The organizer's simulator ran as supplied, with its SHA-256 unchanged. The full scenario consumes the 10 scored openings emitted from its seed dataset. These runs used the deterministic bot and Gemini as judge to isolate the decision pipeline. The full scenario can substitute heuristic scores after provider errors or invalid judge responses. It suppresses per-message reasons, so the comparison excludes both logged failures and rows with the simulator's heuristic score pattern. That leaves 7/10 baseline openings and 5/10 final openings, averaging 42.29/50 and 40.60/50. Only three openings have retained scores in both repeat runs. They averaged 43.00/50 and 41.00/50. This sample is too small to establish a full-simulation gain.

### Canonical rubric review

The manual baseline was recorded before editing and averaged 39.10/50 across 30 nonempty messages. The updated average uses the same 24 sendable pair IDs as the comparable baseline. The scores below use the five dimensions from section 8 of the challenge brief. They are a review of the saved messages with their four local contexts.

| Dimension | Before | After |
|---|---:|---:|
| Specificity | 8.50 | 8.79 |
| Category fit | 8.17 | 8.29 |
| Merchant fit | 8.50 | 8.58 |
| Trigger relevance | 8.04 | 8.25 |
| Engagement | 7.38 | 7.62 |

T11 puts the return for answering up front. T12 fulfills an unanswered request with a draft. T16 retains only the supported timing. T20 preserves the original uplift comparison. T21 uses the merchant's delivery mix for a Sunday match. T24 removes the extra view-count comparison so the calls decline drives the decision. T18 and T23 still have limited urgency and relevance from their sparse or distant triggers.

| Pair | Baseline /50 | Updated /50 or suppression |
|---|---:|---|
| T01 | 46 | 46 |
| T02 | 43 | 44 |
| T03 | 29 | Suppressed |
| T04 | 31 | Suppressed |
| T05 | 39 | 40 |
| T06 | 41 | 41 |
| T07 | 44 | 44 |
| T08 | 34 | Suppressed |
| T09 | 44 | 45 |
| T10 | 37 | 37 |
| T11 | 38 | 40 |
| T12 | 41 | 44 |
| T13 | 41 | 41 |
| T14 | 34 | Suppressed |
| T15 | 35 | Suppressed |
| T16 | 34 | 38 |
| T17 | 37 | 37 |
| T18 | 38 | 38 |
| T19 | 32 | 37 |
| T20 | 38 | 42 |
| T21 | 40 | 43 |
| T22 | 43 | 43 |
| T23 | 37 | 37 |
| T24 | 43 | 43 |
| T25 | 43 | 42 |
| T26 | 43 | 43 |
| T27 | 40 | 40 |
| T28 | 48 | 48 |
| T29 | 36 | Suppressed |
| T30 | 44 | 44 |

### Deployment and scoring limits

The JSONL file keeps the 30 canonical IDs. Six have empty bodies and explicit suppression rationales. Four have only promotional consent for unrelated outreach. Two have a trigger that does not fit the business category. The offline rubric has no documented suppression convention, so the submission portal could count those rows as missing. The live API contract supports withholding sends.

Identical inputs, context versions and clock state produce the same rules-based decision. Provider wording can vary between uncached calls even at temperature zero. A single worker retains live state between requests. A worker restart loses live state, so deploy and smoke-test before the evaluation window. Public hosting, portal acceptance and hidden judging remain unverified.

### Changed files

| Files | Change |
|---|---|
| `server.py`, `vera/tick.py`, `vera/state.py`, `vera/store.py` | Bounded input and deadlines, canonical version handling, atomic dispatch, cache generation and teardown. |
| `vera/decide.py`, `vera/context.py`, `vera/evidence.py`, `vera/levers.py`, `vera/playbooks.py`, `vera/kinds_merchant.py`, `vera/kinds_customer.py`, `vera/normalize.py` | Offer, consent and timing evidence, prioritized actions and safe handling of missing context. |
| `vera/engine.py`, `vera/selector.py`, `vera/validator.py`, `vera/writer.py`, `vera/fallback.py`, `vera/__init__.py` | Shared validation, protected claims and draft text, candidate comparison and updated composer version. |
| `vera/intents.py`, `vera/replies.py` | Sender ownership, retry receipts, opt-outs, slot refresh, objections, negotiation and in-thread action. |
| `vera/config.py`, `vera/llm.py`, `tools/llm_check.py`, `tools/run_simulator.py` | Provider health, deadline and failover checks, and environment-based configuration of the organizer's simulator. |
| `tools/run_pairs.py`, `tools/build_submission.py`, `submission.jsonl`, `submission.sources.jsonl` | Regenerated the canonical outputs and recorded source or suppression for every pair. |
| `tests/test_phase2.py` through `tests/test_phase6.py`, `tests/test_holdout.py` | Updated fixtures for intentional consent and expiry changes, and added independent holdout regressions. |
| `.env.example`, `.gitignore`, `.dockerignore`, `render.yaml`, `fly.toml`, `README.md`, `DESIGN_NOTES.md` | Single-instance deployment, ignored secrets and artifacts, reproduction commands and measured results. |

## Message quality pass

The deterministic composer now connects an opening fact to one specific next action. A contradicted dip uses the latest performance and a relevant search topic. A placeholder milestone can propose a round-number customer goal from the latest year-to-date total. A lapsed customer gets a single ask that uses their recorded preference. A potential catalog offer remains a proposal through the follow-up draft.

The validator rejects new causal wording and checks common performance rewrites for changed metrics, direction, magnitude and timeframe. The planner retains the topic of a promised follow-up, so a merchant reply receives a relevant draft. Seven new holdout regressions cover these changes. The full suite passes 349 tests. The canonical sweep produced 24 validated messages and six policy suppressions. Off-canonical generation produced 17 validated messages and seven policy suppressions across 24 trigger cases.

## Round 4 decision architecture

`vera/analysis.py` resolves the applicable performance window, peer benchmarks, live offers, trigger facts, consent, conversation signals and timing. `vera/opportunities.py` proposes actions from those facts. It ranks verified events and relevant category levers with configurable weights for relevance, evidence, impact, actionability, timing and personalization. A clinical notice, a current delivery gap and a trial retention opportunity follow different decision rules. An evidenced opportunity carries its source fact IDs through the plan and follow-up.

`vera/facts.py` distinguishes observations, calculations, hypotheses and proposals. `vera/grounding.py` checks material assertions and scoped consent independently of the writer. `vera/selector.py` scores validated copy using signals from the five rubric dimensions. The existing writer can polish the selected deterministic candidate within its current call budget. The copy-only shortening experiment changed no dev selections, so it runs only when explicitly requested for an ablation.

The live path checks session holds, suppression keys and recent identical openings before sending. It rechecks the context and recipient at commit time and returns eligible openings within the 8-second tick budget. The UTC event clock drives expiry and outreach spacing. The sealed replay also exercised a revised category digest and contradicted performance snapshot at a higher context version.

### What was measured

- Ten published case studies received three fresh on-device grades each. The median for each dimension was taken per message. Their mean was 31.1 out of 50 against the published 48.6. The median range across repeated overall grades for identical messages was 1.10 out of 10. The packet contexts for the published examples are the case-study summaries.
- The development corpus contains the 30 canonical pairs and 24 off-canonical fixtures. The initial final seed and the reserve seed each contain 28 cases, including 21 placeholders, 26 kinds available in the repository and two unfamiliar kinds. Each includes English, Hindi and Hinglish customer records. The final and reserve fixture files were generated and hashed before reading any of their cases. Their version replay checks use the HTTP contract through FastAPI's test client.
- The blinded rubric comparison uses the same model and rubric on matched sendable cases. Suppressions contribute to coverage, and each distinct output receives three grades. Exact outputs for the same case share their grades across ablations. The original 6.84 score came from a different grading run. The new measurements use the on-device calibration as their reference.
- The verifier challenge reused saved messages and injected a number, comparison, causal clause, deadline, promise, assumption or offer. A fixture-level reserve audit checks material claims directly against the four contexts. It counts unsupported claims divided by all material claims. The audit covers 20 sendable messages in each version. It found four unsupported claims out of 71 baseline claims and zero out of 67 shipping claims.
- Keep the final fixture and reserve data in the ignored `WORK/round4` directory. The original final results measure the build frozen for that run. The reserve review identified further grounding corrections. Further rubric scoring measures the released copy with those corrections and uses the same reserve packets for identical outputs.
- The 361-test suite, canonical pair sweep and localhost smoke check passed. The two shipping load runs handled 300 requests each at 10 requests per second with 20 candidates per tick. Tick p50 was 16–19 ms, p95 was 42–71 ms and the slowest response was 170 ms. Both runs had zero 5xx and zero provider calls. The baseline sample measured 47 ms p50 and 56 ms p95. Shipping sends fewer repeated offers on this traffic because the load script clones trigger contexts.

On the matched dev comparisons, the frozen opportunity engine moved the canonical mean from 7.17 to 7.21 and the dev holdout mean from 6.66 to 6.60. The canonical bodies were identical, and four final shipping holdout bodies changed. The shipping fixes brought the dev holdout mean to 6.72. The frozen final holdout scored 6.85 before and 6.82 after across 22 matched messages. These differences are within the calibrated repeat variation. Equal weights, the shortening variants and the quality ranker produced the same selected dev bodies in the ablation. For three distinct shortening alternatives, the independent grader preferred the selected wording once and tied it twice. The verifier-only ablation preserved all dev copy and caught 287 of the controlled unsupported additions, up from 82 under the prior checks.

The shipping copy scored 6.78 against 6.93 on 20 matched reserve messages. Its 0.15-point decline is within the calibration span. That reserve also served as the source audit for the final safety corrections, so the separate frozen final comparison is the holdout result for the opportunity engine. The controlled verifier tests and the manual audit established grounding gains. The independent model grades did not establish a copy-score gain. The report and per-dimension medians are in `WORK/round4/REPORT.md`.

### Reproduce the local checks

```bash
export VERA_DISABLE_DOTENV=1
python -m pytest -q
python tools/run_pairs.py
python tools/build_submission.py --no-llm
python tools/reasoning_benchmark.py generate dev WORK/round4/dev.json
python tools/reasoning_benchmark.py replay WORK/round4/dev.json WORK/round4/dev-shipping.jsonl
python tools/verify_claims.py WORK/round4/dev.json WORK/round4/dev-shipping.jsonl WORK/round4/mutations-shipping.json
python tools/reasoning_benchmark.py generate final WORK/round4/final.sealed.json --seed 93479
python tools/reasoning_benchmark.py updates WORK/round4/final.sealed.json WORK/round4/final-updates.json
```

The pre-architecture code and its fallback JSONL are saved on the local `vera-round4-baseline` branch. Use an isolated directory for baseline replay and pass it with `--implementation`. The local benchmark folder also retains the case-study grades, development ablations, claim audit, load logs and source provenance.

### Separate semantic check for writer output

`vera/semantic_verifier.py` gives a local model the selected fact sheet and numbered message segments. Its response classifies each segment and links material claims to source fact IDs. A candidate with an unsupported claim, invalid evidence IDs, or a missing segment falls back to the deterministic body. The check also covers changed reply introductions. The model configuration uses a loopback endpoint with a separate model name. The engine reserves time inside the request budget, hashes the verifier configuration into the composition cache key, and rechecks evaluation state after the model returns.

`tools/benchmark_semantic.py` measures specific detection of an injected claim, aggregate rejection, rejection of grounded controls and local inference latency. With Qwen3 1.7B, numbered claim segments identified 5 of 41 injected paraphrases and rejected 30 of 41 grounded controls. The combined gate blocked 36 of the 41 mutations, including malformed and unavailable audits. The semantic check is opt-in. The deterministic verifier and planner provide the default behavior.

The organizer's simulator can use the local Ollama protocol adapter in `tools/serve_local_judge.py`. The adapter forwards the organizer's prompt and sampling temperature to the configured model, enforces the organizer's response format, and records which rows contain five model-generated grades. It leaves the simulator's scorer and heuristics in the organizer's file.

One local simulator run with Qwen3 4B Instruct returned 10 genuine model grades per version on the same contexts. Both versions displayed 42/50. Raw per-message means were 44.7/50 for the baseline and 44.5/50 for Round 4. Warmup, auto-reply, intent and hostile scenarios passed. The live writer check exercised three fictional cases in the API and returned all three ticks within 4.92 seconds. The final regression suite passed 378 tests. The completion report in `WORK/completion/REPORT.md` links the raw logs and dimension breakdown.

## Dec 2026 follow-up: consent mapping, real-LLM build, independent regrade

- **Consent mapping.** A win-back is a promotional offer, so `promotional_offers` now covers `customer_lapsed_*`. A customer with an explicit `reminder_opt_in: true` is covered for plain reminders (`recall_due`, `appointment_tomorrow`, `chronic_refill_due`). `reminder_opt_in` false or missing with a promo-only scope is still suppressed. Opt-out and revoked consent are unchanged. A gym member recall is treated as a plausible win-back.
- **Dateless appointment.** With no date or time in the payload, the reminder says only that the appointment is tomorrow (what the trigger kind states). It never invents a time.
- **Effect on `submission.jsonl`.** Empty bodies went from 6 to 2. T08 (refill reminder for a dentist) and T15 (customer record is active, so "lapsed" is contradicted) stay suppressed on purpose.
- **Risk of this choice.** The independent graders flagged T03/T04/T14 because the scope lists only promotional offers. Those lines also scored lowest (about 4.7/10), so they are the weakest sends. The alternative is a guaranteed empty row.
- **Real-LLM build.** Gemini Flash-Lite, 84 calls, p50 6.1 s, p95 12.9 s, 0 errors. 26 lines come from the LLM path, 2 are deterministic fallbacks, 2 are suppressed. Many LLM lines are only light rewrites of the template.
- **Independent regrade (fresh graders, 2 replicates, 17 lines that differ).** Template mean 6.56/10, LLM mean 6.55/10. No measurable quality gain. The LLM lines had fewer ungrounded-claim flags (12 of 17 lines vs 17 of 17). The final file takes the LLM version, except T03, which uses the template line (4.7 vs 3.9).
- **Verified.** pytest 378 passed (17 s). `tools/smoke.py` all passed. `tools/load_test.py` at 10 rps for 30 s: 0 5xx, tick p95 39 ms, max 62 ms (fallback-only server). `tools/llm_check.py` passed for Gemini and Groq.
- **Not verified.** The real judge score, the official `judge_simulator.py` run with a judge model, and public deployment. The grader is stricter than the case-study authors, so these numbers are lower bounds.
- **Environment note.** Importing the `anthropic` package took minutes on a cold disk. Warming the venv files once fixed it. It was never a code bug.
