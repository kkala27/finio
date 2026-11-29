"""HTTP API. Auth by API key (X-API-Key); every stored record is scoped to its owner."""
from __future__ import annotations

import threading
import time
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import agent, ai, config, intake, snapshot as source, store
from .engine import run
from .money import jsonable
from .policy import POLICY
from .report import render_html


def create_app(engine=None, policy: dict | None = None, ai_provider="default", live_source: bool | None = None) -> FastAPI:
    app = FastAPI(title="Finio Portfolio Recommendation Engine", version="0.1.0")
    pol = policy or POLICY
    state = {"engine": engine}
    provider = ai.OllamaProvider() if ai_provider == "default" else ai_provider

    def db():
        if state["engine"] is None:
            state["engine"] = store.make_engine()
        return state["engine"]

    live = bool(config.get("SOURCE_DATABASE_URL")) and engine is None if live_source is None else live_source
    ttl = int(config.get("SNAPSHOT_TTL_SECONDS") or 600)
    cache = {"snap": None, "at": 0.0, "error": None}
    lock = threading.Lock()

    def current_snapshot():
        """Fund data read straight from the source DB (read-only), reused for `ttl` seconds because the pull takes
        ~15s. Each pull is also saved locally so a recommendation can always be re-run and audited later."""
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

    def user(x_api_key: str | None = Header(default=None)) -> str:
        u = config.api_keys().get(x_api_key or "")
        if not u:
            raise HTTPException(401, "Missing or invalid API key")
        return u

    prod = config.get("APP_ENV") == "prod"

    @app.get("/", include_in_schema=False)
    def ui():
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    @app.get("/ui-config", include_in_schema=False)
    def ui_config(request: Request):
        """Local-dev convenience: lets the page pre-fill the first API key. Never in prod, never off-box."""
        local = request.client and request.client.host in ("127.0.0.1", "::1")
        keys = list(config.api_keys())
        return {"api_key": keys[0] if (local and not prod and keys) else None}

    @app.get("/health")
    def health():
        return {"ok": True, "policy": pol["version"], "policy_status": pol["status"]}

    @app.get("/planning-defaults")
    def planning_defaults():
        """Everything the user must review before setting defaults_confirmed=true."""
        return jsonable({"policy_version": pol["version"], "policy_status": pol["status"],
                         "scenarios": pol["scenarios"], "tax": pol["tax"],
                         "reserve": pol["reserve"], "limits": pol["limits"], "freshness": pol["freshness"],
                         "rounding_tolerance": pol["rounding_tolerance"],
                         "questionnaire": pol["questionnaire"], "currency": "INR"})

    @app.post("/recommendations")
    def create(raw: dict, u: str = Depends(user), asof: date | None = Query(default=None)):
        snap = current_snapshot()
        if snap is None:
            raise HTTPException(503, "No fund data available: the source database could not be read")
        d = asof if (asof and not prod) else date.today()
        res = run(raw, snap, pol, d, allow_draft=not prod)
        if res["status"] == "invalid_input":
            return JSONResponse(status_code=422, content=jsonable(_slim(res)))
        store.save_recommendation(db(), u, raw, res)
        out = _slim(res)
        if cache["error"]:
            out["messages"] = [*out["messages"], cache["error"]]
        return jsonable(out)

    @app.get("/recommendations/{rec_id}")
    def get(rec_id: str, u: str = Depends(user), include_audit: bool = False):
        r = store.get_recommendation(db(), u, rec_id)
        if r is None:
            raise HTTPException(404, "Not found")
        return r if include_audit else _slim(r)

    @app.get("/recommendations/{rec_id}/report", response_class=HTMLResponse)
    def report(rec_id: str, u: str = Depends(user), download: bool = False):
        r = store.get_recommendation(db(), u, rec_id)
        if r is None:
            raise HTTPException(404, "Not found")
        headers = {"Content-Disposition": f'attachment; filename="{rec_id}.html"'} if download else {}
        return HTMLResponse(render_html(r), headers=headers)

    @app.post("/recommendations/{rec_id}/explain")
    def explain(rec_id: str, u: str = Depends(user)):
        r = store.get_recommendation(db(), u, rec_id)
        if r is None:
            raise HTTPException(404, "Not found")
        cached = store.get_ai(db(), rec_id, "explain")
        if cached and cached.get("source") == "ai":
            return cached
        out = ai.explain(r, provider)
        store.save_ai(db(), rec_id, "explain", out)
        return out

    @app.post("/recommendations/{rec_id}/options")
    def options(rec_id: str, u: str = Depends(user)):
        r = store.get_recommendation(db(), u, rec_id)
        raw = store.get_input(db(), u, rec_id)
        if r is None or raw is None:
            raise HTTPException(404, "Not found")
        snap = store.get_snapshot(db(), r["data"]["snapshot_id"])
        if snap is None:
            raise HTTPException(409, "Original data snapshot is no longer available")
        out = ai.suggest_options(r, raw, snap, pol, date.fromisoformat(r["asof"]), provider)
        store.save_ai(db(), rec_id, "options", out)
        return jsonable(out)

    @app.post("/recommendations/{rec_id}/chat")
    def chat(rec_id: str, body: dict, u: str = Depends(user)):
        msg = str(body.get("message") or "").strip()[:agent.MAX_CHARS]
        if not msg:
            raise HTTPException(422, "message is required")
        hist = [{"role": h["role"], "content": str(h.get("content", ""))[:agent.MAX_CHARS]}
                for h in (body.get("history") or [])[-agent.MAX_HISTORY:]
                if isinstance(h, dict) and h.get("role") in ("user", "assistant")]
        r, raw = store.get_recommendation(db(), u, rec_id), store.get_input(db(), u, rec_id)
        if r is None or raw is None:
            raise HTTPException(404, "Not found")
        snap = store.get_snapshot(db(), r["data"]["snapshot_id"])
        if snap is None:
            raise HTTPException(409, "Original data snapshot is no longer available")
        return jsonable(agent.chat(r, raw, snap, pol, date.fromisoformat(r["asof"]), hist, msg, provider))

    @app.post("/intake/turn")
    def intake_turn(body: dict, u: str = Depends(user)):
        """One step of the conversational intake. Stateless: the client sends back the state it was given."""
        msg = body.get("message")
        return jsonable(intake.turn(body.get("state") if isinstance(body.get("state"), dict) else None,
                                    str(msg)[:600] if msg is not None else None,
                                    body.get("action") if body.get("action") in ("start", "back", "restart") else None,
                                    pol, provider, date.today()))

    @app.delete("/me/data")
    def erase(u: str = Depends(user)):
        return {"deleted_recommendations": store.delete_user_data(db(), u)}

    return app


def _quiet(fn):
    try:
        fn()
    except Exception:
        pass


def _slim(res: dict) -> dict:
    """Drop the bulky per-scheme eligibility log from responses; it stays in storage for audit."""
    out = dict(res)
    if "audit" in out:
        out["audit"] = {k: v for k, v in out["audit"].items() if k != "eligibility_log"}
    return out


app = create_app() if config.get("ENGINE_DATABASE_URL") else None
