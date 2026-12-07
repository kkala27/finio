"""Conversational intake: the agent asks every input question in order and turns free-text answers into the same
payload the form builds.

The conversation is a deterministic script, so every required field is always asked. Answers are parsed by rules
first ("10 crore", "in 6 months", "yes", "the second one"). Only when the rules cannot read an answer is the local
model asked to map it to a value, and its output is re-parsed by the same rules, so it can never inject anything the
parsers would reject. State lives in the client; each turn is stateless on the server and nothing is stored until the
recommendation itself is created.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Iterator

from .ai import _inr
from .inputs import ONBOARDING, PAN

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]

RISK_ANSWERS = {
    "q1": ["Sell everything to stop the losses", "Sell some of it", "Wait and do nothing", "Invest a little more", "Invest a lot more"],
    "q2": ["Almost all of my savings", "Most of my savings", "About half of my savings", "A small part of my savings", "A very small part"],
    "q3": ["Not familiar at all", "A little familiar", "Somewhat familiar", "Quite familiar", "Very experienced"],
    "q4": ["Extremely important", "Very important", "Somewhat important", "Not very important", "Not important at all"],
    "q5": ["Less than 1 year", "1 to 3 years", "3 to 5 years", "5 to 10 years", "More than 10 years"],
    "q6": ["Only stable returns", "Mostly stable returns", "A balance of both", "Mostly higher growth", "Highest growth, big swings are fine"],
}


# ---------------------------------------------------------------- parsers: text -> (value | None, error | None)
def _clean(t: str) -> str:
    return re.sub(r"\s+", " ", t.strip().lower())


def parse_yesno(t: str):
    s = _clean(t).strip(" .!")
    if re.fullmatch(r"(y|yes|yeah|yep|yup|sure|ok|okay|correct|right|i do|i will|haan|ha|true|of course|definitely|confirm|i agree|agree|i accept|accept)", s):
        return True, None
    if re.fullmatch(r"(n|no|nope|nah|not really|none|nothing|nahi|false|i don't|i do not|no thanks|disagree)", s):
        return False, None
    return None, "Please answer yes or no."


_UNIT = {"cr": 1e7, "crore": 1e7, "crores": 1e7, "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "l": 1e5, "lk": 1e5,
         "k": 1e3, "thousand": 1e3, "m": 1e6, "mn": 1e6, "million": 1e6}
_MONEY = re.compile(r"(\d+(?:\.\d+)?)\s*(crores?|cr|lakhs?|lacs?|lk|l|k|thousand|million|mn|m)?(?![a-z])")


def parse_money(t: str, allow_zero: bool = True):
    s = _clean(t).replace(",", "").replace("₹", " ").replace("rupees", " ").replace("rs.", " ").replace("rs", " ").replace("inr", " ")
    m = _MONEY.search(s)
    if m:
        v = Decimal(m.group(1)) * Decimal(str(_UNIT.get(m.group(2) or "", 1)))
        v = v.quantize(Decimal("1"))
        if v == 0 and not allow_zero:
            return None, "Please enter an amount above zero."
        return int(v), None
    if allow_zero and re.search(r"\b(nil|none|zero|nothing|no|nahi)\b", s):
        return 0, None
    return None, "I couldn't read an amount. Try something like 5,00,000 or 50 lakh."


def parse_int(t: str, lo: int, hi: int, zero_words: bool = False):
    s = _clean(t)
    m = re.search(r"\d+", s)
    if m:
        v = int(m.group())
    elif zero_words and re.search(r"\b(none|no|nobody|zero|nil|nahi)\b", s):
        v = 0
    else:
        return None, "Please type a number."
    if not lo <= v <= hi:
        return None, f"Please enter a number between {lo} and {hi}."
    return v, None


def parse_months(t: str):
    """A duration -> months. '10 years' / '120 months' / bare number = years."""
    s = _clean(t)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(months?|mos?|years?|yrs?|y)?", s)
    if not m:
        return None, "Please tell me a duration, like 10 years."
    n = float(m.group(1))
    months = round(n if (m.group(2) or "").startswith("mo") else n * 12)
    return (months, None) if 1 <= months <= 600 else (None, "Please give a duration between 1 month and 50 years.")


def parse_when(t: str, today: date):
    """A future month -> ISO first-of-month. Accepts '10 years', '18 months', 'March 2031', '3/2031', '2035'."""
    s = _clean(t)
    y, mo = today.year, today.month
    m = re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?,?\s*(\d{4})", s)
    if m:
        y, mo = int(m.group(2)), MONTHS.index(m.group(1)) + 1
    elif (m := re.search(r"\b(\d{1,2})\s*[/-]\s*(\d{4})\b", s)):
        mo, y = int(m.group(1)), int(m.group(2))
    elif (m := re.search(r"(\d+)\s*(?:months?|mos?)\b", s)):
        total = today.month - 1 + int(m.group(1)); y, mo = today.year + total // 12, total % 12 + 1
    elif (m := re.search(r"\b((?:19|20)\d{2})\b", s)):
        y = int(m.group(1))
    elif (m := re.search(r"(\d+)", s)):
        y = today.year + int(m.group(1))
    else:
        return None, "Tell me when, like “10 years”, “March 2032” or “2035”."
    if not 1 <= mo <= 12 or not today.year <= y <= today.year + 60:
        return None, "That date doesn't look right. Try “10 years” or “March 2032”."
    if (y, mo) <= (today.year, today.month):
        return None, "That date is not in the future. Try again."
    return f"{y}-{mo:02d}-01", None


def parse_list(t: str):
    s = _clean(t)
    if re.fullmatch(r"(none|no|nothing|nil|n/a|na|nahi)\.?", s):
        return [], None
    return [x.strip() for x in re.split(r",|;|\band\b", t) if x.strip()], None


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in {"a", "the", "of", "to", "i", "my", "or", "and", "is", "it"}}


def parse_choice(t: str, options: list[tuple[str, str, tuple]]):
    """options: (value, label, aliases). Match by exact label/alias, number position, then word overlap."""
    s = _clean(t).strip(" .!")
    for v, label, al in options:
        if s == _clean(label) or s == v.lower() or s in [a.lower() for a in al]:
            return v, None
    if re.fullmatch(r"\d", s) and 1 <= int(s) <= len(options):
        return options[int(s) - 1][0], None
    hits = [v for v, label, al in options if any(a.lower() in s for a in al)]
    if len(set(hits)) == 1:
        return hits[0], None
    st, scored = _tokens(s), []
    for v, label, al in options:
        lt = _tokens(label)
        if lt and st:
            scored.append((len(st & lt) / len(lt), v))
    scored.sort(reverse=True)
    if scored and scored[0][0] >= .5 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1], None
    return None, "Please pick one of the options (you can type its number)."


# ---------------------------------------------------------------- script
@dataclass
class Q:
    id: str
    text: str
    parse: Callable[[str], tuple[Any, str | None]]
    options: list[tuple[str, str, tuple]] = field(default_factory=list)
    quick: list[str] = field(default_factory=list)
    help: str = ""
    ack: Callable[[Any], str] = lambda v: "Got it."
    hint: str = ""   # what to tell the model an answer should look like
    llm: bool = False   # model fallback only for numbers, amounts and dates: a wrong guess there is visible and checkable


def _yn(id, text, help="", ack=None):
    return Q(id, text, parse_yesno, quick=["Yes", "No"], help=help, ack=ack or (lambda v: "Okay." if v else "Okay, none."), hint="yes or no")


def _choice(id, text, opts, help="", ack=None):
    return Q(id, text, lambda t: parse_choice(t, opts), options=opts, quick=[o[1] for o in opts], help=help,
             ack=ack or (lambda v: f"Noted: {next(o[1] for o in opts if o[0] == v)}."), hint="one of: " + "; ".join(o[1] for o in opts))


def _money(id, text, help="", allow_zero=True):
    return Q(id, text, lambda t: parse_money(t, allow_zero), help=help, ack=lambda v: f"Noted: {_inr(v)}." if v else "Noted: none.", hint="an amount in rupees as a plain number", llm=True)


def _next_month(today: date) -> str:
    y, m = divmod(today.month, 12)
    return f"{today.year + y}-{m + 1:02d}-01"


def parse_percent(t: str):
    m = re.search(r"\d+(?:\.\d+)?", _clean(t))
    if not m:
        return None, "Please give a percentage, like 2 or 0.5."
    v = float(m.group())
    return (f"{v:g}", None) if v <= 25 else (None, "Please enter a percentage between 0 and 25.")


def _horizon(t: str):
    v, e = parse_months(t)
    if e is None and v > 120:
        return None, "The horizon can be at most 10 years."
    return v, e


def _pan(t: str):
    s = re.sub(r"\s+", "", t).upper()
    return (s, None) if PAN.match(s) else (None, "A PAN looks like AAAAA9999A.")


def _text(t: str):
    return (t.strip()[:120], None) if t.strip() else (None, "Please type an answer.")


ENTITY = [("private_limited", "Private limited company", ("private", "pvt")), ("public_limited", "Public limited company", ("public",)),
          ("llp", "LLP", ("llp", "partnership")), ("other", "Other", ("other", "trust", "society"))]
KIND = [("statutory", "Statutory payment (tax, GST, PF)", ("statutory", "tax", "gst", "pf", "tds")),
        ("capex", "Capital expenditure", ("capex", "capital", "equipment")),
        ("debt", "Debt repayment", ("debt", "loan", "emi", "repayment")), ("other", "Other payment", ("other",))]
APPETITE = [("conservative", "Conservative: protect cash first", ("conservative", "low", "safe")),
            ("moderate", "Moderate: some movement is fine", ("moderate", "medium", "balanced")),
            ("aggressive", "Aggressive: more movement is fine", ("aggressive", "high"))]
CREDIT = [("sovereign_only", "Government securities only", ("sovereign", "government", "gilt")),
          ("high_quality", "High-quality credit only", ("high quality", "high-quality", "aaa")),
          ("as_per_policy", "As per our investment policy", ("as per", "policy"))]
CATS = [("all", "All categories our policy allows", ("all", "any", "everything")),
        ("cash", "Overnight and liquid only", ("overnight and liquid", "liquid only")),
        ("debt", "Debt funds only (no hybrid)", ("debt only", "no hybrid", "debt funds"))]
REDEEM = [("next_day", "Next business day is fine", ("next day", "t+1", "next business")),
          ("same_day", "We need same-day access", ("same day", "same-day", "immediate")),
          ("flexible", "A few days is fine", ("flexible", "few days", "no rush"))]


def category_set(choice: str, pol: dict) -> list[str]:
    if choice == "cash":
        return ["overnight", "liquid"]
    return [c for c in pol["categories"] if choice == "all" or "hybrid" not in c]


def flow(a: dict, pol: dict, today: date) -> Iterator[Q]:
    """Yields questions in order. Each branch reads only answers that were already collected."""
    # 1. corporate onboarding
    yield Q("name", "Let's start with onboarding. What is the company's registered name?", _text, ack=lambda v: f"“{v}”.", hint="a name")
    yield Q("pan", "What is the company's PAN?", _pan, ack=lambda v: "PAN noted.", hint="a PAN")
    yield _choice("entity", "What kind of entity is it?", ENTITY)
    yield _yn("onb_all", "Are all of these already complete?\n" + "\n".join(f"• {v}" for v in ONBOARDING.values()))
    if a.get("onb_all") is False:
        for key, label in ONBOARDING.items():
            yield _yn(f"onb_{key}", f"Is this complete: {label}?", ack=lambda v: "Done." if v else "Marked as pending.")
    # 2. treasury requirement assessment
    yield _money("cash", "Now your treasury. What is the current cash balance? (for example 10 crore)", "All cash and bank balances in rupees.")
    yield _money("opex", "What is the monthly operating expenditure?")
    yield _money("burn", "What is the monthly net burn? (0 if cash flow positive)", "Cash going out minus cash coming in, per month.")
    yield _money("buffer", "What minimum cash must always stay in the bank? (0 if none)")
    yield _yn("pays", "Are there upcoming one-off payments, such as tax, capital expenditure or loan repayments?")
    if a.get("pays"):
        i = 0
        while True:
            yield _choice(f"c{i}_kind", f"Payment {i + 1}: what type is it?", KIND)
            yield Q(f"c{i}_name", f"Payment {i + 1}: a short name?", _text, quick=["Advance tax", "Equipment", "Loan repayment"],
                    ack=lambda v: f"“{v}”.", hint="a short name")
            yield _money(f"c{i}_amt", f"Payment {i + 1}: how much?", allow_zero=False)
            yield Q(f"c{i}_due", f"Payment {i + 1}: when is it due? (for example 4 months, or March 2027)",
                    lambda t: parse_when(t, today), ack=lambda v: f"Due {MONTHS[int(v[5:7]) - 1].title()} {v[:4]}.",
                    hint="a future month or number of months", llm=True)
            yield _yn(f"c{i}_more", "Another upcoming payment?")
            if not a.get(f"c{i}_more"):
                break
            i += 1
    yield _yn("raise", "Is any fundraising expected? (it is noted, but never counted as cash)")
    if a.get("raise"):
        yield _money("raise_amt", "How much?", allow_zero=False)
        yield Q("raise_when", "When is it expected?", lambda t: parse_when(t, today),
                ack=lambda v: f"Expected {MONTHS[int(v[5:7]) - 1].title()} {v[:4]}.", hint="a future month", llm=True)
    # 3. investment policy
    yield Q("horizon", "Now your investment policy. Over what horizon should surplus cash be planned? (for example 18 months)", _horizon,
            quick=["6 months", "12 months", "18 months", "3 years"], ack=lambda v: f"{v} months.", hint="a duration", llm=True)
    yield _choice("appetite", "What is the company's risk appetite?", APPETITE)
    yield Q("decline", "What is the largest temporary fall in value (NAV decline) the policy accepts, in percent?", parse_percent,
            quick=["0.5", "1", "2", "5"], ack=lambda v: f"{v}%.", hint="a percentage", llm=True,
            help="For example 1 means a fall of 1% is acceptable.")
    yield _choice("credit", "What is the credit preference?", CREDIT)
    yield _choice("cats", "Which fund categories are permitted?", CATS)
    yield _choice("redeem", "How quickly must money come back when you redeem?", REDEEM)
    yield Q("amcs", "Any fund houses to exclude? (names separated by commas, or “none”)", parse_list, quick=["None"],
            ack=lambda v: f"{len(v)} fund house(s) excluded." if v else "None excluded.", hint="a comma-separated list or none")
    yield _yn("ack", recap(a) + "\n\nAre you authorised to give this information, and do you acknowledge that the result is a draft "
                    "shortlist from a mutual fund distributor, not investment advice, with no guaranteed returns or liquidity?")
    yield _yn("consent", "Last one: do you consent to this information being used to prepare the shortlist?")


def recap(a: dict) -> str:
    pays = [f"{a[f'c{i}_name']} {_inr(a[f'c{i}_amt'])} ({a[f'c{i}_due'][:7]})" for i in range(30) if f"c{i}_amt" in a] if a.get("pays") else []
    return "\n".join([
        "Here is what I have:",
        f"• {a.get('name')}: cash {_inr(a.get('cash', 0))}, minimum buffer {_inr(a.get('buffer', 0))}.",
        f"• Monthly operating expenditure {_inr(a.get('opex', 0))}, net burn {_inr(a.get('burn', 0))}.",
        "• Upcoming payments: " + ("; ".join(pays) if pays else "none") + ".",
        f"• Horizon {a.get('horizon')} months, {a.get('appetite')} appetite, maximum NAV decline {a.get('decline')}%."])


def current(a: dict, pol: dict, today: date) -> Q | None:
    for q in flow(a, pol, today):
        if q.id not in a:
            return q
    return None


# ---------------------------------------------------------------- payload
def build_payload(a: dict, pol: dict, today: date) -> dict:
    return {
        "consent": bool(a["consent"]), "acknowledged": bool(a["ack"]), "currency": "INR",
        "company": {"name": a["name"], "pan": a["pan"], "entity_type": a["entity"]},
        "onboarding": {k: True if a.get("onb_all") else bool(a.get(f"onb_{k}")) for k in ONBOARDING},
        "treasury": {
            "cash_balance": str(a["cash"]), "monthly_opex": str(a["opex"]), "monthly_net_burn": str(a["burn"]),
            "min_cash_buffer": str(a["buffer"]),
            "commitments": [{"kind": a[f"c{i}_kind"], "name": a[f"c{i}_name"], "amount": str(a[f"c{i}_amt"]), "due_date": a[f"c{i}_due"]}
                            for i in range(30) if f"c{i}_due" in a] if a.get("pays") else "none",
            "fundraising": {"amount": str(a["raise_amt"]), "expected_date": a["raise_when"]} if a.get("raise") else "none"},
        "investment": {"horizon_months": a["horizon"], "risk_appetite": a["appetite"], "max_nav_decline_pct": a["decline"],
                       "credit_preference": a["credit"], "permitted_categories": category_set(a["cats"], pol),
                       "redemption_need": a["redeem"], "excluded_amcs": a["amcs"]},
    }


# ---------------------------------------------------------------- one conversational turn
GREETING = ("Hi, I'm the Finio treasury assistant for a mutual fund distributor (not an investment adviser). I'll ask one question "
            "at a time, then prepare a draft scheme shortlist, summarise it and give you the report. Answer in your own words "
            "(for example “10 crore” or “18 months”), type “back” to change the previous answer, or “restart” to begin again.")


def _view(q: Q) -> dict:
    return {"quick": q.quick}


def _ask_model(provider, q: Q, text: str):
    """Ask the local model to map a free-text answer to a value; re-parse its output with the same rules."""
    if provider is None or not q.llm or len(text) > 300 or not hasattr(provider, "chat_json"):
        return None
    out = provider.chat_json(
        "You convert a user's free-text reply into the answer to ONE question. Reply as JSON: {\"value\": <string or null>}. "
        "Use null if the reply does not answer the question. Never guess. The value must look like: " + (q.hint or "a short answer"),
        json.dumps({"question": q.text.split("\n")[-1], "reply": text}, ensure_ascii=False))
    if not out or out.get("value") in (None, ""):
        return None
    v, err = q.parse(str(out["value"]))
    return None if err else v


def turn(state: dict | None, message: str | None, action: str | None, pol: dict, provider, today: date) -> dict:
    a = copy.deepcopy((state or {}).get("a") or {})
    order = [k for k in ((state or {}).get("order") or []) if k in a]
    msgs: list[str] = []

    def reply(extra_quick=None, done=False):
        q = None if done else current(a, pol, today)
        out = {"state": {"a": a, "order": order}, "messages": msgs, "quick": (q.quick if q else []), "done": q is None,
               "answered": len(order), "can_back": bool(order)}
        if q is None:
            out["payload"] = build_payload(a, pol, today)
        return out

    try:
        text = (message or "").strip()
        low = text.lower().strip(" .!")
        if action == "restart" or low in ("restart", "start over", "reset"):
            a.clear(); order.clear(); msgs.append("Okay, starting over.")
            message = None; text = ""
            action = "start"
        if action == "back" or low in ("back", "go back", "undo", "previous"):
            if order:
                a.pop(order.pop(), None); msgs.append("Okay, let's redo that one.")
            else:
                msgs.append("We're at the start already.")
        elif action == "start" or message is None:
            if not order:
                msgs.append(GREETING)
        else:
            q = current(a, pol, today)
            if q is None:
                return reply()
            if low in ("?", "help", "what", "why", "explain") or text.endswith("?"):
                msgs.append(q.help or "Just type your best answer. You can say “back” to change an earlier one.")
            else:
                v, err = q.parse(text)
                if err:
                    v = _ask_model(provider, q, text)
                if v is None and err:
                    msgs.append(err + ("\n" + q.help if q.help else ""))
                else:
                    a[q.id] = v; order.append(q.id); msgs.append(q.ack(v))
        q = current(a, pol, today)
        if q is not None:
            msgs.append(q.text)
        else:
            msgs.append("Thank you, that's everything. I'll prepare the shortlist now.")
        return reply()
    except Exception:
        return {"state": {"a": {}, "order": []}, "messages": ["Something went wrong with that answer, so let's start again.", GREETING],
                "quick": [], "done": False, "answered": 0, "can_back": False}
