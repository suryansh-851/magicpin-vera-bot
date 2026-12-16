"""Phase 2: store + decision engine + fallback composer (no LLM anywhere)."""
import json
import re

import pytest

from bot import compose, compose_full
from vera.store import ContextStore

SEND_AS = {"vera", "merchant_on_behalf"}
CTAS = {"open_ended", "binary_yes_no", "binary_confirm_cancel", "multi_choice_slot", "none"}


# -- store ------------------------------------------------------------------
def test_store_versioning_and_atomic_replace():
    s = ContextStore()
    assert s.put("merchant", "m1", 1, {"a": 1})[0] == "ok"
    assert s.put("merchant", "m1", 1, {"a": 2}) == ("stale", 1)     # same version -> rejected
    assert s.put("merchant", "m1", 0, {"a": 3}) == ("stale", 1)     # lower -> rejected
    assert s.get("merchant", "m1") == {"a": 1}
    assert s.put("merchant", "m1", 2, {"a": 4})[0] == "ok"
    assert s.get("merchant", "m1") == {"a": 4} and s.version("merchant", "m1") == 2
    assert s.counts() == {"category": 0, "merchant": 1, "customer": 0, "trigger": 0}
    s.clear()
    assert s.counts() == {"category": 0, "merchant": 0, "customer": 0, "trigger": 0}


# -- the 30 canonical pairs --------------------------------------------------
def test_all_30_pairs_compose_or_record_a_policy_suppression_without_llm(data):
    assert len(data["pairs"]) == 30
    bodies = set()
    suppressed = 0
    for p in data["pairs"]:
        t, m = data["triggers"][p["trigger_id"]], data["merchants"][p["merchant_id"]]
        c = data["customers"].get(p["customer_id"]) if p.get("customer_id") else None
        d = compose_full(data["cats"][m["category_slug"]], m, t, c)
        assert d.validation == [], (p["test_id"], d.validation, d.body)
        assert d.send_as in SEND_AS and d.cta in CTAS
        assert d.send_as == ("merchant_on_behalf" if c else "vera")
        assert d.rationale and d.suppression_key
        if not d.sendable:
            assert c and d.cta == "none" and ("consent" in d.skip_reason or "category" in d.skip_reason or "record is active" in d.skip_reason)
            suppressed += 1
            continue
        assert "http" not in d.body.lower() and "www." not in d.body.lower()
        bodies.add(re.sub(r"\W+", " ", d.body.lower()))
    assert suppressed == 2 and len(bodies) == 30 - suppressed


def test_compose_returns_exactly_the_contract_keys(make):
    out = compose(*make("trg_013_corporate_thali_planning"))
    assert set(out) == {"body", "cta", "send_as", "suppression_key", "rationale"}


def test_compose_is_deterministic(make):
    a = compose(*make("trg_013_corporate_thali_planning"))
    b = compose(*make("trg_013_corporate_thali_planning"))
    assert a == b


# -- data traps -------------------------------------------------------------
def test_no_double_dr(data):
    checked = 0
    for m in data["merchants"].values():
        if (m["identity"].get("owner_first_name") or "").startswith("Dr"):
            cat = data["cats"][m["category_slug"]]
            for kind in ("perf_dip", "research_digest", "curious_ask_due", "milestone_reached"):
                trg = {"id": f"t_{kind}", "scope": "merchant", "kind": kind, "merchant_id": m["merchant_id"],
                       "payload": {"placeholder": True}, "urgency": 2}
                body = compose(cat, m, trg)["body"]
                assert body and "Dr. Dr." not in body and "Dr Dr" not in body
                checked += 1
    assert checked >= 8


def test_placeholder_payload_invents_no_event(make):
    # T10: competitor_opened with a placeholder payload -> no name / distance / date / offer invented
    cat, m, t, c = make(next(k for k in _ids("competitor_opened", placeholder=True)))
    out = compose(cat, m, t, c)["body"]
    assert not re.search(r"\d+(\.\d+)?\s*km|opened (on|at)\b", out)


def _ids(kind, placeholder):
    import glob, json, os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for f in sorted(glob.glob(os.path.join(root, "expanded", "triggers", "*.json"))):
        t = json.load(open(f))
        if t["kind"] == kind and bool(t["payload"].get("placeholder")) == placeholder:
            yield t["id"]


def test_contradicted_perf_dip_tells_the_truth(data):
    # T25: trigger says dip, merchant numbers say up -> must not announce a drop
    p = next(p for p in data["pairs"] if p["test_id"] == "T25")
    t, m = data["triggers"][p["trigger_id"]], data["merchants"][p["merchant_id"]]
    d = compose_full(data["cats"][m["category_slug"]], m, t)
    assert d.plan.evidence == "contradicted"
    assert re.search(r"don't show|not a dip|no dip|up \d+%", d.body)
    assert d.tick_skip == "trigger_contradicted_by_data" or d.tick_skip is None


