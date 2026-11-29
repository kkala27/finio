"""Optional AI layer (local open-source model via Ollama). It never changes the engine's numbers.

1. explain(): turns a finished result into plain language. Every number in the text must appear in the
   facts we supplied; otherwise the text is rejected and a deterministic template is used.
2. suggest_options(): the model proposes combinations of changes to close a funding gap, but each proposal is
   re-run through the full engine and only verified-feasible ones are returned. With no model, the engine's own
   single-lever solutions are returned (also verified).
Only numbers and category names are sent to the model: no names, no personal identifiers.
"""
from __future__ import annotations

import copy
import json
import re
from datetime import date
from decimal import ROUND_CEILING, Decimal

import httpx

from . import config
from .engine import run
from .money import D, jsonable

DEFAULT_URL, DEFAULT_MODEL = "http://localhost:11434", "qwen2.5:7b-instruct"


class OllamaProvider:
    def __init__(self, base_url: str | None = None, model: str | None = None, timeout: float = 180):
        self.base = (base_url or config.get("AI_BASE_URL") or DEFAULT_URL).rstrip("/")
        self.model = model or config.get("AI_MODEL") or DEFAULT_MODEL
        self.timeout = timeout

    def chat_json(self, system: str, user: str) -> dict | None:
        """Returns parsed JSON, or None when AI is disabled/unreachable/returns junk."""
        if (config.get("AI_ENABLED") or "true").lower() == "false":
            return None
        try:
            r = httpx.post(f"{self.base}/api/chat", timeout=self.timeout, json={
                "model": self.model, "stream": False, "format": "json",
                "options": {"temperature": 0, "seed": 7},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
            r.raise_for_status()
            return json.loads(r.json()["message"]["content"])
        except Exception:
            return None


    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict | None:
        """One chat turn that may return tool calls. Returns the message dict, or None when unavailable."""
        if (config.get("AI_ENABLED") or "true").lower() == "false":
            return None
        try:
            body = {"model": self.model, "stream": False, "options": {"temperature": 0, "seed": 7}, "messages": messages}
            if tools:
                body["tools"] = tools
            r = httpx.post(f"{self.base}/api/chat", timeout=self.timeout, json=body)
            r.raise_for_status()
            return r.json()["message"]
        except Exception:
            return None


# ---------------------------------------------------------------- facts
def _inr(x) -> str:
    n = int(Decimal(str(x)).quantize(Decimal("1")))
    s = str(abs(n))
    if len(s) > 3:                                   # Indian digit grouping
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:]); head = head[:-2]
        s = ",".join(([head] if head else []) + parts + [tail])
    return ("-" if n < 0 else "") + "₹" + s


def _pct(x) -> str:
    return f"{float(x) * 100:.1f}%"


def build_facts(r: dict) -> dict:
    f: dict = {"status": r["status"], "data_date": r["data"]["snapshot_asof"], "policy_status": r["policy"]["status"],
               "notes": [m for m in r.get("messages", [])]}
    if r.get("profile"):
        p = r["profile"]
        f["investable_capital"] = _inr(p["capital"]["investable_capital"])
        f["goals"] = [{"name": g["name"], "target_amount": _inr(g["target_amount"]), "target_date": g["target_date"]}
                      for g in p.get("goals", [])]
        if p.get("risk"):
            f["risk_profile"] = p["risk"]["effective_name"]
            f["risk_level"] = f"level {p['risk']['effective_level']} of 5"
            f["limited_by"] = p["risk"]["bounded_by"]
    if r.get("feasibility"):
        fe = r["feasibility"]
        f["scenarios"] = {sc: {"result": "feasible" if fe[sc]["feasible"] else "has a funding gap",
                               "ending_capital": _inr(fe[sc]["ending_capital"]),
                               "total_shortfall": _inr(fe[sc]["total_shortfall"]),
                               "inflation": _pct(fe[sc]["inflation"]), "net_return_per_year": _pct(fe[sc]["net_return"])}
                          for sc in ("base", "adverse")}
        short = fe["base"]["shortfalls"] or fe["adverse"]["shortfalls"]
        if short:
            f["first_shortfall"] = {"what": short[0]["name"], "date": short[0]["date"], "amount": _inr(short[0]["shortfall"])}
    if r.get("allocation"):
        a = r["allocation"]
        f["categories"] = [{"name": c["label"], "share": _pct(c["weight"]), "amount": _inr(c["amount"])} for c in a["categories"]]
        f["scheme_count"] = str(len(a["schemes"]))
        f["liquidity_reserve"] = _inr(r["liquidity"]["reserve_held"])
        f["avg_expense_ratio"] = f"{float(r['costs']['weighted_expense_ratio_pct']):.2f}%"
    return f


