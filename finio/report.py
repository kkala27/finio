"""Downloadable summary. Rendered from the same stored result JSON the screen/API uses."""
from __future__ import annotations

from html import escape as e


def _inr(x) -> str:
    try:
        return f"₹{float(x):,.2f}"
    except (TypeError, ValueError):
        return str(x)


def _pct(x) -> str:
    return f"{float(x) * 100:.2f}%"


def render_html(r: dict) -> str:
    h = [f"<!doctype html><html><head><meta charset='utf-8'><title>Finio recommendation {e(r['recommendation_id'])}</title>"
         "<style>body{font-family:system-ui,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;color:#1a1a1a}"
         "table{border-collapse:collapse;width:100%;margin:.5rem 0 1.5rem}th,td{border:1px solid #ddd;padding:6px 8px;"
         "font-size:13px;text-align:left}th{background:#f4f4f4}td.n{text-align:right}.warn{background:#fff4d6;padding:8px;"
         "border-radius:6px;margin:6px 0}.bad{background:#fde2e2}h2{margin-top:2rem}</style></head><body>"]
    h.append(f"<h1>Mutual fund portfolio recommendation</h1><p>ID <b>{e(r['recommendation_id'])}</b> · status "
             f"<b>{e(r['status'])}</b> · as of {e(str(r['asof']))}</p>")
    p, d = r["policy"], r["data"]
    h.append(f"<p>Policy {e(p['version'])} ({e(p['status'])}, hash {e(p['hash'])}) · engine {e(r['engine_version'])} · "
             f"data snapshot {e(d['snapshot_id'])} dated {e(str(d['snapshot_asof']))}</p>")
    for m in r.get("messages", []):
        h.append(f"<div class='warn'>{e(m)}</div>")
    for er in r.get("errors", []):
        h.append(f"<div class='warn bad'><b>{e(er['field'])}</b>: {e(er['message'])}</div>")
    h.append(f"<p><i>{e(r['disclaimer'])}</i></p>")

    if "profile" in r:
        cap = r["profile"]["capital"]
        h.append("<h2>Capital reconciliation</h2><table>")
        for k, v in cap.items():
            h.append(f"<tr><td>{e(k.replace('_', ' '))}</td><td class='n'>{_inr(v)}</td></tr>")
        h.append("</table>")
        if "risk" in r["profile"]:
            k = r["profile"]["risk"]
            h.append(f"<p>Risk profile: <b>{e(k['effective_name'])}</b> (level {k['effective_level']}; questionnaire "
                     f"level {k['questionnaire_level']}, score {k['score']}; caps {e(str(k['caps']))})</p>")

    if "feasibility" in r:
        f = r["feasibility"]
        h.append("<h2>Feasibility</h2><table><tr><th>Scenario</th><th>Inflation</th><th>Net return p.a.</th>"
                 "<th>Feasible</th><th>Total shortfall</th><th>Ending capital</th></tr>")
        for sc in ("base", "adverse"):
            s = f[sc]
            h.append(f"<tr><td>{sc}</td><td class='n'>{_pct(s['inflation'])}</td><td class='n'>{_pct(s['net_return'])}</td>"
                     f"<td>{'yes' if s['feasible'] else 'NO'}</td><td class='n'>{_inr(s['total_shortfall'])}</td>"
                     f"<td class='n'>{_inr(s['ending_capital'])}</td></tr>")
        h.append("</table>")
        for sc in ("base", "adverse"):
            for s in f[sc]["shortfalls"][:10]:
                h.append(f"<div class='warn bad'>{sc}: {e(s['kind'])} “{e(s['name'])}” on {e(str(s['date']))} short by "
                         f"{_inr(s['shortfall'])}</div>")
        if f.get("suggestions"):
            h.append("<h3>Possible changes to close the gap</h3><ul>")
            for k, v in f["suggestions"].items():
                h.append(f"<li>{e(k.replace('_', ' '))}: {_inr(v) if str(v).replace('.', '').isdigit() else e(str(v))}</li>")
            h.append("</ul>")

    if "allocation" in r:
        a = r["allocation"]
        h.append("<h2>Allocation by category</h2><table><tr><th>Category</th><th>Weight</th><th>Amount</th></tr>")
        for c in a["categories"]:
            h.append(f"<tr><td>{e(c['label'])}</td><td class='n'>{_pct(c['weight'])}</td><td class='n'>{_inr(c['amount'])}</td></tr>")
        h.append(f"<tr><th>Total</th><th class='n'>{_pct(a['total_weight'])}</th><th class='n'>{_inr(a['total_amount'])}</th></tr></table>")
        h.append("<h2>Schemes</h2><table><tr><th>Scheme</th><th>Category</th><th>Weight</th><th>Amount</th><th>ER %</th>"
                 "<th>Exit load</th><th>Purpose / rationale</th></tr>")
        for s in a["schemes"]:
            h.append(f"<tr><td>{e(s['name'])}<br><small>{e(s['amc'] or '')} · {e(s['code'])}</small></td><td>{e(s['category'] or '')}</td>"
                     f"<td class='n'>{_pct(s['weight'])}</td><td class='n'>{_inr(s['amount'])}</td><td class='n'>{e(str(s['expense_ratio_pct']))}</td>"
                     f"<td>{e(s['exit_load'])}</td><td>{e(s['purpose'])}<br><small>{e(s['rationale'])}</small></td></tr>")
        h.append("</table>")
        sc = r["schedules"]
        if sc.get("contribution"):
            c = sc["contribution"]
            h.append(f"<h2>Contribution schedule</h2><p>{_inr(c['amount'])} {e(c['frequency'])} from {e(str(c['start_date']))}</p>"
                     "<table><tr><th>Scheme</th><th>Amount per instalment</th></tr>")
            names = {s["code"]: s["name"] for s in a["schemes"]}
            for code, amt in c["split"].items():
                h.append(f"<tr><td>{e(names[code])}</td><td class='n'>{_inr(amt)}</td></tr>")
            h.append("</table>")
        if sc.get("withdrawal_swp_first_12_months"):
            h.append("<h2>Withdrawal / SWP schedule (first 12 months, base scenario)</h2><table><tr><th>Date</th><th>Amount</th></tr>")
            for w in sc["withdrawal_swp_first_12_months"]:
                h.append(f"<tr><td>{e(str(w['date']))}</td><td class='n'>{_inr(w['amount'])}</td></tr>")
            h.append("</table>")
        l = r["liquidity"]
        h.append(f"<h2>Liquidity & costs</h2><p>Reserve held {_inr(l['reserve_held'])} (required {_inr(l['reserve_required'])}). "
                 f"{e(l['replenishment_rule'])}</p><p>Weighted expense ratio {e(str(r['costs']['weighted_expense_ratio_pct']))}% · "
                 f"estimated annual expense {_inr(r['costs']['estimated_annual_expense'])}. {e(r['costs']['exit_load_note'])}</p>")
        h.append("<h2>Review triggers</h2><ul>" + "".join(f"<li>{e(t)}</li>" for t in r["review_triggers"]) + "</ul>")
        h.append(f"<h2>Rationale</h2><p>{e(r['rationale'])}</p>")
    h.append("<h2>Assumptions</h2><pre style='white-space:pre-wrap;font-size:12px'>"
             + e(str(r.get("assumptions", ""))) + "</pre></body></html>")
    return "".join(h)
