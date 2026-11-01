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


def save_recommendation(engine, user: str, raw: dict, result: dict) -> None:
    import uuid
    res = jsonable(result)
    with engine.begin() as c:
        stmt = pg_insert(recommendation).values(
            recommendation_id=res["recommendation_id"], user_id=user, status=res["status"],
            snapshot_id=res["data"]["snapshot_id"], policy_version=res["policy"]["version"], input=jsonable(raw),
            result=res)
        c.execute(stmt.on_conflict_do_update(index_elements=["recommendation_id"],
                                             set_={"result": res, "status": res["status"]}))
        if raw.get("consent") is True:
            c.execute(insert(consent).values(id=uuid.uuid4().hex, user_id=user,
                                             recommendation_id=res["recommendation_id"],
                                             policy_version=res["policy"]["version"]))
        audit(c, user, "recommendation_created", f"{res['recommendation_id']} {res['status']}")


def get_recommendation(engine, user: str, rec_id: str) -> dict | None:
    with engine.connect() as c:
        row = c.execute(select(recommendation.c.result).where(recommendation.c.recommendation_id == rec_id,
                                                              recommendation.c.user_id == user)).first()
    return row[0] if row else None


def delete_user_data(engine, user: str) -> int:
    with engine.begin() as c:
        ids = [r[0] for r in c.execute(select(recommendation.c.recommendation_id).where(recommendation.c.user_id == user))]
        c.execute(delete(ai_output).where(ai_output.c.recommendation_id.in_(ids)))
        n = c.execute(delete(recommendation).where(recommendation.c.user_id == user)).rowcount
        c.execute(delete(consent).where(consent.c.user_id == user))
        audit(c, user, "user_data_deleted", f"{n} recommendation(s)")
    return n


def purge_older_than(engine, days: int) -> int:
    """Retention job: removes stored inputs/results older than `days`. Audit events are kept without payloads."""
    cutoff = now() - timedelta(days=days)
    with engine.begin() as c:
        old = [r[0] for r in c.execute(select(recommendation.c.recommendation_id).where(recommendation.c.created_at < cutoff))]
        c.execute(delete(ai_output).where(ai_output.c.recommendation_id.in_(old)))
        n = c.execute(delete(recommendation).where(recommendation.c.created_at < cutoff)).rowcount
        c.execute(delete(consent).where(consent.c.granted_at < cutoff))
        audit(c, "system", "retention_purge", f"{n} older than {days}d")
    return n


def get_input(engine, user: str, rec_id: str) -> dict | None:
    with engine.connect() as c:
        row = c.execute(select(recommendation.c.input).where(recommendation.c.recommendation_id == rec_id,
                                                             recommendation.c.user_id == user)).first()
    return row[0] if row else None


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
