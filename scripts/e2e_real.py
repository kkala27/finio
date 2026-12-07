"""End-to-end check on the live fund data (source DB read-only): shortlist, determinism, report, draft erase."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
os.environ["API_KEYS"] = "k:e2e:preparer:e2e"

from fastapi.testclient import TestClient  # noqa: E402

from conftest import base_input  # noqa: E402
from finio.api import create_app  # noqa: E402

c, H = TestClient(create_app(ai_provider=None)), {"X-API-Key": "k"}
raw = base_input()
raw["treasury"]["commitments"][0]["due_date"] = "2027-04-15"
a = c.post("/recommendations", json=raw, headers=H).json()
b = c.post("/recommendations", json=raw, headers=H).json()
print("status", a["status"], "| same result twice:", a == b, "| data date", a["data"]["snapshot_asof"])
for m in a["messages"]:
    print("  note:", m)
for x in (a.get("treasury") or {}).get("buckets", []):
    print(f"  {x['label']:>18}  {float(x['amount']):>14,.0f}  {x.get('category_label')}")
for s in (a.get("allocation") or {}).get("schemes", []):
    print(f"  {s['category_label']:<22} {float(s['amount']):>14,.0f}  {s['riskometer']:<20} {s['name']}")
print("gates open:", [g["key"] for g in a.get("gates", []) if not g["ok"]])
print("report bytes", len(c.get(f"/recommendations/{a['recommendation_id']}/report", headers=H).text))
print("monitor alerts", c.get(f"/recommendations/{a['recommendation_id']}/monitor", headers=H).json()["alerts"][:3])
print("erased:", c.delete("/me/data", headers=H).json())
