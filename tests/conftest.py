import copy
import glob
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# tests must never call a real LLM, even when a key is exported in the developer's shell
os.environ["VERA_DISABLE_DOTENV"] = "1"
for _k in ("LLM_API_KEY", "ANTHROPIC_API_KEY", "LLM_MODEL", "GEMINI_API_KEY", "GROQ_API_KEY", "LLM_PROVIDER",
           "LLM_BASE_URL", "LLM_BACKUP_PROVIDER", "LLM_BACKUP_MODEL", "LLM_CACHE_PATH"):
    os.environ[_k] = ""
os.environ["LLM_CANDIDATES"] = "1"


def _load(sub, key):
    out = {}
    for f in glob.glob(os.path.join(ROOT, "expanded", sub, "*.json")):
        d = json.load(open(f))
        out[d.get(key) or d.get("slug") or d.get("id")] = d
    return out


@pytest.fixture(scope="session")
def data():
    return {
        "cats": _load("categories", "slug"),
        "merchants": _load("merchants", "merchant_id"),
        "customers": _load("customers", "customer_id"),
        "triggers": _load("triggers", "id"),
        "pairs": json.load(open(os.path.join(ROOT, "expanded", "test_pairs.json")))["pairs"],
    }


@pytest.fixture()
def make(data):
    """make(trigger_id, merchant_id=None, customer_id=None, **overrides) -> (category, merchant, trigger, customer)."""
    def _make(trigger_id, merchant_id=None, customer_id=None, merchant=None, trigger=None, customer=None):
        t = copy.deepcopy(data["triggers"][trigger_id])
        if trigger:
            t.update(trigger)
        mid = merchant_id or t.get("merchant_id")
        m = copy.deepcopy(data["merchants"][mid])
        if merchant:
            m.update(merchant)
        c = None
        cid = customer_id or t.get("customer_id")
        if cid:
            c = copy.deepcopy(data["customers"][cid])
            if customer:
                c.update(customer)
        return data["cats"][m["category_slug"]], m, t, c
    return _make
