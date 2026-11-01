"""Monthly cash-flow timeline and ledger.

Month 0 is the calendar month of `asof`. Within a month, in order:
  opening + contribution - net withdrawal - goal payments = pre-growth balance; growth; closing.
Payments are capped at the available balance (no negative balances); the uncovered part is recorded
as an explicit shortfall. A capital-preservation floor is checked against the month's closing balance.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from .inputs import PlanInput, goals_list, preserve_obj
from .money import ONE, ZERO, D, escalate, month_date, month_index, monthly_rate, q

PRIORITY = {"high": 0, "medium": 1, "low": 2}
STEP = {"monthly": 1, "quarterly": 3, "yearly": 12}


@dataclass
class Events:
    n: int
    contrib: dict[int, Decimal] = field(default_factory=dict)
    withdraw: dict[int, Decimal] = field(default_factory=dict)
    goals: dict[int, list[dict]] = field(default_factory=dict)
    preserve: dict | None = None


def build_events(inp: PlanInput, asof: date, inflation, extra_monthly=ZERO, need_scale=ONE) -> Events:
    infl = D(str(inflation))
    s = inp.suitability
    n = s.horizon_years * 12
    goals = goals_list(inp)
    pres = preserve_obj(inp)

    g_months = [max(0, month_index(asof, g.target_date)) for g in goals]
    n = max([n, *g_months])
    if pres:
        n = max(n, max(0, month_index(asof, pres.date)))

    need = inp.monthly_need
    w_range: range = range(0)
    if need.amount > 0:
        start_raw = month_index(asof, need.start_date)
        w_range = range(max(0, start_raw), start_raw + need.duration_months)
        n = max(n, w_range.stop)

    ev = Events(n=n)

    r = inp.recurring
    if r.amount > 0:
        m0 = max(0, month_index(asof, r.start_date))
        for m in range(m0, n, STEP[r.frequency]):
            ev.contrib[m] = ev.contrib.get(m, ZERO) + q(r.amount)
    if extra_monthly > 0:
        for m in range(0, n):
            ev.contrib[m] = ev.contrib.get(m, ZERO) + q(extra_monthly)

    for m in w_range:
        gross = escalate(need.amount, infl, m) if need.inflation_linked else q(need.amount)
        net = max(ZERO, gross - need.other_income)
        ev.withdraw[m] = q(net * need_scale)

    for g, m in zip(goals, g_months):
        today_money = g.amount_basis == "todays_money"
        due = escalate(g.target_amount, infl, m) if today_money else q(g.target_amount)   # escalated at most once
        ev.goals.setdefault(m, []).append(
            {"name": g.name, "due": due, "priority": g.priority, "month": m,
             "basis": g.amount_basis, "escalated": today_money})
    for lst in ev.goals.values():
        lst.sort(key=lambda x: (PRIORITY[x["priority"]], x["name"]))

    if pres:
        m = max(0, month_index(asof, pres.date))
        floor = escalate(pres.amount, infl, m) if pres.amount_basis == "todays_money" else q(pres.amount)
        ev.preserve = {"month": m, "floor": floor, "basis": pres.amount_basis,
                       "escalated": pres.amount_basis == "todays_money"}
    return ev


def run_ledger(ev: Events, opening: Decimal, net_annual, asof: date) -> dict:
    rate = monthly_rate(net_annual)
    bal = q(opening)
    rows, shortfalls = [], []
    min_bal = bal
    for m in range(ev.n + 1):
        op = bal
        contrib = ev.contrib.get(m, ZERO)
        bal += contrib
        due_w = ev.withdraw.get(m, ZERO)
        paid_w = min(bal, due_w)
        bal -= paid_w
        if due_w > paid_w:
            shortfalls.append({"month": m, "date": month_date(asof, m), "kind": "withdrawal",
                               "name": "monthly cash requirement", "due": due_w, "paid": paid_w,
                               "shortfall": due_w - paid_w})
        goal_paid = ZERO
        for g in ev.goals.get(m, []):
            paid = min(bal, g["due"])
            bal -= paid
            goal_paid += paid
            if g["due"] > paid:
                shortfalls.append({"month": m, "date": month_date(asof, m), "kind": "goal", "name": g["name"],
                                   "due": g["due"], "paid": paid, "shortfall": g["due"] - paid})
        growth = q(bal * rate)
        bal = q(bal + growth)
        if ev.preserve and ev.preserve["month"] == m and bal < ev.preserve["floor"]:
            shortfalls.append({"month": m, "date": month_date(asof, m), "kind": "preservation",
                               "name": "capital preservation floor", "due": ev.preserve["floor"], "paid": bal,
                               "shortfall": ev.preserve["floor"] - bal})
        min_bal = min(min_bal, bal)
        rows.append({"month": m, "date": month_date(asof, m), "opening": op, "contribution": contrib,
                     "withdrawal": paid_w, "goal_payments": goal_paid, "growth": growth, "closing": bal})
    total = sum((s["shortfall"] for s in shortfalls), ZERO)
    return {"rows": rows, "shortfalls": shortfalls, "total_shortfall": total, "ending_capital": bal,
            "min_balance": min_bal, "feasible": total == 0,
            "first_shortfall": shortfalls[0] if shortfalls else None}
