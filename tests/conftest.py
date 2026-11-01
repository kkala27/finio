import copy
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from finio.policy import POLICY  # noqa: E402

ASOF = date(2026, 10, 29)

SUBCATS = {
    "liquid": ["Debt Scheme - Liquid Fund", "Debt Scheme - Overnight Fund"],
    "short_debt": ["Debt Scheme - Ultra Short Duration Fund", "Debt Scheme - Low Duration Fund"],
    "core_debt": ["Debt Scheme - Corporate Bond Fund", "Debt Scheme - Banking and PSU Fund"],
    "duration_debt": ["Debt Scheme - Gilt Fund", "Debt Scheme - Dynamic Bond"],
    "hybrid_conservative": ["Hybrid Scheme - Conservative Hybrid Fund"],
    "hybrid_growth": ["Hybrid Scheme - Aggressive Hybrid Fund", "Hybrid Scheme - Multi Asset Allocation"],
    "equity": ["Equity Scheme - Large Cap Fund", "Equity Scheme - Flexi Cap Fund"],
}
N_AMC = 8


def make_scheme(i, bucket, k, **kw):
    sub = SUBCATS[bucket][k % len(SUBCATS[bucket])]
    s = {
        "scheme_id": f"id-{bucket}-{k}", "amfi_code": f"{100000 + i}", "isin": f"INF{i:09d}", "name": f"{bucket.upper()} FUND {k}",
        "amc_code": f"AMC{k % N_AMC}", "amc_name": f"Amc {k % N_AMC} Mutual Fund", "plan_type": "regular",
        "option_type": "growth", "sub_category": sub, "risk_level": "Moderate Risk", "expense_ratio": f"{0.3 + 0.05 * k:.2f}",
        "exit_load": "Nil", "lock_in_period": None, "min_lumpsum": "500", "min_sip": "100", "aum": str(500 + 50 * k),
        "is_active": True, "is_stale": False, "purchase_allowed": True, "nav_date": "2026-10-27", "nav": "20.0",
        "history_months": 60, "vol_3y": f"{0.01 + 0.002 * k:.4f}", "maxdd_3y": f"{0.01 + 0.003 * k:.4f}",
        "worst_12m": f"{0.05 - 0.004 * k:.4f}", "source": {"system": "fixture", "retrieved_at": "2026-10-28T00:00:00Z"},
    }
    s.update(kw)
    return s


def make_snapshot(per_bucket=8, equity=8, **over):
    schemes, i = [], 0
    for b in SUBCATS:
        for k in range(equity if b == "equity" else per_bucket):
            schemes.append(make_scheme(i, b, k))
            i += 1
    snap = {"snapshot_id": "snap-fixture", "asof": "2026-10-28", "retrieved_at": "2026-10-28T00:00:00Z",
            "quality": "ok", "datasets": [{"name": "fund_schemes", "status": "ok", "max_effective_date": "2026-10-27"}],
            "schemes": schemes}
    snap.update(over)
    return snap


def base_input(**over):
    inp = {
        "consent": True, "defaults_confirmed": True, "currency": "INR", "residence": "India",
        "lump_sum": "5000000",
        "recurring": {"amount": "25000", "frequency": "monthly", "start_date": "2026-11-01"},
        "monthly_need": {"amount": "30000", "start_date": "2027-01-01", "duration_months": 120,
                         "inflation_linked": True, "other_income": "5000"},
        "goals": [{"name": "Education", "target_amount": "2000000", "target_date": "2036-04-01",
                   "priority": "high", "amount_basis": "todays_money"}],
        "preserve": "none",
        "suitability": {"age": 40, "horizon_years": 10, "risk_answers": {f"q{i}": 3 for i in range(1, 7)},
                        "loss_capacity": "medium", "income_stability": "medium", "dependants": 2,
                        "liabilities_monthly": "20000", "emergency_reserve": "300000", "near_term_liquidity": "100000"},
        "holdings": "none", "exclusions": "none",
    }
    inp.update(over)
    return copy.deepcopy(inp)


@pytest.fixture
def policy():
    return copy.deepcopy(POLICY)


@pytest.fixture
def snapshot():
    return make_snapshot()
