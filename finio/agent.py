"""Chat agent for one recommendation (local open-source model via Ollama).

The model starts with the user's inputs and the finished plan already in context, and may call read-only tools:
look up plan sections, look up a scheme, see why a scheme was excluded, and run what-if scenarios through the real
engine. It never changes the stored recommendation. Every number in its final answer must appear in the context,
a tool result or the user's own message; otherwise it is asked to rewrite once and, failing that, the answer is
withheld and the raw tool findings are shown instead.
"""
from __future__ import annotations

import json
from datetime import date

from . import ai
from .ai import _inr, _pct, apply_changes, build_facts, numbers_ok
from .engine import run
from .money import jsonable

UNAVAILABLE = ("The local AI model isn't reachable, so I can't chat right now. Start it with `brew services start ollama` "
               "and try again. The summary above still shows your plan.")
MAX_STEPS, MAX_HISTORY, MAX_CHARS = 5, 10, 1200

SYSTEM = (
    "You are the assistant inside a mutual-fund planning tool. You answer the investor's questions about ONE plan that "
    "the tool's rules engine already produced. The investor's inputs and the plan are in the context below.\n"
    "Rules:\n"
    "- Use ONLY numbers that appear in the context or in tool results. Copy them exactly as written (keep ₹ and %, "
    "never convert to lakh/crore, never round, never do your own arithmetic). If a number is not available, say so or "
    "call a tool.\n"
    "- Use tools for anything not in the context: scheme details, why a fund was excluded, and 'what if' questions "
    "(what_if re-runs the real engine; its results are illustrative and are NOT saved).\n"
    "- For 'why' questions about the fund mix, a fund, or the risk level, call get_plan_details or get_scheme first and "
    "base the answer on what it returns. When comparing a what-if with the current plan, say a figure changed only if "
    "the two figures differ; never say a change 'increases' something you have not compared. what_if results already "
    "contain the before/after differences: quote them, do not subtract numbers yourself.\n"
    "- Explain the plan; do not create a different one. To adopt a what-if, tell the investor to change the form and "
    "run again.\n"
    "- Do not predict markets, promise returns, or give advice beyond this plan. Say figures are estimates. Policy "
    "values are drafts if the context says so.\n"
    "- Answer in plain English, briefly (under 150 words unless asked for detail). Ask a short question back if the "
    "request is ambiguous.")

TOOLS = [
    {"type": "function", "function": {
        "name": "get_plan_details",
        "description": "Read one section of the recommendation.",
        "parameters": {"type": "object", "required": ["section"], "properties": {"section": {
            "type": "string", "enum": ["risk_profile", "feasibility", "allocation", "schedules", "liquidity_and_costs",
                                        "assumptions", "review_triggers", "notes"]}}}}},
    {"type": "function", "function": {
        "name": "get_scheme",
        "description": "Details and rationale for a recommended scheme, found by part of its name.",
        "parameters": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "why_excluded",
        "description": "Look up a scheme (any scheme, by part of its name) in the eligibility log: was it eligible, and "
                       "if not, why.",
        "parameters": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "what_if",
        "description": "Re-run the engine with changes and compare. Only the keys you need.",
        "parameters": {"type": "object", "properties": {
            "extra_monthly_contribution": {"type": "number", "description": "rupees more per month"},
            "extra_lump_sum": {"type": "number", "description": "rupees more now"},
            "reduce_monthly_need_pct": {"type": "number", "description": "0-60"},
            "delay_goal_months": {"type": "number", "description": "0-60, all goals"},
            "reduce_goal_pct": {"type": "number", "description": "0-50, all goals"}}}}},
]

CHANGE_TEXT = {"extra_monthly_contribution": lambda v: f"save {_inr(v)} more each month",
               "extra_lump_sum": lambda v: f"add {_inr(v)} to the starting amount",
               "reduce_monthly_need_pct": lambda v: f"cut the monthly cash requirement by {v:g}%",
               "delay_goal_months": lambda v: f"move goal dates {v:g} months later",
               "reduce_goal_pct": lambda v: f"reduce goal amounts by {v:g}%"}