def test_customer_without_consent_gets_no_message(make):
    cat, m, t, c = make("trg_076_appointment_tomorrow_m_019_karim_salon_lu")
    c["preferences"]["reminder_opt_in"] = False
    out = compose(cat, m, t, c)
    assert out["body"] == "" and out["skip_reason"]
    cat, m, t, c = make("trg_076_appointment_tomorrow_m_019_karim_salon_lu")
    c["consent"]["scope"] = []
    assert compose(cat, m, t, c)["body"] == ""


def test_customer_trigger_without_customer_record_is_safe(make):
    cat, m, t, _ = make("trg_076_appointment_tomorrow_m_019_karim_salon_lu")
    out = compose(cat, m, t, None)
    assert out["body"] == "" and out["skip_reason"]


def test_promo_only_scope_covers_appointments_only_with_an_explicit_reminder_opt_in(data):
    p = next(p for p in data["pairs"] if p["test_id"] == "T03")
    t, m, c = data["triggers"][p["trigger_id"]], data["merchants"][p["merchant_id"]], data["customers"][p["customer_id"]]
    d = compose_full(data["cats"][m["category_slug"]], m, t, c)
    assert c["preferences"]["reminder_opt_in"] is True and d.consent == "full" and "tomorrow" in d.body
    c = json.loads(json.dumps(c))
    c["preferences"]["reminder_opt_in"] = False
    d = compose_full(data["cats"][m["category_slug"]], m, t, c)
    assert d.consent == "none" and d.body == ""
    c["preferences"].pop("reminder_opt_in")
    d = compose_full(data["cats"][m["category_slug"]], m, t, c)
    assert d.consent == "none" and d.body == "" and "consent scope" in d.skip_reason


def test_unrelated_customer_kind_is_suppressed(data):
    p = next(p for p in data["pairs"] if p["test_id"] == "T08")
    t, m, c = data["triggers"][p["trigger_id"]], data["merchants"][p["merchant_id"]], data["customers"][p["customer_id"]]
    d = compose_full(data["cats"][m["category_slug"]], m, t, c)
    assert not d.sendable and "unrelated" in d.skip_reason
    # T29: a gym member recall is a plausible win-back, so it sends without any clinical recall wording
    p = next(p for p in data["pairs"] if p["test_id"] == "T29")
    t, m, c = data["triggers"][p["trigger_id"]], data["merchants"][p["merchant_id"]], data["customers"][p["customer_id"]]
    d = compose_full(data["cats"][m["category_slug"]], m, t, c)
    assert d.sendable and "check-up" not in d.body.lower()


def test_parent_and_via_son_addressing(data):
    # find a "(parent: X)" customer and a whatsapp_via_son customer, with a customer-facing trigger
    seen_parent = seen_via = False
    for t in data["triggers"].values():
        cid = t.get("customer_id")
        if not cid or cid not in data["customers"]:
            continue
        c = data["customers"][cid]
        m = data["merchants"][t["merchant_id"]]
        name = c["identity"]["name"]
        if "(parent:" in name and not seen_parent:
            parent = re.search(r"parent:\s*([^)]+)", name).group(1).strip()
            body = compose(data["cats"][m["category_slug"]], m, t, c)["body"]
            if body:
                assert parent in body.split(".")[0]
                seen_parent = True
        if c["preferences"].get("channel", "").endswith("via_son") and not seen_via:
            body = compose(data["cats"][m["category_slug"]], m, t, c)["body"]
            if body:
                assert re.search(r"\bji\b|Mr\.|Mrs\.", body)
                seen_via = True
    assert seen_parent or seen_via  # at least one of the patterns exists in the data


def test_weekday_dropped_when_it_disagrees_with_iso_date(data):
    p = next(p for p in data["pairs"] if p["test_id"] == "T28")
    t, m, c = data["triggers"][p["trigger_id"]], data["merchants"][p["merchant_id"]], data["customers"][p["customer_id"]]
    body = compose(data["cats"][m["category_slug"]], m, t, c)["body"]
    assert not re.search(r"\b(Wed|Thu)\b", body)  # '5 Nov' is a Thursday in 2026, the label said Wed


def test_no_url_and_no_invented_numbers_across_all_100_triggers(data):
    bad = []
    for t in data["triggers"].values():
        m = data["merchants"][t["merchant_id"]]
        c = data["customers"].get(t.get("customer_id")) if t.get("customer_id") else None
        d = compose_full(data["cats"][m["category_slug"]], m, t, c)
        if d.body and d.validation:
            bad.append((t["id"], d.validation, d.body))
    assert not bad, bad[:3]


def test_unknown_trigger_kind_never_crashes(make):
    cat, m, t, c = make("trg_013_corporate_thali_planning", trigger={"kind": "brand_new_kind", "payload": {"x": 1}})
    out = compose(cat, m, t, None)
    assert out["body"] and "http" not in out["body"]


def test_garbage_inputs_never_crash():
    out = compose({}, {}, {}, None)
    assert isinstance(out["body"], str)
    out = compose(None, None, None, None)
    assert isinstance(out["body"], str)
