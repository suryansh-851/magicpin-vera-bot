"""Configure the organizer's unchanged local simulator from the current environment."""
from __future__ import annotations

import argparse
import importlib
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vera.config import load  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("url", nargs="?", default=os.environ.get("BOT_URL", "http://localhost:8080"))
    parser.add_argument("--provider", help="a configured provider, or ollama for a local judge")
    parser.add_argument("--model", help="local judge model name when using ollama")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--scenario", default="full_evaluation")
    args = parser.parse_args()
    if args.provider == "ollama":
        local = urlsplit(args.ollama_url)
        if (local.scheme != "http" or local.hostname not in {"127.0.0.1", "::1"}
                or local.username or local.password or local.query or local.fragment):
            parser.error("--ollama-url must use a loopback IP address")
        key, model, provider = "", args.model, "ollama"
    else:
        cfg = load()
        provider = args.provider or cfg.llm_provider
        if provider == cfg.llm_provider:
            key, model = cfg.llm_api_key, cfg.llm_model
        elif provider == cfg.backup_provider:
            key, model = cfg.backup_api_key, cfg.backup_model
        else:
            parser.error("the requested provider is not configured")
        if not key:
            parser.error("the simulator requires a configured key")
    if not model:
        parser.error("the simulator requires a model")
    if not (ROOT / "judge_simulator.py").is_file():
        parser.error("place the organizer's judge_simulator.py and dataset/ beside server.py")
    simulator = importlib.import_module("judge_simulator")
    simulator.BOT_URL = args.url
    simulator.LLM_PROVIDER, simulator.LLM_API_KEY, simulator.LLM_MODEL = provider, key, model
    simulator.OLLAMA_URL = args.ollama_url.rstrip("/")
    simulator.TEST_SCENARIO = args.scenario
    simulator.main()


if __name__ == "__main__":
    main()
