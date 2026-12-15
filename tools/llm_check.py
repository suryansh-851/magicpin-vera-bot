"""One real LLM round-trip to verify key + model + request parameters BEFORE you deploy.

    .venv/bin/python tools/llm_check.py            # uses LLM_API_KEY / LLM_MODEL from env or .env

Composes two sample messages (a normal one and a draft one) through the real pipeline and prints who wrote each
(llm / fallback), the validator verdict and any API error code. Costs a fraction of a cent. Prints no secrets.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from bot import compose_full, get_engine  # noqa: E402
from vera import config  # noqa: E402


def main():
    cfg = config.load()
    print("model:", cfg.llm_model or "<unset>", "| key set:", bool(cfg.llm_api_key), "| effort:", cfg.llm_effort)
    if not cfg.llm_enabled:
        print("LLM is OFF: set LLM_API_KEY and LLM_MODEL (env or .env). The fallback composer would answer.")
        sys.exit(2)
    def load(sub, key):
        import glob
        return {(json.load(open(f)).get(key) or json.load(open(f)).get("slug")): json.load(open(f)) for f in glob.glob(f"{ROOT}/expanded/{sub}/*.json")}
    cats, ms, cs, ts = load("categories", "slug"), load("merchants", "merchant_id"), load("customers", "customer_id"), load("triggers", "id")
    pairs = json.load(open(f"{ROOT}/expanded/test_pairs.json"))["pairs"]
    eng = get_engine()
    for tid in ("T22", "T01", "T28"):
        p = next(p for p in pairs if p["test_id"] == tid)
        t, m = ts[p["trigger_id"]], ms[p["merchant_id"]]
        c = cs.get(p["customer_id"]) if p.get("customer_id") else None
        d = compose_full(cats[m["category_slug"]], m, t, c, use_llm=True)
        print(f"\n--- {tid} {t['kind']}  written by: {d.source}  validator errors: {d.validation or 'none'}")
        print(d.body)
    print("\nengine stats:", eng.stats.as_dict(), "| llm calls:", eng.llm.calls, "errors:", eng.llm.errors)
    if eng.stats.llm_failed:
        print("API errors happened: check the key, the model name, and that the model supports output_config / effort.")


if __name__ == "__main__":
    main()
