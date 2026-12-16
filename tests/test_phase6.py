"""Phase 6: provider layer (Gemini / Groq over OpenAI-compatible HTTP), 429 handling, backup, disk cache, candidates,
selector, source/reason bookkeeping, option replies, new levers. Nothing here calls a real API: httpx.MockTransport
plays the provider."""
import asyncio
import json

import httpx
import pytest

from bot import LLMRequired, compose_full
from test_phase3 import FakeLLM, brief_of, cfg
from vera import config as config_mod
from vera import selector
from vera.engine import Engine
from vera.llm import LLM, LLMResult, parse_retry_seconds
from vera.llmcache import DiskCache


# -- helpers --------------------------------------------------------------------
def ok_response(body="hello", usage=(5, 3)):
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"body": body})}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}})


def oa_cfg(**kw):
    c = config_mod.Config(llm_provider="gemini", llm_api_key="k-primary", llm_model="gemini-test",
                          llm_base_url="https://primary.test/v1/", precompose=False)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def with_backup(c):
    c.backup_provider, c.backup_api_key, c.backup_model = "groq", "k-backup", "openai/gpt-oss-120b"
    c.backup_base_url = "https://backup.test/v1"
    return c


def mock_llm(handler, c=None):
    llm = LLM(c or oa_cfg())
    llm._hx_sync = httpx.Client(transport=httpx.MockTransport(handler))
    return llm


@pytest.fixture()
def sleeps(monkeypatch):
    rec = []
    monkeypatch.setattr("vera.llm.time.sleep", lambda s: rec.append(s))
    return rec


# -- request shape ----------------------------------------------------------------
def test_request_is_openai_compatible_with_temperature_zero_and_generous_max_tokens():
    seen = []

    def h(req):
        seen.append(req)
        return ok_response("hi")

    r = mock_llm(h).complete("sys", "usr", ("body",), timeout=30)
    assert r.ok and r.data == {"body": "hi"} and r.provider == "gemini" and r.model == "gemini-test"
    req = seen[0]
    assert str(req.url) == "https://primary.test/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer k-primary"
    body = json.loads(req.content)
    assert body["temperature"] == 0.0 and body["max_tokens"] == 3000 and body["response_format"] == {"type": "json_object"}
    assert body["messages"][0] == {"role": "system", "content": "sys"} and body["messages"][1]["role"] == "user"


def test_a_rejected_temperature_is_dropped_once_and_remembered():
    seen = []

    def h(req):
        b = json.loads(req.content)
        seen.append("temperature" in b)
        if "temperature" in b:
            return httpx.Response(400, json={"error": {"message": "Unsupported parameter: temperature"}})
        return ok_response()

    llm = mock_llm(h)
    assert llm.complete("s", "u", timeout=30).ok
    assert llm.complete("s", "u2", timeout=30).ok
    assert seen == [True, False, False]


def test_rejected_json_mode_and_effort_are_dropped_too():
    def h(req):
        b = json.loads(req.content)
        if "response_format" in b:
            return httpx.Response(400, text="response_format is not supported by this model")
        if "reasoning_effort" in b:
            return httpx.Response(400, text="reasoning_effort is not supported")
        return ok_response()

    assert mock_llm(h).complete("s", "u", timeout=30).ok


def test_fenced_or_chatty_json_is_still_parsed_and_truncated_thinking_is_named():
    def fenced(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": 'Sure!\n```json\n{"body": "x"}\n```'}, "finish_reason": "stop"}]})

    assert mock_llm(fenced).complete("s", "u", timeout=30).data == {"body": "x"}

    def cut(req):
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})

    assert mock_llm(cut).complete("s", "u", timeout=30).error == "truncated"


@pytest.mark.parametrize("status,code", [(401, "auth"), (403, "permission"), (404, "model_not_found"), (500, "http_500")])
def test_http_errors_become_short_codes_never_exceptions(status, code, sleeps):
    r = mock_llm(lambda req: httpx.Response(status, text="boom")).complete("s", "u", timeout=30)
    assert not r.ok and r.error == code


