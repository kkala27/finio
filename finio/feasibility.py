"""Scenario feasibility and the funding-gap solver."""
from __future__ import annotations

from datetime import date
from decimal import ROUND_CEILING, Decimal

from .cashflow import Events, build_events, run_ledger
from .inputs import PlanInput
from .money import ONE, ZERO, D, q

SCENARIOS = ("base", "adverse")


def net_bucket_return(policy: dict, scen: str, bucket: str, er: Decimal, slab: Decimal) -> Decimal:
    gross = D(policy["scenarios"][scen]["returns"][bucket])
    rate = D(policy["tax"]["equity_rate"]) if policy["bucket_tax_class"][bucket] == "equity" else slab
    return gross * (1 - rate) - er


def blended_net(policy: dict, scen: str, weights: dict[str, Decimal], er: dict[str, Decimal],
                slab: Decimal) -> Decimal:
    return sum((w * net_bucket_return(policy, scen, b, er[b], slab) for b, w in weights.items()), ZERO)


def evaluate(inp: PlanInput, asof: date, policy: dict, opening: Decimal, net_by_scen: dict[str, Decimal],
             extra_monthly=ZERO, need_scale=ONE) -> dict:
    out = {}
    for sc in SCENARIOS:
        ev = build_events(inp, asof, policy["scenarios"][sc]["inflation"], extra_monthly, need_scale)
        res = run_ledger(ev, opening, net_by_scen[sc], asof)
        res["inflation"] = D(policy["scenarios"][sc]["inflation"])
        res["net_return"] = net_by_scen[sc]
        res["events"] = ev
        out[sc] = res
    return out


def is_ok(res: dict, policy: dict) -> bool:
    if policy["feasibility"]["adverse_required"]:
        return res["base"]["feasible"] and res["adverse"]["feasible"]
    return res["base"]["feasible"]


def _ceil_rupee(x: Decimal) -> Decimal:
    return x.to_integral_value(rounding=ROUND_CEILING)


def solve_gap(inp: PlanInput, asof: date, policy: dict, opening: Decimal, net: dict[str, Decimal]) -> dict:
    """Deterministic bisection for the smallest change that closes the gap, risk held constant."""
    def ok(**kw):
        return is_ok(evaluate(inp, asof, policy, kw.get("opening", opening), net,
                              kw.get("extra", ZERO), kw.get("scale", ONE)), policy)

    suggestions = {}

    hi, lo = D(1000), ZERO
    while not ok(extra=hi) and hi < D(10) ** 9:
        lo, hi = hi, hi * 2
    if ok(extra=hi):
        for _ in range(45):
            mid = (lo + hi) / 2
            lo, hi = (lo, mid) if ok(extra=mid) else (mid, hi)
        suggestions["extra_monthly_contribution"] = _ceil_rupee(hi)

    hi, lo = D(1000), ZERO
    while not ok(opening=opening + hi) and hi < D(10) ** 11:
        lo, hi = hi, hi * 2
    if ok(opening=opening + hi):
        for _ in range(45):
            mid = (lo + hi) / 2
            lo, hi = (lo, mid) if ok(opening=opening + mid) else (mid, hi)
        suggestions["extra_lump_sum_today"] = _ceil_rupee(hi)

    if inp.monthly_need.amount > 0 and ok(scale=ZERO):
        lo, hi = ZERO, ONE
        for _ in range(40):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if ok(scale=mid) else (lo, mid)
        suggestions["max_sustainable_monthly_need_pct_of_requested"] = (lo * 100).quantize(D("0.1"))
        suggestions["max_sustainable_monthly_need_today"] = q(inp.monthly_need.amount * lo)
    elif inp.monthly_need.amount > 0:
        suggestions["note_spending"] = ("Goals/preservation are unfunded even with zero monthly spending; "
                                        "spending cuts alone cannot close the gap.")
    suggestions["timing"] = ("Moving goal dates later or lowering goal amounts reduces the gap; V1 reports "
                             "contribution, lump-sum and spending changes quantitatively.")
    return suggestions
