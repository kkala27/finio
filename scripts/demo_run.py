"""Run the engine on the stored real snapshot with the sample input and print a summary."""
import json, sys
from datetime import date
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent)); sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from conftest import base_input
from finio import store
from finio.engine import run
from finio.money import jsonable
from finio.policy import POLICY

snap = store.latest_snapshot(store.make_engine())
asof = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date.today()
r = run(base_input(), snap, POLICY, asof)
print("status:", r["status"], "| executable:", r["executable"], "| id:", r["recommendation_id"])
for m in r["messages"]: print(" -", m)
if "audit" in r:
    print("eligible by bucket:", r["audit"]["eligible_by_bucket"])
    print("rejections:", r["audit"]["rejection_reason_counts"])
if r.get("allocation"):
    for c in r["allocation"]["categories"]: print(f"  {c['label']:<24}{float(c['weight'])*100:6.2f}%  ₹{c['amount']:>14,.2f}")
    for s in r["allocation"]["schemes"]: print(f"    {float(s['weight'])*100:5.2f}% ₹{s['amount']:>12,.2f}  {s['name'][:62]}  [{s['amc']}] ER {s['expense_ratio_pct']}")
if "feasibility" in r:
    for sc in ("base","adverse"):
        f = r["feasibility"][sc]; print(sc, "feasible" if f["feasible"] else "GAP", "shortfall", f["total_shortfall"], "ending", f["ending_capital"])
    if r["feasibility"].get("suggestions"): print("suggestions:", r["feasibility"]["suggestions"])
