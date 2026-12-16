"""Adapt a local OpenAI-compatible judge to the organizer's Ollama provider interface."""
from __future__ import annotations

import argparse
import hashlib
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx

DIMENSIONS = ("specificity", "category_fit", "merchant_fit", "decision_quality", "engagement_compulsion")
REASONS = ("specificity_reason", "category_fit_reason", "merchant_fit_reason", "decision_quality_reason",
           "engagement_reason", "hint")
FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "score_result",
        "schema": {
            "type": "object",
            "properties": {**{d: {"type": "integer", "minimum": 0, "maximum": 10} for d in DIMENSIONS},
                           **{r: {"type": "string"} for r in REASONS}},
            "required": [*DIMENSIONS, *REASONS],
            "additionalProperties": False,
        },
    },
}


def record(out: Path, prompt: str, content: str) -> None:
    context, marker, _ = prompt.partition("\n=== BOT'S MESSAGE ===\n")
    if not marker:
        return
    scores = {}
    try:
        response = json.loads(content)
        if isinstance(response, dict) and all(type(response.get(d)) is int and 0 <= response[d] <= 10 for d in DIMENSIONS):
            scores = {d: response[d] for d in DIMENSIONS}
    except ValueError:
        pass
    row = {"context_sha256": hashlib.sha256(context.encode()).hexdigest(), "scores": scores}
    with out.open("a", encoding="utf-8") as file:
        file.write(json.dumps(row) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:18945/v1")
    parser.add_argument("--model", default="qwen3-4b-judge")
    parser.add_argument("--port", type=int, default=18942)
    parser.add_argument("--scores", type=Path)
    args = parser.parse_args()
    local = urlsplit(args.url)
    if (local.scheme != "http" or local.hostname not in {"127.0.0.1", "::1"}
            or local.username is not None or local.password is not None or local.query or local.fragment):
        parser.error("--url must use a loopback IP address")
    if args.scores:
        args.scores.parent.mkdir(parents=True, exist_ok=True)

    class JudgeHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            if self.path != "/api/generate":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 100_000:
                    self.send_error(413)
                    return
                request = json.loads(self.rfile.read(length))
                prompt = request.get("prompt")
                options = request.get("options", {})
                if request.get("model") != args.model or not isinstance(prompt, str) or not isinstance(options, dict):
                    self.send_error(400)
                    return
            except (ValueError, AttributeError):
                self.send_error(400)
                return
            # Preserve the full prompt and the simulator's sampling temperature.
            payload = {
                "model": args.model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": options.get("temperature", 0.2),
                "max_tokens": 720,
            }
            if "\n=== BOT'S MESSAGE ===\n" in prompt:
                payload["response_format"] = FORMAT
            try:
                response = client.post("/chat/completions", json=payload)
                response.raise_for_status()
                completion = response.json()
                content = completion["choices"][0]["message"]["content"]
                if completion["model"] != args.model or not isinstance(content, str) or not content:
                    raise ValueError("invalid completion")
            except (httpx.HTTPError, IndexError, KeyError, TypeError, ValueError):
                if args.scores:
                    record(args.scores, prompt, "")
                self.send_error(502)
                return
            if args.scores:
                record(args.scores, prompt, content)
            payload = json.dumps({"response": content}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with httpx.Client(base_url=args.url, timeout=82, trust_env=False) as client:
        with HTTPServer(("127.0.0.1", args.port), JudgeHandler) as server:
            server.serve_forever()


if __name__ == "__main__":
    main()