# ---------------------------------------------------------------- verification of model text
_AMT = re.compile(r"₹\s?(-?[\d,]+(?:\.\d+)?)")
_PCT = re.compile(r"(\d+(?:\.\d+)?)\s?%")
_NUM = re.compile(r"(?<![\w.₹])(\d[\d,]*(?:\.\d+)?)(?![\d%])")


def _norm(s: str) -> str:
    return s.replace(",", "").rstrip(".")


def numbers_ok(text: str, facts: dict) -> tuple[bool, str | None]:
    blob = json.dumps(facts, ensure_ascii=False)
    amts = {_norm(x) for x in _AMT.findall(blob)}
    pcts = {_norm(x) for x in _PCT.findall(blob)}
    plain = {_norm(x) for x in _NUM.findall(_AMT.sub("", _PCT.sub("", blob)))}
    for x in _AMT.findall(text):
        if _norm(x) not in amts:
            return False, f"amount ₹{x}"
    for x in _PCT.findall(text):
        if _norm(x) not in pcts:
            return False, f"percentage {x}%"
    for x in _NUM.findall(_AMT.sub("", _PCT.sub("", text))):
        if _norm(x) not in plain and not (_norm(x).isdigit() and int(_norm(x)) <= 12):
            return False, f"number {x}"
    return True, None


# ---------------------------------------------------------------- 1. explanation
EXPLAIN_SYSTEM = (
    "You explain a mutual-fund plan to a retail investor in simple English. Use ONLY the facts in the JSON. "
    "Copy every number exactly as written (keep the ₹ and % signs; never convert to lakh/crore, never round, never "
    "invent numbers). Do not name or recommend funds beyond the facts, do not predict markets, do not guarantee "
    "outcomes, and say these are estimates. Reply as JSON: "
    '{"summary": "3-5 sentences", "key_points": ["3-5 short strings"], "watch_outs": ["1-4 short strings"]}')


def template_explanation(f: dict) -> dict:
    s = []
    if f["status"] == "feasible":
        s.append(f"Based on your inputs, the plan is affordable in both the base and the adverse scenario, starting with "
                 f"{f.get('investable_capital', 'your capital')} of investable capital.")
        s.append(f"Your risk profile is {f.get('risk_profile')} ({f.get('risk_level')}).")
        pts = [f"{c['name']}: {c['share']} ({c['amount']})" for c in f.get("categories", [])]
    elif f["status"] == "infeasible":
        sc = f.get("scenarios", {})
        s.append("As entered, the plan runs short of money, so no portfolio is recommended.")
        if f.get("first_shortfall"):
            x = f["first_shortfall"]
            s.append(f"The first shortfall is for {x['what']} on {x['date']}, short by {x['amount']}.")
        pts = [f"{k}: {v['result']}, ending capital {v['ending_capital']}" for k, v in sc.items()]
    else:
        s.append("No executable recommendation could be produced; see the notes for the reason.")
        pts = []
    return {"summary": " ".join(s), "key_points": pts[:5],
            "watch_outs": ["These figures are estimates, not guarantees.",
                           f"Fund data is dated {f['data_date']}."] + (["The policy values are drafts pending approval."]
                                                                      if f["policy_status"] != "approved" else [])}


