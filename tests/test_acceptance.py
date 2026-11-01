"""One suite per acceptance criterion in the V1 brief."""
import copy
from datetime import date
from decimal import Decimal as D

from conftest import ASOF, base_input, make_scheme, make_snapshot
from finio.cashflow import Events, build_events, run_ledger
from finio.engine import run
from finio.inputs import validate_input
from finio.money import escalate, jsonable
from finio.universe import parse_exit_load


def simple_input(**over):
    """Lump sum only: no contributions, no cash need, no goals."""
    inp = base_input(
        lump_sum="1000000",
        recurring={"amount": "0"},
        monthly_need={"amount": "0"},
        goals="none",
    )
    inp["suitability"]["emergency_reserve"] = "0"
    inp["suitability"]["near_term_liquidity"] = "0"
    inp.update(over)
    return inp


# ---------- input validation ----------
def test_missing_inputs_give_field_specific_errors(policy):
    _, errs = validate_input({}, policy, ASOF)
    fields = {e["field"] for e in errs}
    for f in ("consent", "defaults_confirmed", "currency", "residence", "lump_sum", "recurring", "monthly_need",
              "goals", "preserve", "suitability", "holdings", "exclusions"):
        assert f in fields, f


def test_missing_suitability_answers_and_goal_fields(policy):
    inp = base_input()
    del inp["suitability"]["risk_answers"]["q4"]
    inp["suitability"]["loss_capacity"] = None
    inp["goals"][0]["target_date"] = None
    _, errs = validate_input(inp, policy, ASOF)
    fields = {e["field"] for e in errs}
    assert {"suitability.risk_answers.q4", "suitability.loss_capacity", "goals.0.target_date"} <= fields


def test_explicit_zero_and_none_accepted(policy):
    inp, errs = validate_input(simple_input(), policy, ASOF)
    assert errs == [] and inp is not None


def test_missing_is_not_treated_as_zero(policy):
    inp = simple_input()
    del inp["lump_sum"]
    _, errs = validate_input(inp, policy, ASOF)
    assert any(e["field"] == "lump_sum" and e["code"] == "missing" for e in errs)


def test_engine_rejects_invalid_input(policy, snapshot):
    r = run({}, snapshot, policy, ASOF)
    assert r["status"] == "invalid_input" and r["errors"] and not r["executable"] and "allocation" not in r


# ---------- cash-flow accuracy ----------
def test_ledger_reconciles_hand_checked_fixture(policy):
    inp, _ = validate_input(simple_input(
        monthly_need={"amount": "10000", "start_date": "2026-11-01", "duration_months": 12,
                      "inflation_linked": False, "other_income": "0"},
        goals=[{"name": "G", "target_amount": "200000", "target_date": "2027-04-01", "priority": "high",
                "amount_basis": "future_money"}]), policy, ASOF)
    ev = build_events(inp, ASOF, "0.05")
    led = run_ledger(ev, D("1000000"), D(0), ASOF)     # zero return -> pure arithmetic
    assert led["feasible"] and led["min_balance"] >= 0
    assert led["ending_capital"] == D("1000000") - D("120000") - D("200000")
    for r in led["rows"]:
        assert r["opening"] + r["contribution"] - r["withdrawal"] - r["goal_payments"] + r["growth"] == r["closing"]
    assert sum(r["withdrawal"] for r in led["rows"]) == D("120000")


def test_inflation_goal_escalated_once_future_goal_never(policy):
    mk = lambda basis: validate_input(simple_input(goals=[{
        "name": "G", "target_amount": "100000", "target_date": "2027-10-01", "priority": "high",
        "amount_basis": basis}]), policy, ASOF)[0]
    a = build_events(mk("todays_money"), ASOF, "0.05")
    b = build_events(mk("future_money"), ASOF, "0.05")
    assert a.goals[12][0]["due"] == D("105000.00") == escalate(100000, "0.05", 12)
    assert a.goals[12][0]["escalated"] is True
    assert b.goals[12][0]["due"] == D("100000.00") and b.goals[12][0]["escalated"] is False


def test_shortfall_never_goes_negative_balance(policy):
    inp, _ = validate_input(simple_input(lump_sum="100000", goals=[{
        "name": "G", "target_amount": "500000", "target_date": "2027-01-01", "priority": "high",
        "amount_basis": "future_money"}]), policy, ASOF)
    led = run_ledger(build_events(inp, ASOF, "0.05"), D("100000"), D("0.05"), ASOF)
    assert not led["feasible"] and led["min_balance"] >= 0
    assert led["total_shortfall"] > 0 and led["shortfalls"][0]["kind"] == "goal"


