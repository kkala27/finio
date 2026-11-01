"""Category allocation, scheme construction and the final constraint checker."""
from __future__ import annotations

import math
from collections import defaultdict
from decimal import Decimal

from .money import ZERO, D, apportion, dec, q
from .policy import BUCKETS
from .universe import fund_code


def category_weights(policy: dict, level: int, reserve_share: Decimal) -> dict[str, Decimal]:
    row = policy["allocation_by_risk"][str(level)]
    w = {b: (1 - reserve_share) * D(row.get(b, "0")) for b in BUCKETS}
    for b, share in policy["reserve"]["split"].items():
        w[b] += reserve_share * D(share)
    return w


def construct(policy: dict, bucket_w: dict[str, Decimal], ranked: dict[str, list[dict]], investable: Decimal,
              installment: Decimal) -> dict:
    """Pick schemes per bucket. Spill from a bucket that lacks capacity moves DOWN the risk ladder only."""
    lim = policy["limits"]
    f_cap, a_cap = D(lim["max_fund_weight"]), D(lim["max_amc_weight"])
    min_w, min_k = D(lim["min_funds_if_weight_at_least"]), lim["min_funds"]
    amc_used: dict[str, Decimal] = defaultdict(D)
    picks: dict[str, tuple[dict, Decimal]] = {}
    notes: list[str] = []

    def min_ok(f: dict, w: Decimal) -> bool:
        if investable > 0 and w * investable < dec(f["min_lumpsum"]):
            return False
        if installment > 0 and (f.get("min_sip") in (None, "") or w * installment < dec(f["min_sip"])):
            return False
        return True

    def pick(b: str, k: int, w_each: Decimal, used: dict) -> list[dict]:
        chosen, tmp = [], dict(used)
        for f in ranked.get(b, []):
            if len(chosen) == k:
                break
            amc = f.get("amc_code") or f.get("amc_name") or "?"
            if tmp.get(amc, ZERO) + w_each > a_cap or not min_ok(f, w_each):
                continue
            chosen.append(f)
            tmp[amc] = tmp.get(amc, ZERO) + w_each
        return chosen

    spill = ZERO
    for b in reversed(BUCKETS):
        target = bucket_w.get(b, ZERO) + spill
        spill = ZERO
        if target <= 0:
            continue
        k = max(math.ceil(target / f_cap), min_k if target >= min_w else 1)
        chosen: list[dict] = []
        w_each = ZERO
        while k > 0:
            w_each = min(target / k, f_cap)
            chosen = pick(b, k, w_each, amc_used)
            if len(chosen) == k:
                break
            k = len(chosen)
        got = w_each * len(chosen) if chosen else ZERO
        for f in chosen:
            amc = f.get("amc_code") or f.get("amc_name") or "?"
            amc_used[amc] += w_each
            picks[fund_code(f)] = (f, w_each)
        if target - got > D("1e-9"):
            spill = target - got
            notes.append(f"{b}: {float(spill)*100:.1f}% of portfolio could not be placed (eligible schemes, "
                         f"concentration or minimum-amount limits); moved to lower-risk categories")
    if spill > D("1e-9"):
        return {"ok": False, "reason": "No feasible portfolio: eligible universe cannot absorb the allocation "
                                       "within concentration and minimum-amount limits.", "notes": notes}

    codes = sorted(picks)
    amounts = apportion(investable, [picks[c][1] for c in codes]) if investable > 0 else [ZERO] * len(codes)
    weights = {c: (a / investable if investable > 0 else picks[c][1] / sum(p[1] for p in picks.values()))
               for c, a in zip(codes, amounts)}
    return {"ok": True, "picks": {c: picks[c][0] for c in codes}, "amounts": dict(zip(codes, amounts)),
            "weights": weights, "notes": notes}


def check_constraints(policy: dict, plan: dict, investable: Decimal, installment: Decimal,
                      reserve_required: Decimal, ledgers: dict, ineligible_codes: set[str]) -> list[dict]:
    v: list[dict] = []
    lim = policy["limits"]
    tol = D(policy["rounding_tolerance"])
    picks, amounts, weights = plan["picks"], plan["amounts"], plan["weights"]

    if abs(sum(weights.values()) - 1) > tol:
        v.append({"code": "weights_not_100", "detail": f"sum={sum(weights.values())}"})
    if sum(amounts.values()) != q(investable):
        v.append({"code": "amounts_do_not_reconcile", "detail": f"{sum(amounts.values())} vs {q(investable)}"})
    amc = defaultdict(D)
    cats = defaultdict(D)
    for c, f in picks.items():
        w = weights[c]
        if w > D(lim["max_fund_weight"]) + tol:
            v.append({"code": "fund_concentration", "detail": f"{c} {w:.4f}"})
        amc[f.get("amc_code") or f.get("amc_name")] += w
        cats[f["bucket"]] += w
        if investable > 0 and amounts[c] < dec(f["min_lumpsum"]):
            v.append({"code": "below_min_lumpsum", "detail": c})
        if installment > 0 and w * installment < dec(f["min_sip"]):
            v.append({"code": "below_min_sip", "detail": c})
        if c in ineligible_codes:
            v.append({"code": "ineligible_scheme_selected", "detail": c})
    for a, w in amc.items():
        if w > D(lim["max_amc_weight"]) + tol:
            v.append({"code": "amc_concentration", "detail": f"{a} {w:.4f}"})
    reserve_have = sum((amounts[c] for c, f in picks.items() if f["bucket"] in policy["reserve"]["split"]), ZERO)
    if reserve_have + D("0.01") < reserve_required:
        v.append({"code": "liquidity_coverage", "detail": f"reserve {reserve_have} < required {reserve_required}"})
    for sc, led in ledgers.items():
        if led["min_balance"] < 0:
            v.append({"code": "negative_balance", "detail": sc})
    return v
