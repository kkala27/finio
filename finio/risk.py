"""Risk profile: questionnaire level bounded by capacity and horizon. Never raised to close a gap."""
from __future__ import annotations

from .inputs import PlanInput

LEVEL_NAMES = {1: "Conservative", 2: "Moderately conservative", 3: "Balanced",
               4: "Moderately aggressive", 5: "Aggressive"}


def risk_profile(inp: PlanInput, policy: dict) -> dict:
    s = inp.suitability
    qn = policy["questionnaire"]
    score = sum(s.risk_answers[x["id"]] for x in qn["questions"])
    level = 5
    for i, t in enumerate(qn["level_thresholds"]):
        if score <= t:
            level = i + 1
            break
    caps = policy["risk_caps"]
    applied = {
        "loss_capacity": caps["loss_capacity"][s.loss_capacity],
        "income_stability": caps["income_stability"][s.income_stability],
        "horizon": next((c for h, c in caps["horizon_years"] if s.horizon_years <= h), 5),
        "dependants": caps["dependants_ge_3"] if s.dependants >= 3 else 5,
        "age": next((c for a, c in caps["age"] if s.age >= a), 5),
    }
    effective = min(level, *applied.values())
    binding = [k for k, v in applied.items() if v == effective and v < level]
    return {"questionnaire_version": qn["version"], "score": score, "questionnaire_level": level,
            "caps": applied, "effective_level": effective, "effective_name": LEVEL_NAMES[effective],
            "bounded_by": binding}