# ---------- feasibility ----------
def test_affordable_case_returns_valid_portfolio(policy, snapshot):
    r = run(base_input(), snapshot, policy, ASOF)
    assert r["status"] == "feasible" and r["executable"]
    assert r["feasibility"]["base"]["feasible"] and r["feasibility"]["adverse"]["feasible"]


def test_underfunded_case_quantifies_gap_and_no_portfolio(policy, snapshot):
    inp = base_input(goals=[{"name": "House", "target_amount": "90000000", "target_date": "2031-04-01",
                             "priority": "high", "amount_basis": "todays_money"}])
    r = run(inp, snapshot, policy, ASOF)
    assert r["status"] == "infeasible" and not r["executable"] and "allocation" not in r
    assert r["feasibility"]["base"]["total_shortfall"] > 0
    assert r["feasibility"]["adverse"]["total_shortfall"] > 0
    assert r["feasibility"]["suggestions"]["extra_monthly_contribution"] > 0
    assert any("Funding gap" in m for m in r["messages"])


def test_gap_suggestion_actually_closes_gap(policy, snapshot):
    from finio.feasibility import evaluate, is_ok
    inp = base_input(goals=[{"name": "House", "target_amount": "20000000", "target_date": "2036-04-01",
                             "priority": "high", "amount_basis": "todays_money"}])
    r = run(inp, snapshot, policy, ASOF)
    assert r["status"] == "infeasible"
    extra = r["feasibility"]["suggestions"]["extra_monthly_contribution"]
    pi, _ = validate_input(inp, policy, ASOF)
    net = {sc: r["feasibility"][sc]["net_return"] for sc in ("base", "adverse")}
    opening = r["profile"]["capital"]["investable_capital"]
    assert is_ok(evaluate(pi, ASOF, policy, opening, net, extra_monthly=extra), policy)
    assert not is_ok(evaluate(pi, ASOF, policy, opening, net, extra_monthly=extra - 100), policy)


def test_capital_preservation_target_in_both_scenarios(policy, snapshot):
    inp = base_input(preserve={"amount": "9000000", "date": "2036-10-01", "amount_basis": "future_money"})
    r = run(inp, snapshot, policy, ASOF)
    assert r["status"] == "infeasible"
    for sc in ("base", "adverse"):
        assert any(s["kind"] == "preservation" for s in r["feasibility"][sc]["shortfalls"])


# ---------- suitability & eligibility ----------
def test_short_horizon_stays_within_risk_policy(policy, snapshot):
    inp = simple_input()
    inp["suitability"]["horizon_years"] = 2
    inp["suitability"]["risk_answers"] = {f"q{i}": 5 for i in range(1, 7)}
    r = run(inp, snapshot, policy, ASOF)
    assert r["status"] == "feasible"
    risk = r["profile"]["risk"]
    assert risk["questionnaire_level"] == 5 and risk["effective_level"] == 2 and "horizon" in risk["bounded_by"]
    cats = {c["bucket"] for c in r["allocation"]["categories"]}
    assert not cats & {"equity", "hybrid_growth"}


def test_low_capacity_caps_risk_even_with_aggressive_answers(policy, snapshot):
    inp = simple_input()
    inp["suitability"]["risk_answers"] = {f"q{i}": 5 for i in range(1, 7)}
    inp["suitability"]["loss_capacity"] = "low"
    r = run(inp, snapshot, policy, ASOF)
    assert r["profile"]["risk"]["effective_level"] == 2
    assert "equity" not in {c["bucket"] for c in r["allocation"]["categories"]}


