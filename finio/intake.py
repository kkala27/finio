"""Conversational intake: the agent asks every input question in order and turns free-text answers into the same
payload the form builds.

The conversation is a deterministic script, so every required field is always asked. Answers are parsed by rules
first ("50 lakh", "in 10 years", "yes", "the second one"). Only when the rules cannot read an answer is the local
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


def parse_slab(t: str):
    s = _clean(t)
    if re.search(r"not sure|don'?t know|do not know|default|skip|no idea|unsure", s):
        return "default", None
    v, e = parse_int(t, 0, 40)
    return (str(v), None) if e is None else (None, "Type a percentage like 20 or 30, or say “not sure”.")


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


INCOME = [("low", "Variable or uncertain", ("variable", "uncertain", "unstable", "irregular", "freelance", "business", "low")),
          ("medium", "Fairly steady", ("fairly", "steady", "moderate", "average", "medium")),
          ("high", "Very stable", ("very stable", "salaried", "government", "secure", "stable job", "high"))]
LOSS = [("low", "Low: can't take big drops", ("low", "can't", "cannot", "none", "very little")),
        ("medium", "Medium: some drops are OK", ("medium", "some", "moderate")),
        ("high", "High: can ride out drops", ("high", "a lot", "can ride", "plenty"))]
FREQ = [("monthly", "Every month", ("month", "monthly", "sip")), ("quarterly", "Every quarter", ("quarter", "quarterly", "3 months")),
        ("yearly", "Every year", ("year", "yearly", "annual", "annually"))]
PRIORITY = [("high", "High: must happen", ("high", "must", "important", "essential")), ("medium", "Medium", ("medium", "moderate", "normal")),
            ("low", "Low: nice to have", ("low", "nice", "optional"))]
BASIS = [("todays_money", "Today's money", ("today", "current", "present", "now")), ("future_money", "Future money", ("future", "then", "that time", "at that"))]


def defaults_text(pol: dict) -> str:
    sc, lim = pol["scenarios"], pol["limits"]
    draft = " These values are drafts pending approval." if pol["status"] != "approved" else ""
    return (f"Standard assumptions: inflation {float(sc['base']['inflation']) * 100:.1f}% in the base case and "
            f"{float(sc['adverse']['inflation']) * 100:.1f}% in the adverse case; a safety reserve covering {pol['reserve']['months']} months "
            f"of outflows; at most {float(lim['max_fund_weight']) * 100:.0f}% in one fund and {float(lim['max_amc_weight']) * 100:.0f}% with one fund house. "
            f"Returns are estimates, not guarantees.{draft}")


def flow(a: dict, pol: dict, today: date) -> Iterator[Q]:
    """Yields questions in order. Each branch reads only answers that were already collected."""
    yield Q("age", "Let's start with you. How old are you?", lambda t: parse_int(t, 18, 100), ack=lambda v: f"Age {v}.", hint="a whole number", llm=True)
    yield Q("dependants", "How many people depend on you financially? (type 0 if nobody)", lambda t: parse_int(t, 0, 15, True),
            quick=["0", "1", "2", "3", "4"], ack=lambda v: f"{v} dependant(s)." if v else "No dependants.", hint="a whole number", llm=True)
    yield _choice("income", "How steady is your income?", INCOME, help="Salaried or government jobs are usually very stable; business or freelance income is often variable.")
    yield _choice("loss", "If markets fell sharply, how much loss could you afford to take?", LOSS,
                  help="This is about your finances, not your feelings: could you still meet your needs if the portfolio dropped a lot for a while?")
    yield Q("horizon", "For how many years do you plan to stay invested?", lambda t: parse_int(t, 1, 40), quick=["3", "5", "10", "15", "20"],
            ack=lambda v: f"{v} years.", hint="a whole number of years", llm=True)
    yield Q("tax", "Which income tax slab are you in? Type a percentage like 20 or 30, or say “not sure”.", parse_slab,
            quick=["Not sure", "5", "10", "20", "30"], ack=lambda v: "I'll use the default tax assumption." if v == "default" else f"{v}% slab.", hint="a percentage, or 'default' if unsure", llm=True)
    yield _money("lump", "How much can you invest today as a lump sum? (for example 5,00,000 or 50 lakh)", "The amount you can put in right now, in rupees.")
    yield _yn("sip", "Will you also invest regularly, like a monthly SIP?", "A SIP means adding a fixed amount every month or quarter.")
    if a.get("sip"):
        yield _money("sip_amt", "How much each time?", allow_zero=False)
        yield _choice("sip_freq", "How often?", FREQ, ack=lambda v: f"{ {'monthly':'Monthly','quarterly':'Quarterly','yearly':'Yearly'}[v] }, starting next month.")
    yield _money("reserve", "How much emergency money do you want to keep untouched? (0 if none)", "Money for surprises like medical bills or job loss. It stays safe and liquid.")
    yield _money("near", "How much will you need within the next year? (0 if none)", "Planned expenses in the coming 12 months. We'll keep it in very safe funds.")
    yield _money("liab", "What do you pay each month in loan EMIs and other fixed dues? (0 if none)")
    yield _yn("need", "Do you plan to withdraw a regular monthly amount from this portfolio, for example to cover living costs?")
    if a.get("need"):
        yield _money("need_amt", "How much do you need each month, in today's money?", allow_zero=False)
        yield _money("need_other", "How much other income covers part of that each month? (0 if none)")
        yield Q("need_dur", "For how long will you need it? (for example 10 years)", parse_months, quick=["5 years", "10 years", "20 years"],
                ack=lambda v: f"{v // 12} year(s)." if v % 12 == 0 else f"{v} months.", hint="a duration", llm=True)
        yield _yn("need_infl", "Will that amount rise with prices (inflation) over time?", "Say yes if you'll need more rupees each year to keep the same lifestyle.")
    yield _yn("has_goals", "Do you have future goals that need a lump of money, like a child's education or a home?")
    if a.get("has_goals"):
        i = 0
        while True:
            n = i + 1
            yield Q(f"g{i}_name", f"Goal {n}: what is it for?", lambda t: (t.strip()[:60], None) if t.strip() else (None, "Please give it a name."),
                    quick=["Child's education", "Home purchase", "Retirement"], ack=lambda v: f"“{v}”.", hint="a short name")
            yield _money(f"g{i}_amt", f"How much will goal {n} cost, in today's money?", allow_zero=False)
            yield Q(f"g{i}_when", f"When will you need it? (for example 10 years, or March 2035)", lambda t: parse_when(t, today),
                    ack=lambda v: f"Target month: {MONTHS[int(v[5:7]) - 1].title()} {v[:4]}.", hint="a future month or number of years", llm=True)
            yield _choice(f"g{i}_prio", f"How important is goal {n}?", PRIORITY)
            yield _yn(f"g{i}_more", "Do you have another goal to add?")
            if not a.get(f"g{i}_more"):
                break
            i += 1
    yield _yn("pres", "Do you want to keep a minimum amount of capital safe by a certain date?", "For example, making sure at least ₹10,00,000 is still there in 5 years.")
    if a.get("pres"):
        yield _money("pres_amt", "What is the minimum amount to keep?", allow_zero=False)
        yield Q("pres_when", "By when? (for example 5 years)", lambda t: parse_when(t, today), ack=lambda v: f"By {MONTHS[int(v[5:7]) - 1].title()} {v[:4]}.", hint="a future month or number of years", llm=True)
        yield _choice("pres_basis", "Is that amount in today's money or future money?", BASIS)
    yield _yn("holds", "Do you already hold any mutual funds that should be counted in this plan?")
    if a.get("holds"):
        i = 0
        while True:
            n = i + 1
            yield Q(f"h{i}_code", f"Holding {n}: what is the fund's AMFI scheme code?", lambda t: (re.sub(r"\s+", "", t)[:30], None) if t.strip() else (None, "Please enter the code."), hint="a code")
            yield _money(f"h{i}_val", "What is its current value?", allow_zero=False)
            yield _money(f"h{i}_com", "How much of it is already set aside for goals? (0 if none)")
            yield _yn(f"h{i}_lock", "Is it locked in, so it can't be sold yet?")
            yield _yn(f"h{i}_more", "Another holding?")
            if not a.get(f"h{i}_more"):
                break
            i += 1
    yield _yn("excl", "Is there anything you do not want in the portfolio, like a specific fund, fund house or category?")
    if a.get("excl"):
        yield Q("ex_schemes", "Which schemes to avoid? (codes or ISINs separated by commas, or “none”)", parse_list, ack=lambda v: f"{len(v)} scheme(s)." if v else "None.", hint="a comma-separated list or none")
        yield Q("ex_amcs", "Which fund houses to avoid? (or “none”)", parse_list, ack=lambda v: f"{len(v)} fund house(s)." if v else "None.", hint="a comma-separated list or none")
        yield Q("ex_cats", "Which categories to avoid? (or “none”)", parse_list, ack=lambda v: f"{len(v)} categor(ies)." if v else "None.", hint="a comma-separated list or none")
    for k, q in enumerate(pol["questionnaire"]["questions"], 1):
        labels = RISK_ANSWERS.get(q["id"], ["1 (most cautious)", "2", "3", "4", "5 (most aggressive)"])
        opts = [(str(i + 1), t, ()) for i, t in enumerate(labels)]
        yield Q(q["id"], f"Risk question {k} of {len(pol['questionnaire']['questions'])}: {q['text']}",
                (lambda opts: lambda t: parse_choice(t, opts))(opts), options=opts, quick=labels,
                ack=lambda v: "Noted.", hint="one of: " + "; ".join(labels))
    yield _yn("assume", recap(a, pol, today) + "\n\n" + defaults_text(pol) + "\n\nDo you accept these planning assumptions?")
    yield _yn("consent", "Last one: do you agree to your information being used to create this recommendation?")


def recap(a: dict, pol: dict, today: date) -> str:
    L = ["Here is what I have so far:",
         f"• You are {a.get('age')}, investing for {a.get('horizon')} years, with {a.get('dependants')} dependant(s).",
         f"• Lump sum {_inr(a.get('lump', 0))}" + (f", plus {_inr(a['sip_amt'])} {a.get('sip_freq')}" if a.get("sip") else ", no regular investing") + ".",
         f"• Emergency money {_inr(a.get('reserve', 0))}; needed within a year {_inr(a.get('near', 0))}; monthly dues {_inr(a.get('liab', 0))}."]
    if a.get("need"):
        L.append(f"• Monthly withdrawals: {_inr(a['need_amt'])} for {a['need_dur'] // 12 if a['need_dur'] % 12 == 0 else a['need_dur']} {'years' if a['need_dur'] % 12 == 0 else 'months'}.")
    goals = [f"{a[f'g{i}_name']} {_inr(a[f'g{i}_amt'])} by {a[f'g{i}_when'][:7]}" for i in range(20) if f"g{i}_amt" in a] if a.get("has_goals") else []
    L.append("• Goals: " + ("; ".join(goals) if goals else "none") + ".")
    return "\n".join(L)


def current(a: dict, pol: dict, today: date) -> Q | None:
    for q in flow(a, pol, today):
        if q.id not in a:
            return q
    return None


# ---------------------------------------------------------------- payload
def build_payload(a: dict, pol: dict, today: date) -> dict:
    nm = _next_month(today)
    p: dict = {"consent": bool(a["consent"]), "defaults_confirmed": bool(a["assume"]), "currency": "INR", "residence": "India",
               "lump_sum": str(a["lump"]),
               "recurring": ({"amount": str(a["sip_amt"]), "frequency": a["sip_freq"], "start_date": nm} if a.get("sip") else {"amount": "0"}),
               "monthly_need": ({"amount": str(a["need_amt"]), "start_date": nm, "duration_months": a["need_dur"], "inflation_linked": bool(a["need_infl"]),
                                 "other_income": str(a["need_other"])} if a.get("need") else {"amount": "0"}),
               "suitability": {"age": a["age"], "horizon_years": a["horizon"], "loss_capacity": a["loss"], "income_stability": a["income"],
                               "dependants": a["dependants"], "liabilities_monthly": str(a["liab"]), "emergency_reserve": str(a["reserve"]),
                               "near_term_liquidity": str(a["near"]),
                               "risk_answers": {q["id"]: int(a[q["id"]]) for q in pol["questionnaire"]["questions"]}}}
    if a.get("tax") not in (None, "default"):
        p["tax_slab_pct"] = a["tax"]
    p["goals"] = [{"name": a[f"g{i}_name"], "target_amount": str(a[f"g{i}_amt"]), "target_date": a[f"g{i}_when"], "priority": a[f"g{i}_prio"],
                   "amount_basis": "todays_money"} for i in range(30) if f"g{i}_amt" in a] if a.get("has_goals") else "none"
    p["preserve"] = ({"amount": str(a["pres_amt"]), "date": a["pres_when"], "amount_basis": a["pres_basis"]} if a.get("pres") else "none")
    p["holdings"] = [{"amfi_code": a[f"h{i}_code"], "value": str(a[f"h{i}_val"]), "committed_to_goals": str(a[f"h{i}_com"]),
                      "locked": bool(a[f"h{i}_lock"])} for i in range(30) if f"h{i}_val" in a] if a.get("holds") else "none"
    p["exclusions"] = ({"schemes": a["ex_schemes"], "amcs": a["ex_amcs"], "categories": a["ex_cats"]}
                       if a.get("excl") and (a["ex_schemes"] or a["ex_amcs"] or a["ex_cats"]) else "none")
    return p


# ---------------------------------------------------------------- one conversational turn
GREETING = ("Hi, I'm your Finio planning agent. I'll ask you a series of questions, one at a time, then build your plan, "
            "explain it, and give you a report to download. You can answer in your own words (for example “50 lakh” or “in 10 years”), "
            "type “back” to change the previous answer, or “restart” to begin again.")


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
            msgs.append("Thank you, that's everything. I'll work out your plan now.")
        return reply()
    except Exception:
        return {"state": {"a": {}, "order": []}, "messages": ["Something went wrong with that answer, so let's start again.", GREETING],
                "quick": [], "done": False, "answered": 0, "can_back": False}