def test_a_network_failure_is_a_code_not_a_crash():
    def h(req):
        raise httpx.ConnectError("down")

    assert mock_llm(h).complete("s", "u", timeout=30).error == "connection"


# -- 429, pacing, backup -----------------------------------------------------------
def test_429_is_waited_out_using_retry_after_then_succeeds(sleeps):
    n = {"i": 0}

    def h(req):
        n["i"] += 1
        if n["i"] == 1:
            return httpx.Response(429, headers={"retry-after": "7"}, text="slow down")
        return ok_response()

    llm = mock_llm(h)
    r = llm.complete("s", "u", timeout=60)
    assert r.ok and n["i"] == 2 and any(s >= 7 for s in sleeps) and llm.rate_limit_hits == 1 and r.waited_s >= 7


def test_429_longer_than_the_budget_is_reported_as_rate_limited_not_waited(sleeps):
    r = mock_llm(lambda req: httpx.Response(429, headers={"retry-after": "50"}, text="x")).complete("s", "u", timeout=5)
    assert r.error == "rate_limited" and not sleeps


def test_daily_quota_parks_the_primary_and_the_backup_answers(sleeps):
    hosts = []

    def h(req):
        hosts.append(req.url.host)
        if req.url.host == "primary.test":
            return httpx.Response(429, text='{"error": "Quota exceeded: requests per day limit reached"}')
        return ok_response("from backup")

    llm = mock_llm(h, with_backup(oa_cfg()))
    r1 = llm.complete("s", "u1", timeout=30)
    r2 = llm.complete("s", "u2", timeout=30)
    assert r1.ok and r1.provider == "groq" and r2.provider == "groq"
    assert hosts.count("primary.test") == 1                    # parked for an hour after the first daily-quota 429
    assert not sleeps


def test_a_server_error_on_the_primary_falls_over_to_the_backup(sleeps):
    hosts = []

    def h(req):
        hosts.append(req.url.host)
        return httpx.Response(503, text="x") if req.url.host == "primary.test" else ok_response("b")

    r = mock_llm(h, with_backup(oa_cfg())).complete("s", "u", timeout=30)
    assert r.ok and r.provider == "groq" and r.model == "openai/gpt-oss-120b"
    assert hosts == ["primary.test", "primary.test", "backup.test"]            # one retry on the overloaded provider first


def test_a_single_503_blip_is_retried_on_the_same_provider_and_succeeds(sleeps):
    n = {"i": 0}

    def h(req):
        n["i"] += 1
        return httpx.Response(503, text="overloaded") if n["i"] == 1 else ok_response("second try")

    r = mock_llm(h, with_backup(oa_cfg())).complete("s", "u", timeout=30)
    assert r.ok and r.provider == "gemini" and r.data == {"body": "second try"} and sleeps == [2.0]


def test_no_503_retry_when_the_budget_is_nearly_gone(sleeps):
    r = mock_llm(lambda req: httpx.Response(503, text="x")).complete("s", "u", timeout=3)
    assert r.error == "http_503" and not sleeps


def test_requests_per_minute_pacing_spaces_calls(sleeps):
    llm = mock_llm(lambda req: ok_response(), oa_cfg(llm_rpm=30.0))      # one request every 2 s
    llm.complete("s", "a", timeout=60)
    llm.complete("s", "b", timeout=60)
    assert sleeps and 1.0 <= sleeps[0] <= 2.1


def test_pacing_that_would_exceed_the_budget_says_so_instead_of_blocking(sleeps):
    llm = mock_llm(lambda req: ok_response(), oa_cfg(llm_rpm=1.0))       # one a minute
    assert llm.complete("s", "a", timeout=3).ok
    r = llm.complete("s", "b", timeout=3)
    assert r.error == "rate_limited_local" and not sleeps


def test_async_path_also_waits_out_a_429():
    n = {"i": 0}

    def h(req):
        n["i"] += 1
        return httpx.Response(429, headers={"retry-after": "0"}, text="x") if n["i"] == 1 else ok_response("async")

    async def go():
        llm = LLM(oa_cfg())
        llm._hx_async[id(asyncio.get_running_loop())] = httpx.AsyncClient(transport=httpx.MockTransport(h))
        return await llm.acomplete("s", "u", timeout=20)

    r = asyncio.run(go())
    assert r.ok and r.data == {"body": "async"} and n["i"] == 2


