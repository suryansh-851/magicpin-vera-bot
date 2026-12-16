# Vera bot for the magicpin AI Challenge

Vera composes merchant and customer WhatsApp messages from four versioned contexts. A rules engine ranks opportunities and builds a fact sheet and a complete message. Gemini or Groq can refine the wording. Validated alternatives compete with the deterministic draft, which is available inside the request deadline. An optional local verifier links new claims to facts and can veto a rewrite. Replies use a state machine for acceptance, objections, scheduling, auto-replies and opt-outs.

## Run locally

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
cp -n .env.example .env
uvicorn server:app --host 127.0.0.1 --port 8080 --workers 1
```

Set `GEMINI_API_KEY` and optionally `GROQ_API_KEY` in the ignored `.env`. An empty configuration uses deterministic messages. Provider models, pacing, deadlines and team metadata are configured in [.env.example](.env.example). Place the organizer's `dataset/`, `expanded/`, and `judge_simulator.py` beside the code for local evaluation. The service starts with empty state.

## Verify and regenerate

```bash
pytest -q
python tools/run_pairs.py
python tools/smoke.py http://127.0.0.1:8080
python tools/load_test.py http://127.0.0.1:8080 --seconds 30 --rps 10 --per-tick 20
python tools/llm_check.py
VERA_DISABLE_DOTENV=1 python tools/build_submission.py --no-llm
```

The writer probe sends three self-contained fictional scenarios and records provider status, quota headers and attempted HTTP requests. The organizer's simulator uses wall-clock time with historical triggers. Start a separate bot in fixture replay mode and give the simulator its own local model.

```bash
# Bot terminal
VERA_DISABLE_DOTENV=1 VERA_REPLAY_EXPIRED_FIXTURES=1 uvicorn server:app --host 127.0.0.1 --port 8081 --workers 1
# Local judge model terminal
llama-server -m /path/to/qwen3-4b-instruct.gguf --alias qwen3-4b-judge --host 127.0.0.1 --port 18945 --ctx-size 4096 --parallel 1 --reasoning off
# Local Ollama adapter terminal
mkdir -p WORK
python tools/serve_local_judge.py --scores WORK/simulator-scores.jsonl
# Evaluation terminal
python tools/run_simulator.py http://127.0.0.1:8081 --provider ollama --model qwen3-4b-judge --ollama-url http://127.0.0.1:18942 --scenario full_evaluation
curl -fsS -X POST http://127.0.0.1:8081/v1/teardown
python tools/run_simulator.py http://127.0.0.1:8081 --provider ollama --model qwen3-4b-judge --ollama-url http://127.0.0.1:18942 --scenario all
```

**378 tests passed.** The canonical sweep found zero validator flags. Two dedicated localhost fallback runs at 10 requests per second recorded tick p95 of 42 ms and 71 ms. [Evaluation and trade-offs](DESIGN_NOTES.md#round-4-decision-architecture)

The reproducible submission has 24 validated deterministic messages and six explicit suppressions across 30 rows. Suppressed rows retain their test IDs, empty bodies and rationales. The live server can still use Gemini or Groq to refine eligible messages. [Submission](submission.jsonl) · [Source report](submission.sources.jsonl)

### Semantic audit

Use a verifier model distinct from the writer and judge. The default build uses the deterministic verifier. The separate model is opt-in because inference competes with the tick budget. Configured audits fall back to the deterministic message when evidence is missing, the response is invalid, or the model times out. [Verifier settings](.env.example)

```bash
llama-server -m /path/to/qwen3-1.7b.gguf --alias qwen3-verifier --host 127.0.0.1 --port 18941 --ctx-size 8192 --parallel 2 --reasoning off
# In the bot terminal, before starting the service
export VERA_VERIFIER_BASE_URL=http://127.0.0.1:18941/v1 VERA_VERIFIER_MODEL=qwen3-verifier
# In the benchmark terminal, using the development data produced by the commands in DESIGN_NOTES.md
python tools/benchmark_semantic.py WORK/round4/dev.json WORK/round4/dev-shipping.jsonl WORK/semantic-trace.jsonl
```

## Deploy

```bash
docker build -t vera-bot .
docker run --rm --env-file .env -p 8080:8080 vera-bot
```

- **Render.** Create a Blueprint from [render.yaml](render.yaml) and enter the writer keys and team metadata in the dashboard. The blueprint uses one always-on instance and manual deploys. [Render Blueprint reference](https://render.com/docs/blueprint-spec)
- **Fly.io.** Run `fly launch --no-deploy --copy-config --ha=false` and choose a unique app name. Put only the deployment secrets and team metadata in an ignored `.env.fly`. Run `fly secrets import < .env.fly` and `fly deploy --ha=false`. Keep one Machine. [Fly app availability](https://fly.io/docs/apps/app-availability/) · [Fly secrets import](https://fly.io/docs/flyctl/secrets-import/)

Keep fixture replay off on the public service. Freeze deploys and scaling during judging, because a process restart loses in-memory evaluation state. Run `python tools/smoke.py https://YOUR-PUBLIC-HOST` before judging, since smoke invokes teardown. The public deployment and judging portal remain unverified.
