# Vera bot — magicpin AI Challenge entry

A single always-on FastAPI process that writes WhatsApp messages to merchants (`send_as: vera`) and, on the merchant's behalf, to their customers (`merchant_on_behalf`), and holds multi-turn conversations.

## How it works (one pipeline, same code for tests and server)

```
/v1/context -> versioned in-memory store -> decision engine (code) -> fact sheet
            -> LLM writer (strict JSON) -> validator (one retry) -> deterministic fallback -> cache
```

* **Code decides, the LLM only words it.** `vera/decide.py` picks the angle, lead fact and ask and builds a complete fallback message *before* any LLM call. The LLM is an upgrade, never a dependency.
* **Every number, date, price and name comes from the pushed context** (or simple arithmetic on it). `vera/validator.py` rejects invented numbers, URLs, taboo words, action claims ("I've sent it") and text too close to the case-study examples. The rationale is built from the actual decision, not by the LLM.
* **Replies** (`/v1/reply`) use a deterministic intent classifier (stop, auto-reply, later, commit, decline, off-topic, question…) with per-merchant memory: auto-reply ladder send → wait 24 h → end, 30-day opt-out on stop, draft-then-`CONFIRM` on "let's do it".
* `bot.compose(category, merchant, trigger, customer=None) -> {body, cta, send_as, suppression_key, rationale}` is the public function; `conversation_handlers.respond(state, merchant_message)` is the reply entry.

## Run

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # optional; without LLM_API_KEY the deterministic composer answers
uvicorn server:app --port 8080 --workers 1
```

`LLM_API_KEY` and `LLM_MODEL` (Anthropic) are read from the environment or a git-ignored `.env`; they are never committed or logged. `TEAM_NAME`, `TEAM_MEMBERS`, `CONTACT_EMAIL` fill `/v1/metadata`.

## Verify

```bash
pytest -q                                       # 266 tests: contract, versioning, every data trap, every examples scenario, replies
python tools/run_pairs.py --write               # regenerates submission.jsonl (30 lines) with the validator on each
python tools/smoke.py http://localhost:8080     # end-to-end against a running bot (local or public URL)
python tools/load_test.py http://localhost:8080 # 20 triggers/tick at 10 rps
python tools/llm_check.py                       # one real LLM call, once a key is in .env
```

(Tests read the challenge's `expanded/` and `dataset/` folders, which are not shipped in the Docker image on purpose: the bot never preloads data.)

## Deploy

One instance, one worker, always on (state is in memory; do not scale out, do not use serverless).

```bash
docker build -t vera-bot . && docker run -p 8080:8080 --env-file .env vera-bot
```

`render.yaml` (Render Starter) and `fly.toml` (Fly.io, 1 machine, auto-stop off) are ready; set the secrets in the platform's dashboard. After deploying, run `tools/smoke.py <public-url>` and the judge's `/v1/healthz` should show all zeros until the judge pushes context.

## Design trade-offs you should know

* **Customer consent ("light mode").** 186 of 200 customers consented only to `promotional_offers`. For those we still send a recall/lapsed *reminder*, but short, non-clinical, with an opt-out line, because we treat reminders as transactional. A stricter reading would send nothing; customers with no consent at all get nothing.
* **Restraint over volume.** At most one merchant-facing message per merchant per tick, 30 judge-minutes between nudges, nothing after 3 unanswered, nothing after expiry, nothing when the data shows the trigger is wrong (e.g. a "dip" alert on a merchant whose numbers rose; the message says so).
* **Placeholder triggers** (`{"placeholder": true}`) get only facts from the record, never an invented event, so those messages are less specific by design.

## Not verified (honest list)

* **No real LLM call has been made** (no key in the build environment). The LLM adapter, prompts and the optional reply polish are tested against a scripted fake only. All 30 lines in `submission.jsonl` are the deterministic fallback text.
* **No judge score exists.** My own strict grading of the 30 messages averages about 7.8/10 (see DESIGN_NOTES.md, Phase 6); the simulator was run with a stub scorer, so its numbers mean nothing, only its operational checks do.
* **Latency with a real LLM** is unmeasured; the 8 s tick deadline and fallback are tested with a deliberately slow fake.
* **Public deployment** is prepared and the Docker image is verified locally, but is not live until the owner approves hosting and its cost.

Details, decisions and likely interview questions: `DESIGN_NOTES.md`.