def input_summary(raw: dict) -> list[str]:
    """The investor's request in the same ₹/% format the model must quote."""
    def amt(x):
        try:
            return _inr(x)
        except Exception:
            return str(x)
    out = [f"Lump sum today: {amt(raw.get('lump_sum') or 0)}"]
    rec = raw.get("recurring") or {}
    if rec and float(rec.get("amount") or 0) > 0:
        out.append(f"Recurring contribution: {amt(rec['amount'])} {rec.get('frequency')} from {rec.get('start_date')}")
    mn = raw.get("monthly_need") or {}
    if mn and float(mn.get("amount") or 0) > 0:
        out.append(f"Monthly cash need (today's money): {amt(mn['amount'])} from {mn.get('start_date')} for "
                   f"{mn.get('duration_months')} months; other income {amt(mn.get('other_income') or 0)}; "
                   f"inflation linked: {mn.get('inflation_linked')}")
    for g in raw.get("goals") or []:
        if isinstance(g, dict):
            out.append(f"Goal: {g.get('name')} {amt(g.get('target_amount'))} on {g.get('target_date')} "
                       f"({g.get('priority')} priority, {g.get('amount_basis')})")
    s = raw.get("suitability") or {}
    if s:
        out.append(f"Age {s.get('age')}, horizon {s.get('horizon_years')} years, loss capacity {s.get('loss_capacity')}, "
                   f"income stability {s.get('income_stability')}, dependants {s.get('dependants')}, monthly liabilities "
                   f"{amt(s.get('liabilities_monthly') or 0)}, emergency reserve {amt(s.get('emergency_reserve') or 0)}")
    if isinstance(raw.get("holdings"), list) and raw["holdings"]:
        out.append(f"Existing holdings: {len(raw['holdings'])} fund(s)")
    if isinstance(raw.get("exclusions"), (list, dict)) and raw["exclusions"]:
        out.append(f"Exclusions: {json.dumps(raw['exclusions'], ensure_ascii=False)}")
    return out


def _schemes(r: dict) -> list[dict]:
    return (r.get("allocation") or {}).get("schemes") or []


def context_text(r: dict, raw: dict) -> str:
    facts = build_facts(r)
    lines = ["INVESTOR INPUTS:", *input_summary(raw), "", "PLAN SUMMARY (json):",
             json.dumps(facts, ensure_ascii=False)]
    if _schemes(r):
        lines += ["", "RECOMMENDED SCHEMES:", *[f"{s['name']} ({s['label'] if 'label' in s else s['bucket']}): "
                                                 f"{_pct(s['weight'])}, {_inr(s['amount'])}" for s in _schemes(r)]]
    return "\n".join(lines)


# ---------------------------------------------------------------- tools
def _scheme_line(s: dict) -> str:
    return (f"{s['name']} | AMC {s['amc']} | {_pct(s['weight'])} = {_inr(s['amount'])} | expense ratio "
            f"{s['expense_ratio_pct']}% | exit load: {s['exit_load']} | purpose: {s['purpose']} | why: {s['rationale']}")


