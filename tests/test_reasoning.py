from copy import deepcopy
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from server import create_app
from vera.config import Config
from vera.decide import decide
from vera.grounding import verify


def pharmacy():
    category = {"slug": "pharmacies", "voice": {"tone": "precise"}, "peer_stats": {"avg_calls_30d": 30},
                "trend_signals": [{"query": "medicine home delivery", "delta_yoy": .46}]}
    merchant = {"merchant_id": "clearwater", "category_slug": "pharmacies", "identity": {
        "name": "Clearwater Pharmacy", "owner_first_name": "Kiran", "city": "Surat", "languages": ["en"], "verified": True},
        "performance": {"window_days": 30, "calls": 9, "views": 910, "delta_7d": {"calls_pct": .03, "views_pct": .04}},
        "signals": ["delivery_not_set_up"], "offers": []}
    trigger = {"id": "small-increase", "kind": "perf_spike", "scope": "merchant", "merchant_id": "clearwater",
               "payload": {"placeholder": True}, "urgency": 2}
    return category, merchant, trigger


def test_category_reasons_over_multiple_actions_and_reacts_to_new_capability_data():
    category, merchant, trigger = pharmacy()
    first = decide(category, merchant, trigger)
    assert {"event", "delivery_gap", "calls_gap"} <= {op["key"] for op in first.opportunities}
    assert "steps to add delivery" in first.body and first.next_action == "recommend"
    assert any(link.kind == "proposal" and any(source.startswith("category.trend_signals") for source in link.sources)
               for link in first.claims)
    merchant["signals"] = []
    second = decide(category, merchant, trigger)
    assert "steps to add delivery" not in second.body
    assert "delivery_gap" not in {op["key"] for op in second.opportunities}


def test_falling_delivery_interest_never_becomes_a_growth_claim():
    category, merchant, trigger = pharmacy()
    category["trend_signals"][0]["delta_yoy"] = -.39
    decision = decide(category, merchant, trigger)
    assert "39%" not in decision.body
    assert "delivery_gap" not in {op["key"] for op in decision.opportunities}


def test_rank_weights_are_operational_and_expose_the_decision_features():
    category, merchant, trigger = pharmacy()
    decision = decide(category, merchant, trigger, weights={"impact": 1, "actionability": 0,
                      "relevance": 0, "evidence": 0, "timing": 0, "personalization": 0})
    top = decision.opportunities[0]
    assert set(top["features"]) == {"impact", "actionability", "relevance", "evidence", "timing", "personalization"}
    assert top["score"] == top["features"]["impact"]
    assert any(candidate["score"] < top["score"] for candidate in decision.opportunities[1:])


def test_peer_conversion_uses_the_measured_window():
    category, merchant, trigger = pharmacy()
    merchant["performance"]["window_days"] = 14
    decision = decide(category, merchant, trigger)
    assert all(op["key"] != "calls_gap" for op in decision.opportunities)
    assert "against a pharmacy average of 30" not in decision.body


def test_explicit_intent_selects_an_inline_draft():
    category, merchant, trigger = pharmacy()
    trigger.update(kind="active_planning_intent", payload={"intent_topic": "refill reminder note"})
    decision = decide(category, merchant, trigger)
    assert decision.next_action == "draft" and decision.plan.draft and "CONFIRM" in decision.body


def test_evidence_graph_distinguishes_a_hypothesis_from_measured_calls():
    category, merchant, trigger = pharmacy()
    merchant["performance"]["delta_7d"]["calls_pct"] = .18
    trigger["payload"] = {"metric": "calls", "window": "7d", "delta_pct": .18, "likely_driver": "delivery awareness post"}
    decision = decide(category, merchant, trigger)
    facts = {fact.key: fact for fact in decision.ctx.facts.facts}
    assert facts["spike"].kind == "verified"
    assert facts["possible_driver"].kind == "hypothesis" and facts["possible_driver"].parents == ("spike",)
    assert "likely" in decision.body


def test_rechecked_consent_blocks_a_previous_customer_message():
    category, merchant, trigger = pharmacy()
    now = datetime(2027, 5, 1, 12, tzinfo=timezone.utc)
    trigger.update(kind="appointment_tomorrow", scope="customer", customer_id="iri", payload={
        "service_due": "collection", "slot_iso": "2027-05-02T15:30:00Z", "is_imminent": True})
    customer = {"customer_id": "iri", "merchant_id": "clearwater", "identity": {"name": "Ira", "language_pref": "en"},
                "relationship": {"last_visit": "2027-04-20"}, "consent": {"scope": ["appointment_reminders"]}}
    decision = decide(category, merchant, trigger, customer, now=now)
    assert decision.sendable
    ctx = deepcopy(decision.ctx)
    ctx.customer["consent"]["scope"] = ["promotional_offers"]
    assert "consent" in " ".join(verify(decision.body, ctx, decision.plan))
    assert decide(category, merchant, trigger, ctx.customer, now=now).next_action == "suppress"


