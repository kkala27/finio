"""Conversational intake: rule-based parsing, a full scripted conversation, back/restart, model fallback, API."""
from datetime import date

import pytest
from fastapi.testclient import TestClient

from conftest import ASOF, make_snapshot
from finio import config, intake, store
from finio.api import create_app
from finio.engine import run
from finio.money import jsonable
from finio.policy import POLICY

TODAY = date(2026, 10, 29)
URL = config.get("TEST_DATABASE_URL") or "postgresql+psycopg://localhost/finio_test"


def test_money_parsing_indian_styles():
    ok = lambda t, **k: intake.parse_money(t, **k)[0]
    assert ok("50 lakh") == 5_000_000 and ok("₹5,00,000") == 500_000 and ok("2.5 crore") == 25_000_000
    assert ok("25k") == 25_000 and ok("about 1,50,000 per month") == 150_000 and ok("5L") == 500_000
    assert ok("none") == 0 and ok("nil") == 0
    assert intake.parse_money("lots")[0] is None and intake.parse_money("0", allow_zero=False)[0] is None


def test_other_parsers():
    assert intake.parse_yesno("yeah")[0] is True and intake.parse_yesno("nope")[0] is False and intake.parse_yesno("maybe")[0] is None
    assert intake.parse_int("I'm 40 years old", 18, 100)[0] == 40 and intake.parse_int("12", 18, 100)[0] is None
    assert intake.parse_int("nobody", 0, 15, True)[0] == 0
    assert intake.parse_months("10 years")[0] == 120 and intake.parse_months("18 months")[0] == 18
    w = lambda t: intake.parse_when(t, TODAY)[0]
    assert w("10 years") == "2036-10-01" and w("March 2031") == "2031-03-01" and w("3/2032") == "2032-03-01" and w("2035") == "2035-10-01"
    assert w("18 months") == "2028-04-01" and intake.parse_when("Jan 2020", TODAY)[0] is None and intake.parse_when("soon", TODAY)[0] is None
    assert intake.parse_list("none")[0] == [] and intake.parse_list("HDFC, Axis and SBI")[0] == ["HDFC", "Axis", "SBI"]
    assert intake.parse_slab("not sure")[0] == "default" and intake.parse_slab("30%")[0] == "30"


def test_choice_by_number_phrase_and_label():
    opts = intake.INCOME
    assert intake.parse_choice("2", opts)[0] == "medium" and intake.parse_choice("I'm salaried", opts)[0] == "high"
    assert intake.parse_choice("Fairly steady", opts)[0] == "medium" and intake.parse_choice("banana", opts)[0] is None


SCRIPT = ["40", "2", "fairly steady", "medium", "10 years", "not sure", "50 lakh", "yes", "25000", "monthly",
          "3 lakh", "1 lakh", "20000", "yes", "30000", "5000", "10 years", "yes",
          "yes", "Child's education", "20 lakh", "10 years", "high", "no", "no", "no", "no",
          "3", "3", "3", "3", "3", "3", "yes", "yes"]


def converse(answers, provider=None):
    st, res = None, intake.turn(None, None, "start", POLICY, provider, TODAY)
    for ans in answers:
        assert not res["done"], f"finished early before {ans!r}"
        st = res["state"]; res = intake.turn(st, ans, None, POLICY, provider, TODAY)
    return res


def test_full_conversation_builds_a_payload_the_engine_accepts():
    res = converse(SCRIPT)
    assert res["done"] and res["payload"]["consent"] is True and res["payload"]["defaults_confirmed"] is True
    p = res["payload"]
    assert p["lump_sum"] == "5000000" and p["recurring"]["amount"] == "25000" and p["monthly_need"]["duration_months"] == 120
    assert p["goals"][0]["target_date"] == "2036-10-01" and p["holdings"] == "none" and p["exclusions"] == "none"
    assert len(p["suitability"]["risk_answers"]) == 6 and "tax_slab_pct" not in p
    r = run(p, make_snapshot(), POLICY, ASOF)
    assert r["status"] in ("feasible", "infeasible"), r.get("errors")          # no input errors from the agent's answers