def tool_get_plan_details(r: dict, section: str) -> str:
    if section == "risk_profile":
        k = (r.get("profile") or {}).get("risk")
        if not k:
            return "No risk profile (plan stopped earlier)."
        return (f"Effective risk: {k['effective_name']} (level {k['effective_level']} of 5). Questionnaire level "
                f"{k['questionnaire_level']}, score {k['score']}. Limited by: {', '.join(k['bounded_by']) or 'nothing'}.")
    if section == "feasibility":
        fe = r.get("feasibility")
        if not fe:
            return "No feasibility result."
        parts = [f"{sc}: {'feasible' if fe[sc]['feasible'] else 'has a funding gap'}, inflation {_pct(fe[sc]['inflation'])}, "
                 f"net return {_pct(fe[sc]['net_return'])} a year, total shortfall {_inr(fe[sc]['total_shortfall'])}, "
                 f"ending capital {_inr(fe[sc]['ending_capital'])}" for sc in ("base", "adverse")]
        for sc in ("base", "adverse"):
            for x in fe[sc]["shortfalls"][:3]:
                parts.append(f"{sc} shortfall: {x['name']} on {x['date']} short by {_inr(x['shortfall'])}")
        return " ; ".join(parts)
    if section == "allocation":
        a = r.get("allocation")
        if not a:
            return "No allocation (plan not feasible)."
        return " ; ".join(f"{c['label']}: {_pct(c['weight'])} ({_inr(c['amount'])})" for c in a["categories"]) + \
            f" ; total {_inr(a['total_amount'])}"
    if section == "schedules":
        sc = r.get("schedules") or {}
        c = sc.get("contribution")
        parts = [f"Contribution {_inr(c['amount'])} {c['frequency']} from {c['start_date']}" if c else "No recurring contribution"]
        sw = sc.get("withdrawal_swp_first_12_months") or []
        parts += [f"Withdrawal {w['date']}: {_inr(w['amount'])}" for w in sw[:12]]
        return " ; ".join(parts)
    if section == "liquidity_and_costs":
        if not r.get("liquidity"):
            return "Not available."
        L, c = r["liquidity"], r["costs"]
        return (f"Reserve held {_inr(L['reserve_held'])}, required {_inr(L['reserve_required'])} to cover "
                f"{L['covers_outflows_months']} months of outflows. {L['replenishment_rule']} ; weighted expense ratio "
                f"{c['weighted_expense_ratio_pct']}%, about {_inr(c['estimated_annual_expense'])} a year. {c['exit_load_note']}")
    if section == "assumptions":
        return json.dumps(jsonable({"assumptions": r.get("assumptions"), "data": r.get("data")}), ensure_ascii=False)[:2500]
    if section == "review_triggers":
        return " ; ".join(r.get("review_triggers") or ["None"])
    if section == "notes":
        return " ; ".join(r.get("messages") or ["None"])
    return "Unknown section."


def tool_get_scheme(r: dict, name: str) -> str:
    q = name.lower().strip()
    hits = [s for s in _schemes(r) if q and (q in s["name"].lower() or q in str(s.get("code", "")).lower())]
    if not hits:
        return "No recommended scheme matches that name. Recommended: " + "; ".join(s["name"] for s in _schemes(r))
    return " ;; ".join(_scheme_line(s) for s in hits[:3])


def tool_why_excluded(r: dict, name: str) -> str:
    q = name.lower().strip()
    log = (r.get("audit") or {}).get("eligibility_log") or []
    hits = [d for d in log if q and q in (d.get("name") or "").lower()]
    if not hits:
        return "No scheme in the data matches that name."
    out = []
    for d in hits[:5]:
        out.append(f"{d['name']}: " + ("eligible (considered for ranking)" if d["eligible"]
                                        else "NOT eligible, reasons: " + ", ".join(d["reasons"])))
    if len(hits) > 5:
        out.append(f"{len(hits)} schemes matched; first 5 shown")
    return " ; ".join(out)


def tool_what_if(r: dict, raw: dict, snapshot: dict, policy: dict, asof: date, args: dict) -> str:
    ch = ai._clean({k: args.get(k) for k in ai.BOUNDS if args.get(k) not in (None, "")}, {})
    if not ch:
        return "No valid change given. Allowed: extra_monthly_contribution, extra_lump_sum, reduce_monthly_need_pct (0-60), " \
               "delay_goal_months (0-60), reduce_goal_pct (0-50)."
    res = run(apply_changes(raw, ch, asof), snapshot, policy, asof)
    desc = ", ".join(CHANGE_TEXT[k](v) for k, v in ch.items())
    head = f"Scenario tested (not saved): {desc}. Result status: {res['status']}."
    if res["status"] == "invalid_input":
        return head + " The engine rejected the changed inputs."
    parts = [head]
    fe = res.get("feasibility")
    if fe:
        for sc in ("base", "adverse"):
            parts.append(f"{sc}: {'feasible' if fe[sc]['feasible'] else 'has a funding gap'}, shortfall "
                         f"{_inr(fe[sc]['total_shortfall'])}, ending capital {_inr(fe[sc]['ending_capital'])}")
    if res.get("allocation"):
        parts.append("allocation: " + ", ".join(f"{c['label']} {_pct(c['weight'])}" for c in res["allocation"]["categories"]))
    k = (res.get("profile") or {}).get("risk")
    if k:
        parts.append(f"risk level {k['effective_level']} of 5")
    old = r.get("feasibility")
    if fe and old:
        from .money import D
        for sc in ("base", "adverse"):
            d = D(str(fe[sc]["ending_capital"])) - D(str(old[sc]["ending_capital"]))
            s = D(str(old[sc]["total_shortfall"])) - D(str(fe[sc]["total_shortfall"]))
            parts.append(f"{sc} vs current plan: ending capital {'up' if d >= 0 else 'down'} by {_inr(abs(d))}"
                         + (f", shortfall reduced by {_inr(s)}" if s > 0 else ""))
    parts.append("Current plan for comparison: " + tool_get_plan_details(r, "feasibility")[:600])
    return " ; ".join(parts)


