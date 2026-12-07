"""The six-stage SOP: onboarding, assessment, mapping, shortlisting, client approval and execution, monitoring.

State is derived from an append-only list of events. Maker-checker: the preparer cannot review or approve their own
record, and the reviewer cannot also be the client approver. Nothing here places a trade.
"""
from __future__ import annotations

from datetime import date

STAGES = [("onboarding", "Corporate onboarding"), ("assessment", "Treasury requirement assessment"),
          ("mapping", "Product suitability mapping"), ("shortlist", "Scheme shortlisting"),
          ("approval", "Client approval and execution"), ("monitoring", "Portfolio monitoring")]
REVIEW_CHECKS = {"credit_quality": "I checked the credit quality of every shortlisted scheme",
                 "liquidity": "I checked the liquidity and redemption terms of every shortlisted scheme",
                 "suitability": "The categories suit this client's cash needs and investment policy",
                 "disclosures": "Disclosures, commissions and conflicts are complete and accurate"}
LABELS = {"not_applicable": "No shortlist", "awaiting_review": "Draft: awaiting qualified review", "rejected": "Rejected by reviewer",
          "reviewed": "Reviewed: awaiting client approval", "client_approved": "Approved by client: awaiting execution record",
          "executed": "Execution recorded: under monitoring"}


class WorkflowError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def state(result: dict, events: list[dict]) -> dict:
    if result["status"] != "shortlisted":
        s = "not_applicable"
    else:
        s = "awaiting_review"
        for e in events:
            if e["action"] == "review":
                s = "reviewed" if e["detail"]["decision"] == "approve" else "rejected"
            elif e["action"] == "approve":
                s = "client_approved"
            elif e["action"] == "execution":
                s = "executed"
    onboarded = bool((result.get("onboarding") or {}).get("complete"))
    produced = result["status"] == "shortlisted"
    done = {"onboarding": onboarded, "assessment": "treasury" in result, "mapping": produced, "shortlist": produced,
            "approval": s == "executed", "monitoring": False}
    current = next((k for k, _ in STAGES if not done[k] and k != "onboarding"), "monitoring")
    return {"state": s, "label": LABELS[s],
            "next_role": {"awaiting_review": "reviewer", "reviewed": "approver", "client_approved": "preparer"}.get(s),
            "stages": [{"key": k, "label": v, "status": "done" if done[k] else "current" if k == current else
                        "attention" if k == "onboarding" else "todo"} for k, v in STAGES],
            "events": events}


def apply(result: dict, events: list[dict], actor: dict, action: str, body: dict, prod: bool) -> dict:
    """Validates a transition and returns the event detail to store. Raises WorkflowError."""
    s = state(result, events)["state"]
    owner = result["owner"]["user"]
    reviewer = next((e["user"] for e in reversed(events) if e["action"] == "review"), None)
    open_gates = [g["label"] for g in result.get("gates", []) if not g["ok"]]

    def need(cond, status, msg):
        if not cond:
            raise WorkflowError(status, msg)

    if action == "review":
        need(actor["role"] == "reviewer", 403, "Only a qualified reviewer can review")
        need(actor["user"] != owner, 403, "Maker-checker: you cannot review your own submission")
        need(s == "awaiting_review", 409, f"Cannot review in state “{LABELS[s]}”")
        decision, comment = body.get("decision"), str(body.get("comment") or "").strip()
        need(decision in ("approve", "reject"), 422, "decision must be approve or reject")
        need(comment, 422, "A review comment is required")
        checks = {k: bool((body.get("checks") or {}).get(k)) for k in REVIEW_CHECKS}
        if decision == "approve":
            need(all(checks.values()), 422, "Every review check must be confirmed before approving")
            need(not (prod and open_gates), 409, "Release blocked: " + "; ".join(open_gates))
        return {"decision": decision, "comment": comment[:2000], "checks": checks, "open_gates": open_gates,
                "disclosures_version": result["disclosures"]["version"]}
    if action == "approve":
        need(actor["role"] == "approver", 403, "Only an authorised signatory can approve")
        need(actor["user"] not in (owner, reviewer), 403, "Maker-checker: the approver must differ from preparer and reviewer")
        need(s == "reviewed", 409, "The shortlist must pass qualified review first")
        need(body.get("disclosures_acknowledged") is True, 422, "The disclosures must be acknowledged")
        name = str(body.get("signatory_name") or "").strip()
        need(name, 422, "Signatory name is required")
        return {"signatory_name": name[:120], "disclosures_acknowledged": True,
                "disclosures_version": result["disclosures"]["version"]}
    if action == "execution":
        need(actor["role"] in ("preparer", "approver"), 403, "Reviewers do not record executions")
        need(s == "client_approved", 409, "Client approval is required before an execution is recorded")
        d = {k: str(body.get(k) or "").strip()[:200] for k in ("arn", "euin", "reference", "platform")}
        need(all(d.values()), 422, "ARN, EUIN, transaction reference and platform are all required")
        configured = result["distributor"].get("arn")
        need(not configured or d["arn"] == configured, 422, "ARN does not match the registered distributor")
        return {**d, "note": "Recorded only. Transactions are placed through authorised AMC or transaction infrastructure."}
    raise WorkflowError(404, "Unknown action")


def monitor(result: dict, snapshot: dict | None, policy: dict, today: date) -> dict:
    """Compares the stored shortlist with the latest fund data and the review calendar."""
    alerts = list(result.get("alerts") or [])
    due = result.get("review_due")
    if due and date.fromisoformat(str(due)) < today:
        alerts.append(f"Suitability review is overdue (was due {due}).")
    rows = []
    if snapshot and result.get("allocation"):
        by_code = {(s.get("amfi_code") or s.get("scheme_code") or s["scheme_id"]): s for s in snapshot["schemes"]}
        for x in result["allocation"]["schemes"]:
            cur, changes = by_code.get(x["code"]), []
            if cur is None:
                changes.append("no longer in the fund data")
            else:
                if not cur.get("is_active") or cur.get("is_stale") or not cur.get("purchase_allowed"):
                    changes.append("closed, stale or not open for purchase")
                if cur.get("riskometer") != x.get("riskometer"):
                    changes.append(f"Riskometer changed from {x.get('riskometer')} to {cur.get('riskometer')}")
                if str(cur.get("expense_ratio")) != str(x.get("expense_ratio_pct")):
                    changes.append(f"expense ratio changed from {x.get('expense_ratio_pct')}% to {cur.get('expense_ratio')}%")
            rows.append({"code": x["code"], "name": x["name"], "changes": changes})
            alerts += [f"{x['name']}: {c}" for c in changes]
    age = (today - date.fromisoformat(snapshot["asof"])).days if snapshot else None
    return {"checked_on": today.isoformat(), "review_due": due, "data_date": snapshot["asof"] if snapshot else None,
            "data_age_days": age, "alerts": alerts, "schemes": rows}
