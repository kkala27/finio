"""Chat agent for one treasury shortlist (local open-source model via Ollama).

The model starts with the client's inputs and the finished shortlist already in context, and may call read-only tools:
look up sections, look up a scheme, see why a scheme was excluded, and run what-if scenarios through the real
engine. It never changes the stored recommendation. Every number in its final answer must appear in the context,
a tool result or the user's own message; otherwise it is asked to rewrite once and, failing that, the answer is
withheld and the raw tool findings are shown instead.
"""
from __future__ import annotations

import copy
import json
import re
from datetime import date
from decimal import Decimal

from .ai import _inr, _pct, build_facts, claims_ok, numbers_ok
from .engine import run

UNAVAILABLE = ("The local AI model isn't reachable, so I can't chat right now. Start it with `brew services start ollama` "
               "and try again. The shortlist is still available.")
MAX_STEPS, MAX_HISTORY, MAX_CHARS = 5, 10, 1200

SYSTEM = (
    "You are the assistant inside a mutual fund distributor's corporate treasury tool. You are not an investment "
    "adviser. You answer questions about ONE draft shortlist that a rules engine already produced.\n"
    "Rules:\n"
    "- Use ONLY numbers that appear in the context or tool results. Copy them exactly (keep ₹ and %, never convert to "
    "lakh/crore, never round, never do your own arithmetic).\n"
    "- Use tools for scheme details, why a scheme was excluded, scoring, disclosures and 'what if' questions. what_if "
    "re-runs the engine and is NOT saved.\n"
    "- Never promise or guarantee returns, capital or liquidity. Never predict markets. Never tell the client to buy, "
    "switch or redeem, and do not add schemes beyond the shortlist. Decisions rest with the client after qualified review.\n"
    "- Say when something was not scored or not available.\n"
    "- Answer briefly in plain English (under 150 words unless asked).")

TOOLS = [
    {"type": "function", "function": {"name": "get_details", "description": "Read one section of the shortlist.",
        "parameters": {"type": "object", "required": ["section"], "properties": {"section": {
            "type": "string", "enum": ["treasury", "ladder", "allocation", "scoring", "disclosures", "alerts"]}}}}},
    {"type": "function", "function": {"name": "get_scheme", "description": "Details for a shortlisted scheme, by part of its name.",
        "parameters": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "why_excluded", "description": "Was a scheme (any, by part of its name) eligible, and if not why.",
        "parameters": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "what_if", "description": "Re-run the engine with changed treasury figures. Only the keys you need.",
        "parameters": {"type": "object", "properties": {
            "extra_cash": {"type": "number", "description": "rupees added to (or, if negative, removed from) cash"},
            "monthly_net_burn": {"type": "number"}, "min_cash_buffer": {"type": "number"},
            "horizon_months": {"type": "number"}}}}},
]


def input_summary(raw: dict) -> list[str]:
    """The client's request in the same ₹ format the model must quote. Company name and PAN are left out."""
    t, p = raw.get("treasury") or {}, raw.get("investment") or {}
    out = [f"Cash balance {_inr(t.get('cash_balance') or 0)}; monthly operating expenditure {_inr(t.get('monthly_opex') or 0)}; "
           f"monthly net burn {_inr(t.get('monthly_net_burn') or 0)}; minimum bank buffer {_inr(t.get('min_cash_buffer') or 0)}"]
    for c in t.get("commitments") if isinstance(t.get("commitments"), list) else []:
        out.append(f"Payment: {c.get('kind')} {c.get('name')} {_inr(c.get('amount') or 0)} due {c.get('due_date')}")
    out.append(f"Investment policy: horizon {p.get('horizon_months')} months, {p.get('risk_appetite')} risk appetite, maximum "
               f"acceptable NAV decline {p.get('max_nav_decline_pct')}%, redemption need {p.get('redemption_need')}")
    return out


def _schemes(r: dict) -> list[dict]:
    return (r.get("allocation") or {}).get("schemes") or []


