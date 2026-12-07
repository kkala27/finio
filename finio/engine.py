"""Deterministic corporate treasury shortlist. No randomness, no clocks, no network, no AI.

Pipeline (framework section 8): treasury data -> policy and risk filters -> scheme screening -> explainable
shortlist. Human review, client approval and execution happen outside this function.
run(raw, snapshot, policy, asof) gives identical results for identical inputs, data, policy and configuration.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import date, timedelta

from . import ENGINE_VERSION, disclosures, ladder
from .inputs import ONBOARDING, validate_input
from .money import ZERO, D, apportion, canonical_hash, dec, q
from .policy import policy_hash
from .universe import evaluate_scheme, exit_days, fund_code, score_category

DISCLAIMER = disclosures.MARKET_RISK + " No return, capital protection or liquidity is guaranteed."


def run(raw: dict, snapshot: dict, policy: dict, asof: date, allow_draft: bool = True,
        distributor: dict | None = None, commission: dict | None = None) -> dict:
    dist = distributor if distributor is not None else disclosures.distributor()
    comm = commission if commission is not None else disclosures.commissions()
    rec_id = "rec_" + canonical_hash([raw, snapshot["snapshot_id"], policy_hash(policy), ENGINE_VERSION,
                                      asof.isoformat(), dist, comm])[:20]
    out: dict = {
        "recommendation_id": rec_id, "engine_version": ENGINE_VERSION, "asof": asof,
        "policy": {"version": policy["version"], "status": policy["status"], "hash": policy_hash(policy)},
        "data": {"snapshot_id": snapshot["snapshot_id"], "snapshot_asof": snapshot["asof"],
                 "retrieved_at": snapshot.get("retrieved_at"), "datasets": snapshot.get("datasets", []),
                 "quality": snapshot.get("quality")},
        "status": None, "messages": [], "errors": [], "alerts": [], "disclaimer": DISCLAIMER,
        "distributor": {k: dist.get(k) for k in ("name", "arn", "euin", "configured")},
    }

    def finish(status: str, msg: str | None = None) -> dict:
        out["status"] = status
        if msg:
            out["messages"].append(msg)
        if "disclosures" not in out:
            out["disclosures"] = disclosures.build(dist, [])
        if policy["status"] != "approved":
            out["messages"].append("DRAFT POLICY: category mapping and weights are proposals pending compliance approval.")
        return out

    if not allow_draft and policy["status"] != "approved":
        return finish("blocked_policy", "Policy bundle is not approved; refusing to run in this environment.")

    inp, errors = validate_input(raw, policy, asof)
    if errors:
        out["errors"] = errors
        return finish("invalid_input", f"{len(errors)} input problem(s); fix the listed fields.")

    bad = [d for d in snapshot.get("datasets", []) if d.get("status", "ok") != "ok"]
    age = (asof - date.fromisoformat(snapshot["asof"])).days
    if snapshot.get("quality") != "ok" or bad:
        return finish("blocked_data", f"Fund data snapshot failed quality checks (data date {snapshot['asof']}).")
    fr, nav_ref = policy["freshness"], asof
    if age > fr["max_snapshot_age_days"]:
        if fr["snapshot_stale_action"] == "block":
            return finish("blocked_data", f"Fund data is stale: dated {snapshot['asof']}, {age} days old.")
        nav_ref = date.fromisoformat(snapshot["asof"])
        out["messages"].append(f"Fund data is dated {snapshot['asof']} ({age} days old, limit {fr['max_snapshot_age_days']}). "
                               "Refresh the data before acting.")

    out["company"] = {"name": inp.company.name, "pan": inp.company.pan.upper(), "entity_type": inp.company.entity_type}
    missing = [label for f, label in ONBOARDING.items() if not getattr(inp.onboarding, f)]
    out["onboarding"] = {"missing": missing, "complete": not missing}
    out["investment"] = inp.investment.model_dump(mode="python")
    tr = ladder.build(inp, policy, asof)
    out["treasury"] = tr

    if tr["runway_months"] is not None and tr["runway_months"] < policy["monitoring"]["runway_alert_months"]:
        out["alerts"].append(f"Runway is {tr['runway_months']} months, below the {policy['monitoring']['runway_alert_months']}-month alert level.")
    if tr["unfunded_within_horizon"] > 0:
        out["alerts"].append(f"Cash does not cover all scheduled outflows within the horizon: unfunded ₹{tr['unfunded_within_horizon']:,.2f}.")
    f = inp.treasury.fundraising
    if f != "none":
        out["alerts"].append("Expected fundraising is recorded but not counted as cash until received.")
    if inp.investment.redemption_need == "same_day":
        out["alerts"].append("Mutual fund redemptions are generally not same-day. Keep same-day needs in the bank buffer.")
    if tr["shortfall_today"] > 0:
        return finish("cash_shortfall", f"Cash is short of the minimum buffer plus payments due soon by ₹{tr['shortfall_today']:,.2f}. Nothing to invest.")
    if tr["available_to_invest"] == 0:
        return finish("nothing_to_invest", "All cash is committed or held as the minimum buffer.")

    inv = inp.investment
    permitted = set(inv.permitted_categories)
    if inv.credit_preference == "sovereign_only":
        permitted &= set(policy["sovereign_categories"])
    limits = {"permitted": permitted, "max_decline": inv.max_nav_decline_pct / 100,
              "excluded_amcs": {x.strip().lower() for x in inv.excluded_amcs},
              "empanelled": set(dist["empanelled_amcs"]) if dist.get("empanelled_amcs") else None}

    by_code = {fund_code(s): s for s in snapshot["schemes"]}
    decisions = [evaluate_scheme(s, policy, nav_ref, limits) for s in snapshot["schemes"]]
    ranked = {}
    for cat in policy["categories"]:
        ranked[cat] = score_category([{**by_code[d["code"]], "code": d["code"], "category": cat, "exit_tiers": d["exit_tiers"],
                                       "exit_days": exit_days(d["exit_tiers"]), "flags": d["flags"]}
                                      for d in decisions if d["eligible"] and d["category"] == cat], policy)
    out["audit"] = {
        "eligible_by_category": {c: len(v) for c, v in ranked.items()},
        "rejection_reason_counts": dict(sorted(Counter(r for d in decisions for r in d["reasons"]).items())),
        "scores": {c: [{"code": x["code"], "name": x["name"], "score": x["score"], "parts": x["score_parts"],
                        "missing": x["factors_missing"]} for x in v] for c, v in ranked.items() if v},
        "eligibility_log": [{k: d[k] for k in ("code", "name", "category", "eligible", "reasons", "flags")} for d in decisions]}

    # ladder -> category: preferred category of the horizon, else fall back to SHORTER horizons only
    order = [b["key"] for b in policy["ladder"]]
    cat_amount: dict[str, object] = defaultdict(D)
    unplaced = ZERO
    for b in tr["buckets"]:
        chosen = None
        for key in reversed(order[: order.index(b["key"]) + 1]):
            chosen = next((c for c in policy["preference"][key][inv.risk_appetite] if ranked.get(c)), None)
            if chosen:
                if key != b["key"]:
                    b["note"] = "No eligible scheme in the usual category; moved to a shorter-horizon category."
                break
        b["category"] = chosen
        b["category_label"] = policy["categories"][chosen]["label"] if chosen else "Bank balance"
        if chosen:
            cat_amount[chosen] += b["amount"]
        else:
            unplaced += b["amount"]
    invested = sum(cat_amount.values(), ZERO)
    if invested == 0:
        return finish("no_solution", "No scheme passes the suitability filters for this policy. Cash stays in the bank.")

    sl, lim = policy["shortlist"], policy["limits"]
    cap, amc_cap = q(invested * D(lim["max_scheme_weight"])), q(invested * D(lim["max_amc_weight"]))
    amc_used: dict[str, object] = defaultdict(D)
    schemes = []
    for cat in [c for c in policy["categories"] if c in cat_amount]:
        amount = cat_amount[cat]
        n = min(sl["max"], max(sl["min"], math.ceil(amount / cap)))
        picks: list[dict] = []
        while n > 0:
            each = min(amount / n, cap)
            picks, used = [], dict(amc_used)
            for fund in ranked[cat]:
                if len(picks) == n:
                    break
                amc = fund.get("amc_code") or fund.get("amc_name") or "?"
                if used.get(amc, ZERO) + each > amc_cap + D("0.01") or each < dec(fund["min_lumpsum"]):
                    continue
                used[amc] = used.get(amc, ZERO) + each
                picks.append(fund)
            if len(picks) == n:
                break
            n = len(picks)
        if not picks:
            unplaced += amount
            out["messages"].append(f"{policy['categories'][cat]['label']}: nothing fits the concentration and minimum-amount limits; left in bank.")
            continue
        placed = q(min(amount, cap * len(picks)))
        if amount - placed > 0:
            unplaced += amount - placed
            out["messages"].append(f"{policy['categories'][cat]['label']}: ₹{amount - placed:,.2f} left in bank to respect the per-scheme limit.")
        if len(picks) < sl["min"]:
            out["messages"].append(f"{policy['categories'][cat]['label']}: only {len(picks)} suitable scheme (policy shows {sl['min']} to {sl['max']}).")
        for fund, part in zip(picks, apportion(placed, [D(1)] * len(picks))):
            amc = fund.get("amc_code") or fund.get("amc_name") or "?"
            amc_used[amc] += part
            tiers = fund["exit_tiers"]
            rank = [x["code"] for x in ranked[cat]].index(fund["code"]) + 1
            schemes.append({
                "code": fund["code"], "name": fund["name"], "isin": fund.get("isin"), "amc": fund.get("amc_name"),
                "amc_website": fund.get("amc_website"), "category": cat, "category_label": policy["categories"][cat]["label"],
                "plan_type": "regular", "amount": part, "riskometer": fund.get("riskometer"),
                "expense_ratio_pct": fund["expense_ratio"], "commission_trail_pct": comm.get(fund["code"]),
                "exit_load": "Nil" if tiers == [] else "; ".join(f"{p}% within {d} days" for d, p in tiers),
                "redemption": "Usually T+1 business day; confirm cut-off times and holidays with the AMC.",
                "score": fund["score"], "score_parts": fund["score_parts"], "factors_missing": fund["factors_missing"],
                "nav_date": fund["nav_date"], "holdings_date": fund.get("holdings_date"), "flags": fund["flags"],
                "reason": f"Ranked {rank} of {len(ranked[cat])} eligible {policy['categories'][cat]['label']} schemes on the scored factors.",
                "risks": "Credit and liquidity risk not scored from data: the reviewer must check them.",
            })
    total = sum((s["amount"] for s in schemes), ZERO)
    if not schemes:
        return finish("no_solution", "No scheme fits the concentration and minimum-amount limits.")
    for s in schemes:
        s["weight"] = (s["amount"] / total).quantize(D("0.0001"))
    cats = defaultdict(D)
    for s in schemes:
        cats[s["category"]] += s["amount"]
    out["allocation"] = {
        "categories": [{"key": c, "label": policy["categories"][c]["label"], "amount": a,
                        "weight": (a / total).quantize(D("0.0001"))} for c, a in cats.items()],
        "schemes": schemes, "total_amount": total}
    out["bank_amount"] = q(tr["cash_balance"] - total)

    sc = policy["scoring"]
    used = [k for k in sc["weights"] if k not in sc["unavailable"]]
    out["scoring"] = {"version": sc["version"], "weights": {sc["labels"][k]: v for k, v in sc["weights"].items()},
                      "scored_share": sum((D(sc["weights"][k]) for k in used), ZERO),
                      "not_scored": [sc["labels"][k] for k in sc["unavailable"]],
                      "proxies": {sc["labels"][k]: v for k, v in sc["proxies"].items()}}
    out["messages"].append(f"Only {out['scoring']['scored_share'] * 100:.0f}% of the framework's scoring weight has data. "
                           f"{', '.join(out['scoring']['not_scored'])} are not scored and need manual review.")
    flags = sorted({fl for s in schemes for fl in s["flags"]})
    if flags:
        out["messages"].append("Data fallbacks used: " + "; ".join(flags))
    out["disclosures"] = disclosures.build(dist, schemes)
    out["gates"] = disclosures.gates(dist, policy, out["disclosures"], missing)
    out["review_due"] = asof + timedelta(days=policy["monitoring"]["review_after_days"])
    out["review_triggers"] = policy["review_triggers"]
    return finish("shortlisted")