@pytest.mark.parametrize("headers,text,expected", [
    ({"retry-after": "7"}, "", 7.0),
    ({}, '{"details":[{"retryDelay":"34s"}]}', 34.0),
    ({}, "Please try again in 1m30s.", 90.0),
    ({}, "Please try again in 2.5s", 2.5),
    ({}, "no hint here", 10.0),
])
def test_retry_hints_are_parsed(headers, text, expected):
    assert parse_retry_seconds(headers, text) == pytest.approx(expected)


# -- disk cache ---------------------------------------------------------------------
def test_disk_cache_answers_the_second_identical_call_without_http(tmp_path):
    calls = {"n": 0}

    def h(req):
        calls["n"] += 1
        return ok_response("once")

    path = str(tmp_path / "c.jsonl")
    llm = mock_llm(h, oa_cfg(llm_cache_path=path))
    a, b = llm.complete("s", "u", timeout=30), llm.complete("s", "u", timeout=30)
    assert calls["n"] == 1 and not a.cached and b.cached and b.data == a.data
    again = mock_llm(h, oa_cfg(llm_cache_path=path))                   # a new process reads the file
    assert again.complete("s", "u", timeout=30).cached and calls["n"] == 1
    assert len(DiskCache(path)) == 1


def test_disk_cache_key_separates_candidates_and_never_stores_errors(tmp_path):
    n = {"i": 0}

    def h(req):
        n["i"] += 1
        return httpx.Response(401, text="x") if n["i"] == 1 else ok_response(f"v{n['i']}")

    llm = mock_llm(h, oa_cfg(llm_cache_path=str(tmp_path / "c.jsonl")))
    assert not llm.complete("s", "u", extra_key="stake", timeout=30).ok                 # error: not cached
    a = llm.complete("s", "u", extra_key="stake", timeout=30)
    b = llm.complete("s", "u", extra_key="proof", timeout=30)
    assert a.ok and b.ok and a.data != b.data


def test_the_live_server_config_has_no_disk_cache_by_default():
    assert config_mod.Config().llm_cache_path == ""
    assert LLM(oa_cfg()).disk is None


def test_summary_reports_latency_percentiles_errors_and_429_hits(sleeps):
    n = {"i": 0}

    def h(req):
        n["i"] += 1
        return httpx.Response(429, headers={"retry-after": "1"}, text="x") if n["i"] == 1 else ok_response()

    llm = mock_llm(h)
    llm.complete("s", "a", timeout=60)
    llm.complete("s", "b", timeout=60)
    s = llm.summary()
    p = s["providers"]["gemini:gemini-test"]
    assert s["rate_limit_hits"] == 1 and p["ok"] == 2 and p["latency_ms_p50"] is not None and p["latency_ms_p95"] is not None


# -- config / provider selection --------------------------------------------------------
def _env(monkeypatch, **kw):
    for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY", "LLM_BACKUP_PROVIDER"):
        monkeypatch.setenv(k, kw.get(k, ""))


def test_no_key_means_llm_off(monkeypatch):
    _env(monkeypatch)
    c = config_mod.load()
    assert not c.llm_enabled and c.llm_provider == "anthropic" and LLM(c).enabled is False


def test_gemini_key_alone_selects_gemini_flash_lite_with_temperature_zero(monkeypatch):
    _env(monkeypatch, GEMINI_API_KEY="g")
    c = config_mod.load()
    assert c.llm_provider == "gemini" and c.llm_enabled and c.llm_model.startswith("gemini-") and "lite" in c.llm_model
    assert c.llm_temperature == 0.0 and c.llm_base_url.endswith("/openai/") and c.backup_provider == ""


