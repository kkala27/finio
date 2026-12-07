"""Optional AI layer (local open-source model via Ollama). It explains a finished shortlist; it never changes it.

Model text is shown only if every number appears in the supplied facts and it makes no guarantee or adviser claim.
The company name and PAN are never sent to the model.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal

import httpx

from . import config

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
               "notes": [m for m in r.get("messages", [])], "alerts": r.get("alerts") or []}
    t = r.get("treasury")
    if t:
        f["cash_balance"] = _inr(t["cash_balance"])
        f["monthly_net_burn"] = _inr(t["monthly_net_burn"])
        f["runway"] = f"{t['runway_months']} months" if t["runway_months"] is not None else "no net burn"
        f["bank_buffer"] = _inr(t["min_cash_buffer"])
        f["payments_due_soon_kept_in_bank"] = _inr(t["committed_near_term"])
        f["cash_ladder"] = [{"horizon": b["label"], "amount": _inr(b["amount"]), "category": b.get("category_label")}
                            for b in t["buckets"]]
    a = r.get("allocation")
    if a:
        f["total_for_mutual_funds"] = _inr(a["total_amount"])
        f["kept_in_bank"] = _inr(r["bank_amount"])
        f["categories"] = [{"name": c["label"], "share": _pct(c["weight"]), "amount": _inr(c["amount"])} for c in a["categories"]]
        f["scheme_count"] = str(len(a["schemes"]))
        f["not_scored"] = r["scoring"]["not_scored"]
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


# ---------------------------------------------------------------- claims that must never reach a client
_BANNED = re.compile(r"\b(guarantee[sd]?|assured|risk[- ]?free|capital[- ]protect(?:ed|ion)|will (?:earn|return|grow|make)|"
                     r"sure returns?|completely safe|fully safe|investment advis[eo]r|financial advis[eo]r|fund manager for you)\b", re.I)
_NEGATION = re.compile(r"\b(no|not|never|cannot|can't|isn't|aren't|neither|nor|without)\b[^.;!?]{0,40}$", re.I)


def claims_ok(text: str) -> tuple[bool, str | None]:
    for m in _BANNED.finditer(text):
        if not _NEGATION.search(text[:m.start()]):
            return False, f"claim “{m.group(0)}”"
    return True, None


# ---------------------------------------------------------------- explanation
EXPLAIN_SYSTEM = (
    "You explain a corporate treasury mutual-fund shortlist to a finance team in plain English. You work for a mutual "
    "fund distributor, not an investment adviser. Use ONLY the facts in the JSON. Copy every number exactly as written "
    "(keep the ₹ and % signs; never convert, round or invent numbers). Never promise or guarantee returns, capital or "
    "liquidity, never predict markets, and say it is a draft that needs qualified review and the company's own decision. "
    'Reply as JSON: {"summary": "3-5 sentences", "key_points": ["3-5 short strings"], "watch_outs": ["1-4 short strings"]}')


def template_explanation(f: dict) -> dict:
    if f["status"] == "shortlisted":
        s = (f"Of {f['cash_balance']} cash, {f['total_for_mutual_funds']} is mapped to mutual fund categories by when it "
             f"is likely to be needed, and {f['kept_in_bank']} stays in the bank. This is a draft shortlist that needs "
             "qualified review and your own decision.")
        points = [f"{c['name']}: {c['share']} ({c['amount']})" for c in f["categories"]]
    else:
        s, points = "No scheme shortlist was produced; see the notes for the reason.", []
    watch = ["Returns, capital and liquidity are not guaranteed.", f"Fund data is dated {f['data_date']}."]
    if f.get("not_scored"):
        watch.append("Not scored from data: " + ", ".join(f["not_scored"]) + ".")
    return {"summary": s, "key_points": points[:6], "watch_outs": watch}


def explain(result: dict, provider) -> dict:
    facts = build_facts(result)
    out = provider.chat_json(EXPLAIN_SYSTEM, json.dumps(facts, ensure_ascii=False)) if provider else None
    if out and isinstance(out.get("summary"), str):
        text = " ".join([out["summary"], *map(str, out.get("key_points", [])), *map(str, out.get("watch_outs", []))])
        ok, why = numbers_ok(text, facts)
        if ok:
            ok, why = claims_ok(text)
        if ok:
            return {"source": "ai", "model": provider.model, "verified_numbers": True,
                    "summary": out["summary"], "key_points": [str(x) for x in out.get("key_points", [])][:6],
                    "watch_outs": [str(x) for x in out.get("watch_outs", [])][:5]}
        return {**template_explanation(facts), "source": "template",
                "note": f"AI text rejected (unverified {why}); standard summary shown."}
    return {**template_explanation(facts), "source": "template", "note": "AI model not available; standard summary shown."}
