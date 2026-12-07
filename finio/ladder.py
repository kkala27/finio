"""Treasury arithmetic: exclude committed cash, then match the rest to the horizon in which it will be needed."""
from __future__ import annotations

from datetime import date, timedelta

from .inputs import PlanInput
from .money import ZERO, D, q


def bucket_for(policy: dict, days: int) -> str:
    return next(b["key"] for b in policy["ladder"] if b["max_days"] is None or days <= b["max_days"])


def build(inp: PlanInput, policy: dict, asof: date) -> dict:
    t, horizon = inp.treasury, inp.investment.horizon_months
    commitments = [] if t.commitments == "none" else sorted(t.commitments, key=lambda c: (c.due_date, c.name))
    near_limit = asof + timedelta(days=policy["committed_exclude_days"])
    committed = sum((c.amount for c in commitments if c.due_date <= near_limit), ZERO)
    later = [c for c in commitments if c.due_date > near_limit]
    cash, buffer, burn = t.cash_balance, t.min_cash_buffer, t.monthly_net_burn
    available = q(cash - buffer - committed)
    horizon_days = 10_000 if horizon > 36 else round(horizon * 365 / 12)

    demands: list[tuple[int, object, str]] = [((c.due_date - asof).days, c.amount, f"{c.kind}: {c.name}") for c in later]
    if burn > 0:
        week = q(burn * 7 / 30)
        demands += [(7, week, "net burn, first week"), (30, q(burn - week), "net burn, rest of month 1")]
        for m in range(2, min(horizon, 36) + 1):
            demands.append((round(m * 365 / 12), q(burn), f"net burn, month {m}"))
    demands.sort(key=lambda d: (d[0], d[2]))

    amounts = {b["key"]: ZERO for b in policy["ladder"]}
    reasons: dict[str, list[str]] = {b["key"]: [] for b in policy["ladder"]}
    left, unfunded = max(available, ZERO), ZERO
    for days, amount, why in demands:
        take = min(left, amount)
        unfunded += amount - take
        left -= take
        if take > 0:
            k = bucket_for(policy, min(days, horizon_days))
            amounts[k] += take
            reasons[k].append(why)
    if left > 0:                                    # surplus: no scheduled use inside the horizon
        k = bucket_for(policy, horizon_days)
        amounts[k] += left
        reasons[k].append("surplus with no scheduled use")

    runway = (cash / burn).quantize(D("0.1")) if burn > 0 else None
    return {"cash_balance": cash, "monthly_opex": t.monthly_opex, "monthly_net_burn": burn, "min_cash_buffer": buffer,
            "committed_near_term": committed, "available_to_invest": max(available, ZERO),
            "shortfall_today": max(-available, ZERO), "runway_months": runway, "unfunded_within_horizon": q(unfunded),
            "buckets": [{"key": b["key"], "label": b["label"], "amount": q(amounts[b["key"]]),
                         "uses": _summarise(reasons[b["key"]])} for b in policy["ladder"] if amounts[b["key"]] > 0]}


def _summarise(uses: list[str]) -> list[str]:
    burn = [u for u in uses if u.startswith("net burn")]
    rest = [u for u in uses if not u.startswith("net burn")]
    if len(burn) > 2:
        burn = [f"{burn[0]} to {burn[-1].replace('net burn, ', '')}"]
    return burn + rest
