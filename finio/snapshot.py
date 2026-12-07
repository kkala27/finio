"""Build a pinned fund-data snapshot from the source DB (strictly read-only) and persist it locally.

The engine never queries the live DB: it reads a snapshot, which is what makes runs reproducible.
Derived metrics come from month-end NAVs only; nothing is imputed (missing stays missing).
"""
from __future__ import annotations

import math
import uuid
from datetime import date, datetime, timezone

from sqlalchemy import create_engine, text

from . import config
from .money import canonical_hash, jsonable

NAV_MONTHS = 37  # 36 monthly returns


def _metrics(points: list[tuple[date, float]]) -> dict:
    """points: ascending (nav_date, nav) month-end observations."""
    out = {"history_months": len(points), "vol_3y": None, "maxdd_3y": None, "worst_12m": None}
    navs = [n for _, n in points if n and n > 0]
    if len(navs) < NAV_MONTHS:
        return out
    navs = navs[-NAV_MONTHS:]
    rets = [navs[i] / navs[i - 1] - 1 for i in range(1, len(navs))]
    mean = sum(rets) / len(rets)
    out["vol_3y"] = f"{math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(12):.6f}"
    peak, mdd = navs[0], 0.0
    for n in navs:
        peak = max(peak, n)
        mdd = max(mdd, 1 - n / peak)
    out["maxdd_3y"] = f"{mdd:.6f}"
    out["worst_12m"] = f"{min(navs[i] / navs[i - 12] - 1 for i in range(12, len(navs))):.6f}"
    return out


def build_snapshot(asof: date | None = None) -> dict:
    src = config.get("SOURCE_DATABASE_URL")
    if not src:
        raise RuntimeError("SOURCE_DATABASE_URL is not set")
    retrieved = datetime.now(timezone.utc)
    eng = create_engine(src, pool_pre_ping=True)
    datasets, schemes = [], []
    with eng.connect() as c:
        c.execute(text("set transaction read only"))
        rows = c.execute(text("""
            select s.id, s.isin, s.scheme_code, s.amfi_code, s.scheme_name, s.plan_type, s.option_type,
                   s.sub_category, s.risk_level, s.expense_ratio, s.exit_load, s.lock_in_period,
                   s.min_lumpsum_amount, s.min_sip_amount, s.aum, s.aum_date, s.is_active, s.is_stale,
                   s.purchase_allowed, s.updated_at, f.amc_code, f.name as amc_name, f.website_url as amc_website
            from fund_schemes s left join fund_houses f on f.id = s.fund_house_id""")).mappings().all()
        datasets.append({"name": "fund_schemes", "source": "finio_db.fund_schemes", "status": "ok",
                         "rows": len(rows), "retrieved_at": retrieved,
                         "max_effective_date": max((r["updated_at"] for r in rows if r["updated_at"]), default=None)})
        growth_ids = [r["id"] for r in rows if r["is_active"] and r["option_type"] == "growth"]
        nav: dict = {}
        for i in range(0, len(growth_ids), 150):
            chunk = growth_ids[i:i + 150]
            res = c.execute(text("""
                select distinct on (scheme_id, date_trunc('month', nav_date)) scheme_id, nav_date, nav_value
                from nav_history
                where scheme_id = any(cast(:ids as uuid[])) and nav_date >= current_date - interval '75 months'
                order by scheme_id, date_trunc('month', nav_date), nav_date desc"""),
                {"ids": [str(x) for x in chunk]})
            for sid, d, v in res:
                nav.setdefault(sid, []).append((d, float(v)))
        newest = max((p[-1][0] for p in nav.values() if p), default=None)
        top10 = {r[0]: (r[1], r[2]) for r in c.execute(text("""
            select scheme_id, sum(weight_percent), max(last_updated_at) from (
                select scheme_id, weight_percent, last_updated_at,
                       row_number() over (partition by scheme_id order by weight_percent desc) rn from holdings) t
            where rn <= 10 group by scheme_id"""))}
        sharpe = dict(c.execute(text("select scheme_id, max(sharpe_ratio) from fund_risk_measures where period_years = 3 group by scheme_id")).all())
        riskometer = dict(c.execute(text("select fund_scheme_id, riskometer_scheme from fund_performance")).all())
        for name, found in (("holdings", top10), ("fund_risk_measures", sharpe), ("fund_performance", riskometer)):
            datasets.append({"name": name, "source": f"finio_db.{name}", "status": "ok", "schemes": len(found), "retrieved_at": retrieved,
                             "max_effective_date": max((v[1] for v in found.values() if v[1]), default=None) if name == "holdings" else None})
        datasets.append({"name": "nav_history", "source": "finio_db.nav_history (month-end)", "status": "ok",
                         "schemes": len(nav), "retrieved_at": retrieved, "max_effective_date": newest})

    for r in rows:
        pts = sorted(nav.get(r["id"], []))
        m = _metrics(pts)
        last = pts[-1] if pts else (None, None)
        schemes.append({
            "scheme_id": str(r["id"]), "amfi_code": r["amfi_code"], "scheme_code": r["scheme_code"], "isin": r["isin"],
            "name": r["scheme_name"], "amc_code": r["amc_code"], "amc_name": r["amc_name"],
            "plan_type": r["plan_type"], "option_type": r["option_type"], "sub_category": r["sub_category"],
            "risk_level": r["risk_level"], "expense_ratio": None if r["expense_ratio"] is None else str(r["expense_ratio"]),
            "exit_load": r["exit_load"], "lock_in_period": None if r["lock_in_period"] is None else str(r["lock_in_period"]),
            "min_lumpsum": None if r["min_lumpsum_amount"] is None else str(r["min_lumpsum_amount"]),
            "min_sip": None if r["min_sip_amount"] is None else str(r["min_sip_amount"]),
            "aum": None if r["aum"] is None else str(r["aum"]), "aum_date": r["aum_date"],
            "is_active": bool(r["is_active"]), "is_stale": bool(r["is_stale"]), "purchase_allowed": bool(r["purchase_allowed"]),
            "nav_date": last[0], "nav": None if last[1] is None else str(last[1]),
            "amc_website": r["amc_website"], "riskometer": riskometer.get(r["id"]) or r["risk_level"],
            "top10_pct": str(top10[r["id"]][0]) if r["id"] in top10 and top10[r["id"]][0] is not None else None,
            "holdings_date": str(top10[r["id"]][1])[:10] if r["id"] in top10 and top10[r["id"]][1] else None,
            "sharpe_3y": str(sharpe[r["id"]]) if sharpe.get(r["id"]) is not None else None,
            **m,
            "source": {"system": "finio_db", "tables": ["fund_schemes", "fund_houses", "nav_history"],
                       "retrieved_at": retrieved},
        })
    quality = "ok" if newest and any(s["vol_3y"] for s in schemes) else "failed"
    snap = {"asof": (asof or newest or date.today()).isoformat(), "retrieved_at": retrieved,
            "quality": quality, "datasets": datasets, "schemes": schemes}
    snap["snapshot_id"] = "snap_" + canonical_hash([snap["asof"], datasets[0]["rows"], datasets[1]["schemes"],
                                                    [(s["scheme_id"], s["nav_date"], s["nav"], s["riskometer"], s["top10_pct"], s["sharpe_3y"]) for s in schemes]])[:16]
    return jsonable(snap)
