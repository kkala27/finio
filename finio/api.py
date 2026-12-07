"""HTTP API. Auth by API key (X-API-Key) with a role; records are visible to the owning organisation and reviewers."""
from __future__ import annotations

import threading
import time
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import agent, ai, config, disclosures, intake, snapshot as source, store, workflow
from .engine import run
from .inputs import ONBOARDING
from .money import jsonable
from .policy import POLICY
from .report import render_html


def create_app(engine=None, policy: dict | None = None, ai_provider="default", live_source: bool | None = None) -> FastAPI:
    app = FastAPI(title="Finio Corporate Treasury: mutual fund suitability engine", version="2.0.0")
    pol = policy or POLICY
    state = {"engine": engine}
    provider = ai.OllamaProvider() if ai_provider == "default" else ai_provider
    prod = config.get("APP_ENV") == "prod"

    def db():
        if state["engine"] is None:
            state["engine"] = store.make_engine()
        return state["engine"]

    live = bool(config.get("SOURCE_DATABASE_URL")) and engine is None if live_source is None else live_source
    ttl = int(config.get("SNAPSHOT_TTL_SECONDS") or 600)
    cache = {"snap": None, "at": 0.0, "error": None}
    lock = threading.Lock()
    wf_lock = threading.Lock()      # one workflow transition at a time

    def current_snapshot():
        """Fund data read straight from the source DB (read-only), reused for `ttl` seconds because the pull takes
        ~20s. Each pull is also saved locally so a record can always be re-run and audited later."""
        if not live:
            return store.latest_snapshot(db())
        with lock:
            if cache["snap"] is None or time.time() - cache["at"] > ttl:
                try:
                    snap = source.build_snapshot()
                    store.save_snapshot(db(), snap)
                    cache.update(snap=snap, at=time.time(), error=None)
                except Exception as e:  # source unreachable: fall back to the last stored pull, and say so
                    cache.update(error=f"Live fund data unavailable ({type(e).__name__}); using the last stored copy")
                    cache["snap"] = cache["snap"] or store.latest_snapshot(db())
                    cache["at"] = time.time()
            return cache["snap"]

    if live:
        threading.Thread(target=lambda: _quiet(current_snapshot), daemon=True).start()   # warm up at start

    def user(x_api_key: str | None = Header(default=None)) -> dict:
        u = config.users().get(x_api_key or "")
        if not u:
            raise HTTPException(401, "Missing or invalid API key")
        return u

    def record(rec_id: str, u: dict) -> dict:
        r = store.get_recommendation(db(), u, rec_id)
        if r is None:
            raise HTTPException(404, "Not found")
        return r

    def with_workflow(r: dict) -> dict:
        return {**_slim(r), "workflow": workflow.state(r, store.events(db(), r["recommendation_id"]))}

    @app.get("/", include_in_schema=False)
    def ui():
        return FileResponse(Path(__file__).parent / "static" / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/ui-config", include_in_schema=False)
    def ui_config(request: Request):
        """Local-dev convenience: hands the page one key per role. Never in prod, never off-box."""
        local = request.client and request.client.host in ("127.0.0.1", "::1")
        keys: dict = {}
        if local and not prod:
            for k, u in config.users().items():
                keys.setdefault(u["role"], {"key": k, "user": u["user"]})
        return {"keys": keys}

    @app.get("/health")
    def health():
        return {"ok": True, "policy": pol["version"], "policy_status": pol["status"]}

    @app.get("/planning-defaults")
    def planning_defaults():
        d = disclosures.distributor()
        return jsonable({"policy_version": pol["version"], "policy_status": pol["status"], "currency": "INR",
                         "categories": {k: v["label"] for k, v in pol["categories"].items()}, "onboarding": ONBOARDING,
                         "ladder": [{"label": b["label"], "categories": sorted({c for v in pol["preference"][b["key"]].values() for c in v})}
                                    for b in pol["ladder"]],
                         "committed_exclude_days": pol["committed_exclude_days"], "limits": pol["limits"], "scoring": pol["scoring"],
                         "review_checks": workflow.REVIEW_CHECKS, "distributor": d, "statement": disclosures.statement(d)})

    @app.post("/recommendations")
    def create(raw: dict, u: dict = Depends(user), asof: date | None = Query(default=None)):
        if u["role"] != "preparer":
            raise HTTPException(403, "Only a preparer can create a shortlist")
        snap = current_snapshot()
        if snap is None:
            raise HTTPException(503, "No fund data available: the source database could not be read")
        d = asof if (asof and not prod) else date.today()
        res = run(raw, snap, pol, d, allow_draft=not prod)
        if res["status"] == "invalid_input":
            return JSONResponse(status_code=422, content=jsonable(_slim(res)))
        if cache["error"]:
            res["messages"] = [*res["messages"], cache["error"]]
        stored = store.save_recommendation(db(), u, raw, res)
        if stored is None:
            raise HTTPException(409, "An identical submission already exists for another organisation")
        return with_workflow(stored)

    @app.get("/recommendations")
    def listing(u: dict = Depends(user)):
        out = []
        for x in store.list_recommendations(db(), u):
            r = x["result"]
            wf = workflow.state(r, store.events(db(), r["recommendation_id"]))
            out.append({"recommendation_id": r["recommendation_id"], "company": (r.get("company") or {}).get("name"),
                        "created_at": x["created_at"], "status": r["status"], "state": wf["state"], "label": wf["label"],
                        "amount": (r.get("allocation") or {}).get("total_amount")})
        return jsonable(out)

    @app.get("/recommendations/{rec_id}")
    def get(rec_id: str, u: dict = Depends(user), include_audit: bool = False):
        r = record(rec_id, u)
        out = with_workflow(r)
        if include_audit:
            out["audit"] = r.get("audit")
        return out

    def act(rec_id: str, u: dict, action: str, body: dict):
        r = record(rec_id, u)
        with wf_lock:
            try:
                detail = workflow.apply(r, store.events(db(), rec_id), u, action, body, prod)
            except workflow.WorkflowError as e:
                raise HTTPException(e.status, e.message)
            store.add_event(db(), rec_id, u, action, detail)
        return with_workflow(r)

    @app.post("/recommendations/{rec_id}/review")
    def review(rec_id: str, body: dict, u: dict = Depends(user)):
        return act(rec_id, u, "review", body)

    @app.post("/recommendations/{rec_id}/approve")
    def approve(rec_id: str, body: dict, u: dict = Depends(user)):
        return act(rec_id, u, "approve", body)

    @app.post("/recommendations/{rec_id}/execution")
    def execution(rec_id: str, body: dict, u: dict = Depends(user)):
        return act(rec_id, u, "execution", body)

    @app.get("/recommendations/{rec_id}/monitor")
    def monitor(rec_id: str, u: dict = Depends(user)):
        return workflow.monitor(record(rec_id, u), current_snapshot(), pol, date.today())

    @app.get("/recommendations/{rec_id}/report", response_class=HTMLResponse)
    def report(rec_id: str, u: dict = Depends(user), download: bool = False):
        r = record(rec_id, u)
        headers = {"Content-Disposition": f'attachment; filename="{rec_id}.html"'} if download else {}
        return HTMLResponse(render_html(r, workflow.state(r, store.events(db(), rec_id))), headers=headers)

    @app.post("/recommendations/{rec_id}/explain")
    def explain(rec_id: str, u: dict = Depends(user)):
        r = record(rec_id, u)
        cached = store.get_ai(db(), rec_id, "explain")
        if cached and cached.get("source") == "ai":
            return cached
        out = ai.explain(r, provider)
        store.save_ai(db(), rec_id, "explain", out)
        return out

    @app.post("/recommendations/{rec_id}/chat")
    def chat(rec_id: str, body: dict, u: dict = Depends(user)):
        msg = str(body.get("message") or "").strip()[:agent.MAX_CHARS]
        if not msg:
            raise HTTPException(422, "message is required")
        hist = [{"role": h["role"], "content": str(h.get("content", ""))[:agent.MAX_CHARS]}
                for h in (body.get("history") or [])[-agent.MAX_HISTORY:]
                if isinstance(h, dict) and h.get("role") in ("user", "assistant")]
        r, raw = record(rec_id, u), store.get_input(db(), u, rec_id)
        snap = store.get_snapshot(db(), r["data"]["snapshot_id"])
        if snap is None:
            raise HTTPException(409, "Original data snapshot is no longer available")
        out = jsonable(agent.chat(r, raw, snap, pol, date.fromisoformat(r["asof"]), hist, msg, provider))
        store.log_chat(db(), rec_id, u, {"question": msg, **out})
        return out

    @app.post("/intake/turn")
    def intake_turn(body: dict, u: dict = Depends(user)):
        """One step of the conversational intake. Stateless: the client sends back the state it was given."""
        msg = body.get("message")
        return jsonable(intake.turn(body.get("state") if isinstance(body.get("state"), dict) else None,
                                    str(msg)[:600] if msg is not None else None,
                                    body.get("action") if body.get("action") in ("start", "back", "restart") else None,
                                    pol, provider, date.today()))

    @app.delete("/me/data")
    def erase(u: dict = Depends(user)):
        return store.delete_user_data(db(), u["user"])

    return app


def _quiet(fn):
    try:
        fn()
    except Exception:
        pass


def _slim(res: dict) -> dict:
    """Drop the bulky audit trail from responses; it stays in storage."""
    out = dict(res)
    if "audit" in out:
        out["audit"] = {k: v for k, v in out["audit"].items() if k not in ("eligibility_log", "scores")}
    return out


app = create_app() if config.get("ENGINE_DATABASE_URL") else None
