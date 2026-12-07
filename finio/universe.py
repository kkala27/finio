"""Scheme eligibility (hard suitability filters with reason codes) and the documented, versioned score."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from .money import ZERO, D, dec

_NIL = re.compile(r"^[\W_]*(exit\s*load\s*[:\-]?)?[\W_]*(\(if applicable\))?[\W_]*nil\b", re.I)
_UNIT = {"day": 1, "month": 30, "year": 365}
_T1 = re.compile(r"(?:within|upto|up to|before|less than|<)\s*(\d+)\s*(day|month|year)s?[^%]*?(\d+(?:\.\d+)?)\s*%", re.I)
_T2 = re.compile(r"(\d+(?:\.\d+)?)\s*%[^%]*?(?:within|upto|up to|before|less than|<)\s*(\d+)\s*(day|month|year)", re.I)


def parse_exit_load(text) -> list[tuple[int, Decimal]] | None:
    """[] = nil; list of (days, pct) tiers; None = unparseable (never guessed)."""
    if text is None or not str(text).strip():
        return None
    t = str(text).strip()
    if _NIL.match(t):
        return []
    tiers = {(int(n) * _UNIT[u.lower()], D(p)) for n, u, p in _T1.findall(t)}
    if not tiers:   # "1% if redeemed within 365 days" style, only when the primary form is absent
        tiers = {(int(n) * _UNIT[u.lower()], D(p)) for p, n, u in _T2.findall(t)}
    return sorted(tiers) or None


def fund_code(s: dict) -> str:
    return s.get("amfi_code") or s.get("scheme_code") or s["scheme_id"]


def exit_days(tiers) -> int:
    return max([d for d, p in tiers or [] if p > 0] or [0])


def evaluate_scheme(s: dict, policy: dict, asof: date, limits: dict) -> dict:
    """limits: {permitted: set, max_decline: fraction, excluded_amcs: set, empanelled: set | None}"""
    reasons: list[str] = []
    flags: list[str] = []
    by_sub = {v["subcategory"]: k for k, v in policy["categories"].items()}
    cat = by_sub.get(s.get("sub_category") or "")
    out = {"code": fund_code(s), "name": s.get("name"), "category": cat, "reasons": reasons, "flags": flags, "exit_tiers": None}
    if cat is None:
        reasons.append("category_not_in_corporate_universe")
        out["eligible"] = False
        return out
    if cat not in limits["permitted"]:
        reasons.append("category_not_permitted_by_client_policy")
    if s.get("plan_type") not in policy["allowed_plan_types"]:
        reasons.append("not_a_regular_plan")
    if s.get("option_type") not in policy["allowed_options"]:
        reasons.append("option_not_allowed")
    if not s.get("is_active"):
        reasons.append("scheme_inactive")
    if s.get("is_stale"):
        reasons.append("source_marked_stale")
    if not s.get("purchase_allowed"):
        reasons.append("purchase_not_allowed")
    amc = {str(s.get("amc_name") or "").lower(), str(s.get("amc_code") or "").lower()} - {""}
    if amc & limits["excluded_amcs"]:
        reasons.append("client_excluded_amc")
    if limits.get("empanelled") is not None and not amc & limits["empanelled"]:
        reasons.append("amc_not_empanelled")

    nav_date = date.fromisoformat(s["nav_date"]) if s.get("nav_date") else None
    if nav_date is None:
        reasons.append("nav_missing")
    elif (asof - nav_date).days > policy["freshness"]["max_nav_age_days"]:
        reasons.append("stale_nav")
    for f, code in (("expense_ratio", "expense_ratio_missing"), ("min_lumpsum", "min_purchase_missing"),
                    ("riskometer", "riskometer_missing")):
        if s.get(f) in (None, ""):
            reasons.append(code)

    lock = s.get("lock_in_period")
    if lock is None:
        if policy["data"]["lock_in_missing"] == "block":
            reasons.append("lock_in_missing")
        else:
            flags.append("lock_in_not_in_source_assumed_none")
    elif dec(lock) > 0:
        reasons.append("lock_in_scheme")

    tiers = parse_exit_load(s.get("exit_load"))
    out["exit_tiers"] = tiers
    if tiers is None:
        reasons.append("exit_load_unparseable_or_missing")
    elif exit_days(tiers) > policy["categories"][cat]["max_exit_load_days"]:
        reasons.append("exit_load_period_exceeds_category_limit")

    if (s.get("history_months") or 0) < policy["data"]["min_history_months"] or s.get("maxdd_3y") is None:
        reasons.append("insufficient_nav_history")
    elif dec(s["maxdd_3y"]) > limits["max_decline"]:
        reasons.append("nav_decline_above_client_limit")

    aum = s.get("aum")
    if aum in (None, ""):
        if policy["data"]["aum_missing"] == "block":
            reasons.append("aum_missing")
        else:
            flags.append("aum_missing")
    elif dec(aum) < D(policy["data"]["min_aum_cr"]):
        reasons.append("aum_below_minimum")

    out["eligible"] = not reasons
    return out


def _pct_ranks(vals: list[Decimal | None], higher_better: bool) -> list[Decimal]:
    present = [v for v in vals if v is not None]
    n = len(present)
    out = []
    for v in vals:
        if v is None:
            out.append(ZERO)
        elif n == 1:
            out.append(D(1))
        else:
            less = sum(1 for x in present if x < v)
            eq = sum(1 for x in present if x == v)
            p = (D(less) + D(eq - 1) / 2) / (n - 1)
            out.append(p if higher_better else 1 - p)
    return out


# factor -> (source field, higher is better). Commission is deliberately absent: it must not influence ranking.
FACTORS = {"duration": ("vol_3y", False), "concentration": ("top10_pct", False), "risk_adjusted": ("sharpe_3y", True),
           "expense_ratio": ("expense_ratio", False), "manager": ("manager_years", True), "aum": ("aum", True),
           "exit_load": ("exit_days", False)}


def score_category(funds: list[dict], policy: dict) -> list[dict]:
    """Percentile rank within one category (like-for-like) over the factors that have data. Ties break on code."""
    if not funds:
        return []
    w = {k: D(v) for k, v in policy["scoring"]["weights"].items()}
    used = [k for k in FACTORS if k not in policy["scoring"]["unavailable"]]
    total_w = sum((w[k] for k in used), ZERO)
    comp = {k: _pct_ranks([None if f.get(FACTORS[k][0]) in (None, "") else dec(f[FACTORS[k][0]]) for f in funds],
                          FACTORS[k][1]) for k in used}
    scored = []
    for i, f in enumerate(funds):
        parts = {k: comp[k][i].quantize(D("0.0001")) for k in used}
        missing = [k for k in used if f.get(FACTORS[k][0]) in (None, "")]
        score = (sum((w[k] * comp[k][i] for k in used), ZERO) / total_w).quantize(D("0.0001"))
        scored.append({**f, "score": score, "score_parts": parts, "factors_missing": missing})
    scored.sort(key=lambda x: (-x["score"], fund_code(x)))
    return scored
