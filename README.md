# Vera bot — magicpin AI Challenge entry

A single always-on FastAPI process that writes WhatsApp messages to merchants (`send_as: vera`) and, on the merchant's behalf, to their customers (`merchant_on_behalf`), and holds multi-turn conversations.

## How it works (one pipeline, same code for tests and server)

```
/v1/context -> versioned in-memory store -> decision engine (code) -> fact sheet
            -> LLM writer (strict JSON; Gemini Flash-Lite free tier, Groq backup) -> validator (one retry)
            -> deterministic fallback -> cache
```

* **Code decides, the LLM only words it.** `vera/decide.py` picks the angle, lead fact and ask and builds a complete fallback message *before* any LLM call. The LLM is an upgrade, never a dependency, and **nothing falls back silently**: every composed message records `source` (`llm` / `fallback` / `cache`) and the reason when it is a fallback (`llm_disabled`, `llm_error:rate_limited`, `validator_rejected: …`).
* **Free-tier LLM layer** (`vera/llm.py`): Gemini (`gemini-3.5-flash-lite`) over its OpenAI-compatible endpoint, Groq `openai/gpt-oss-120b` as backup, plain `httpx`, temperature 0 (dropped once if a provider rejects it), paced per provider, a 429 is waited out (`Retry-After` / `retryDelay`), a daily-quota 429 parks that provider for an hour and the backup answers.
* **Every number, date, price and name comes from the pushed context** (or simple arithmetic on it). `vera/validator.py` rejects invented numbers, URLs, taboo words, action claims ("I've sent it") and text too close to the case-study examples. The rationale is built from the actual decision, not by the LLM.
* **Replies** (`/v1/reply`) use a deterministic intent classifier (stop, auto-reply, later, commit, decline, off-topic, question…) with per-merchant memory: auto-reply ladder send → wait 24 h → end, 30-day opt-out on stop, draft-then-`CONFIRM` on "let's do it".
* `bot.compose(category, merchant, trigger, customer=None) -> {body, cta, send_as, suppression_key, rationale}` is the public function; `conversation_handlers.respond(state, merchant_message)` is the reply entry.

## Run

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # optional; without GEMINI_API_KEY / GROQ_API_KEY the deterministic composer answers
uvicorn server:app --port 8080 --workers 1
```

`GEMINI_API_KEY` (primary) and `GROQ_API_KEY` (backup) are read from the environment or a git-ignored `.env`; they are never committed or logged. (`LLM_PROVIDER=anthropic` + `LLM_API_KEY` + `LLM_MODEL` still works, but is paid.) `TEAM_NAME`, `TEAM_MEMBERS`, `CONTACT_EMAIL` fill `/v1/metadata`.

## Verify

```bash
pytest -q                                       # 316 tests: contract, versioning, every data trap, every examples scenario, replies, provider layer (mock HTTP)
python tools/run_pairs.py --write               # regenerates submission.jsonl (30 lines) with the validator on each
python tools/smoke.py http://localhost:8080     # end-to-end against a running bot (local or public URL)
python tools/load_test.py http://localhost:8080 # 20 triggers/tick at 10 rps
python tools/llm_check.py                       # real LLM round-trip + 3 sample lines; exit code != 0 if ANY line is a template
python tools/build_submission.py --strict       # offline: real LLM, 3 candidates/message, paced, disk-cached; reports llm vs fallback count
python tools/grading.py packets|calibration|aggregate   # independent-grader kit (see DESIGN_NOTES.md, Phase 9)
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

* **No real Gemini or Groq call has been made** (no key in the build environment). The provider layer is tested against `httpx.MockTransport` (request shape, temperature drop, 429 wait, daily quota, backup, cache, pacing), not against the live APIs. All 30 lines in `submission.jsonl` are the deterministic fallback text; `tools/build_submission.py --strict` fails loudly until that is no longer true.
* **No judge score exists.** The only independent numbers are from fresh grader subagents that saw just the 4 contexts + message + rubric (DESIGN_NOTES.md, Phase 9). That grader is stricter than the case-study authors (calibration gap +13.4/50), so its numbers are a lower bound, not a prediction.
* **Latency with a real LLM** is unmeasured; `tools/llm_check.py` / `build_submission.py` print p50/p95 once a key exists. The 8 s tick deadline and fallback are tested with a deliberately slow fake.
* **Public deployment** is prepared and the Docker image is verified locally, but is not live until the owner deploys it (a Render dashboard step) and the public-URL contract test (`tools/smoke.py <url>`) has been run.

Details, decisions and likely interview questions: `DESIGN_NOTES.md`.
