"""Versioned corporate treasury policy bundle.

DRAFT: the framework document calls its mapping and weights illustrative proposals, not regulator-approved.
Compliance owners must approve every value, then flip `status` to "approved" in a new version.
"""
from __future__ import annotations

from .money import canonical_hash

POLICY: dict = {
    "version": "corp-draft-1",
    "status": "draft",
    "rounding_tolerance": "0.0001",
    "allowed_plan_types": ["regular"],          # MFD capacity: direct plans are out of scope
    "allowed_options": ["growth"],
    "categories": {
        "overnight":           {"label": "Overnight",            "subcategory": "Debt Scheme - Overnight Fund",            "max_exit_load_days": 0},
        "liquid":              {"label": "Liquid",               "subcategory": "Debt Scheme - Liquid Fund",               "max_exit_load_days": 7},
        "ultra_short":         {"label": "Ultra short duration", "subcategory": "Debt Scheme - Ultra Short Duration Fund", "max_exit_load_days": 30},
        "low_duration":        {"label": "Low duration",         "subcategory": "Debt Scheme - Low Duration Fund",         "max_exit_load_days": 90},
        "money_market":        {"label": "Money market",         "subcategory": "Debt Scheme - Money Market Fund",         "max_exit_load_days": 30},
        "short_duration":      {"label": "Short duration",       "subcategory": "Debt Scheme - Short Duration Fund",       "max_exit_load_days": 180},
        "corporate_bond":      {"label": "Corporate bond",       "subcategory": "Debt Scheme - Corporate Bond Fund",       "max_exit_load_days": 365},
        "banking_psu":         {"label": "Banking and PSU",      "subcategory": "Debt Scheme - Banking and PSU Fund",      "max_exit_load_days": 365},
        "gilt":                {"label": "Gilt",                 "subcategory": "Debt Scheme - Gilt Fund",                 "max_exit_load_days": 365},
        "conservative_hybrid": {"label": "Conservative hybrid",  "subcategory": "Hybrid Scheme - Conservative Hybrid Fund", "max_exit_load_days": 365},
    },
    "sovereign_categories": ["overnight", "gilt"],
    # Cash horizon ladder (framework section 4). Order is shortest first.
    "ladder": [
        {"key": "d1_7",   "label": "1 to 7 days",       "max_days": 7},
        {"key": "d7_30",  "label": "7 to 30 days",      "max_days": 30},
        {"key": "m1_3",   "label": "1 to 3 months",     "max_days": 91},
        {"key": "m3_6",   "label": "3 to 6 months",     "max_days": 183},
        {"key": "m6_12",  "label": "6 to 12 months",    "max_days": 365},
        {"key": "y1_3",   "label": "1 to 3 years",      "max_days": 1095},
        {"key": "long",   "label": "Long-term surplus", "max_days": None},
    ],
    "preference": {   # first permitted category with eligible schemes wins
        "d1_7":  {"conservative": ["overnight"], "moderate": ["overnight"], "aggressive": ["overnight"]},
        "d7_30": {"conservative": ["overnight", "liquid"], "moderate": ["liquid", "overnight"], "aggressive": ["liquid", "overnight"]},
        "m1_3":  {"conservative": ["liquid"], "moderate": ["liquid"], "aggressive": ["liquid"]},
        "m3_6":  {"conservative": ["liquid", "ultra_short"], "moderate": ["ultra_short", "liquid"], "aggressive": ["ultra_short", "liquid"]},
        "m6_12": {"conservative": ["ultra_short", "low_duration"], "moderate": ["low_duration", "ultra_short"], "aggressive": ["low_duration", "ultra_short"]},
        "y1_3":  {"conservative": ["money_market", "low_duration"], "moderate": ["money_market", "short_duration", "low_duration"], "aggressive": ["short_duration", "money_market", "low_duration"]},
        "long":  {"conservative": ["money_market"], "moderate": ["corporate_bond", "banking_psu", "gilt", "money_market"], "aggressive": ["conservative_hybrid", "corporate_bond", "banking_psu", "money_market"]},
    },
    "committed_exclude_days": 30,   # payments due this soon stay in the bank
    "shortlist": {"min": 2, "max": 4},
    "limits": {"max_scheme_weight": "0.25", "max_amc_weight": "0.35"},
    "freshness": {"max_nav_age_days": 7, "max_snapshot_age_days": 3, "snapshot_stale_action": "warn"},
    "data": {"min_history_months": 36, "min_aum_cr": "500", "lock_in_missing": "assume_none_flagged", "aum_missing": "block"},
    "scoring": {
        "version": "corp-score-draft-1",
        # framework section 5
        "weights": {"credit_quality": "0.25", "liquidity": "0.20", "duration": "0.15", "concentration": "0.10",
                    "risk_adjusted": "0.10", "expense_ratio": "0.05", "manager": "0.05", "aum": "0.05", "exit_load": "0.05"},
        "labels": {"credit_quality": "Credit quality", "liquidity": "Liquidity", "duration": "Duration and interest-rate risk",
                   "concentration": "Concentration", "risk_adjusted": "Risk-adjusted performance", "expense_ratio": "Expense ratio",
                   "manager": "AMC / manager track record", "aum": "AUM and stability", "exit_load": "Exit load / redemption terms"},
        # No source data: never estimated. The reviewer must check these by hand before release.
        "unavailable": ["credit_quality", "liquidity", "manager"],
        "proxies": {"duration": "3-year NAV volatility (duration data not available)",
                    "concentration": "share of the 10 largest holdings",
                    "risk_adjusted": "3-year Sharpe ratio"},
    },
    "monitoring": {"review_after_days": 90, "runway_alert_months": 12},
    "retention_years": 8,
    "review_triggers": [
        "Quarterly suitability review", "Cash balance, burn or committed payments change materially",
        "Runway falls below the alert level", "A shortlisted scheme's Riskometer, credit profile or expense ratio changes",
        "Board investment policy or authorised signatories change",
    ],
}


def policy_hash(p: dict = POLICY) -> str:
    return canonical_hash(p)[:16]
