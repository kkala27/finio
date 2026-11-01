import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent)); sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from fastapi.testclient import TestClient
from conftest import base_input
from finio import config, store
from finio.api import create_app
import os; os.environ["API_KEYS"] = "k:e2e"
c = TestClient(create_app()); H = {"X-API-Key": "k"}
a = c.post("/recommendations?asof=2026-10-29", json=base_input(), headers=H).json()
b = c.post("/recommendations?asof=2026-10-29", json=base_input(), headers=H).json()
print("status", a["status"], "| deterministic:", a == b, "| id", a["recommendation_id"])
rep = c.get(f"/recommendations/{a['recommendation_id']}/report", headers=H)
Path("sample_report.html").write_text(rep.text); print("report bytes", len(rep.text))
# stale-data behaviour on the real snapshot: run 10 days later
s = c.post("/recommendations?asof=2026-11-08", json=base_input(), headers=H).json()
print("10 days later:", s["status"], "-", s["messages"][0])
print("erased:", c.delete("/me/data", headers=H).json())
