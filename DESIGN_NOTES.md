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