def test_both_keys_make_groq_the_backup(monkeypatch):
    _env(monkeypatch, GEMINI_API_KEY="g", GROQ_API_KEY="q")
    c = config_mod.load()
    assert c.llm_provider == "gemini" and c.backup_provider == "groq" and c.backup_model == "openai/gpt-oss-120b"
    assert [e.provider for e in LLM(c).endpoints] == ["gemini", "groq"]


def test_groq_alone_is_primary_and_a_gemini_model_name_is_ignored_for_it(monkeypatch):
    _env(monkeypatch, GROQ_API_KEY="q", LLM_MODEL="gemini-3.5-flash-lite")
    c = config_mod.load()
    assert c.llm_provider == "groq" and c.llm_model == "openai/gpt-oss-120b"


# -- engine: reasons, candidates, selector -------------------------------------------------
def _pair(data, test_id):
    p = next(p for p in data["pairs"] if p["test_id"] == test_id)
    t, m = data["triggers"][p["trigger_id"]], data["merchants"][p["merchant_id"]]
    c = data["customers"].get(p["customer_id"]) if p.get("customer_id") else None
    return data["cats"][m["category_slug"]], m, t, c


def test_llm_off_is_recorded_not_silent(data):
    d = compose_full(*_pair(data, "T22"), use_llm=True, engine=Engine(config_mod.Config()))
    assert d.source == "fallback" and d.source_reason.startswith("llm_disabled")
    with pytest.raises(LLMRequired):
        compose_full(*_pair(data, "T22"), use_llm=True, engine=Engine(config_mod.Config()), require_llm=True)


def test_use_llm_false_is_recorded_and_require_llm_refuses_it(data):
    d = compose_full(*_pair(data, "T22"), use_llm=False)
    assert d.source == "fallback" and d.source_reason == "llm_not_requested"
    with pytest.raises(LLMRequired):
        compose_full(*_pair(data, "T22"), use_llm=False, require_llm=True)


def test_an_api_error_is_the_recorded_reason_and_is_not_cached(data):
    c = cfg()
    eng = Engine(c, llm=FakeLLM(c, script=lambda b: LLMResult(error="rate_limited")))
    d = compose_full(*_pair(data, "T22"), use_llm=True, engine=eng)
    assert d.source == "fallback" and d.source_reason == "llm_error:rate_limited"
    assert eng.stats.fallback_reasons == {"llm_error:rate_limited": 1}
    eng.llm.script = lambda b: {"body": b["reference_draft"]}                   # provider recovers
    d2 = compose_full(*_pair(data, "T22"), use_llm=True, engine=eng)
    assert d2.source == "llm"


def test_a_message_the_validator_rejects_twice_is_a_fallback_with_the_validator_reason(data):
    c = cfg()
    eng = Engine(c, llm=FakeLLM(c, script=lambda b: {"body": "Sure! 99999 patients waiting, see http://x.com"}))
    d = compose_full(*_pair(data, "T22"), use_llm=True, engine=eng)
    assert d.source == "fallback" and d.source_reason.startswith("validator_rejected")


def test_llm_success_records_provider_model_and_source(data):
    c = cfg()
    eng = Engine(c, llm=FakeLLM(c, script=lambda b: LLMResult(data={"body": b["reference_draft"]}, provider="gemini", model="gemini-test")))
    d = compose_full(*_pair(data, "T22"), use_llm=True, engine=eng, require_llm=True)
    assert d.source == "llm" and d.provider == "gemini" and d.model == "gemini-test" and not d.validation


def test_three_candidates_use_three_different_angles_and_one_wins(data):
    c = cfg(llm_candidates=3)
    eng = Engine(c, llm=FakeLLM(c))
    d = compose_full(*_pair(data, "T22"), use_llm=True, engine=eng)
    angles = [b.get("angle", "") for b in eng.llm.briefs]
    assert len(angles) == 3 and len(set(angles)) == 3
    assert d.source in ("llm", "fallback") and d.candidates and not d.validation


def test_a_rate_limited_provider_is_not_hammered_for_every_candidate(data):
    c = cfg(llm_candidates=3)
    eng = Engine(c, llm=FakeLLM(c, script=lambda b: LLMResult(error="quota_exhausted")))
    d = compose_full(*_pair(data, "T22"), use_llm=True, engine=eng)
    assert eng.llm.calls == 1 and d.source == "fallback" and d.source_reason == "llm_error:quota_exhausted"


