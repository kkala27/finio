"""Roles, maker-checker, isolation, retention, monitoring and report. Uses the local finio_test database."""
import pytest
from fastapi.testclient import TestClient

from conftest import base_input, make_snapshot
from finio import config, store
from finio.api import create_app

URL = config.get("TEST_DATABASE_URL") or "postgresql+psycopg://localhost/finio_test"
KEYS = "p:alice:preparer:acme,r:rita:reviewer:dist,a:sam:approver:acme,o:otto:preparer:other,oa:olga:approver:other"
P, R, A, O, OA = ({"X-API-Key": k} for k in ("p", "r", "a", "o", "oa"))
Q = "?asof=2026-10-29"
CHECKS = {k: True for k in ("credit_quality", "liquidity", "suitability", "disclosures")}
REVIEW = {"decision": "approve", "comment": "Checked factsheets.", "checks": CHECKS}
APPROVE = {"disclosures_acknowledged": True, "signatory_name": "S. Kumar"}
EXEC = {"arn": "ARN-000000", "euin": "E000000", "reference": "TXN-1", "platform": "AMC portal"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("API_KEYS", KEYS)
    for k in ("APP_ENV", "DISTRIBUTOR_NAME", "DISTRIBUTOR_ARN", "DISTRIBUTOR_EUIN", "EMPANELLED_AMCS", "COMMISSION_FILE"):
        monkeypatch.setenv(k, "")
    store.md.drop_all(store.create_engine(URL))
    eng = store.make_engine(URL)
    store.save_snapshot(eng, make_snapshot())
    return TestClient(create_app(engine=eng, ai_provider=None)), eng


def create(c):
    r = c.post("/recommendations" + Q, json=base_input(), headers=P)
    assert r.status_code == 200, r.text
    return r.json()


def test_auth_roles_and_organisation_isolation(client):
    c, _ = client
    assert c.post("/recommendations" + Q, json=base_input()).status_code == 401
    assert c.post("/recommendations" + Q, json=base_input(), headers=R).status_code == 403
    rid = create(c)["recommendation_id"]
    assert c.get(f"/recommendations/{rid}", headers=R).status_code == 200
    assert c.get(f"/recommendations/{rid}", headers=A).status_code == 200
    assert c.get(f"/recommendations/{rid}", headers=O).status_code == 404
    assert c.get("/recommendations", headers=O).json() == []
    assert c.post(f"/recommendations/{rid}/approve", json=APPROVE, headers=OA).status_code == 404


def test_full_maker_checker_flow(client):
    c, _ = client
    j = create(c)
    rid, url = j["recommendation_id"], f"/recommendations/{j['recommendation_id']}"
    assert j["workflow"]["state"] == "awaiting_review"
    assert c.post(url + "/approve", json=APPROVE, headers=A).status_code == 409          # review comes first
    assert c.post(url + "/execution", json=EXEC, headers=P).status_code == 409
    assert c.post(url + "/review", json=REVIEW, headers=P).status_code == 403            # preparer cannot review
    assert c.post(url + "/review", json={**REVIEW, "checks": {}}, headers=R).status_code == 422
    assert c.post(url + "/review", json=REVIEW, headers=R).json()["workflow"]["state"] == "reviewed"
    assert c.post(url + "/approve", json=APPROVE, headers=R).status_code == 403
    assert c.post(url + "/approve", json={"signatory_name": "x"}, headers=A).status_code == 422
    assert c.post(url + "/approve", json=APPROVE, headers=A).json()["workflow"]["state"] == "client_approved"
    done = c.post(url + "/execution", json=EXEC, headers=P).json()
    assert done["workflow"]["state"] == "executed"
    assert [e["action"] for e in done["workflow"]["events"]] == ["review", "approve", "execution"]
    html = c.get(url + "/report", headers=P).text
    for s in j["allocation"]["schemes"]:
        assert s["name"] in html and f"₹{float(s['amount']):,.2f}" in html
    assert "TXN-1" in html and "not a SEBI-registered Investment Adviser" in html
    assert c.delete("/me/data", headers=P).json() == {"deleted_drafts": 0, "retained_records": 1}
    assert c.get(url + f"/monitor", headers=P).json()["schemes"]
    assert rid


def test_production_blocks_release_with_open_gates(client, monkeypatch):
    c, eng = client
    url = f"/recommendations/{create(c)['recommendation_id']}"
    monkeypatch.setenv("APP_ENV", "prod")
    prod = TestClient(create_app(engine=eng, ai_provider=None))
    res = prod.post(url + "/review", json=REVIEW, headers=R)
    assert res.status_code == 409 and "Release blocked" in res.json()["detail"]
    assert prod.get("/ui-config").json() == {"keys": {}}


def test_invalid_input_stores_nothing_and_drafts_can_be_erased(client):
    c, eng = client
    r = c.post("/recommendations" + Q, json={"consent": True}, headers=P)
    assert r.status_code == 422 and any(e["field"] == "company" for e in r.json()["errors"])
    with eng.connect() as conn:
        assert conn.execute(store.recommendation.select()).first() is None
    create(c)
    assert c.delete("/me/data", headers=P).json() == {"deleted_drafts": 1, "retained_records": 0}


def test_monitor_reports_changes(client):
    c, eng = client
    j = create(c)
    snap = make_snapshot(snapshot_id="snap-2", asof="2026-10-29")
    code = j["allocation"]["schemes"][0]["code"]
    next(s for s in snap["schemes"] if s["amfi_code"] == code)["riskometer"] = "High"
    store.save_snapshot(eng, snap)
    m = c.get(f"/recommendations/{j['recommendation_id']}/monitor", headers=P).json()
    assert any("Riskometer changed" in a for a in m["alerts"])
