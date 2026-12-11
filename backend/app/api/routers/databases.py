"""Database connections (Settings page, admins) and sources / targets read from SQL tables or queries."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...services import dbconn
from ...services import runs as run_svc
from ..deps import DB, Admin, Analyst, Viewer, after_change, get_run, row

router = APIRouter()


def _call(fn, *a, **k):
    try:
        return fn(*a, **k)
    except dbconn.DbError as e:
        raise HTTPException(e.status, str(e)) from e
    except run_svc.WorkflowError as e:
        raise HTTPException(e.status, str(e)) from e


class ConnectionBody(BaseModel):
    type: str
    host: str = Field(default="", max_length=255)
    port: int | str | None = None
    database: str = Field(default="", max_length=128)
    schema_: str = Field(default="", max_length=128, alias="schema")
    user: str = Field(default="", max_length=255)
    password: str = Field(default="", max_length=1024)  # write-only: never returned
    auth: str = Field(default="", max_length=32)
    warehouse: str = Field(default="", max_length=128)
    role: str = Field(default="", max_length=128)
    encrypt: bool | None = None
    trust_server_certificate: bool | None = None
    sslmode: str = Field(default="", max_length=16)
    dev_sandbox: bool | None = None  # the dev code check may create a temporary schema here (development databases only)

    model_config = {"populate_by_name": True}


def _body(b: ConnectionBody) -> dict:
    d = b.model_dump(by_alias=True)
    return d


@router.get("/settings/databases")
def connections(db: DB, p: Analyst):
    """Saved connections without passwords; the database types this app can read."""
    return {
        "connections": dbconn.list_connections(db),
        "types": {k: v["label"] for k, v in dbconn.TYPES.items() if k != "sqlite"},
        "auth": dbconn.AUTH,
    }


@router.put("/settings/databases/{name}")
def save_connection(name: str, body: ConnectionBody, db: DB, p: Admin):
    out = _call(dbconn.save_connection, db, name, _body(body), p.user)
    db.commit()
    return out


@router.delete("/settings/databases/{name}")
def delete_connection(name: str, db: DB, p: Admin):
    dbconn.delete_connection(db, name, p.user)
    db.commit()
    return {"deleted": name}


@router.post("/settings/databases/{name}/test")
def test_connection(name: str, db: DB, p: Analyst):
    return _call(lambda: dbconn.test_connection(dbconn.get_connection(db, name)))


@router.get("/settings/databases/{name}/tables")
def tables(name: str, db: DB, p: Analyst, schema: str = ""):
    return _call(lambda: dbconn.list_tables(dbconn.get_connection(db, name), schema))


class SqlSource(BaseModel):
    connection: str = Field(max_length=48)
    table: str = Field(default="", max_length=400)
    query: str = Field(default="", max_length=20000)
    row_limit: int = Field(default=dbconn.DEFAULT_ROW_LIMIT, ge=1, le=20_000_000)
    alias: str = Field(default="", max_length=64)
    label: str = Field(default="", max_length=200)


@router.post("/runs/{run_id}/datasets/sql/preview")
def sql_preview(run_id: str, body: SqlSource, db: DB, p: Viewer):
    """The first 20 rows of the table / query (nothing is stored)."""
    get_run(db, run_id, p)

    def go():
        cfg = dbconn.get_connection(db, body.connection)
        return {**dbconn.preview(cfg, dbconn.build_sql(cfg, body.table, body.query)), "sql": dbconn.build_sql(cfg, body.table, body.query)}

    return _call(go)


def _add(run_id: str, role: str, body: SqlSource, db, p):
    run = get_run(db, run_id, p)
    ds = _call(dbconn.add_dataset, db, run, role, body.model_dump(), p.user, body.label, body.alias if role == "SOURCE" else "")
    db.flush()
    if run.mode == "STANDALONE":
        after_change(db, run, p.user)
    db.commit()
    return row(ds)


@router.post("/runs/{run_id}/datasets/sources/sql")
def source_from_sql(run_id: str, body: SqlSource, db: DB, p: Analyst):
    return _add(run_id, "SOURCE", body, db, p)


@router.post("/runs/{run_id}/datasets/target/sql")
def target_from_sql(run_id: str, body: SqlSource, db: DB, p: Analyst):
    return _add(run_id, "TARGET", body, db, p)


class PreviewBody(BaseModel):
    table: str = Field(default="", max_length=400)
    query: str = Field(default="", max_length=20000)


@router.post("/settings/databases/{name}/preview")
def connection_preview(name: str, body: PreviewBody, db: DB, p: Analyst):
    """The first 20 rows of a table / query on a saved connection (nothing is stored)."""

    def go():
        cfg = dbconn.get_connection(db, name)
        sql = dbconn.build_sql(cfg, body.table, body.query)
        return {**dbconn.preview(cfg, sql), "sql": sql}

    return _call(go)
