"""The conversational intake must produce a payload that passes the same validation as the form."""
from conftest import ASOF
from finio import intake
from finio.inputs import validate_input

ANSWERS = ["Example Labs Pvt Ltd", "AAAAA0000A", "private", "yes", "10 crore", "80 lakh", "50 lakh", "1 crore", "yes", "tax",
           "Advance tax", "40 lakh", "3 months", "no", "no", "18 months", "conservative", "1", "as per policy", "all", "next day",
           "none", "yes", "yes"]


def talk(policy, answers):
    out = intake.turn(None, None, "start", policy, None, ASOF)
    for a in answers:
        out = intake.turn(out["state"], a, None, policy, None, ASOF)
    return out


def test_complete_conversation_is_valid(policy):
    out = talk(policy, ANSWERS)
    assert out["done"] and validate_input(out["payload"], policy, ASOF)[1] == []
    p = out["payload"]
    assert p["treasury"]["cash_balance"] == "100000000" and p["treasury"]["commitments"][0]["amount"] == "4000000"
    assert "conservative_hybrid" in p["investment"]["permitted_categories"]


def test_bad_answer_repeats_question_and_back_works(policy):
    out = talk(policy, ["Example Labs", "not-a-pan"])
    assert out["answered"] == 1 and any("PAN" in m for m in out["messages"])
    assert intake.turn(out["state"], "back", None, policy, None, ASOF)["answered"] == 0
