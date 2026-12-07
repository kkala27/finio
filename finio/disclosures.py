"""Distributor identity, mandatory disclosures, commission data and release gates (framework sections 2 and 7).

Identity and commission come from configuration. Anything missing is shown as missing, never invented:
  DISTRIBUTOR_NAME, DISTRIBUTOR_ARN, DISTRIBUTOR_EUIN, EMPANELLED_AMCS (comma separated),
  COMMISSION_FILE (CSV: amfi_code,trail_pct)
"""
from __future__ import annotations

import csv
from pathlib import Path

from . import config
from .money import canonical_hash

MARKET_RISK = "Mutual Fund investments are subject to market risks, read all scheme related documents carefully."


def distributor() -> dict:
    emp = {x.strip().lower() for x in (config.get("EMPANELLED_AMCS") or "").split(",") if x.strip()}
    d = {"name": config.get("DISTRIBUTOR_NAME") or None, "arn": config.get("DISTRIBUTOR_ARN") or None,
         "euin": config.get("DISTRIBUTOR_EUIN") or None, "empanelled_amcs": sorted(emp) or None}
    d["configured"] = bool(d["name"] and d["arn"] and d["euin"])
    return d


def commissions() -> dict[str, str]:
    path = config.get("COMMISSION_FILE")
    if not path:
        return {}
    p = Path(path) if Path(path).is_absolute() else config.ROOT / path
    if not p.exists():
        return {}
    with p.open() as f:
        return {r["amfi_code"].strip(): r["trail_pct"].strip() for r in csv.DictReader(f) if r.get("trail_pct")}


def statement(d: dict) -> str:
    return (f"{d['name'] or '[Registered entity: NOT CONFIGURED]'} (ARN: {d['arn'] or 'NOT CONFIGURED'}) is an AMFI-registered "
            "Mutual Fund Distributor and is not a SEBI-registered Investment Adviser. Scheme suggestions are incidental to "
            "distribution and based on client-provided objectives, liquidity needs, horizon and risk appetite. Regular-plan "
            "investments may generate AMC commissions, disclosed separately. Investment decisions remain with the client. "
            "No return, capital protection or liquidity is guaranteed. " + MARKET_RISK)


def build(d: dict, schemes: list[dict]) -> dict:
    missing = [s["code"] for s in schemes if s.get("commission_trail_pct") is None]
    body = {
        "statement": statement(d), "capacity": "AMFI-registered Mutual Fund Distributor (not a SEBI-registered Investment Adviser)",
        "entity": d["name"], "arn": d["arn"], "euin": d["euin"], "plan_type": "Regular plans only",
        "commission_status": "complete" if schemes and not missing else "not available",
        "commission_note": ("Trail commission is shown for each scheme and does not affect ranking." if schemes and not missing else
                            "Commission rates are not loaded for every shortlisted scheme. This shortlist cannot be released "
                            "to a client until they are disclosed."),
        "conflicts": "The distributor earns commission from AMCs on regular plans, which differs between schemes. "
                     "The schemes considered may not cover all alternatives available in the market.",
        "risks": ["Returns are not guaranteed and capital can fall.", "Liquidity is not guaranteed; redemption timelines, "
                  "settlement holidays and exit loads apply.", "Debt schemes carry credit and interest-rate risk."],
        "documents": "Read the Scheme Information Document (SID), Key Information Memorandum (KIM) and Statement of "
                     "Additional Information (SAI), available on each AMC's website and at amfiindia.com.",
        "market_risk": MARKET_RISK,
    }
    body["version"] = canonical_hash(body)[:12]
    return body


def gates(d: dict, policy: dict, disclosure: dict, onboarding_missing: list[str]) -> list[dict]:
    """Conditions that must hold before a shortlist may be released to a client."""
    return [
        {"key": "distributor_identity", "label": "Registered entity, ARN and EUIN configured", "ok": d["configured"]},
        {"key": "amc_empanelment", "label": "AMC empanelment list configured", "ok": d["empanelled_amcs"] is not None},
        {"key": "commission", "label": "Commission disclosed for every shortlisted scheme", "ok": disclosure["commission_status"] == "complete"},
        {"key": "onboarding", "label": "Corporate onboarding complete", "ok": not onboarding_missing},
        {"key": "policy_approved", "label": "Scoring and category policy approved", "ok": policy["status"] == "approved"},
    ]