def test_ineligible_schemes_never_selected(policy):
    snap = make_snapshot()
    by = {s["name"]: s for s in snap["schemes"]}
    by["EQUITY FUND 0"]["is_active"] = False                         # closed
    by["EQUITY FUND 1"]["purchase_allowed"] = False
    by["EQUITY FUND 2"]["lock_in_period"] = "3"                      # locked
    by["EQUITY FUND 3"]["nav_date"] = "2026-09-01"                   # stale NAV
    by["CORE_DEBT FUND 0"]["exit_load"] = None                        # missing restriction
    inp = base_input(exclusions={"schemes": [by["EQUITY FUND 4"]["amfi_code"]], "amcs": ["Amc 5 Mutual Fund"],
                                 "categories": []},
                     holdings=[{"amfi_code": by["EQUITY FUND 6"]["amfi_code"], "value": "10000", "locked": True}])
    r = run(inp, snap, policy, ASOF)
    assert r["status"] == "feasible"
    chosen = {s["code"] for s in r["allocation"]["schemes"]}
    banned = {by[n]["amfi_code"] for n in ("EQUITY FUND 0", "EQUITY FUND 1", "EQUITY FUND 2", "EQUITY FUND 3",
                                           "EQUITY FUND 4", "EQUITY FUND 6", "CORE_DEBT FUND 0")}
    assert not chosen & banned
    assert not any(s["amc"] == "Amc 5 Mutual Fund" for s in r["allocation"]["schemes"])
    log = {d["code"]: d for d in r["audit"]["eligibility_log"]}
    assert "scheme_inactive" in log[by["EQUITY FUND 0"]["amfi_code"]]["reasons"]
    assert "stale_nav" in log[by["EQUITY FUND 3"]["amfi_code"]]["reasons"]
    assert "exit_load_unparseable_or_missing" in log[by["CORE_DEBT FUND 0"]["amfi_code"]]["reasons"]


def test_exit_load_parser():
    assert parse_exit_load("Nil") == [] and parse_exit_load("Exit Load: NIL") == []
    assert parse_exit_load("(if applicable) Nil") == []
    assert parse_exit_load("1% if redeemed within 365 days") == [(365, D("1"))]
    assert parse_exit_load("Exits within 1 day from date of allotment of units: 0.0070%; Exits within 2 days "
                           "from date of allotment of units: 0.0065%") == [(1, D("0.0070")), (2, D("0.0065"))]
    assert parse_exit_load("weird text") is None and parse_exit_load(None) is None and parse_exit_load("") is None


# ---------- allocation integrity ----------
def test_allocation_integrity(policy, snapshot):
    r = run(base_input(), snapshot, policy, ASOF)
    a = r["allocation"]
    inv = r["profile"]["capital"]["investable_capital"]
    assert a["total_amount"] == inv == sum(s["amount"] for s in a["schemes"])
    assert abs(a["total_weight"] - 1) <= D(policy["rounding_tolerance"])
    for s in a["schemes"]:
        assert s["amount"] >= D(s["min_lumpsum"])
        assert s["weight"] <= D(policy["limits"]["max_fund_weight"]) + D(policy["rounding_tolerance"])
    amc = {}
    for s in a["schemes"]:
        amc[s["amc"]] = amc.get(s["amc"], 0) + s["weight"]
    assert max(amc.values()) <= D(policy["limits"]["max_amc_weight"]) + D(policy["rounding_tolerance"])
    assert r["schedules"]["contribution"]["amount"] == sum(r["schedules"]["contribution"]["split"].values())


def test_fund_minimums_conflict_gives_clear_no_solution(policy):
    snap = make_snapshot()
    for s in snap["schemes"]:
        s["min_lumpsum"] = "50000000"           # nobody can meet this
    r = run(base_input(), snap, policy, ASOF)
    assert r["status"] == "no_solution" and not r["executable"] and "allocation" not in r
    assert "No feasible portfolio" in " ".join(r["messages"])


def test_limited_universe_spills_down_not_up(policy):
    snap = make_snapshot(equity=1)             # only one equity fund -> cannot fill equity target
    inp = base_input()
    inp["suitability"]["risk_answers"] = {f"q{i}": 4 for i in range(1, 7)}
    inp["suitability"]["loss_capacity"] = "high"
    inp["suitability"]["income_stability"] = "high"
    r = run(inp, snap, policy, ASOF)
    assert r["status"] == "feasible" and r["allocation"]["universe_limited"]
    eq = next(c for c in r["allocation"]["categories"] if c["bucket"] == "equity")
    assert eq["weight"] <= D(policy["limits"]["max_fund_weight"]) + D("0.0001")
    assert any("Universe-limited" in m for m in r["messages"])


def test_no_equity_universe_never_raises_risk(policy):
    snap = make_snapshot(equity=0)
    inp = base_input()
    inp["suitability"]["risk_answers"] = {f"q{i}": 5 for i in range(1, 7)}
    inp["suitability"]["loss_capacity"] = "high"
    inp["suitability"]["income_stability"] = "high"
    r = run(inp, snap, policy, ASOF)
    assert r["status"] in ("feasible", "infeasible")
    if r["status"] == "feasible":
        assert "equity" not in {c["bucket"] for c in r["allocation"]["categories"]}


