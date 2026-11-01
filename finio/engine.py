"""Deterministic recommendation pipeline. No randomness, no clocks, no network, no AI.

run(raw_input, snapshot, policy, asof) -> result dict. Identical (input, snapshot, policy, engine version,
asof) give identical numeric results; `recommendation_id` is a hash of exactly those.
"""
from __future__ import annotations

from collections import Counter
from datetime import date
from decimal import Decimal

from . import ENGINE_VERSION
from .allocation import category_weights, check_constraints, construct
from .feasibility import SCENARIOS, blended_net, evaluate, is_ok, solve_gap
from .inputs import goals_list, holdings_list, preserve_obj, validate_input, zero_if_none_exclusions
from .money import ZERO, D, apportion, canonical_hash, dec, month_date, q
from .policy import BUCKETS, policy_hash
from .risk import risk_profile
from .universe import evaluate_scheme, fund_code, score_bucket

DISCLAIMER = ("All projections are estimates based on stated assumptions, not guarantees. Returns, inflation, "
              "tax and costs may differ. Policy values marked draft are placeholders pending approval.")

BUCKET_LABEL = {"liquid": "Liquid/overnight", "short_debt": "Short-duration debt", "core_debt": "Core debt",
                "duration_debt": "Duration/gilt debt", "hybrid_conservative": "Conservative hybrid",
                "hybrid_growth": "Growth hybrid", "equity": "Equity"}


def _scen_view(res: dict) -> dict:
    return {k: v for k, v in res.items() if k != "events"}


def _frac_er(f: dict) -> Decimal:
    return dec(f["expense_ratio"]) / 100