def explain(result: dict, provider) -> dict:
    facts = build_facts(result)
    out = provider.chat_json(EXPLAIN_SYSTEM, json.dumps(facts, ensure_ascii=False)) if provider else None
    if out and isinstance(out.get("summary"), str):
        text = " ".join([out["summary"], *map(str, out.get("key_points", [])), *map(str, out.get("watch_outs", []))])
        ok, why = numbers_ok(text, facts)
        if ok:
            return {"source": "ai", "model": provider.model, "verified_numbers": True,
                    "summary": out["summary"], "key_points": [str(x) for x in out.get("key_points", [])][:6],
                    "watch_outs": [str(x) for x in out.get("watch_outs", [])][:5]}
        return {**template_explanation(facts), "source": "template",
                "note": f"AI text rejected (unverified {why}); standard summary shown."}
    return {**template_explanation(facts), "source": "template",
            "note": "AI model not available; standard summary shown."}


# ---------------------------------------------------------------- 2. gap-closing options
BOUNDS = {"extra_monthly_contribution": (0, None), "extra_lump_sum": (0, None), "reduce_monthly_need_pct": (0, 60),
          "delay_goal_months": (0, 60), "reduce_goal_pct": (0, 50)}


def _add_months(iso: str, n: int) -> str:
    d = date.fromisoformat(iso)
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1).isoformat()


def _ceil(x, step=100) -> Decimal:
    return (D(str(x)) / step).to_integral_value(rounding=ROUND_CEILING) * step


def apply_changes(raw: dict, ch: dict, asof: date) -> dict:
    r = copy.deepcopy(raw)
    if ch.get("extra_lump_sum"):
        r["lump_sum"] = str(D(str(r["lump_sum"])) + D(str(ch["extra_lump_sum"])))
    if ch.get("extra_monthly_contribution"):
        rec, x = r["recurring"], D(str(ch["extra_monthly_contribution"]))
        if D(str(rec.get("amount") or 0)) == 0:
            nxt = _add_months(asof.replace(day=1).isoformat(), 1)
            r["recurring"] = {"amount": str(x), "frequency": "monthly", "start_date": nxt}
        else:
            step = {"monthly": 1, "quarterly": 3, "yearly": 12}[rec["frequency"]]
            rec["amount"] = str(D(str(rec["amount"])) + x * step)
    if ch.get("reduce_monthly_need_pct") and D(str(r["monthly_need"].get("amount") or 0)) > 0:
        n = r["monthly_need"]
        n["amount"] = str((D(str(n["amount"])) * (1 - D(str(ch["reduce_monthly_need_pct"])) / 100)).quantize(D("1")))
    if r.get("goals") not in (None, "none"):
        for g in r["goals"]:
            if ch.get("delay_goal_months"):
                g["target_date"] = _add_months(g["target_date"], int(ch["delay_goal_months"]))
            if ch.get("reduce_goal_pct"):
                g["target_amount"] = str((D(str(g["target_amount"])) * (1 - D(str(ch["reduce_goal_pct"])) / 100)).quantize(D("1")))
    return r


def _clean(ch: dict, cap: dict) -> dict:
    out = {}
    for k, (lo, hi) in BOUNDS.items():
        try:
            v = D(str(ch.get(k, 0) or 0))
        except Exception:
            continue
        hi = cap.get(k, hi)
        if v > lo:
            out[k] = float(min(v, D(str(hi))) if hi is not None else v)
    return out


def _verify(raw, ch, snapshot, policy, asof) -> dict | None:
    res = run(apply_changes(raw, ch, asof), snapshot, policy, asof)
    if res["status"] != "feasible":
        return None
    fe = res["feasibility"]
    return {"status": "feasible", "base_ending_capital": fe["base"]["ending_capital"],
            "adverse_ending_capital": fe["adverse"]["ending_capital"]}