def test_same_opening_for_a_second_trigger_waits_even_with_a_new_suppression_key():
    category, merchant, first = pharmacy()
    second = {**first, "id": "another-small-increase", "suppression_key": "separate-event"}
    with TestClient(create_app(Config())) as client:
        for scope, cid, payload in (("category", "pharmacies", category), ("merchant", "clearwater", merchant),
                                    ("trigger", first["id"], first), ("trigger", second["id"], second)):
            assert client.post("/v1/context", json={"scope": scope, "context_id": cid, "payload": payload,
                                                   "version": 1}).status_code == 200
        response = client.post("/v1/tick", json={"now": "2027-05-01T12:00:00Z", "available_triggers": [first["id"]]})
        assert len(response.json()["actions"]) == 1
        response = client.post("/v1/tick", json={"now": "2027-05-01T12:45:00Z", "available_triggers": [second["id"]]})
        assert response.json()["actions"] == []


def test_supply_notice_without_batch_scope_never_implies_the_pharmacy_stocks_it():
    category, merchant, trigger = pharmacy()
    trigger["kind"] = "supply_alert"
    category["digest"] = [{"id": "inventory-notice", "kind": "alert", "title": "Voluntary product recall notice by manufacturer X",
                           "summary": "The distributor posted a batch recall.", "source": "Distributor Bulletin"}]
    decision = decide(category, merchant, trigger)
    assert "Distributor Bulletin" in decision.body and "one of your medicines" not in decision.body
    assert decision.tick_skip == "recall_has_no_verified_batches" and decision.next_action == "wait"


def test_placeholder_wedding_followup_uses_the_recorded_date_and_no_unverified_service():
    category, merchant, trigger = pharmacy()
    category["slug"] = merchant["category_slug"] = "salons"
    trigger.update(kind="wedding_package_followup", scope="customer", customer_id="tara")
    customer = {"customer_id": "tara", "merchant_id": "clearwater", "identity": {"name": "Tara", "language_pref": "en"},
                "preferences": {"wedding_date": "2027-08-10"}, "consent": {"scope": ["wedding_package_followup"]}}
    now = datetime(2027, 5, 1, 12, tzinfo=timezone.utc)
    decision = decide(category, merchant, trigger, customer, now=now)
    assert "10 Aug" in decision.body and "skin-prep" not in decision.body
    customer["preferences"].clear()
    assert not decide(category, merchant, trigger, customer, now=now).sendable


def test_seasonal_label_does_not_explain_a_decline_with_an_unrelated_peak():
    category, merchant, trigger = pharmacy()
    category["slug"] = merchant["category_slug"] = "gyms"
    category["seasonal_beats"] = [{"month_range": "Jan", "note": "resolution surge"},
                                  {"month_range": "Apr-Jun", "note": "lowest acquisition window"}]
    trigger["kind"] = "seasonal_perf_dip"
    merchant["performance"]["delta_7d"] = {"views_pct": -.35, "calls_pct": -.20}
    january = datetime(2027, 1, 5, 12, tzinfo=timezone.utc)
    decision = decide(category, merchant, trigger, now=january)
    assert "down 35%" in decision.body and "resolution surge" not in decision.body and "expected" not in decision.body
    merchant["performance"]["delta_7d"] = {"views_pct": .35, "calls_pct": .20}
    decision = decide(category, merchant, trigger, now=january)
    assert "up 35%" in decision.body and decision.tick_skip == "trigger_contradicted_by_data"


def test_lapsed_total_does_not_assume_year_to_date_cohort_membership():
    category, merchant, trigger = pharmacy()
    trigger["kind"] = "winback_eligible"
    merchant["subscription"] = {"status": "expired", "days_since_expiry": 24}
    merchant["customer_aggregate"] = {"lapsed_90d_plus": 221, "total_unique_ytd": 710}
    decision = decide(category, merchant, trigger)
    assert "221 customers haven't been back in 90+ days" in decision.body
    assert "710" not in decision.body