def context_text(r: dict, raw: dict) -> str:
    lines = ["CLIENT INPUTS:", *input_summary(raw), "", "SHORTLIST SUMMARY (json):", json.dumps(build_facts(r), ensure_ascii=False)]
    if _schemes(r):
        lines += ["", "SHORTLISTED SCHEMES:", *[f"{s['name']} ({s['category_label']}): {_pct(s['weight'])}, {_inr(s['amount'])}" for s in _schemes(r)]]
    return "\n".join(lines)


# ---------------------------------------------------------------- tools
def tool_get_details(r: dict, section: str) -> str:
    t, a = r.get("treasury") or {}, r.get("allocation")
    if section == "treasury" and t:
        return (f"Cash {_inr(t['cash_balance'])}; buffer {_inr(t['min_cash_buffer'])}; payments due soon {_inr(t['committed_near_term'])}; "
                f"available {_inr(t['available_to_invest'])}; net burn {_inr(t['monthly_net_burn'])} a month; runway "
                f"{t['runway_months']} months; unfunded outflows {_inr(t['unfunded_within_horizon'])}")
    if section == "ladder" and t:
        return " ; ".join(f"{b['label']}: {_inr(b['amount'])} -> {b.get('category_label')} (for {', '.join(b['uses'])})" for b in t["buckets"])
    if section == "allocation" and a:
        return " ; ".join(f"{c['label']}: {_pct(c['weight'])} ({_inr(c['amount'])})" for c in a["categories"]) + \
            f" ; mutual funds {_inr(a['total_amount'])} ; bank {_inr(r['bank_amount'])}"
    if section == "scoring" and r.get("scoring"):
        sc = r["scoring"]
        return (f"Weights: {', '.join(f'{k} {_pct(v)}' for k, v in sc['weights'].items())}. Not scored: {', '.join(sc['not_scored'])}. "
                f"Share of weight with data: {_pct(sc['scored_share'])}. Proxies: {json.dumps(sc['proxies'])}. Commission is not part of ranking.")
    if section == "disclosures":
        d = r["disclosures"]
        return " ".join([d["statement"], d["commission_note"], d["conflicts"], *d["risks"], d["documents"]])
    if section == "alerts":
        return " ; ".join((r.get("alerts") or []) + (r.get("messages") or [])) or "None"
    return "Not available for this record."


def _scheme_line(s: dict) -> str:
    return (f"{s['name']} | {s['category_label']} | {_pct(s['weight'])} = {_inr(s['amount'])} | Riskometer {s['riskometer']} | "
            f"expense ratio {s['expense_ratio_pct']}% | trail commission "
            f"{s['commission_trail_pct'] + '%' if s['commission_trail_pct'] else 'not loaded'} | exit load: {s['exit_load']} | "
            f"{s['reason']} | {s['risks']}")


def tool_get_scheme(r: dict, name: str) -> str:
    q = name.lower().strip()
    hits = [s for s in _schemes(r) if q and (q in s["name"].lower() or q in str(s.get("code", "")).lower())]
    if not hits:
        return "No shortlisted scheme matches that name. Shortlisted: " + "; ".join(s["name"] for s in _schemes(r))
    return " ;; ".join(_scheme_line(s) for s in hits[:3])


def tool_why_excluded(r: dict, name: str) -> str:
    q = name.lower().strip()
    hits = [d for d in (r.get("audit") or {}).get("eligibility_log") or [] if q and q in (d.get("name") or "").lower()]
    if not hits:
        return "No scheme in the data matches that name."
    out = [f"{d['name']}: " + ("eligible (considered for ranking)" if d["eligible"] else "NOT eligible, reasons: " + ", ".join(d["reasons"]))
           for d in hits[:5]]
    if len(hits) > 5:
        out.append(f"{len(hits)} schemes matched; first 5 shown")
    return " ; ".join(out)