def fallback_options(result: dict) -> list[dict]:
    s = (result.get("feasibility") or {}).get("suggestions") or {}
    m, L = s.get("extra_monthly_contribution"), s.get("extra_lump_sum_today")
    pct = s.get("max_sustainable_monthly_need_pct_of_requested")
    opts = []
    if m:
        opts.append({"title": "Save more each month", "rationale": "Smallest extra monthly contribution that closes the gap.",
                     "changes": {"extra_monthly_contribution": float(_ceil(m))}})
    if L:
        opts.append({"title": "Add a bigger starting amount", "rationale": "Smallest extra lump sum today that closes the gap.",
                     "changes": {"extra_lump_sum": float(_ceil(L, 1000))}})
    if pct is not None and float(pct) > 0:
        opts.append({"title": "Spend a little less each month", "rationale": "Largest monthly cash requirement the plan can sustain.",
                     "changes": {"reduce_monthly_need_pct": float(min(60, 100 - float(pct) + 1))}})
    if m and L:
        opts.append({"title": "A bit of both", "rationale": "Split between extra monthly saving and a larger starting amount.",
                     "changes": {"extra_monthly_contribution": float(_ceil(D(str(m)) * D("0.55"))),
                                 "extra_lump_sum": float(_ceil(D(str(L)) * D("0.55"), 1000))}})
    return opts


OPTIONS_SYSTEM = (
    "You help an investor close a funding gap in a mutual-fund plan. Propose 3 or 4 different, realistic combinations "
    "of changes. Allowed change keys only: extra_monthly_contribution (rupees per month), extra_lump_sum (rupees now), "
    "reduce_monthly_need_pct (0-60), delay_goal_months (0-60, applies to every goal), reduce_goal_pct (0-50, applies "
    "to every goal). Use the single-lever minimums in 'anchors' as a guide for sizes. Keep titles under 8 words and "
    "rationales under 25 words. Never mention funds or returns. Reply as JSON: "
    '{"options":[{"title":"...","rationale":"...","changes":{"key":number}}]}')


def suggest_options(result: dict, raw: dict, snapshot: dict, policy: dict, asof: date, provider) -> dict:
    if result["status"] != "infeasible":
        return {"source": "none", "options": [], "note": "Only offered when the plan has a funding gap."}
    s = result["feasibility"].get("suggestions") or {}
    anchors = {"single_lever_minimums": {k: v for k, v in s.items() if k != "timing"}}
    facts = {**build_facts(result), "anchors": jsonable(anchors),
             "has_monthly_need": result["profile"]["monthly_need"]["amount"] != "0.00" and
             float(result["profile"]["monthly_need"]["amount"] or 0) > 0}
    cap = {"extra_monthly_contribution": float(s.get("extra_monthly_contribution") or 0) * 3 or None,
           "extra_lump_sum": float(s.get("extra_lump_sum_today") or 0) * 3 or None}
    proposed, source, model = [], "engine", None
    out = provider.chat_json(OPTIONS_SYSTEM, json.dumps(facts, ensure_ascii=False)) if provider else None
    if out and isinstance(out.get("options"), list):
        for o in out["options"][:5]:
            ch = _clean(o.get("changes") or {}, cap) if isinstance(o, dict) else {}
            if ch:
                proposed.append({"title": str(o.get("title", "Option"))[:80], "rationale": str(o.get("rationale", ""))[:240],
                                 "changes": ch, "origin": "ai"})
        source, model = "ai", provider.model
    verified, seen = [], set()
    for o in proposed + [{**x, "origin": "engine"} for x in fallback_options(result)]:
        key = json.dumps(o["changes"], sort_keys=True)
        if key in seen or len(verified) >= 5:
            continue
        seen.add(key)
        v = _verify(raw, o["changes"], snapshot, policy, asof)
        if v:
            verified.append({**o, "verified": v})
    if not any(o["origin"] == "ai" for o in verified):
        source = "engine"
    return {"source": source, "model": model, "options": verified,
            "note": "Each option was re-run through the full engine and is feasible in the base and adverse scenarios."
                    + ("" if source == "ai" else " (Generated by the engine's own solver; AI model not available or proposed nothing verifiable.)")}
