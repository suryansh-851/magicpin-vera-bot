import asyncio
import json

import httpx
import pytest

from tools.llm_check import sample_cases
from vera import selector, validator
from vera.config import Config
from vera.decide import decide
from vera.engine import Engine
from vera.facts import FactSheet
from vera.llm import LLMResult
from vera.semantic_verifier import Assessment, SemanticVerifier


URL = "http://127.0.0.1:18941/v1"
MODEL = "local-auditor"


def model_reply(claims, model=MODEL):
    return httpx.Response(200, request=httpx.Request("POST", URL), json={
        "model": model, "choices": [{"message": {"content": json.dumps({"claims": claims})}}],
    })


def claim(segment, ids, kind="number", verdict="supported"):
    return {"segment": segment, "kind": kind, "verdict": verdict, "fact_ids": ids}


def test_audit_links_supported_claim_to_specific_source():
    verifier = SemanticVerifier(URL, MODEL)
    facts = FactSheet()
    facts.add("calls", "There were 14 calls in 30 days.", "merchant.performance.calls")
    body = "You got 14 calls in 30 days."
    _, indexed, segments = verifier._payload(body, facts)
    audit = verifier._read(model_reply([claim(1, ["f1"])]), indexed, segments)
    assert audit.ok
    assert audit.claims[0].fact_ids == ("calls",)
    assert audit.claims[0].sources == ("merchant.performance.calls",)


@pytest.mark.parametrize(("rows", "model", "status"), [
    ([claim(4, ["f1"])], MODEL, "invalid_response"),
    ([claim(1, ["f22"])], MODEL, "invalid_response"),
    ([claim(1, ["f1"])], "writer", "model_mismatch"),
    ([], MODEL, "incomplete"),
    ([claim(1, ["f1"])], MODEL, "incomplete"),
    ([claim(2, ["f2"], "offer")], MODEL, "unsupported"),
    ([claim(2, ["f1", "f2"], "offer")], MODEL, "unsupported"),
    ([claim(1, ["f2"])], MODEL, "unsupported"),
])
def test_audit_rejects_missing_citations_omitted_numbers_and_proposals(rows, model, status):
    verifier = SemanticVerifier(URL, MODEL)
    facts = FactSheet()
    facts.add("calls", "There were 14 calls.", "merchant.performance.calls")
    facts.add("idea", "Promotion idea for tomorrow.", "category.offer_catalog", kind="proposal")
    body = "There were 14 calls. Promotion is live. You have 2 days."
    _, indexed, segments = verifier._payload(body, facts)
    assert verifier._read(model_reply(rows, model), indexed, segments).status == status


@pytest.mark.parametrize("url", ["https://example.com/v1", "http://127.0.0.1@example.com", "http://127.0.0.1/?x=1"])
def test_audit_transport_accepts_only_loopback_without_credentials(url):
    with pytest.raises(ValueError, match="loopback"):
        SemanticVerifier(url, MODEL)


def engine_and_candidate(monkeypatch, *, insert_cause=True, model=MODEL):
    cfg = Config(llm_provider="openai_compat", llm_api_key="test-only", llm_model="writer",
                 verifier_base_url=URL, verifier_model=model)
    engine = Engine(cfg)
    decision = decide(*next(sample_cases()))
    body = decision.body
    if insert_cause:
        body = body.replace(decision.plan.ask, "A neighbor closing explains the change. " + decision.plan.ask)
    else:
        body = body.replace("calls are up", "your calls are up")
    assert not validator.check(body, decision.ctx, decision.plan, decision.cta).errors
    answer = LLMResult(data={"body": body}, provider="openai_compat", model=cfg.llm_model)

    async def complete(*args, **kwargs):
        return answer

    monkeypatch.setattr(engine.llm, "complete", lambda *args, **kwargs: answer)
    monkeypatch.setattr(engine.llm, "acomplete", complete)
    monkeypatch.setattr(selector, "pick", lambda candidates, *args, **kwargs: (0, candidates[0][1], {"c0": 8}))
    return engine, decision, body


def test_sync_semantic_veto_discards_a_cause_the_rules_missed(monkeypatch):
    engine, decision, body = engine_and_candidate(monkeypatch)

    def audit(text, facts, timeout):
        assert text == body and 0 < timeout <= engine.cfg.verifier_timeout_s
        assert any(f.source.startswith("merchant.performance") for f in facts.facts)
        return Assessment("unsupported")

    monkeypatch.setattr(engine.verifier, "audit", audit)
    result = engine.compose_sync(decision, "context-hash", budget_s=1)
    assert result.body == decision.body and result.reason == "semantic_unsupported"
    assert engine.stats.llm_used == 0 and engine.stats.verifier_calls == 1


@pytest.mark.asyncio
async def test_supported_rewrite_is_cached_after_verification(monkeypatch):
    engine, decision, body = engine_and_candidate(monkeypatch, insert_cause=False)

    async def audit(*args, **kwargs):
        return Assessment("pass")

    monkeypatch.setattr(engine.verifier, "aaudit", audit)
    result = await engine.compose_async(decision, "context-hash", budget_s=1)
    cached = await engine.compose_async(decision, "context-hash", budget_s=1)
    assert result.body == cached.body == body
    assert (result.source, cached.source) == ("llm", "cache")
    assert engine.stats.verifier_calls == 1 and engine.stats.llm_used == 1


@pytest.mark.asyncio
async def test_verifier_failure_falls_back_and_is_retryable(monkeypatch):
    engine, decision, _ = engine_and_candidate(monkeypatch)

    async def audit(*args, **kwargs):
        return Assessment("unavailable")

    monkeypatch.setattr(engine.verifier, "aaudit", audit)
    result = await engine.compose_async(decision, "context-hash", budget_s=1)
    assert result.reason == "semantic_unavailable" and result.body == decision.body
    assert not len(engine.cache)


@pytest.mark.asyncio
async def test_audit_in_flight_cannot_restore_a_reset_cache(monkeypatch):
    engine, decision, _ = engine_and_candidate(monkeypatch)
    started, complete = asyncio.Event(), asyncio.Event()

    async def audit(*args, **kwargs):
        started.set()
        await complete.wait()
        return Assessment("pass")

    monkeypatch.setattr(engine.verifier, "aaudit", audit)
    task = asyncio.create_task(engine.compose_async(decision, "context-hash", budget_s=1))
    await asyncio.wait_for(started.wait(), timeout=1)
    engine.invalidate()
    complete.set()
    result = await task
    assert result.reason == "evaluation_reset" and not result.body
    assert engine.stats.verifier_calls == 0 and not len(engine.cache)


def test_same_writer_and_verifier_model_uses_deterministic_copy(monkeypatch):
    engine, decision, _ = engine_and_candidate(monkeypatch, model="publisher/writer")
    monkeypatch.setattr(engine.llm, "complete", lambda *args, **kwargs: pytest.fail("writer must not be called"))
    result = engine.compose_sync(decision, "context-hash", budget_s=1)
    assert result.reason == "semantic_config" and result.body == decision.body