def test_branches_skip_when_answers_are_no():
    short = ["40", "0", "high", "high", "10", "20", "10 lakh", "no", "0", "0", "0", "no", "no", "no", "no", "no"] + ["3"] * 6 + ["yes", "yes"]
    res = converse(short)
    p = res["payload"]
    assert p["recurring"] == {"amount": "0"} and p["monthly_need"] == {"amount": "0"} and p["goals"] == "none" and p["preserve"] == "none"
    assert p["tax_slab_pct"] == "20"


def test_bad_answer_reasks_and_back_and_restart():
    st = intake.turn(None, None, "start", POLICY, None, TODAY)["state"]
    r = intake.turn(st, "twelve", None, POLICY, None, TODAY)
    assert "number" in r["messages"][0].lower() and r["answered"] == 0 and "old are you" in r["messages"][-1]
    r = intake.turn(r["state"], "40", None, POLICY, None, TODAY); assert r["answered"] == 1 and r["can_back"]
    r = intake.turn(r["state"], "back", None, POLICY, None, TODAY); assert r["answered"] == 0 and "old are you" in r["messages"][-1]
    r = intake.turn(r["state"], "40", None, POLICY, None, TODAY)
    r = intake.turn(r["state"], None, "restart", POLICY, None, TODAY); assert r["answered"] == 0 and intake.GREETING in r["messages"]
    r = intake.turn(r["state"], "what does that mean?", None, POLICY, None, TODAY)
    assert r["answered"] == 0                                                # a question is not an answer


def test_model_fallback_is_reparsed_by_the_rules():
    class M:
        def __init__(self, v): self.v = v
        def chat_json(self, s, u): return {"value": self.v}
    st = intake.turn(None, None, "start", POLICY, None, TODAY)["state"]
    ok = intake.turn(st, "I am forty years old", None, POLICY, M("40"), TODAY)
    assert ok["answered"] == 1 and ok["state"]["a"]["age"] == 40
    bad = intake.turn(st, "I am ancient", None, POLICY, M("500"), TODAY)         # model output outside the allowed range is rejected
    assert bad["answered"] == 0
    assert intake.turn(st, "gibberish", None, POLICY, M(None), TODAY)["answered"] == 0
    st = intake.turn(st, "40", None, POLICY, None, TODAY)["state"]; st = intake.turn(st, "2", None, POLICY, None, TODAY)["state"]
    assert intake.turn(st, "every month", None, POLICY, M("medium"), TODAY)["answered"] == 2   # choices are never guessed by the model


def test_corrupt_state_restarts_instead_of_crashing():
    r = intake.turn({"a": {"has_goals": True, "g0_name": "x"}, "order": ["has_goals"]}, "5", None, POLICY, None, TODAY)
    assert r["messages"] and "state" in r


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("API_KEYS", "k1:alice")
    monkeypatch.delenv("APP_ENV", raising=False)
    store.md.drop_all(store.create_engine(URL))
    eng = store.make_engine(URL); store.save_snapshot(eng, make_snapshot())
    return eng


def test_endpoint_needs_key_and_round_trips_state(client):
    c = TestClient(create_app(engine=client, ai_provider=None))
    assert c.post("/intake/turn", json={"action": "start"}).status_code == 401
    H = {"X-API-Key": "k1"}
    r = c.post("/intake/turn", json={"action": "start"}, headers=H).json()
    assert r["messages"][0] == intake.GREETING and "old are you" in r["messages"][-1]
    r = c.post("/intake/turn", json={"state": r["state"], "message": "40"}, headers=H).json()
    assert r["answered"] == 1 and r["state"]["a"]["age"] == 40
    r2 = c.post("/intake/turn", json={"state": "garbage", "message": "hi"}, headers=H)
    assert r2.status_code == 200
