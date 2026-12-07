"""AI layer guardrails: numbers must be verified, guarantee/adviser claims never shown, no company identity sent."""
import json

from conftest import ASOF, DIST, base_input
from finio import agent, ai
from finio.engine import run
from finio.money import jsonable


class Fake:
    model = "fake"

    def __init__(self, json_reply=None, replies=()):
        self.json_reply, self.replies, self.seen = json_reply, list(replies), []

    def chat_json(self, system, user):
        self.seen.append(user)
        return self.json_reply

    def chat(self, messages, tools=None):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        return self.replies.pop(0) if self.replies else {"content": "No further detail."}


def result(snapshot, policy):
    return jsonable(run(base_input(), snapshot, policy, ASOF, distributor=DIST, commission={}))


def test_claims_filter():
    assert not ai.claims_ok("Returns are guaranteed.")[0]
    assert not ai.claims_ok("This is a risk-free option.")[0]
    assert not ai.claims_ok("As your investment adviser, I suggest this.")[0]
    assert ai.claims_ok("Returns are not guaranteed.")[0]
    assert ai.claims_ok("We are not a SEBI-registered Investment Adviser.")[0]


def test_unsafe_or_invented_explanation_falls_back(snapshot, policy):
    r = result(snapshot, policy)
    for bad in ("Your capital is guaranteed.", "You will have ₹999 next year."):
        out = ai.explain(r, Fake({"summary": bad, "key_points": [], "watch_outs": []}))
        assert out["source"] == "template" and bad not in out["summary"]


def test_identity_not_sent_to_model(snapshot, policy):
    r, p = result(snapshot, policy), Fake(replies=[{"content": "The cash is laid out by horizon."}])
    ai.explain(r, p)
    agent.chat(r, base_input(), snapshot, policy, ASOF, [], "Why?", p)
    assert not any("Example Labs" in s or "AAAAA0000A" in s for s in p.seen)


def test_chat_withholds_guarantee(snapshot, policy):
    p = Fake(replies=[{"content": "Returns are assured."}, {"content": "Returns are assured."}])
    out = agent.chat(result(snapshot, policy), base_input(), snapshot, policy, ASOF, [], "Is it safe?", p)
    assert "assured" not in out["reply"]


def test_what_if_reruns_engine(snapshot, policy):
    call = {"content": "", "tool_calls": [{"function": {"name": "what_if", "arguments": {"extra_cash": 10000000}}}]}
    p = Fake(replies=[call, {"content": "I tested adding ₹1,00,00,000 of cash; nothing was saved."}])
    out = agent.chat(result(snapshot, policy), base_input(), snapshot, policy, ASOF, [], "Add one crore?", p)
    assert out["source"] == "ai" and out["steps"][0]["tool"] == "what_if"


def test_what_if_ignores_changes_the_user_did_not_ask_for():
    args = {"monthly_net_burn": 7500000, "min_cash_buffer": 1000000, "horizon_months": 18, "extra_cash": 0}
    kept = agent.asked_only(args, "What if monthly net burn rises to 7500000?")
    assert set(kept) == {"monthly_net_burn"}
    assert set(agent.asked_only(args, "Use a 2 year horizon and add cash")) == {"horizon_months", "extra_cash"}
