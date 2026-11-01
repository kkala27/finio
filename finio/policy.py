"""Versioned policy bundle.

EVERY VALUE BELOW IS A DRAFT PLACEHOLDER. Engineering does not set financial policy: product and
domain owners must approve the questionnaire, universe, assumptions, scenarios, limits, weights,
thresholds, tax treatment and rounding tolerance, then flip `status` to "approved" in a new version.
The engine labels every result with this version and status.
"""
from __future__ import annotations

from .money import canonical_hash

# Ladder from lowest to highest risk. Spill-over on capacity shortfalls only moves DOWN this ladder.
BUCKETS = ["liquid", "short_debt", "core_debt", "duration_debt",
           "hybrid_conservative", "hybrid_growth", "equity"]

POLICY: dict = {
    "version": "draft-0.1",
    "status": "draft",
    "rounding_tolerance": "0.0001",
    "allowed_plan_types": ["direct", "regular"],
    "allowed_options": ["growth"],

    "questionnaire": {
        "version": "q-draft-1",
        "scale": "1 (most cautious) to 5 (most aggressive)",
        "questions": [
            {"id": "q1", "text": "How would you react if your portfolio fell 15% in three months?"},
            {"id": "q2", "text": "How much of your wealth would this portfolio represent?"},
            {"id": "q3", "text": "How familiar are you with market-linked investments?"},
            {"id": "q4", "text": "How important is it to avoid any loss of capital?"},
            {"id": "q5", "text": "How long could you leave money untouched without needing it?"},
            {"id": "q6", "text": "What matters more: stable returns or higher growth with swings?"},
        ],
        # total score (6-30) -> level 1..5 ; <=t[0] -> 1, <=t[1] -> 2 ...
        "level_thresholds": [12, 16, 21, 26],
    },
    "risk_caps": {
        "loss_capacity": {"low": 2, "medium": 4, "high": 5},
        "income_stability": {"low": 2, "medium": 4, "high": 5},
        "dependants_ge_3": 3,
        "age": [[70, 2], [60, 3]],            # age >= first -> cap second (first match)
        "horizon_years": [[1, 1], [3, 2], [5, 3], [7, 4]],  # horizon <= first -> cap second; else 5
    },

    "subcategory_to_bucket": {
        "Debt Scheme - Liquid Fund": "liquid",
        "Debt Scheme - Overnight Fund": "liquid",
        "Debt Scheme - Ultra Short Duration Fund": "short_debt",
        "Debt Scheme - Low Duration Fund": "short_debt",
        "Debt Scheme - Money Market Fund": "short_debt",
        "Debt Scheme - Short Duration Fund": "short_debt",
        "Debt Scheme - Floater Fund": "short_debt",
        "Debt Scheme - Corporate Bond Fund": "core_debt",
        "Debt Scheme - Banking and PSU Fund": "core_debt",
        "Debt Scheme - Medium Duration Fund": "core_debt",
        "Debt Scheme - Gilt Fund": "duration_debt",
        "Debt Scheme - Gilt Fund with 10 year constant duration": "duration_debt",
        "Debt Scheme - Medium to Long Duration Fund": "duration_debt",
        "Debt Scheme - Long Duration Fund": "duration_debt",
        "Debt Scheme - Dynamic Bond": "duration_debt",
        "Hybrid Scheme - Conservative Hybrid Fund": "hybrid_conservative",
        "Hybrid Scheme - Aggressive Hybrid Fund": "hybrid_growth",
        "Hybrid Scheme - Dynamic Asset Allocation or Balanced Advantage": "hybrid_growth",
        "Hybrid Scheme - Multi Asset Allocation": "hybrid_growth",
        "Hybrid Scheme - Balanced Hybrid Fund": "hybrid_growth",
        "Equity Scheme - Large Cap Fund": "equity",
        "Equity Scheme - Flexi Cap Fund": "equity",
        "Equity Scheme - Focused Fund": "equity",
        "Equity Scheme - Dividend Yield Fund": "equity",
        # Deliberately NOT in V1: index/FoF/ETF (mixed asset class), credit risk, sectoral/thematic,
        # ELSS (lock-in), retirement/children's, overseas.
    },
    "bucket_tax_class": {"liquid": "slab", "short_debt": "slab", "core_debt": "slab", "duration_debt": "slab",
                         "hybrid_conservative": "slab", "hybrid_growth": "equity", "equity": "equity"},
    "tax": {"equity_rate": "0.125", "default_slab_rate": "0.30",
            "method": "Annual drag = rate x gross return; simplification, not a tax computation."},

    # Gross (pre-expense, pre-tax) annual return assumptions per bucket.
    "scenarios": {
        "base": {"inflation": "0.05",
                 "returns": {"liquid": "0.065", "short_debt": "0.070", "core_debt": "0.075",
                             "duration_debt": "0.075", "hybrid_conservative": "0.085",
                             "hybrid_growth": "0.100", "equity": "0.115"}},
        "adverse": {"inflation": "0.065",
                    "returns": {"liquid": "0.050", "short_debt": "0.050", "core_debt": "0.050",
                                "duration_debt": "0.040", "hybrid_conservative": "0.045",
                                "hybrid_growth": "0.055", "equity": "0.040"}},
    },
    "default_expense_ratio": {"liquid": "0.0020", "short_debt": "0.0050", "core_debt": "0.0060",
                              "duration_debt": "0.0070", "hybrid_conservative": "0.0100",
                              "hybrid_growth": "0.0120", "equity": "0.0130"},

    # Growth-portion weights by effective risk level (reserve is carved out first).
    "allocation_by_risk": {
        "1": {"liquid": "0.20", "short_debt": "0.40", "core_debt": "0.40"},
        "2": {"liquid": "0.10", "short_debt": "0.25", "core_debt": "0.35", "duration_debt": "0.15",
              "hybrid_conservative": "0.15"},
        "3": {"short_debt": "0.10", "core_debt": "0.25", "duration_debt": "0.15",
              "hybrid_conservative": "0.20", "hybrid_growth": "0.20", "equity": "0.10"},
        "4": {"core_debt": "0.15", "duration_debt": "0.10", "hybrid_conservative": "0.15",
              "hybrid_growth": "0.30", "equity": "0.30"},
        "5": {"core_debt": "0.10", "hybrid_conservative": "0.10", "hybrid_growth": "0.30", "equity": "0.50"},
    },
    "reserve": {
        "months": 12,                                   # outflows due within N months are held in reserve
        "split": {"liquid": "0.5", "short_debt": "0.5"},
        "replenish_below_months": 6,
        "replenish_rule": "If reserve covers fewer than 6 months of scheduled outflows, top it up from the "
                          "growth bucket at the next review (sell the most over-weight growth category first).",
    },
    "limits": {"max_fund_weight": "0.25", "max_amc_weight": "0.35",
               "min_funds_if_weight_at_least": "0.10", "min_funds": 2},
    "freshness": {"max_nav_age_days": 7, "max_snapshot_age_days": 3,
                  # "warn": use the snapshot, state its date; NAV age is judged against the snapshot date.
                  # "block": refuse when the snapshot is older than max_snapshot_age_days (use in production).
                  "snapshot_stale_action": "warn"},
    "data": {"min_history_months": 36, "min_aum_cr": "100",
             "lock_in_missing": "assume_none_flagged",    # or "block"
             "aum_missing": "warn"},                      # or "block"
    "exit_load_max_days": {"liquid": 7, "short_debt": 30, "core_debt": 365, "duration_debt": 365,
                           "hybrid_conservative": 365, "hybrid_growth": 365, "equity": 365},
    "scoring": {"version": "score-draft-1",
                "weights": {"vol_3y": "0.25", "maxdd_3y": "0.20", "worst_12m": "0.20",
                            "expense_ratio": "0.25", "aum": "0.10"},
                "note": "Percentile rank within bucket. Recent returns alone are never used."},
    "feasibility": {"adverse_required": True},
    "review_triggers": [
        "Scheduled review every 12 months",
        "Any bucket weight drifts more than 5 percentage points from target",
        "Liquidity reserve falls below the replenishment threshold",
        "A recommended scheme is closed, suspended, merged or its expense ratio changes materially",
        "Any input changes (capital, cash need, goal amount or date, suitability answers)",
        "A goal falls due within 12 months",
        "Approved data or policy version changes",
    ],
}


def policy_hash(p: dict = POLICY) -> str:
    return canonical_hash(p)[:16]
