"""Fund eligibility (hard filters with reason codes) and the documented, versioned score."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from .inputs import Exclusions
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


def _matches_exclusion(s: dict, bucket: str | None, ex: Exclusions, locked_codes: set[str]) -> str | None:
    low = lambda xs: {x.strip().lower() for x in xs}
    ids = {str(s.get(k)).lower() for k in ("amfi_code", "scheme_code", "isin") if s.get(k)}
    if ids & low(ex.schemes) or fund_code(s).lower() in locked_codes:
        return "user_excluded_scheme"
    if (s.get("amc_name") or "").lower() in low(ex.amcs) or (s.get("amc_code") or "").lower() in low(ex.amcs):
        return "user_excluded_amc"
    cats = low(ex.categories)
    if bucket in cats or (s.get("sub_category") or "").lower() in cats:
        return "user_excluded_category"
    return None


def evaluate_scheme(s: dict, policy: dict, asof: date, ex: Exclusions, locked_codes: set[str]) -> dict:
    reasons: list[str] = []
    flags: list[str] = []
    bucket = policy["subcategory_to_bucket"].get(s.get("sub_category") or "")
    out = {"code": fund_code(s), "name": s.get("name"), "bucket": bucket, "reasons": reasons, "flags": flags,
           "exit_tiers": None}

    if bucket is None:
        reasons.append("category_not_in_v1_universe")
        out["eligible"] = False
        return out
    if s.get("plan_type") not in policy["allowed_plan_types"]:
        reasons.append("plan_type_not_allowed")
    if s.get("option_type") not in policy["allowed_options"]:
        reasons.append("option_not_allowed")
    if not s.get("is_active"):
        reasons.append("scheme_inactive")
    if s.get("is_stale"):
        reasons.append("source_marked_stale")
    if not s.get("purchase_allowed"):
        reasons.append("purchase_not_allowed")

    ex_reason = _matches_exclusion(s, bucket, ex, locked_codes)
    if ex_reason:
        reasons.append(ex_reason)

    fr = policy["freshness"]
    nav_date = date.fromisoformat(s["nav_date"]) if s.get("nav_date") else None
    if nav_date is None:
        reasons.append("nav_missing")
    elif (asof - nav_date).days > fr["max_nav_age_days"]:
        reasons.append("stale_nav")

    for f, code in (("expense_ratio", "expense_ratio_missing"), ("min_lumpsum", "min_purchase_missing"),
                    ("risk_level", "risk_level_missing")):
        if s.get(f) in (None, ""):
            reasons.append(code)

    lock = s.get("lock_in_period")
    if lock is None:
        if policy["data"]["lock_in_missing"] == "block":
            reasons.append("lock_in_missing")
        else:
            flags.append("lock_in_not_in_source_assumed_none (policy fallback; needs approval)")
    elif dec(lock) > 0:
        reasons.append("lock_in_scheme")

    tiers = parse_exit_load(s.get("exit_load"))
    out["exit_tiers"] = tiers
    if tiers is None:
        reasons.append("exit_load_unparseable_or_missing")
    else:
        max_days = max([d for d, p in tiers if p > 0] or [0])
        if max_days > policy["exit_load_max_days"][bucket]:
            reasons.append("exit_load_period_exceeds_bucket_limit")

    if (s.get("history_months") or 0) < policy["data"]["min_history_months"] or s.get("vol_3y") is None:
        reasons.append("insufficient_nav_history")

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


def score_bucket(funds: list[dict], policy: dict) -> list[dict]:
    """Percentile-rank score within the bucket. Deterministic: ties break on scheme code."""
    if not funds:
        return []
    w = {k: D(v) for k, v in policy["scoring"]["weights"].items()}
    spec = {"vol_3y": False, "maxdd_3y": False, "worst_12m": True, "expense_ratio": False, "aum": True}
    comp = {}
    for k, hb in spec.items():
        vals = [None if f.get(k) in (None, "") else dec(f[k]) for f in funds]
        comp[k] = _pct_ranks(vals, hb)
    scored = []
    for i, f in enumerate(funds):
        parts = {k: comp[k][i] for k in spec}
        total = sum((w[k] * parts[k] for k in spec), ZERO)
        scored.append({**f, "score": total.quantize(D("0.0001")), "score_parts": {k: v.quantize(D("0.0001")) for k, v in parts.items()},
                       "score_version": policy["scoring"]["version"]})
    scored.sort(key=lambda x: (-x["score"], fund_code(x)))
    return scored
