"""Corporate treasury input models and field-level validation.

Every field is optional at the type level so that "missing" can be told apart from an explicit zero
or an explicit "none". Missing never defaults to zero; it produces a field-specific error.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

PAN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
ONBOARDING = {"incorporation_docs": "Incorporation and constitutional documents", "kyc": "KYC completed",
              "ubo_fatca": "UBO and FATCA/CRS declarations", "bank_details": "Bank details",
              "signatories": "Authorised signatories and delegated authority", "investment_policy": "Investment policy",
              "board_approval": "Board approval (Companies Act)"}


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Company(_M):
    name: str | None = None
    pan: str | None = None
    entity_type: Literal["private_limited", "public_limited", "llp", "other"] | None = None


class Onboarding(_M):
    incorporation_docs: bool | None = None
    kyc: bool | None = None
    ubo_fatca: bool | None = None
    bank_details: bool | None = None
    signatories: bool | None = None
    investment_policy: bool | None = None
    board_approval: bool | None = None


class Commitment(_M):
    kind: Literal["statutory", "capex", "debt", "other"] | None = None
    name: str | None = None
    amount: Decimal | None = None
    due_date: date | None = None


class Fundraise(_M):
    amount: Decimal | None = None
    expected_date: date | None = None


class Treasury(_M):
    cash_balance: Decimal | None = None
    monthly_opex: Decimal | None = None
    monthly_net_burn: Decimal | None = None
    min_cash_buffer: Decimal | None = None
    commitments: Literal["none"] | list[Commitment] | None = None
    fundraising: Literal["none"] | Fundraise | None = None


class InvestmentPolicy(_M):
    horizon_months: int | None = None
    risk_appetite: Literal["conservative", "moderate", "aggressive"] | None = None
    max_nav_decline_pct: Decimal | None = None
    credit_preference: Literal["sovereign_only", "high_quality", "as_per_policy"] | None = None
    permitted_categories: list[str] | None = None
    redemption_need: Literal["same_day", "next_day", "flexible"] | None = None
    excluded_amcs: list[str] = []


class PlanInput(_M):
    consent: bool | None = None
    acknowledged: bool | None = None
    currency: str | None = None
    company: Company | None = None
    onboarding: Onboarding | None = None
    treasury: Treasury | None = None
    investment: InvestmentPolicy | None = None


def _loc(loc: tuple) -> str:
    return ".".join(str(p) for p in loc if not str(p).startswith(("literal[", "list[", "function-", "Commitment", "Fundraise")))


def validate_input(raw: dict, policy: dict, asof: date) -> tuple[PlanInput | None, list[dict]]:
    errors: list[dict] = []

    def err(field, msg, code="invalid"):
        errors.append({"field": field, "code": code, "message": msg})

    try:
        inp = PlanInput.model_validate(raw)
    except ValidationError as e:
        for x in e.errors():
            err(_loc(x["loc"]), x["msg"])
        return None, errors

    def need(val, field, hint=None):
        if val is None or val == "":
            err(field, "This field is required" + (f" ({hint})" if hint else ""), "missing")
            return False
        return True

    def money(val, field, hint="enter 0 if none"):
        if need(val, field, hint) and val < 0:
            err(field, "Cannot be negative")

    if inp.consent is not True:
        err("consent", "Consent to use the supplied information is required", "missing")
    if inp.acknowledged is not True:
        err("acknowledged", "An authorised person must acknowledge the information and disclosures", "missing")
    if need(inp.currency, "currency") and inp.currency != "INR":
        err("currency", "Only INR is supported")

    c = inp.company
    if need(c, "company"):
        need(c.name, "company.name")
        if need(c.pan, "company.pan") and not PAN.match(c.pan.upper()):
            err("company.pan", "PAN should look like AAAAA9999A")
        need(c.entity_type, "company.entity_type")

    if need(inp.onboarding, "onboarding"):
        for f in ONBOARDING:
            need(getattr(inp.onboarding, f), f"onboarding.{f}", "yes or no")

    t = inp.treasury
    if need(t, "treasury"):
        for f in ("cash_balance", "monthly_opex", "monthly_net_burn", "min_cash_buffer"):
            money(getattr(t, f), f"treasury.{f}")
        if need(t.commitments, "treasury.commitments", "use 'none' if there are none") and t.commitments != "none":
            for i, x in enumerate(t.commitments):
                p = f"treasury.commitments.{i}"
                need(x.kind, f"{p}.kind")
                need(x.name, f"{p}.name")
                if need(x.amount, f"{p}.amount") and x.amount <= 0:
                    err(f"{p}.amount", "Must be positive")
                if need(x.due_date, f"{p}.due_date") and x.due_date < asof.replace(day=1):
                    err(f"{p}.due_date", "Date is in the past")
        if need(t.fundraising, "treasury.fundraising", "use 'none' if none is expected") and t.fundraising != "none":
            need(t.fundraising.amount, "treasury.fundraising.amount")
            need(t.fundraising.expected_date, "treasury.fundraising.expected_date")

    p = inp.investment
    if need(p, "investment"):
        if need(p.horizon_months, "investment.horizon_months") and not 1 <= p.horizon_months <= 120:
            err("investment.horizon_months", "Horizon must be 1 to 120 months")
        need(p.risk_appetite, "investment.risk_appetite")
        if need(p.max_nav_decline_pct, "investment.max_nav_decline_pct") and not 0 <= p.max_nav_decline_pct <= 25:
            err("investment.max_nav_decline_pct", "Must be between 0 and 25 (percent)")
        need(p.credit_preference, "investment.credit_preference")
        need(p.redemption_need, "investment.redemption_need")
        if need(p.permitted_categories, "investment.permitted_categories"):
            bad = [x for x in p.permitted_categories if x not in policy["categories"]]
            if not p.permitted_categories or bad:
                err("investment.permitted_categories", f"Unknown or empty category list {bad}")

    return (inp if not errors else None), errors