# ---------- data failure handling ----------
def test_failed_feed_blocks_with_reason_and_date(policy):
    snap = make_snapshot(quality="failed",
                         datasets=[{"name": "nav_history", "status": "failed", "error": "feed timeout"}])
    r = run(base_input(), snap, policy, ASOF)
    assert r["status"] == "blocked_data" and "feed timeout" in " ".join(r["messages"])
    assert "2026-10-28" in " ".join(r["messages"]) and "allocation" not in r


def test_stale_snapshot_blocks_when_policy_says_block(policy):
    policy["freshness"]["snapshot_stale_action"] = "block"
    r = run(base_input(), make_snapshot(asof="2026-10-01"), policy, ASOF)
    assert r["status"] == "blocked_data" and "stale" in " ".join(r["messages"]).lower()


def test_stale_snapshot_warns_and_still_recommends_by_default(policy):
    snap = make_snapshot(asof="2026-10-01")
    for s in snap["schemes"]:
        s["nav_date"] = "2026-09-30"
    r = run(base_input(), snap, policy, ASOF)
    assert r["status"] == "feasible"
    assert "2026-10-01" in " ".join(r["messages"]) and "days old" in " ".join(r["messages"])


def test_all_stale_navs_leave_no_portfolio_and_nothing_invented(policy):
    snap = make_snapshot()
    for s in snap["schemes"]:
        s["nav_date"] = "2026-08-01"
    r = run(base_input(), snap, policy, ASOF)
    assert r["status"] == "no_solution" and r["audit"]["rejection_reason_counts"]["stale_nav"] == len(snap["schemes"])


def test_lock_in_missing_blocks_when_policy_says_block(policy, snapshot):
    policy["data"]["lock_in_missing"] = "block"
    r = run(base_input(), snapshot, policy, ASOF)
    assert r["status"] == "no_solution"


def test_draft_policy_refused_in_production_mode(policy, snapshot):
    r = run(base_input(), snapshot, policy, ASOF, allow_draft=False)
    assert r["status"] == "blocked_policy" and not r["executable"]


# ---------- explainability & reproducibility ----------
def test_output_contains_everything_needed_to_explain(policy, snapshot):
    r = run(base_input(), snapshot, policy, ASOF)
    for k in ("recommendation_id", "policy", "data", "assumptions", "profile", "feasibility", "allocation",
              "schedules", "liquidity", "costs", "review_triggers", "rationale", "disclaimer", "audit"):
        assert k in r, k
    assert r["policy"]["version"] and r["data"]["snapshot_id"] and r["data"]["snapshot_asof"]
    assert all(s["rationale"] and s["purpose"] and s["score_version"] for s in r["allocation"]["schemes"])


def test_identical_inputs_identical_results(policy, snapshot):
    a = jsonable(run(base_input(), snapshot, policy, ASOF))
    b = jsonable(run(base_input(), copy.deepcopy(snapshot), copy.deepcopy(policy), ASOF))
    assert a == b


def test_policy_or_data_change_changes_id(policy, snapshot):
    base = run(base_input(), snapshot, policy, ASOF)["recommendation_id"]
    p2 = copy.deepcopy(policy)
    p2["version"] = "draft-0.2"
    assert run(base_input(), snapshot, p2, ASOF)["recommendation_id"] != base
    assert run(base_input(), make_snapshot(snapshot_id="other"), policy, ASOF)["recommendation_id"] != base


# ---------- capital reconciliation ----------
def test_no_double_counting_of_reserves_locked_and_committed(policy, snapshot):
    inp = base_input(holdings=[
        {"amfi_code": "111", "value": "500000", "committed_to_goals": "200000"},
        {"amfi_code": "222", "value": "400000", "locked": True}])
    r = run(inp, snapshot, policy, ASOF)
    cap = r["profile"]["capital"]
    assert cap["investable_capital"] == D("5000000") - D("300000") - D("100000") + D("300000")
    assert cap["less_locked_holdings"] == D("400000") and cap["less_committed_to_goals"] == D("200000")


def test_reserve_exceeding_lump_sum_is_an_error(policy, snapshot):
    inp = base_input(lump_sum="200000")
    r = run(inp, snapshot, policy, ASOF)
    assert r["status"] == "invalid_input" and r["errors"][0]["field"] == "lump_sum"
