"""AI layer: the model may explain and propose, but only verified numbers and verified-feasible options get through."""
import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from conftest import ASOF, base_input, make_snapshot
from finio import ai, config, store
from finio.api import create_app
from finio.engine import run
from finio.money import jsonable
from finio.policy import POLICY

URL = config.get("TEST_DATABASE_URL") or "postgresql+psycopg://localhost/finio_test"


class Fake:
    model = "fake-model"

    def __init__(self, fn):
        self.fn = fn

    def chat_json(self, system, user):
        return self.fn(system, json.loads(user))


def stored(raw, snap=None):
    return jsonable(run(raw, snap or make_snapshot(), POLICY, ASOF))


UNDERFUNDED = lambda: base_input(goals=[{"name": "House", "target_amount": "20000000", "target_date": "2036-04-01",
                                         "priority": "high", "amount_basis": "todays_money"}])


# ---------- number verification ----------
def test_numbers_ok_accepts_only_supplied_numbers():
    facts = {"a": "₹46,00,000", "b": "10.0%", "c": "level 3 of 5", "d": "2036-04-01"}
    assert ai.numbers_ok("You start with ₹46,00,000 and hold 10.0% in equity at level 3.", facts)[0]
    assert not ai.numbers_ok("You start with ₹50,00,000.", facts)[0]
    assert not ai.numbers_ok("Equity is 12.5% of the plan.", facts)[0]
    assert not ai.numbers_ok("Expect 14 returns.", facts)[0]
    assert ai.numbers_ok("Over 3 years.", facts)[0]            # tiny counts are harmless


# ---------- 1. explanation ----------
def test_explanation_uses_ai_text_when_numbers_verify():
    r = stored(base_input())
    good = lambda s, f: {"summary": f"You start with {f['investable_capital']} of capital.",
                         "key_points": [f"{f['categories'][0]['name']} is {f['categories'][0]['share']}"],
                         "watch_outs": ["These are estimates."]}
    out = ai.explain(r, Fake(good))
    assert out["source"] == "ai" and out["verified_numbers"] and r["profile"]["capital"]["investable_capital"]


def test_explanation_rejects_invented_numbers_and_falls_back():
    r = stored(base_input())
    bad = lambda s, f: {"summary": "You start with ₹99,99,999 of capital.", "key_points": [], "watch_outs": []}
    out = ai.explain(r, Fake(bad))
    assert out["source"] == "template" and "rejected" in out["note"] and "99,99,999" not in out["summary"]


def test_explanation_falls_back_when_model_unavailable():
    r = stored(base_input())
    out = ai.explain(r, Fake(lambda s, f: None))
    assert out["source"] == "template" and out["summary"] and out["watch_outs"]
    assert ai.explain(r, None)["source"] == "template"


def test_template_covers_infeasible_result():
    out = ai.explain(stored(UNDERFUNDED()), None)
    assert "no portfolio" in out["summary"].lower() and out["source"] == "template"


def test_facts_contain_no_personal_identifiers():
    f = json.dumps(ai.build_facts(stored(base_input(holdings=[{"amfi_code": "111", "value": "1000"}]))))
    assert "111" not in f and "India" not in f and "dev-" not in f


# ---------- 2. gap-closing options ----------
def test_ai_options_are_verified_and_unverifiable_ones_dropped():
    raw, snap = UNDERFUNDED(), make_snapshot()
    r = stored(raw, snap)
    assert r["status"] == "infeasible"
    need = float(r["feasibility"]["suggestions"]["extra_monthly_contribution"])

    def propose(system, facts):
        return {"options": [
            {"title": "Save more", "rationale": "x", "changes": {"extra_monthly_contribution": need * 1.2}},
            {"title": "Tiny tweak", "rationale": "y", "changes": {"extra_monthly_contribution": 100}},
            {"title": "Bad keys", "rationale": "z", "changes": {"buy_bitcoin": 5}}]}

    out = ai.suggest_options(r, raw, snap, POLICY, ASOF, Fake(propose))
    assert out["source"] == "ai" and out["options"]
    titles = [o["title"] for o in out["options"] if o["origin"] == "ai"]
    assert titles == ["Save more"]                                   # tiny tweak and bad keys never shown
    for o in out["options"]:
        assert o["verified"]["status"] == "feasible"
        again = run(ai.apply_changes(raw, o["changes"], ASOF), snap, POLICY, ASOF)
        assert again["status"] == "feasible"                          # independently re-verifiable


def test_options_fall_back_to_engine_solver_without_ai():
    raw, snap = UNDERFUNDED(), make_snapshot()
    out = ai.suggest_options(stored(raw, snap), raw, snap, POLICY, ASOF, None)
    assert out["source"] == "engine" and out["options"]
    assert all(o["origin"] == "engine" and o["verified"]["status"] == "feasible" for o in out["options"])


def test_options_only_for_infeasible_plans():
    raw = base_input()
    out = ai.suggest_options(stored(raw), raw, make_snapshot(), POLICY, ASOF, None)
    assert out["options"] == [] and out["source"] == "none"


def test_apply_changes_maps_each_lever():
    raw = base_input()
    r = ai.apply_changes(raw, {"extra_lump_sum": 100000, "extra_monthly_contribution": 5000,
                               "reduce_monthly_need_pct": 10, "delay_goal_months": 12, "reduce_goal_pct": 20}, ASOF)
    assert r["lump_sum"] == "5100000" and r["recurring"]["amount"] == "30000"
    assert r["monthly_need"]["amount"] == "27000" and r["goals"][0]["target_date"] == "2037-04-01"
    assert r["goals"][0]["target_amount"] == "1600000" and raw["lump_sum"] == "5000000"   # input untouched
    z = ai.apply_changes(base_input(recurring={"amount": "0"}), {"extra_monthly_contribution": 7000}, ASOF)
    assert z["recurring"] == {"amount": "7000", "frequency": "monthly", "start_date": "2026-11-01"}


# ---------- API ----------
@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("API_KEYS", "k1:alice,k2:bob")
    monkeypatch.delenv("APP_ENV", raising=False)
    store.md.drop_all(store.create_engine(URL))
    eng = store.make_engine(URL)
    store.save_snapshot(eng, make_snapshot())
    return eng


H1, H2 = {"X-API-Key": "k1"}, {"X-API-Key": "k2"}


def test_endpoints_explain_and_options_with_ownership(client):
    app = create_app(engine=client, ai_provider=Fake(lambda s, f: None))
    c = TestClient(app)
    j = c.post("/recommendations?asof=2026-10-29", json=UNDERFUNDED(), headers=H1).json()
    rid = j["recommendation_id"]
    e = c.post(f"/recommendations/{rid}/explain", headers=H1).json()
    assert e["source"] == "template" and e["summary"]
    o = c.post(f"/recommendations/{rid}/options", headers=H1).json()
    assert o["options"] and all(x["verified"]["status"] == "feasible" for x in o["options"])
    assert c.post(f"/recommendations/{rid}/explain", headers=H2).status_code == 404
    assert c.post(f"/recommendations/{rid}/options", headers=H2).status_code == 404
    assert c.post(f"/recommendations/{rid}/explain").status_code == 401
    assert c.delete("/me/data", headers=H1).status_code == 200
    with client.connect() as conn:
        assert conn.execute(store.ai_output.select()).first() is None      # erased with the recommendation


def test_ai_disabled_via_env(monkeypatch):
    monkeypatch.setenv("AI_ENABLED", "false")
    assert ai.OllamaProvider().chat_json("s", "{}") is None