def test_a_bad_candidate_is_dropped_and_a_good_one_still_wins(data):
    c = cfg(llm_candidates=3)

    def script(b):                                  # the "question" angle returns a URL, which the validator must reject
        if b.get("angle", "").startswith("Open with the specific thing you noticed"):
            return {"body": "Check http://spam.example now"}
        return {"body": b["reference_draft"]}

    eng = Engine(c, llm=FakeLLM(c, script=script))
    d = compose_full(*_pair(data, "T22"), use_llm=True, engine=eng)
    assert eng.stats.llm_rejected == 1 and "http" not in d.body and not d.validation


def test_selector_prefers_a_concrete_opening_and_a_tiny_reply_and_punishes_filler():
    concrete = "Dr Meera, 124 patients searched for dental cleaning near you last week. Want me to draft the post? Reply YES."
    filler = "Hope you are doing well. Just checking in to touch base about your profile, kindly let me know your thoughts whenever."
    assert selector.score(concrete, ["124"]) > selector.score(filler, ["124"])
    idx, body, scores = selector.pick([("a", filler), ("b", concrete)], ["124"], "")
    assert idx == 1 and body == concrete and "c1" in scores


def test_the_template_competes_with_a_small_penalty_so_a_worse_rewrite_cannot_beat_it():
    good = "Dr Meera, 124 patients searched for dental cleaning near you last week. Want me to draft the post? Reply YES."
    bad = "Hope you are doing well, just checking in to touch base, kindly reply when free."
    idx, body, _ = selector.pick([("a", bad)], ["124"], good)
    assert idx == -1 and body == good


# -- option replies (1 / 2) ------------------------------------------------------------
def test_validator_allows_the_digits_1_and_2_only_when_the_message_offers_options(data):
    from copy import deepcopy
    from bot import decide
    cat, merchant, trigger, customer = deepcopy(_pair(data, "T03"))
    customer["consent"]["scope"] = ["appointment_reminders"]
    trigger["payload"] = {"appointment_iso": "2026-04-27T15:30:00+05:30"}
    d = decide(cat, merchant, trigger, customer)
    assert d.plan.options and ("1" in d.body and "2" in d.body)
    assert not d.validation


def test_no_message_in_the_30_pairs_is_flagged_by_the_validator(data):
    for p in data["pairs"]:
        d = compose_full(*_pair(data, p["test_id"]), use_llm=False)
        assert not d.validation, (p["test_id"], d.validation)


# -- planner behaviour added in this phase ------------------------------------------------
def _body(data, tid):
    return compose_full(*_pair(data, tid), use_llm=False)


def test_a_lapsed_customer_is_told_it_has_been_a_while_but_never_for_how_long(data):
    from copy import deepcopy
    cat, merchant, trigger, customer = deepcopy(_pair(data, "T14"))
    customer["consent"]["scope"] = ["winback_offers"]
    d = compose_full(cat, merchant, trigger, customer, use_llm=False)
    assert "it's been a while since your last visit on 1 apr" in d.body.lower()
    assert not any(w in d.body for w in ("months", "weeks", "days", "year"))
    assert d.plan.options == ["this week", "next week"] and "check-up" in d.body


def test_the_while_wording_is_not_used_for_a_trigger_that_does_not_say_lapsed(data):
    d = _body(data, "T08")                                           # chronic_refill_due on a dentist: mismatch
    assert "been a while" not in d.body and "medicine" not in d.body.lower()
    assert d.body == "" and "unrelated" in d.skip_reason


def test_a_pharmacy_thank_you_names_the_last_visit_and_asks_for_a_medicine_name_or_strip_photo(data):
    from copy import deepcopy
    cat, merchant, trigger, customer = deepcopy(_pair(data, "T15"))
    customer["consent"]["scope"] = ["winback_offers"]
    customer["state"] = "lapsed_soft"
    d = compose_full(cat, merchant, trigger, customer, use_llm=False)
    assert "12" in d.body and "1 Apr" in d.body and "strip" in d.body and "delivery" not in d.body.lower()


