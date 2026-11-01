"""API, auth, privacy, retention and export consistency. Uses the local finio_test database."""
import os

import pytest
from fastapi.testclient import TestClient

from conftest import base_input, make_snapshot
from finio import config, store
from finio.api import create_app

URL = config.get("TEST_DATABASE_URL") or "postgresql+psycopg://localhost/finio_test"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("API_KEYS", "k1:alice,k2:bob")
    monkeypatch.delenv("APP_ENV", raising=False)
    store.md.drop_all(store.create_engine(URL))
    eng = store.make_engine(URL)
    store.save_snapshot(eng, make_snapshot())
    return TestClient(create_app(engine=eng)), eng


H1, H2 = {"X-API-Key": "k1"}, {"X-API-Key": "k2"}
Q = "?asof=2026-10-29"


def test_unauthorised_rejected(client):
    c, _ = client
    assert c.post("/recommendations" + Q, json=base_input()).status_code == 401
    assert c.post("/recommendations" + Q, json=base_input(), headers={"X-API-Key": "nope"}).status_code == 401


def test_create_get_and_isolation(client):
    c, _ = client
    r = c.post("/recommendations" + Q, json=base_input(), headers=H1)
    assert r.status_code == 200 and r.json()["status"] == "feasible"
    rid = r.json()["recommendation_id"]
    assert "eligibility_log" not in r.json()["audit"]
    assert c.get(f"/recommendations/{rid}", headers=H1).status_code == 200
    assert c.get(f"/recommendations/{rid}", headers=H2).status_code == 404        # another user cannot read it
    assert c.get(f"/recommendations/{rid}").status_code == 401
    assert "eligibility_log" in c.get(f"/recommendations/{rid}?include_audit=true", headers=H1).json()["audit"]


def test_invalid_input_returns_422_with_fields_and_stores_nothing(client):
    c, eng = client
    r = c.post("/recommendations" + Q, json={"consent": True}, headers=H1)
    assert r.status_code == 422 and any(e["field"] == "lump_sum" for e in r.json()["errors"])
    with eng.connect() as conn:
        assert conn.execute(store.recommendation.select()).first() is None


def test_export_matches_on_screen_numbers(client):
    c, _ = client
    j = c.post("/recommendations" + Q, json=base_input(), headers=H1).json()
    html = c.get(f"/recommendations/{j['recommendation_id']}/report", headers=H1).text
    for s in j["allocation"]["schemes"]:
        assert f"₹{float(s['amount']):,.2f}" in html and s["name"] in html
    for sc in ("base", "adverse"):
        assert f"₹{float(j['feasibility'][sc]['ending_capital']):,.2f}" in html
    assert j["recommendation_id"] in html and j["policy"]["version"] in html
    dl = c.get(f"/recommendations/{j['recommendation_id']}/report?download=true", headers=H1)
    assert "attachment" in dl.headers["content-disposition"]


def test_prod_mode_refuses_draft_policy(client, monkeypatch):
    c, _ = client
    monkeypatch.setenv("APP_ENV", "prod")
    # re-create the app under prod: draft policy must not yield an executable recommendation
    from finio.api import create_app as mk
    r = TestClient(mk(engine=client[1])).post("/recommendations", json=base_input(), headers=H1).json()
    assert r["status"] == "blocked_policy" and r["executable"] is False


def test_erasure_and_retention(client):
    c, eng = client
    c.post("/recommendations" + Q, json=base_input(), headers=H1)
    assert c.delete("/me/data", headers=H1).json()["deleted_recommendations"] == 1
    c.post("/recommendations" + Q, json=base_input(), headers=H1)
    assert store.purge_older_than(eng, 365) == 0          # fresh data is kept
    assert store.purge_older_than(eng, -1) == 1           # everything older than "tomorrow" is purged


def test_planning_defaults_endpoint_lists_assumptions(client):
    c, _ = client
    d = c.get("/planning-defaults").json()
    assert d["scenarios"]["adverse"]["inflation"] and d["tax"] and d["reserve"] and d["currency"] == "INR"


def test_ui_page_is_served(client):
    c, _ = client
    r = c.get("/")
    assert r.status_code == 200 and "Finio Portfolio Planner" in r.text and "/planning-defaults" in r.text


def test_ui_config_only_exposes_key_to_localhost_outside_prod(client, monkeypatch):
    c, eng = client
    assert c.get("/ui-config").json() == {"api_key": None}          # testclient is not loopback
    local = TestClient(create_app(engine=eng), client=("127.0.0.1", 5000))
    assert local.get("/ui-config").json() == {"api_key": "k1"}
    monkeypatch.setenv("APP_ENV", "prod")
    prod = TestClient(create_app(engine=eng), client=("127.0.0.1", 5000))
    assert prod.get("/ui-config").json() == {"api_key": None}
