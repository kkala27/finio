"""Deterministic engine: cash ladder, hard filters, like-for-like scoring, disclosures and limits."""
from decimal import Decimal

from conftest import ASOF, DIST, NO_DIST, base_input, make_snapshot
from finio.engine import run
from finio.money import D


def go(snapshot, policy, raw=None, **kw):
    kw.setdefault("distributor", DIST)
    kw.setdefault("commission", {})
    return run(raw or base_input(), snapshot, policy, ASOF, **kw)


def codes(r):
    return [s["code"] for s in r["allocation"]["schemes"]]


def test_shortlist_is_deterministic_and_reconciles(snapshot, policy):
    a, b = go(snapshot, policy), go(snapshot, policy)
    assert a == b and a["status"] == "shortlisted"
    total = a["allocation"]["total_amount"]
    assert total == sum(s["amount"] for s in a["allocation"]["schemes"])
    assert total + a["bank_amount"] == D("100000000")
    assert a["bank_amount"] >= D("10000000")
    assert all(s["amount"] <= total * D("0.25") + D("0.01") for s in a["allocation"]["schemes"])


def test_payments_due_soon_stay_in_bank(snapshot, policy):
    raw = base_input()
    raw["treasury"]["commitments"] = [{"kind": "capex", "name": "Machine", "amount": "20000000", "due_date": "2026-11-10"}]
    r = go(snapshot, policy, raw)
    assert r["treasury"]["committed_near_term"] == D("20000000") and r["bank_amount"] >= D("30000000")


def test_shortfall_invests_nothing(snapshot, policy):
    raw = base_input()
    raw["treasury"]["cash_balance"] = "5000000"
    r = go(snapshot, policy, raw)
    assert r["status"] == "cash_shortfall" and "allocation" not in r


def test_missing_values_are_errors_not_zero(snapshot, policy):
    raw = base_input()
    del raw["treasury"]["monthly_net_burn"]
    raw["treasury"].pop("commitments")
    r = go(snapshot, policy, raw)
    fields = {e["field"] for e in r["errors"]}
    assert r["status"] == "invalid_input" and {"treasury.monthly_net_burn", "treasury.commitments"} <= fields


def test_direct_plans_never_shortlisted(policy):
    snap = make_snapshot()
    for s in snap["schemes"]:
        if s["name"].endswith("FUND 0"):
            s.update(plan_type="direct", expense_ratio="0.01", sharpe_3y="9")
    r = go(snap, policy)
    assert all(not s["name"].endswith("FUND 0") and s["plan_type"] == "regular" for s in r["allocation"]["schemes"])


def test_commission_does_not_change_ranking(snapshot, policy):
    plain = go(snapshot, policy)
    skew = {s["amfi_code"]: str(i % 7) for i, s in enumerate(snapshot["schemes"])}
    paid = go(snapshot, policy, commission=skew)
    assert codes(plain) == codes(paid)
    assert plain["audit"]["scores"] == paid["audit"]["scores"]
    assert paid["disclosures"]["commission_status"] == "complete" and plain["disclosures"]["commission_status"] == "not available"


def test_client_limits_are_hard_filters(snapshot, policy):
    raw = base_input()
    raw["investment"].update(credit_preference="sovereign_only")
    r = go(snapshot, policy, raw)
    assert {s["category"] for s in r["allocation"]["schemes"]} <= {"overnight", "gilt"}
    raw = base_input()
    raw["investment"]["excluded_amcs"] = ["Amc 0 Mutual Fund"]
    assert all(s["amc"] != "Amc 0 Mutual Fund" for s in go(snapshot, policy, raw)["allocation"]["schemes"])


def test_unavailable_factors_are_declared_not_estimated(snapshot, policy):
    r = go(snapshot, policy)
    assert r["scoring"]["scored_share"] == Decimal("0.50")
    assert "Credit quality" in r["scoring"]["not_scored"]
    assert all("credit_quality" not in s["score_parts"] for s in r["allocation"]["schemes"])


def test_missing_identity_blocks_release_and_is_not_invented(snapshot, policy):
    r = go(snapshot, policy, distributor=NO_DIST)
    assert "NOT CONFIGURED" in r["disclosures"]["statement"]
    gates = {g["key"]: g["ok"] for g in r["gates"]}
    assert not gates["distributor_identity"] and not gates["commission"] and not gates["policy_approved"]


def test_draft_policy_refused_when_not_allowed(snapshot, policy):
    assert go(snapshot, policy, allow_draft=False)["status"] == "blocked_policy"


def test_stale_scheme_data_excluded(policy):
    snap = make_snapshot()
    for s in snap["schemes"]:
        s["nav_date"] = "2026-09-01"
    assert go(snap, policy)["status"] == "no_solution"