def test_a_performance_message_never_pivots_to_a_plan_renewal_when_a_performance_lever_exists(data):
    d = _body(data, "T25")
    assert "up 8%" in d.body and "lapsed" not in d.body.lower() and "renew" not in d.body.lower()
    assert "fell" not in d.body.lower() and "dip" not in d.body.lower()


def test_an_appointment_reminder_uses_the_categorys_own_word(data):
    import copy
    from bot import decide
    cat, m, t, c = copy.deepcopy(_pair(data, "T03"))
    c["consent"]["scope"] = ["appointment_reminders"]
    t["payload"] = {"appointment_iso": "2026-04-27T15:30:00+05:30"}
    assert "appointment" in decide(cat, m, t, c).body
    rest = next(x for x in data["merchants"].values() if x["category_slug"] == "restaurants")
    gym = next(x for x in data["merchants"].values() if x["category_slug"] == "gyms")
    for merch, word in ((rest, "table booking"), (gym, "booking")):
        cust = copy.deepcopy(c)
        cust["merchant_id"] = merch["merchant_id"]
        trg = copy.deepcopy(t)
        trg["merchant_id"] = merch["merchant_id"]
        d = decide(data["cats"][merch["category_slug"]], merch, trg, cust)
        assert word in d.body and "appointment" not in d.body, (merch["category_slug"], d.body)


def test_a_curious_ask_is_never_a_bare_question(data):
    for tid in ("T12",):
        assert any(ch.isdigit() for ch in _body(data, tid).body), tid


# -- the live server records who wrote what -------------------------------------------------
def _tick_with(llm_script, data, **kw):
    from fastapi.testclient import TestClient
    from server import create_app
    from test_phase3 import load_all
    from vera.state import BotState
    c = cfg(**kw)
    state = BotState(c, Engine(c, llm=FakeLLM(c, script=llm_script)))
    with TestClient(create_app(c, state)) as client:
        load_all(client, data)
        ids = list(data["triggers"])[:8]
        acts = client.post("/v1/tick", json={"now": "2026-04-26T10:00:00Z", "available_triggers": ids}).json()["actions"]
        stats = client.get("/v1/stats").json()
    return acts, stats, state


def test_stats_say_how_many_sent_messages_the_llm_wrote(data):
    acts, stats, state = _tick_with(lambda b: {"body": b["reference_draft"]} if "reference_draft" in b else {"intro": "", "closing": ""}, data)
    assert acts and stats["sent_by"].get("llm", 0) + stats["sent_by"].get("fallback", 0) + stats["sent_by"].get("cache", 0) == len(acts)
    assert {c.source for c in state.conversations.values()} <= {"llm", "fallback", "cache"} and all(c.source for c in state.conversations.values())


def test_stats_name_the_reason_when_the_llm_failed_in_the_live_tick(data):
    acts, stats, state = _tick_with(lambda b: LLMResult(error="rate_limited"), data)
    assert acts and stats["sent_by"].get("llm", 0) == 0 and stats["sent_by"]["fallback"] == len(acts)
    assert stats["sent_by"]["fallback_reasons"] == {"llm_error:rate_limited": len(acts)}
    assert all(c.source_reason.startswith("llm_error:rate_limited") for c in state.conversations.values())


def test_teardown_wipes_the_source_counters(data):
    from fastapi.testclient import TestClient
    from server import create_app
    from test_phase3 import load_all
    from vera.state import BotState
    c = cfg()
    state = BotState(c, Engine(c, llm=FakeLLM(c, script=lambda b: LLMResult(error="rate_limited"))))
    with TestClient(create_app(c, state)) as client:
        load_all(client, data)
        client.post("/v1/tick", json={"now": "2026-04-26T10:00:00Z", "available_triggers": list(data["triggers"])[:5]})
        assert state.sent_sources
        client.post("/v1/teardown")
        assert not state.sent_sources and not state.conversations