def tool_what_if(r: dict, raw: dict, snapshot: dict, policy: dict, asof: date, args: dict) -> str:
    changed, said = copy.deepcopy(raw), []
    try:
        if args.get("extra_cash"):
            x = Decimal(str(args["extra_cash"]))
            changed["treasury"]["cash_balance"] = str(Decimal(str(raw["treasury"]["cash_balance"])) + x)
            said.append(f"{'add' if x > 0 else 'remove'} {_inr(abs(x))} cash")
        for key, label in (("monthly_net_burn", "monthly net burn"), ("min_cash_buffer", "bank buffer")):
            if args.get(key) not in (None, ""):
                changed["treasury"][key] = str(Decimal(str(args[key])))
                said.append(f"{label} {_inr(args[key])}")
        if args.get("horizon_months"):
            changed["investment"]["horizon_months"] = int(args["horizon_months"])
            said.append(f"horizon {int(args['horizon_months'])} months")
    except (ArithmeticError, ValueError):
        return "Those values are not numbers."
    if not said:
        return "No valid change given. Allowed: extra_cash, monthly_net_burn, min_cash_buffer, horizon_months."
    res = run(changed, snapshot, policy, asof)
    head = f"Scenario tested (not saved): {', '.join(said)}. Result: {res['status']}."
    if res["status"] != "shortlisted":
        return head + " " + " ".join(res.get("messages", [])[:2])
    return " ; ".join([head, "scenario ladder: " + tool_get_details(res, "ladder"), "scenario mix: " + tool_get_details(res, "allocation"),
                       "current mix for comparison: " + tool_get_details(r, "allocation")])


def run_tool(name: str, args: dict, r, raw, snapshot, policy, asof) -> str:
    try:
        if name == "get_details":
            return tool_get_details(r, str(args.get("section", "")))
        if name == "get_scheme":
            return tool_get_scheme(r, str(args.get("name", "")))
        if name == "why_excluded":
            return tool_why_excluded(r, str(args.get("name", "")))
        if name == "what_if":
            return tool_what_if(r, raw, snapshot, policy, asof, args)
    except Exception as e:  # a tool failure is reported to the model, never raised to the user
        return f"Tool error: {type(e).__name__}"
    return "Unknown tool."


# A what-if may only change what the user actually talked about: small models like to "fill in" other arguments.
_ASKED = {"extra_cash": r"cash|add|extra|more|less|remove|withdraw|receive|raise|invest", "monthly_net_burn": r"burn|spend|expense|outflow",
          "min_cash_buffer": r"buffer|minimum", "horizon_months": r"horizon|\b(\d+|one|two|three|five)[\s-]*(months?|years?)\b"}


def asked_only(args: dict, said: str) -> dict:
    return {k: v for k, v in args.items() if k in _ASKED and re.search(_ASKED[k], said, re.I)}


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
                if name == "what_if":
                    args = asked_only(args, " ".join([*[h["content"] for h in history if h["role"] == "user"], message]))
                out = run_tool(name, args, result, raw, snapshot, policy, asof)
                allowed.append(out)
                findings.append(out)
                steps.append({"tool": name, "args": args, "result": out[:300]})
                msgs.append({"role": "tool", "tool_name": name, "content": out})
            continue
        text = (reply.get("content") or "").strip()
        ok, why = numbers_ok(text, _allowed(allowed)) if text else (False, "empty answer")
        if ok:
            ok, why = claims_ok(text)
        if ok:
            return {"source": "ai", "model": provider.model, "verified_numbers": True, "steps": steps, "reply": text}
        if not retried:
            retried = True
            msgs += [{"role": "assistant", "content": text},
                     {"role": "user", "content": f"Your answer cannot be shown ({why}). Rewrite it using only numbers from the "
                                                 "context or tool results, copied exactly, with no calculations of your own, and "
                                                 "without any promise, guarantee or adviser claim."}]
            continue
        break
    shown = "\n".join("• " + f for f in findings[-3:])
    return {"source": "withheld", "steps": steps,
            "reply": "I couldn't verify my answer, so I'm not showing it. "
                     + ("Here is what the engine reported:\n" + shown if shown else "Try asking in a different way.")}
