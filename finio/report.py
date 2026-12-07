"""Downloadable recommendation report, rendered from the same stored result the screen uses (framework section 7)."""
from __future__ import annotations

from html import escape

from .workflow import REVIEW_CHECKS


def e(x) -> str:
    return escape(str(x if x is not None else "not available"))


def _inr(x) -> str:
    try:
        return f"₹{float(x):,.2f}"
    except (TypeError, ValueError):
        return e(x)


def _table(head: list[str], rows: list[list[str]]) -> str:
    return ("<table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>"
            + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>")


def render_html(r: dict, wf: dict) -> str:
    d, c = r.get("disclosures") or {}, r.get("company") or {}
    h = [f"<!doctype html><html><head><meta charset='utf-8'><title>Finio shortlist {e(r['recommendation_id'])}</title>"
         "<style>body{font-family:system-ui,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;color:#1b2a3a}"
         "table{border-collapse:collapse;width:100%;margin:.5rem 0 1.5rem}th,td{border:1px solid #d9e6f2;padding:6px 8px;"
         "font-size:12px;text-align:left;vertical-align:top}th{background:#e9f1fa}.box{background:#e9f1fa;padding:12px;border-radius:8px}"
         ".warn{background:#fdf1db;padding:8px;border-radius:6px;margin:6px 0}h2{margin-top:2rem}</style></head><body>",
         "<h1>Corporate treasury: mutual fund scheme shortlist</h1>",
         f"<div class='warn'><b>{e(wf['label'])}</b></div>", f"<div class='box'>{e(d.get('statement'))}</div>",
         f"<p>{e(c.get('name'))} · PAN {e(c.get('pan'))} · reference {e(r['recommendation_id'])} · as of {e(r['asof'])}<br>"
         f"Distributor ARN {e(r['distributor'].get('arn') or 'NOT CONFIGURED')} · EUIN {e(r['distributor'].get('euin') or 'NOT CONFIGURED')}<br>"
         f"Policy {e(r['policy']['version'])} ({e(r['policy']['status'])}) · engine {e(r['engine_version'])} · fund data "
         f"{e(r['data']['snapshot_asof'])}</p>"]
    h += [f"<div class='warn'>{e(m)}</div>" for m in (r.get("alerts") or []) + (r.get("messages") or [])]
    t = r.get("treasury")
    if t:
        h.append("<h2>Treasury position</h2>" + _table(["Item", "Amount"], [
            ["Cash balance", _inr(t["cash_balance"])], ["Minimum bank buffer", _inr(t["min_cash_buffer"])],
            ["Payments due soon (kept in bank)", _inr(t["committed_near_term"])], ["Available to invest", _inr(t["available_to_invest"])],
            ["Monthly net burn", _inr(t["monthly_net_burn"])], ["Runway (months)", e(t["runway_months"])]]))
        h.append("<h2>Cash horizon ladder</h2>" + _table(["Horizon", "Amount", "Category", "Needed for"], [
            [e(b["label"]), _inr(b["amount"]), e(b.get("category_label")), e(", ".join(b["uses"]))] for b in t["buckets"]]))
    a = r.get("allocation")
    if a:
        h.append("<h2>Shortlisted regular plans</h2>" + _table(
            ["Scheme", "Category", "Amount", "Riskometer", "Expense %", "Trail commission", "Exit load / redemption", "Reason and risks"], [
                [f"{e(s['name'])}<br><small>{e(s['amc'])} · {e(s['code'])}</small>", e(s["category_label"]), _inr(s["amount"]), e(s["riskometer"]),
                 e(s["expense_ratio_pct"]), e(s["commission_trail_pct"] + "%" if s["commission_trail_pct"] else "NOT LOADED"),
                 f"{e(s['exit_load'])}<br><small>{e(s['redemption'])}</small>", f"{e(s['reason'])}<br><small>{e(s['risks'])}</small>"]
                for s in a["schemes"]]))
        h.append(f"<p>Mutual funds {_inr(a['total_amount'])} · bank {_inr(r['bank_amount'])}</p>")
        sc = r["scoring"]
        h.append("<h2>Scoring method</h2>" + _table(["Factor", "Weight", "Scored"], [
            [e(k), f"{float(v) * 100:.0f}%", "NO: manual review" if k in sc["not_scored"] else "yes"] for k, v in sc["weights"].items()]))
        h.append("<p>Hard suitability filters apply before scoring. Commission does not influence ranking. Weights are internal proposals, not regulator-prescribed.</p>")
    if d.get("risks"):
        h.append("<h2>Disclosures</h2><ul>" + "".join(f"<li>{e(x)}</li>" for x in
                 [d["capacity"], d["plan_type"], d["commission_note"], d["conflicts"], *d["risks"], d["documents"]]) + "</ul>"
                 f"<p><b>{e(d['market_risk'])}</b></p>")
        links = {s["amc"]: s["amc_website"] for s in (a or {}).get("schemes", []) if s.get("amc_website")}
        if links:
            h.append("<ul>" + "".join(f"<li>{e(k)}: {e(v)}</li>" for k, v in links.items()) + "</ul>")
    if r.get("gates"):
        h.append("<h2>Release conditions</h2>" + _table(["Condition", "Met"], [[e(g["label"]), "yes" if g["ok"] else "NO"] for g in r["gates"]]))
    h.append("<h2>Review, approval and execution record</h2>")
    if wf["events"]:
        rows = []
        for x in wf["events"]:
            det = x["detail"]
            text = "; ".join(f"{k}: {v}" for k, v in det.items() if k not in ("checks", "open_gates"))
            if det.get("checks"):
                text += "; confirmed: " + ", ".join(REVIEW_CHECKS[k] for k, v in det["checks"].items() if v)
            rows.append([e(x["at"][:19]), e(f"{x['user']} ({x['role']})"), e(x["action"]), e(text)])
        h.append(_table(["When (UTC)", "Who", "Action", "Detail"], rows))
    else:
        h.append("<p>No review or approval recorded yet.</p>")
    h.append(f"<p>Next suitability review due: {e(r.get('review_due'))}</p><p><i>{e(r['disclaimer'])} Investment decisions remain with the client.</i></p></body></html>")
    return "".join(h)