def run_tool(name: str, args: dict, r, raw, snapshot, policy, asof) -> str:
    try:
        if name == "get_plan_details":
            return tool_get_plan_details(r, str(args.get("section", "")))
        if name == "get_scheme":
            return tool_get_scheme(r, str(args.get("name", "")))
        if name == "why_excluded":
            return tool_why_excluded(r, str(args.get("name", "")))
        if name == "what_if":
            return tool_what_if(r, raw, snapshot, policy, asof, args)
    except Exception as e:  # a tool failure is reported to the model, never raised to the user
        return f"Tool error: {type(e).__name__}"
    return "Unknown tool."


# ---------------------------------------------------------------- the loop
def _args(call: dict) -> dict:
    a = (call.get("function") or {}).get("arguments") or {}
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except Exception:
            a = {}
    return a if isinstance(a, dict) else {}


def _allowed(parts: list[str]) -> dict:
    return {"t": " ; ".join(p.replace("\n", " ; ") for p in parts)}


def chat(result: dict, raw: dict, snapshot: dict, policy: dict, asof: date, history: list[dict], message: str,
         provider) -> dict:
    if provider is None:
        return {"source": "unavailable", "steps": [], "reply": UNAVAILABLE}
    ctx = context_text(result, raw)
    allowed = [ctx, message, *[h["content"] for h in history]]
    msgs = [{"role": "system", "content": SYSTEM + "\n\n" + ctx}, *history, {"role": "user", "content": message}]
    steps, findings, retried = [], [], False
    for _ in range(MAX_STEPS + 2):
        reply = provider.chat(msgs, TOOLS) if provider else None
        if reply is None:
            return {"source": "unavailable", "steps": steps, "reply": UNAVAILABLE}
        calls = reply.get("tool_calls") or []
        if calls and len(steps) < MAX_STEPS:
            msgs.append({"role": "assistant", "content": reply.get("content") or "", "tool_calls": calls})
            for c in calls:
                name, args = (c.get("function") or {}).get("name", ""), _args(c)
                out = run_tool(name, args, result, raw, snapshot, policy, asof)
                allowed.append(out)
                findings.append(out)
                steps.append({"tool": name, "args": args, "result": out[:300]})
                msgs.append({"role": "tool", "tool_name": name, "content": out})
            continue
        text = (reply.get("content") or "").strip()
        ok, why = numbers_ok(text, _allowed(allowed)) if text else (False, "empty answer")
        if ok:
            return {"source": "ai", "model": provider.model, "verified_numbers": True, "steps": steps, "reply": text}
        if not retried:
            retried = True
            msgs += [{"role": "assistant", "content": text},
                     {"role": "user", "content": f"Your answer contained a figure that is not in the data ({why}). "
                                                 "Rewrite it using only numbers from the context or tool results, "
                                                 "copied exactly, with no calculations of your own."}]
            continue
        break
    shown = "\n".join("• " + f for f in findings[-3:])
    return {"source": "withheld", "steps": steps,
            "reply": "I couldn't verify the figures in my answer, so I'm not showing it. "
                     + ("Here is what the engine reported:\n" + shown if shown else "Try asking in a different way.")}
