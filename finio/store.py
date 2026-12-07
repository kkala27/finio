"""Engine-owned tables in a LOCAL Postgres (never in the source Finio DB)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import (Column, DateTime, MetaData, String, Table, Text, create_engine, delete, func, insert,
                        select, text)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert

from . import config
from .money import jsonable

md = MetaData()
now = lambda: datetime.now(timezone.utc)  # noqa: E731

data_snapshot = Table("data_snapshot", md,
                      Column("snapshot_id", String, primary_key=True), Column("asof", String, nullable=False),
                      Column("quality", String, nullable=False), Column("created_at", DateTime(timezone=True), default=now),
                      Column("body", JSONB, nullable=False))
consent = Table("consent", md,
                Column("id", String, primary_key=True), Column("user_id", String, index=True),
                Column("recommendation_id", String), Column("granted_at", DateTime(timezone=True), default=now),
                Column("policy_version", String))
recommendation = Table("recommendation", md,
                       Column("recommendation_id", String, primary_key=True), Column("user_id", String, index=True),
                       Column("status", String), Column("snapshot_id", String), Column("policy_version", String),
                       Column("created_at", DateTime(timezone=True), default=now),
                       Column("input", JSONB, nullable=False), Column("result", JSONB, nullable=False))
audit_event = Table("audit_event", md,
                    Column("id", String, primary_key=True), Column("user_id", String, index=True),
                    Column("event", String), Column("detail", Text), Column("at", DateTime(timezone=True), default=now))


ai_output = Table("ai_output", md,
                  Column("id", String, primary_key=True), Column("recommendation_id", String, index=True),
                  Column("kind", String), Column("created_at", DateTime(timezone=True), default=now),
                  Column("payload", JSONB, nullable=False))


workflow_event = Table("workflow_event", md,
                       Column("id", String, primary_key=True), Column("recommendation_id", String, index=True),
                       Column("user_id", String), Column("role", String), Column("action", String),
                       Column("at", DateTime(timezone=True), default=now), Column("detail", JSONB, nullable=False))
chat_log = Table("chat_log", md,
                 Column("id", String, primary_key=True), Column("recommendation_id", String, index=True),
                 Column("user_id", String), Column("at", DateTime(timezone=True), default=now),
                 Column("payload", JSONB, nullable=False))


def make_engine(url: str | None = None):
    e = create_engine(url or config.get("ENGINE_DATABASE_URL"))
    md.create_all(e)
    return e


def audit(conn, user: str, event: str, detail: str = "") -> None:
    import uuid
    conn.execute(insert(audit_event).values(id=uuid.uuid4().hex, user_id=user, event=event, detail=detail))


def save_snapshot(engine, snap: dict) -> None:
    with engine.begin() as c:
        stmt = pg_insert(data_snapshot).values(snapshot_id=snap["snapshot_id"], asof=snap["asof"],
                                               quality=snap["quality"], body=snap)
        c.execute(stmt.on_conflict_do_nothing(index_elements=["snapshot_id"]))


def latest_snapshot(engine) -> dict | None:
    with engine.connect() as c:
        row = c.execute(select(data_snapshot.c.body).order_by(data_snapshot.c.asof.desc(),
                                                              data_snapshot.c.created_at.desc()).limit(1)).first()
    return row[0] if row else None


def _uid() -> str:
    import uuid
    return uuid.uuid4().hex


def _row(c, rec_id: str):
    return c.execute(select(recommendation.c.result, recommendation.c.input)
                     .where(recommendation.c.recommendation_id == rec_id)).first()


def _visible(result: dict, actor: dict) -> bool:
    owner = result.get("owner")
    return bool(owner) and (actor["role"] == "reviewer" or owner["org"] == actor["org"])


def save_recommendation(engine, actor: dict, raw: dict, result: dict) -> dict | None:
    """First write wins, so a stored record never changes. Returns the stored result, or None on an ownership clash."""
    res = jsonable({**result, "owner": {"user": actor["user"], "org": actor["org"]}})
    with engine.begin() as c:
        stmt = pg_insert(recommendation).values(
            recommendation_id=res["recommendation_id"], user_id=actor["user"], status=res["status"],
            snapshot_id=res["data"]["snapshot_id"], policy_version=res["policy"]["version"], input=jsonable(raw), result=res)
        new = c.execute(stmt.on_conflict_do_nothing(index_elements=["recommendation_id"])).rowcount
        if new and raw.get("consent") is True:
            c.execute(insert(consent).values(id=_uid(), user_id=actor["user"], recommendation_id=res["recommendation_id"],
                                             policy_version=res["policy"]["version"]))
        audit(c, actor["user"], "recommendation_requested", f"{res['recommendation_id']} {res['status']}")
        stored = _row(c, res["recommendation_id"])[0]
    return stored if _visible(stored, actor) else None


def get_recommendation(engine, actor: dict, rec_id: str) -> dict | None:
    with engine.connect() as c:
        row = _row(c, rec_id)
    return row[0] if row and _visible(row[0], actor) else None


def get_input(engine, actor: dict, rec_id: str) -> dict | None:
    with engine.connect() as c:
        row = _row(c, rec_id)
    return row[1] if row and _visible(row[0], actor) else None


def list_recommendations(engine, actor: dict, limit: int = 30) -> list[dict]:
    with engine.connect() as c:
        rows = c.execute(select(recommendation.c.result, recommendation.c.created_at)
                         .order_by(recommendation.c.created_at.desc()).limit(500)).all()
    return [{"result": r, "created_at": at} for r, at in rows if _visible(r, actor)][:limit]


def add_event(engine, rec_id: str, actor: dict, action: str, detail: dict) -> None:
    with engine.begin() as c:
        c.execute(insert(workflow_event).values(id=_uid(), recommendation_id=rec_id, user_id=actor["user"],
                                                role=actor["role"], action=action, detail=jsonable(detail)))
        audit(c, actor["user"], f"workflow_{action}", rec_id)


def events(engine, rec_id: str) -> list[dict]:
    with engine.connect() as c:
        rows = c.execute(select(workflow_event).where(workflow_event.c.recommendation_id == rec_id)
                         .order_by(workflow_event.c.at)).mappings().all()
    return [{"user": r["user_id"], "role": r["role"], "action": r["action"], "at": r["at"].isoformat(), "detail": r["detail"]} for r in rows]


def log_chat(engine, rec_id: str, actor: dict, payload: dict) -> None:
    with engine.begin() as c:
        c.execute(insert(chat_log).values(id=_uid(), recommendation_id=rec_id, user_id=actor["user"], payload=jsonable(payload)))


def delete_user_data(engine, user: str) -> dict:
    """Erases drafts only. Records that entered review are kept for the regulatory retention period."""
    with engine.begin() as c:
        ids = [r[0] for r in c.execute(select(recommendation.c.recommendation_id).where(recommendation.c.user_id == user))]
        kept = {r[0] for r in c.execute(select(workflow_event.c.recommendation_id).where(workflow_event.c.recommendation_id.in_(ids)))}
        gone = [i for i in ids if i not in kept]
        for table in (ai_output, chat_log, consent, recommendation):
            c.execute(delete(table).where(table.c.recommendation_id.in_(gone)))
        audit(c, user, "draft_data_deleted", f"{len(gone)} deleted, {len(kept)} retained")
    return {"deleted_drafts": len(gone), "retained_records": len(kept)}


def purge_older_than(engine, days: int) -> int:
    """Retention job: removes inputs/results older than `days`. Audit events are kept without payloads."""
    cutoff = now() - timedelta(days=days)
    with engine.begin() as c:
        old = [r[0] for r in c.execute(select(recommendation.c.recommendation_id).where(recommendation.c.created_at < cutoff))]
        for table in (ai_output, chat_log, consent, workflow_event):
            c.execute(delete(table).where(table.c.recommendation_id.in_(old)))
        n = c.execute(delete(recommendation).where(recommendation.c.recommendation_id.in_(old))).rowcount
        audit(c, "system", "retention_purge", f"{n} older than {days}d")
    return n


def get_snapshot(engine, snapshot_id: str) -> dict | None:
    with engine.connect() as c:
        row = c.execute(select(data_snapshot.c.body).where(data_snapshot.c.snapshot_id == snapshot_id)).first()
    return row[0] if row else None


def save_ai(engine, rec_id: str, kind: str, payload: dict) -> None:
    with engine.begin() as c:
        stmt = pg_insert(ai_output).values(id=f"{rec_id}:{kind}", recommendation_id=rec_id, kind=kind,
                                           payload=jsonable(payload))
        c.execute(stmt.on_conflict_do_update(index_elements=["id"], set_={"payload": jsonable(payload)}))


def get_ai(engine, rec_id: str, kind: str) -> dict | None:
    with engine.connect() as c:
        row = c.execute(select(ai_output.c.payload).where(ai_output.c.id == f"{rec_id}:{kind}")).first()
    return row[0] if row else None
