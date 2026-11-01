"""Input models and field-level validation.

Every field is optional at the type level so that "missing" can be told apart from an explicit zero
or an explicit "none". Missing never defaults to zero; it produces a field-specific error.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from .money import ZERO, D

Date = date  # alias: Preserve has a field named `date` that would shadow the type


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Recurring(_M):
    amount: Decimal | None = None
    frequency: Literal["monthly", "quarterly", "yearly"] | None = None
    start_date: date | None = None


class MonthlyNeed(_M):
    amount: Decimal | None = None
    start_date: date | None = None
    duration_months: int | None = None
    inflation_linked: bool | None = None
    other_income: Decimal | None = None


class Goal(_M):
    name: str | None = None
    target_amount: Decimal | None = None
    target_date: date | None = None
    priority: Literal["high", "medium", "low"] | None = None
    amount_basis: Literal["todays_money", "future_money"] | None = None


class Preserve(_M):
    amount: Decimal | None = None
    date: Date | None = None
    amount_basis: Literal["todays_money", "future_money"] | None = None


class Suitability(_M):
    age: int | None = None
    horizon_years: int | None = None
    risk_answers: dict[str, int] | None = None
    loss_capacity: Literal["low", "medium", "high"] | None = None
    income_stability: Literal["low", "medium", "high"] | None = None
    dependants: int | None = None
    liabilities_monthly: Decimal | None = None
    emergency_reserve: Decimal | None = None
    near_term_liquidity: Decimal | None = None


class Holding(_M):
    amfi_code: str | None = None
    scheme_name: str | None = None
    value: Decimal | None = None
    committed_to_goals: Decimal = ZERO
    locked: bool = False


class Exclusions(_M):
    schemes: list[str] = []
    amcs: list[str] = []
    categories: list[str] = []


class PlanInput(_M):
    consent: bool | None = None
    defaults_confirmed: bool | None = None
    currency: str | None = None
    residence: str | None = None
    tax_slab_pct: Decimal | None = None
    lump_sum: Decimal | None = None
    recurring: Recurring | None = None
    monthly_need: MonthlyNeed | None = None
    goals: Literal["none"] | list[Goal] | None = None
    preserve: Literal["none"] | Preserve | None = None
    suitability: Suitability | None = None
    holdings: Literal["none"] | list[Holding] | None = None
    exclusions: Literal["none"] | Exclusions | None = None


def _err(errors: list, field: str, code: str, msg: str) -> None:
    errors.append({"field": field, "code": code, "message": msg})


def _loc(loc: tuple) -> str:
    parts = [str(p) for p in loc if not str(p).startswith(("literal[", "list[", "function-", "Goal", "Preserve",
                                                           "Exclusions", "Holding"))]
    return ".".join(parts)


def validate_input(raw: dict, policy: dict, asof: date) -> tuple[PlanInput | None, list[dict]]:
    errors: list[dict] = []
    try:
        inp = PlanInput.model_validate(raw)
    except ValidationError as e:
        for x in e.errors():
            _err(errors, _loc(x["loc"]), "invalid", x["msg"])
        return None, errors

    def need(val, field, hint=None):
        if val is None:
            _err(errors, field, "missing", "This field is required" + (f" ({hint})" if hint else ""))
            return False
        return True

    if inp.consent is not True:
        _err(errors, "consent", "missing", "Consent to use the supplied information is required")
    if inp.defaults_confirmed is not True:
        _err(errors, "defaults_confirmed", "missing", "Planning defaults must be reviewed and confirmed")
    if need(inp.currency, "currency") and inp.currency != "INR":
        _err(errors, "currency", "invalid", "Only INR is supported in V1")
    need(inp.residence, "residence")
    if inp.tax_slab_pct is not None and not (ZERO <= inp.tax_slab_pct <= 40):
        _err(errors, "tax_slab_pct", "invalid", "Tax slab must be between 0 and 40 (percent)")

    if need(inp.lump_sum, "lump_sum", "enter 0 if none") and inp.lump_sum < 0:
        _err(errors, "lump_sum", "invalid", "Lump sum cannot be negative")

    r = inp.recurring
    if need(r, "recurring"):
        if need(r.amount, "recurring.amount", "enter 0 if none"):
            if r.amount < 0:
                _err(errors, "recurring.amount", "invalid", "Cannot be negative")
            elif r.amount > 0:
                need(r.frequency, "recurring.frequency")
                need(r.start_date, "recurring.start_date")

    n = inp.monthly_need
    if need(n, "monthly_need"):
        if need(n.amount, "monthly_need.amount", "enter 0 if none"):
            if n.amount < 0:
                _err(errors, "monthly_need.amount", "invalid", "Cannot be negative")
            elif n.amount > 0:
                need(n.start_date, "monthly_need.start_date")
                if need(n.duration_months, "monthly_need.duration_months") and n.duration_months <= 0:
                    _err(errors, "monthly_need.duration_months", "invalid", "Must be positive")
                need(n.inflation_linked, "monthly_need.inflation_linked")
                if need(n.other_income, "monthly_need.other_income") and n.other_income < 0:
                    _err(errors, "monthly_need.other_income", "invalid", "Cannot be negative")

    if need(inp.goals, "goals", "use 'none' if there are no goals") and inp.goals != "none":
        for i, g in enumerate(inp.goals):
            p = f"goals.{i}"
            need(g.name, f"{p}.name")
            if need(g.target_amount, f"{p}.target_amount") and g.target_amount <= 0:
                _err(errors, f"{p}.target_amount", "invalid", "Must be positive")
            if need(g.target_date, f"{p}.target_date") and g.target_date < asof.replace(day=1):
                _err(errors, f"{p}.target_date", "invalid", "Target date is in the past")
            need(g.priority, f"{p}.priority")
            need(g.amount_basis, f"{p}.amount_basis")

    if need(inp.preserve, "preserve", "use 'none' if no minimum capital must be preserved") \
            and inp.preserve != "none":
        pr = inp.preserve
        if need(pr.amount, "preserve.amount") and pr.amount <= 0:
            _err(errors, "preserve.amount", "invalid", "Must be positive")
        if need(pr.date, "preserve.date") and pr.date < asof.replace(day=1):
            _err(errors, "preserve.date", "invalid", "Date is in the past")
        need(pr.amount_basis, "preserve.amount_basis")

    s = inp.suitability
    if need(s, "suitability"):
        if need(s.age, "suitability.age") and not 18 <= s.age <= 100:
            _err(errors, "suitability.age", "invalid", "Age must be 18-100")
        if need(s.horizon_years, "suitability.horizon_years") and not 1 <= s.horizon_years <= 60:
            _err(errors, "suitability.horizon_years", "invalid", "Horizon must be 1-60 years")
        if need(s.risk_answers, "suitability.risk_answers"):
            for qn in policy["questionnaire"]["questions"]:
                v = s.risk_answers.get(qn["id"])
                if v is None:
                    _err(errors, f"suitability.risk_answers.{qn['id']}", "missing", f"Answer required: {qn['text']}")
                elif not 1 <= v <= 5:
                    _err(errors, f"suitability.risk_answers.{qn['id']}", "invalid", "Answer must be 1-5")
        need(s.loss_capacity, "suitability.loss_capacity")
        need(s.income_stability, "suitability.income_stability")
        if need(s.dependants, "suitability.dependants") and s.dependants < 0:
            _err(errors, "suitability.dependants", "invalid", "Cannot be negative")
        for f in ("liabilities_monthly", "emergency_reserve", "near_term_liquidity"):
            v = getattr(s, f)
            if need(v, f"suitability.{f}") and v < 0:
                _err(errors, f"suitability.{f}", "invalid", "Cannot be negative")

    if need(inp.holdings, "holdings", "use 'none' if there are no existing investments") \
            and inp.holdings != "none":
        for i, h in enumerate(inp.holdings):
            p = f"holdings.{i}"
            need(h.amfi_code, f"{p}.amfi_code")
            if need(h.value, f"{p}.value") and h.value <= 0:
                _err(errors, f"{p}.value", "invalid", "Must be positive")
            elif h.value is not None and h.committed_to_goals > h.value:
                _err(errors, f"{p}.committed_to_goals", "invalid", "Committed amount exceeds holding value")

    need(inp.exclusions, "exclusions", "use 'none' if nothing is excluded")

    return (inp if not errors else None), errors


def zero_if_none_exclusions(inp: PlanInput) -> Exclusions:
    return Exclusions() if inp.exclusions in (None, "none") else inp.exclusions


def holdings_list(inp: PlanInput) -> list[Holding]:
    return [] if inp.holdings in (None, "none") else inp.holdings


def goals_list(inp: PlanInput) -> list[Goal]:
    return [] if inp.goals in (None, "none") else inp.goals


def preserve_obj(inp: PlanInput) -> Preserve | None:
    return None if inp.preserve in (None, "none") else inp.preserve


__all__ = ["PlanInput", "validate_input", "D"]
