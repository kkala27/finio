import copy
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from finio.policy import POLICY  # noqa: E402

ASOF = date(2026, 10, 29)
N_AMC = 8
DIST = {"name": "Test Distributors Pvt Ltd", "arn": "ARN-000000", "euin": "E000000", "empanelled_amcs": None, "configured": True}
NO_DIST = {"name": None, "arn": None, "euin": None, "empanelled_amcs": None, "configured": False}


def make_scheme(i, cat, k, **kw):
    s = {
        "scheme_id": f"id-{cat}-{k}", "amfi_code": f"{100000 + i}", "isin": f"INF{i:09d}", "name": f"{cat.upper()} FUND {k}",
        "amc_code": f"AMC{k % N_AMC}", "amc_name": f"Amc {k % N_AMC} Mutual Fund", "amc_website": None, "plan_type": "regular",
        "option_type": "growth", "sub_category": POLICY["categories"][cat]["subcategory"], "risk_level": "Low to Moderate",
        "riskometer": "Low to Moderate", "expense_ratio": f"{0.20 + 0.03 * k:.2f}", "exit_load": "Nil", "lock_in_period": None,
        "min_lumpsum": "500", "aum": str(900 + 50 * k), "is_active": True, "is_stale": False, "purchase_allowed": True,
        "nav_date": "2026-10-27", "history_months": 60, "vol_3y": f"{0.002 + 0.0005 * k:.4f}", "maxdd_3y": f"{0.001 + 0.0004 * k:.4f}",
        "top10_pct": str(40 + k), "sharpe_3y": f"{2 - 0.1 * k:.2f}", "holdings_date": "2026-09-30",
    }
    s.update(kw)
    return s


def make_snapshot(per_category=8, **over):
    schemes, i = [], 0
    for cat in POLICY["categories"]:
        for k in range(per_category):
            schemes.append(make_scheme(i, cat, k))
            i += 1
    snap = {"snapshot_id": "snap-fixture", "asof": "2026-10-28", "retrieved_at": "2026-10-28T00:00:00Z", "quality": "ok",
            "datasets": [{"name": "fund_schemes", "status": "ok", "max_effective_date": "2026-10-27"}], "schemes": schemes}
    snap.update(over)
    return snap


def base_input(**over):
    inp = {
        "consent": True, "acknowledged": True, "currency": "INR",
        "company": {"name": "Example Labs Private Limited", "pan": "AAAAA0000A", "entity_type": "private_limited"},
        "onboarding": {k: True for k in ("incorporation_docs", "kyc", "ubo_fatca", "bank_details", "signatories",
                                         "investment_policy", "board_approval")},
        "treasury": {"cash_balance": "100000000", "monthly_opex": "8000000", "monthly_net_burn": "5000000",
                     "min_cash_buffer": "10000000",
                     "commitments": [{"kind": "statutory", "name": "Advance tax", "amount": "4000000", "due_date": "2027-02-15"}],
                     "fundraising": "none"},
        "investment": {"horizon_months": 18, "risk_appetite": "conservative", "max_nav_decline_pct": "1",
                       "credit_preference": "as_per_policy", "redemption_need": "next_day", "excluded_amcs": [],
                       "permitted_categories": [c for c in POLICY["categories"] if "hybrid" not in c]},
    }
    inp.update(over)
    return copy.deepcopy(inp)


@pytest.fixture
def policy():
    return copy.deepcopy(POLICY)


@pytest.fixture
def snapshot():
    return make_snapshot()