def run(raw: dict, snapshot: dict, policy: dict, asof: date, allow_draft: bool = True) -> dict:
    rec_id = "rec_" + canonical_hash([raw, snapshot["snapshot_id"], policy_hash(policy), ENGINE_VERSION,
                                      asof.isoformat()])[:20]
    out: dict = {
        "recommendation_id": rec_id, "engine_version": ENGINE_VERSION, "asof": asof,
        "policy": {"version": policy["version"], "status": policy["status"], "hash": policy_hash(policy)},
        "data": {"snapshot_id": snapshot["snapshot_id"], "snapshot_asof": snapshot["asof"],
                 "retrieved_at": snapshot.get("retrieved_at"), "datasets": snapshot.get("datasets", []),
                 "quality": snapshot.get("quality")},
        "status": None, "executable": False, "messages": [], "errors": [], "disclaimer": DISCLAIMER,
    }

    def finish(status: str, msg: str | None = None) -> dict:
        out["status"] = status
        if msg:
            out["messages"].append(msg)
        out["executable"] = status == "feasible" and (allow_draft or policy["status"] == "approved")
        if policy["status"] != "approved":
            out["messages"].append("DRAFT POLICY: placeholder values pending product/domain approval; "
                                   "not for customer use.")
        return out

    if not allow_draft and policy["status"] != "approved":
        return finish("blocked_policy", "Policy bundle is not approved; refusing to run in this environment.")

    # 1. validate
    inp, errors = validate_input(raw, policy, asof)
    if errors:
        out["errors"] = errors
        return finish("invalid_input", f"{len(errors)} input problem(s); fix the listed fields.")

    # data gates
    bad = [d for d in snapshot.get("datasets", []) if d.get("status", "ok") != "ok"]
    age = (asof - date.fromisoformat(snapshot["asof"])).days
    if snapshot.get("quality") != "ok" or bad:
        return finish("blocked_data", "Fund data snapshot failed quality checks: "
                      + ", ".join(f"{d['name']} ({d.get('error', 'failed')})" for d in bad)
                      + f". Data date {snapshot['asof']}. No recommendation produced.")
    fr = policy["freshness"]
    nav_ref = asof
    if age > fr["max_snapshot_age_days"]:
        if fr["snapshot_stale_action"] == "block":
            return finish("blocked_data", f"Fund data is stale: snapshot dated {snapshot['asof']} is {age} days old "
                          f"(limit {fr['max_snapshot_age_days']}). Refresh data and retry.")
        nav_ref = date.fromisoformat(snapshot["asof"])     # judge NAV age against the data's own date
        out["messages"].append(f"Fund data is dated {snapshot['asof']} ({age} days old, limit "
                               f"{fr['max_snapshot_age_days']}). This recommendation is based on that data; "
                               "refresh the data before acting on it.")

    # capital reconciliation (no double counting)
    s = inp.suitability
    cash_part = inp.lump_sum - s.emergency_reserve - s.near_term_liquidity
    if cash_part < 0:
        out["errors"] = [{"field": "lump_sum", "code": "insufficient",
                          "message": "Emergency reserve + near-term liquidity exceed the lump sum; the lump sum "
                                     "cannot cover them. Reduce them or add capital."}]
        return finish("invalid_input", "Capital cannot cover emergency reserve and near-term liquidity.")
    hold = holdings_list(inp)
    locked_v = sum((h.value for h in hold if h.locked), ZERO)
    committed_v = sum((h.committed_to_goals for h in hold if not h.locked), ZERO)
    avail_hold = sum((h.value - h.committed_to_goals for h in hold if not h.locked), ZERO)
    investable = q(cash_part + avail_hold)
    recon = {"lump_sum": inp.lump_sum, "less_emergency_reserve": s.emergency_reserve,
             "less_near_term_liquidity": s.near_term_liquidity, "cash_available": cash_part,
             "holdings_total": sum((h.value for h in hold), ZERO), "less_locked_holdings": locked_v,
             "less_committed_to_goals": committed_v, "holdings_available": avail_hold,
             "investable_capital": investable}
    out["profile"] = {"capital": recon, "recurring": inp.recurring.model_dump(mode="python"),
                      "monthly_need": inp.monthly_need.model_dump(mode="python"),
                      "goals": [g.model_dump(mode="python") for g in goals_list(inp)],
                      "preserve": preserve_obj(inp).model_dump(mode="python") if preserve_obj(inp) else None,
                      "suitability": s.model_dump(mode="python"), "residence": inp.residence,
                      "currency": inp.currency}
    if avail_hold > 0:
        out["messages"].append("Existing unlocked holdings are counted as capital to be reallocated. Exit loads "
                               "and taxes on redeeming them are NOT modelled in V1.")
    if investable == 0 and inp.recurring.amount == 0:
        return finish("no_capital", "No investable capital and no recurring contribution: nothing to invest.")

    # 3. risk
    risk = risk_profile(inp, policy)
    out["profile"]["risk"] = risk
    slab = (inp.tax_slab_pct / 100) if inp.tax_slab_pct is not None else D(policy["tax"]["default_slab_rate"])
    out["assumptions"] = {
        "scenarios": policy["scenarios"], "tax": {"equity_rate": policy["tax"]["equity_rate"], "slab_rate": slab,
        "slab_source": "user" if inp.tax_slab_pct is not None else "policy default (confirm)",
        "method": policy["tax"]["method"]},
        "return_basis": "Gross category assumptions, less expense ratio and the tax drag above.",
        "inflation_rule": "Only amounts entered in today's money are inflated, once, to their due month.",
        "reserve_months": policy["reserve"]["months"], "rounding_tolerance": policy["rounding_tolerance"],
        "questionnaire_version": policy["questionnaire"]["version"],
        "scoring_version": policy["scoring"]["version"], "limits": policy["limits"]}

    # 2/4. timeline + preliminary feasibility using category assumptions
    ev_base = evaluate(inp, asof, policy, investable, {sc: D(0) for sc in SCENARIOS})["base"]["events"]
    horizon_out = sum((v for m, v in ev_base.withdraw.items() if m < policy["reserve"]["months"]), ZERO) + \
        sum((g["due"] for m, gs in ev_base.goals.items() if m < policy["reserve"]["months"] for g in gs), ZERO)
    reserve_required = min(investable, q(horizon_out))
    reserve_share = (reserve_required / investable) if investable > 0 else ZERO
    cat_w = category_weights(policy, risk["effective_level"], reserve_share)
    er_default = {b: D(policy["default_expense_ratio"][b]) for b in BUCKETS}
    net0 = {sc: blended_net(policy, sc, cat_w, er_default, slab) for sc in SCENARIOS}
    pre = evaluate(inp, asof, policy, investable, net0)
    out["category_allocation_target"] = {b: cat_w[b] for b in BUCKETS if cat_w[b] > 0}

    def feas_block(res: dict) -> dict:
        return {sc: _scen_view(res[sc]) for sc in SCENARIOS}

    def infeasible(res, net, label):
        out["feasibility"] = {**feas_block(res), "feasible": False,
                              "suggestions": solve_gap(inp, asof, policy, investable, net)}
        gaps = {sc: res[sc]["total_shortfall"] for sc in SCENARIOS}
        return finish("infeasible", f"{label} Funding gap: base ₹{gaps['base']:,.2f}, adverse ₹{gaps['adverse']:,.2f}. "
                      "No executable recommendation. See suggested changes.")

    if not is_ok(pre, policy):
        return infeasible(pre, net0, "Plan is not affordable at the policy-bounded risk level "
                                     f"({risk['effective_name']}); risk was not raised to close the gap.")

    # 6. universe
    ex = zero_if_none_exclusions(inp)
    locked_codes = {h.amfi_code.lower() for h in hold if h.locked}
    decisions = [evaluate_scheme(sc, policy, nav_ref, ex, locked_codes) for sc in snapshot["schemes"]]
    by_code = {fund_code(sc): sc for sc in snapshot["schemes"]}
    reason_counts = Counter(r for d in decisions for r in d["reasons"])
    ineligible_codes = {d["code"] for d in decisions if not d["eligible"]}
    ranked: dict[str, list[dict]] = {}
    for b in BUCKETS:
        funds = [{**by_code[d["code"]], "bucket": b, "code": d["code"], "exit_tiers": d["exit_tiers"],
                  "flags": d["flags"], "amc_code": by_code[d["code"]].get("amc_code")}
                 for d in decisions if d["eligible"] and d["bucket"] == b]
        for f in funds:
            f["min_sip"] = f.get("min_sip")
        ranked[b] = score_bucket(funds, policy)
    out["audit"] = {"eligible_by_bucket": {b: len(v) for b, v in ranked.items()},
                    "rejection_reason_counts": dict(sorted(reason_counts.items())),
                    "eligibility_log": [{"code": d["code"], "name": d["name"], "bucket": d["bucket"],
                                         "eligible": d["eligible"], "reasons": d["reasons"], "flags": d["flags"]}
                                        for d in decisions]}

    installment = inp.recurring.amount
    plan = construct(policy, cat_w, ranked, investable, installment)
    if not plan["ok"]:
        out["audit"]["construction_notes"] = plan["notes"]
        return finish("no_solution", plan["reason"])

    # final feasibility with the actual schemes' costs and the actual category weights
    wt_bucket: dict[str, Decimal] = {b: ZERO for b in BUCKETS}
    er_acc: dict[str, Decimal] = {b: ZERO for b in BUCKETS}
    for c, f in plan["picks"].items():
        wt_bucket[f["bucket"]] += plan["weights"][c]
        er_acc[f["bucket"]] += plan["weights"][c] * _frac_er(f)
    er_act = {b: (er_acc[b] / wt_bucket[b] if wt_bucket[b] > 0 else er_default[b]) for b in BUCKETS}
    net1 = {sc: blended_net(policy, sc, wt_bucket, er_act, slab) for sc in SCENARIOS}
    fin = evaluate(inp, asof, policy, investable, net1)
    out["category_allocation_final"] = {b: wt_bucket[b] for b in BUCKETS if wt_bucket[b] > 0}
    out["audit"]["construction_notes"] = plan["notes"]
    if not is_ok(fin, policy):
        return infeasible(fin, net1, "After applying real scheme costs and capacity limits the plan no longer "
                                     "meets the feasibility test.")

    # 7. final constraint check
    viol = check_constraints(policy, plan, investable, installment, reserve_required,
                             {sc: fin[sc] for sc in SCENARIOS}, ineligible_codes)
    if viol:
        out["audit"]["constraint_violations"] = viol
        return finish("no_solution", "Final constraint checks failed: " + "; ".join(v["code"] for v in viol))

    out["feasibility"] = {**feas_block(fin), "feasible": True}
    out["goal_schedule"] = [{**g, "date": month_date(asof, m)} for m, gs in sorted(ev_base.goals.items()) for g in gs]

    # outputs
    reserve_buckets = set(policy["reserve"]["split"])
    codes = list(plan["picks"])
    schemes = []
    for c in codes:
        f = plan["picks"][c]
        is_res = f["bucket"] in reserve_buckets
        tiers = f["exit_tiers"]
        schemes.append({
            "code": c, "name": f["name"], "isin": f.get("isin"), "amc": f.get("amc_name"), "bucket": f["bucket"],
            "category": f.get("sub_category"), "weight": plan["weights"][c], "amount": plan["amounts"][c],
            "min_lumpsum": f["min_lumpsum"], "expense_ratio_pct": f["expense_ratio"],
            "purpose": ("Liquidity reserve: funds scheduled withdrawals/near-term goals" if is_res
                        else f"Growth/core holding ({BUCKET_LABEL[f['bucket']]})"),
            "score": f["score"], "score_parts": f["score_parts"], "score_version": f["score_version"],
            "exit_load": ("Nil" if tiers == [] else "; ".join(f"{p}% within {d} days" for d, p in tiers)),
            "lock_in": "none in source data" if f.get("lock_in_period") is None else str(f["lock_in_period"]),
            "flags": f["flags"],
            "nav_date": f["nav_date"], "source": f.get("source"),
            "rationale": (f"Ranked #{[x['code'] for x in ranked[f['bucket']]].index(c) + 1} of "
                          f"{len(ranked[f['bucket']])} eligible {BUCKET_LABEL[f['bucket']]} schemes "
                          f"(score {f['score']}; lower 3y volatility, shallower drawdown, better worst rolling-12m "
                          f"return and lower cost score higher; recent returns are not used alone)."),
        })
    out["allocation"] = {
        "categories": [{"bucket": b, "label": BUCKET_LABEL[b], "weight": wt_bucket[b],
                        "amount": sum((x["amount"] for x in schemes if x["bucket"] == b), ZERO)}
                       for b in BUCKETS if wt_bucket[b] > 0],
        "schemes": schemes, "total_amount": sum((x["amount"] for x in schemes), ZERO),
        "total_weight": sum((x["weight"] for x in schemes), ZERO),
        "universe_limited": bool(plan["notes"])}

    sched = None
    if installment > 0:
        parts = apportion(installment, [plan["weights"][c] for c in codes])
        sched = {"frequency": inp.recurring.frequency, "start_date": inp.recurring.start_date,
                 "amount": installment, "split": dict(zip(codes, parts))}
    res_codes = [c for c in codes if plan["picks"][c]["bucket"] in reserve_buckets] or codes
    swp = []
    for r in fin["base"]["rows"]:
        if r["month"] >= policy["reserve"]["months"]:
            break
        out_amt = r["withdrawal"] + r["goal_payments"]
        if out_amt > 0:
            parts = apportion(out_amt, [plan["amounts"][c] or D(1) for c in res_codes])
            swp.append({"date": r["date"], "amount": out_amt, "from": dict(zip(res_codes, parts))})
    out["schedules"] = {"contribution": sched, "withdrawal_swp_first_12_months": swp,
                        "note": "Full monthly flows are in feasibility.<scenario>.rows."}
    out["liquidity"] = {"reserve_required": reserve_required,
                        "reserve_held": sum((plan["amounts"][c] for c in res_codes
                                             if plan["picks"][c]["bucket"] in reserve_buckets), ZERO),
                        "covers_outflows_months": policy["reserve"]["months"],
                        "replenishment_rule": policy["reserve"]["replenish_rule"]}
    out["costs"] = {"weighted_expense_ratio_pct": (sum((x["amount"] * dec(x["expense_ratio_pct"]) for x in schemes), ZERO)
                                                    / investable).quantize(D("0.0001")) if investable > 0 else None,
                    "estimated_annual_expense": q(sum((x["amount"] * dec(x["expense_ratio_pct"]) / 100
                                                       for x in schemes), ZERO)),
                    "exit_load_note": "Exit loads apply on redemption within the stated windows; see per-scheme "
                                      "exit_load. Taxes on redemption are not modelled beyond the stated drag."}
    out["review_triggers"] = policy["review_triggers"]
    out["rationale"] = (f"Risk level {risk['effective_level']} ({risk['effective_name']}), questionnaire level "
                        f"{risk['questionnaire_level']}" + (f", bounded by {', '.join(risk['bounded_by'])}"
                                                           if risk["bounded_by"] else "")
                        + f". {BUCKET_LABEL['liquid']}/short-debt reserve ₹{out['liquidity']['reserve_required']:,.2f} "
                        f"covers outflows due in the next {policy['reserve']['months']} months; the rest follows the "
                        "policy allocation for this risk level. Feasible in both base and adverse scenarios.")
    flags = sorted({fl for x in schemes for fl in x["flags"]})
    if flags:
        out["messages"].append("Data fallbacks used: " + "; ".join(flags))
    if plan["notes"]:
        out["messages"].append("Universe-limited: " + " | ".join(plan["notes"]))
    min_k = policy["limits"]["min_funds"]
    for b in BUCKETS:
        n = sum(1 for f in plan["picks"].values() if f["bucket"] == b)
        if wt_bucket[b] >= D(policy["limits"]["min_funds_if_weight_at_least"]) and 0 < n < min_k:
            out["messages"].append(f"Limited diversification: only {n} eligible scheme(s) available for "
                                   f"{BUCKET_LABEL[b]} (policy minimum {min_k}).")
    return finish("feasible")
