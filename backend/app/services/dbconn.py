"""Database connections and SQL tables as sources / targets.

Named connections (SQL Server / Azure SQL / Synapse, Snowflake, PostgreSQL, MySQL / MariaDB) are kept on the
Settings page: the password is stored encrypted (core/secrets.py) and is never returned to the browser or written
to logs. A source or the target can then be read from a table or a read-only SELECT on such a connection: the rows
are fetched once into a Parquet snapshot (with the database's own column types) and go through the same steps as an
uploaded file. Reloading reads the table again (the scheduler does that too).

Each database is reached through its own driver (DB-API): pymssql or pyodbc (an installed "ODBC Driver 17/18 for
SQL Server" is needed for Microsoft Entra ID sign-in), snowflake-connector-python, psycopg, PyMySQL.
"""

from __future__ import annotations

import re
import tempfile
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import sqlglot
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlglot import exp

from ..core.common import audit
from ..core.secrets import decrypt, encrypt
from ..models import AppSetting

TYPES = {
    "sqlserver": {"label": "SQL Server / Azure SQL / Synapse", "port": 1433, "dialect": "tsql"},
    "snowflake": {"label": "Snowflake", "port": None, "dialect": "snowflake"},
    "postgres": {"label": "PostgreSQL", "port": 5432, "dialect": "postgres"},
    "mysql": {"label": "MySQL / MariaDB", "port": 3306, "dialect": "mysql"},
    "sqlite": {"label": "SQLite file (testing)", "port": None, "dialect": "sqlite"},
}
AUTH = {
    "sqlserver": ("password", "entra_password", "entra_interactive", "entra_integrated", "windows"),
    "snowflake": ("password", "externalbrowser"),
    "postgres": ("password",),
    "mysql": ("password",),
    "sqlite": ("none",),
}
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,47}$")
DEFAULT_ROW_LIMIT = 2_000_000
FORBIDDEN = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter, exp.Command, exp.Into, exp.TruncateTable)


class DbError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ connections (Settings)
def _key(name: str) -> str:
    return f"db:{name}"


def public(name: str, v: dict, has_password: bool) -> dict:
    """What the browser may see: everything but the password."""
    return {
        "name": name,
        **{k: v.get(k) for k in FIELDS},
        "label": TYPES.get(v.get("type"), {}).get("label", ""),
        "has_password": has_password,
    }


FIELDS = (
    "dev_sandbox",  # an admin allows the dev code check to create a temporary schema here (development databases only)
    "type",
    "host",
    "port",
    "database",
    "schema",
    "user",
    "auth",
    "warehouse",
    "role",
    "encrypt",
    "trust_server_certificate",
    "sslmode",
)


def list_connections(db: Session) -> list[dict]:
    rows = db.scalars(select(AppSetting).where(AppSetting.key.like("db:%")).order_by(AppSetting.key))
    return [public(r.key[3:], r.value or {}, bool(r.secret_enc)) for r in rows]


def get_connection(db: Session, name: str) -> dict:
    """The full configuration with the decrypted password: internal use only, never return it to a client."""
    r = db.get(AppSetting, _key(name))
    if not r:
        raise DbError(f"There is no database connection called '{name}' (Settings page)", 404)
    pw = decrypt(r.secret_enc) if r.secret_enc else ""
    if r.secret_enc and pw is None:
        raise DbError(f"The saved password of '{name}' cannot be read on this machine (the encryption key changed): enter it again", 409)
    return {"name": name, **(r.value or {}), "password": pw or ""}


def save_connection(db: Session, name: str, data: dict, actor: str) -> dict:
    if not NAME.match(name or ""):
        raise DbError("The connection name must start with a letter and use letters, digits, - or _ (max 48)")
    t = data.get("type")
    if t not in TYPES:
        raise DbError(f"Unknown database type '{t}'; use one of {', '.join(k for k in TYPES if k != 'sqlite')}")
    auth = data.get("auth") or AUTH[t][0]
    if auth not in AUTH[t]:
        raise DbError(f"Sign-in '{auth}' is not available for {TYPES[t]['label']}; use {', '.join(AUTH[t])}")
    v = {k: data.get(k) for k in FIELDS}
    v["type"], v["auth"] = t, auth
    v["host"] = (v.get("host") or "").strip()
    if not v["host"]:
        raise DbError("The account identifier is required" if t == "snowflake" else "The server / host is required")
    if t != "snowflake" and t != "sqlite" and not re.match(r"^[A-Za-z0-9.\-_:\\]+$", v["host"]):
        raise DbError("The server name may only contain letters, digits, '.', '-', '_', ':' and '\\'")
    if v.get("port") not in (None, ""):
        try:
            v["port"] = int(v["port"])
            assert 0 < v["port"] < 65536
        except (TypeError, ValueError, AssertionError) as e:
            raise DbError("The port must be a number between 1 and 65535") from e
    else:
        v["port"] = TYPES[t]["port"]
    v["dev_sandbox"] = bool(data.get("dev_sandbox"))
    if t == "sqlserver":
        v["encrypt"] = True if v.get("encrypt") is None else bool(v["encrypt"])
        v["trust_server_certificate"] = bool(v.get("trust_server_certificate"))
    r = db.get(AppSetting, _key(name))
    if r is None:
        r = AppSetting(key=_key(name), value={}, updated_by=actor)
        db.add(r)
    pw = data.get("password")
    if pw:  # a blank password keeps the saved one
        r.secret_enc = encrypt(pw)
    elif auth in ("externalbrowser", "entra_interactive", "entra_integrated", "windows", "none"):
        r.secret_enc = None
    r.value, r.updated_by = v, actor
    db.flush()
    audit(
        db,
        actor,
        "DB_CONNECTION_SAVED",
        None,
        "SETTINGS",
        name,
        type=t,
        host=v["host"],
        database=v.get("database"),
        password_changed=bool(pw),
    )
    return public(name, v, bool(r.secret_enc))


def delete_connection(db: Session, name: str, actor: str) -> None:
    r = db.get(AppSetting, _key(name))
    if r:
        db.delete(r)
        audit(db, actor, "DB_CONNECTION_DELETED", None, "SETTINGS", name)


# ------------------------------------------------------------------ connecting (one driver per database)
def _scrub(msg: str, cfg: dict) -> str:
    """Driver messages without the password (some drivers echo parts of the connection string)."""
    m = str(msg).splitlines()[0][:400] if msg else "unknown error"
    pw = cfg.get("password")
    return m.replace(pw, "***") if pw else m


def _odbc_driver() -> str | None:
    try:
        import pyodbc
    except Exception:  # noqa: BLE001 - pyodbc or the system ODBC library is not installed
        return None
    names = [d for d in pyodbc.drivers() if "SQL Server" in d]
    for want in ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server"):
        if want in names:
            return want
    return names[0] if names else None


def connect(cfg: dict, writable: bool = False):
    """A DB-API connection for a saved configuration. Read-only, except for the dev code check's sandbox run on a
    connection an admin marked as a development sandbox (devsandbox.py)."""
    t = cfg["type"]
    if writable and not cfg.get("dev_sandbox"):
        raise DbError(f"'{cfg.get('name')}' is not marked as a development sandbox (Settings → Database connections)", 403)
    try:
        if t == "sqlserver":
            drv = _odbc_driver()
            if cfg.get("auth", "password") != "password" or drv:
                if not drv:
                    raise DbError(
                        "Microsoft Entra ID / Windows sign-in needs the 'ODBC Driver 18 for SQL Server' installed on this machine"
                    )
                import pyodbc

                auth = {
                    "entra_password": "Authentication=ActiveDirectoryPassword;",
                    "entra_interactive": "Authentication=ActiveDirectoryInteractive;",
                    "entra_integrated": "Authentication=ActiveDirectoryIntegrated;",
                    "windows": "Trusted_Connection=yes;",
                }.get(cfg.get("auth"), "")
                parts = [
                    f"Driver={{{drv}}};Server=tcp:{cfg['host']},{cfg.get('port') or 1433};",
                    f"Database={{{cfg.get('database') or ''}}};" if cfg.get("database") else "",
                    f"Encrypt={'yes' if cfg.get('encrypt', True) else 'no'};",
                    f"TrustServerCertificate={'yes' if cfg.get('trust_server_certificate') else 'no'};",
                    auth,
                    f"UID={{{cfg.get('user')}}};" if cfg.get("user") and cfg.get("auth") not in ("entra_integrated", "windows") else "",
                    f"PWD={{{cfg.get('password')}}};" if cfg.get("password") and cfg.get("auth") in ("password", "entra_password") else "",
                    "Connection Timeout=20;" + ("" if writable else "ApplicationIntent=ReadOnly;"),
                ]
                return pyodbc.connect("".join(parts), readonly=not writable)
            import pymssql

            return pymssql.connect(
                server=cfg["host"],
                port=str(cfg.get("port") or 1433),
                user=cfg.get("user") or "",
                password=cfg.get("password") or "",
                database=cfg.get("database") or "",
                login_timeout=20,
                timeout=900,
                tds_version="7.4",
                appname="S2T QA Agent",
            )
        if t == "snowflake":
            import snowflake.connector

            kw = {
                "account": cfg["host"],
                "user": cfg.get("user"),
                "warehouse": cfg.get("warehouse") or None,
                "database": cfg.get("database") or None,
                "schema": cfg.get("schema") or None,
                "role": cfg.get("role") or None,
                "login_timeout": 30,
                "network_timeout": 900,
                "application": "S2T_QA_Agent",
            }
            if cfg.get("auth") == "externalbrowser":
                kw["authenticator"] = "externalbrowser"
            else:
                kw["password"] = cfg.get("password")
            return snowflake.connector.connect(**{k: v for k, v in kw.items() if v is not None})
        if t == "postgres":
            import psycopg

            return psycopg.connect(
                host=cfg["host"],
                port=cfg.get("port") or 5432,
                dbname=cfg.get("database") or None,
                user=cfg.get("user") or None,
                password=cfg.get("password") or None,
                connect_timeout=20,
                sslmode=cfg.get("sslmode") or "prefer",
                options="" if writable else "-c default_transaction_read_only=on",
                application_name="S2T QA Agent",
            )
        if t == "mysql":
            import pymysql

            return pymysql.connect(
                host=cfg["host"],
                port=int(cfg.get("port") or 3306),
                user=cfg.get("user") or None,
                password=cfg.get("password") or "",
                database=cfg.get("database") or None,
                connect_timeout=20,
                read_timeout=900,
                charset="utf8mb4",
            )
        if t == "sqlite":
            import sqlite3

            return sqlite3.connect(f"file:{cfg['host']}?mode={'rwc' if writable else 'ro'}", uri=True, timeout=20)
    except DbError:
        raise
    except ImportError as e:
        raise DbError(f"The driver for {TYPES[t]['label']} is not installed: {e}. Run the setup again (start.bat installs it).", 500) from e
    except Exception as e:  # noqa: BLE001 - every driver has its own error classes
        raise DbError(f"Could not connect to {cfg.get('name') or TYPES[t]['label']}: {_scrub(e, cfg)}", 502) from e
    raise DbError(f"Unknown database type {t}")


def test_connection(cfg: dict) -> dict:
    con = connect(cfg)
    try:
        cur = con.cursor()
        q = {
            "sqlserver": "SELECT @@VERSION",
            "snowflake": "SELECT CURRENT_VERSION()",
            "postgres": "SELECT version()",
            "mysql": "SELECT VERSION()",
            "sqlite": "SELECT sqlite_version()",
        }[cfg["type"]]
        cur.execute(q)
        v = str(cur.fetchone()[0]).splitlines()[0][:160]
        return {"ok": True, "server": v}
    except Exception as e:  # noqa: BLE001
        raise DbError(f"Connected, but the test query failed: {_scrub(e, cfg)}", 502) from e
    finally:
        con.close()


def list_tables(cfg: dict, schema: str = "") -> list[dict]:
    """Tables and views the account can see (at most 1000), for picking one."""
    t = cfg["type"]
    if t == "sqlite":
        q, params = "SELECT '' AS s, name, type FROM sqlite_master WHERE type IN ('table','view') ORDER BY name", ()
    else:
        where = "WHERE table_schema NOT IN ('information_schema','pg_catalog','INFORMATION_SCHEMA','sys','mysql','performance_schema')"
        if schema:
            where += " AND table_schema = %s" if t in ("postgres", "mysql", "sqlserver") else " AND table_schema = %s"
        q = f"SELECT table_schema, table_name, table_type FROM information_schema.tables {where} ORDER BY table_schema, table_name"
        params = (schema,) if schema else ()
        if t == "sqlserver" and _odbc_driver():
            q = q.replace("%s", "?")
    con = connect(cfg)
    try:
        cur = con.cursor()
        cur.execute(q, params) if params else cur.execute(q)
        out = []
        for r in cur.fetchmany(1000):
            s, n, typ = r[0], r[1], r[2]
            out.append(
                {
                    "schema": s or "",
                    "name": n,
                    "full_name": f"{s}.{n}" if s else n,
                    "kind": "view" if "VIEW" in str(typ).upper() else "table",
                }
            )
        return out
    except Exception as e:  # noqa: BLE001
        raise DbError(f"Could not list the tables: {_scrub(e, cfg)}", 502) from e
    finally:
        con.close()


# ------------------------------------------------------------------ reading a table or a query
def split_name(name: str, with_quotes: bool = False) -> list:
    """'dbo.orders', '[my db].[dbo].[orders]', '"Sales"."Orders"' -> its parts (dots inside quotes kept).
    with_quotes=True gives (part, was_quoted) pairs: a quoted name keeps its exact case."""
    parts, cur, close, quoted = [], "", None, False
    for ch in name.strip():
        if close:
            if ch == close:
                close = None
            else:
                cur += ch
        elif ch in '["`':
            close, quoted = {"[": "]", '"': '"', "`": "`"}[ch], True
        elif ch == ".":
            parts.append((cur.strip(), quoted))
            cur, quoted = "", False
        else:
            cur += ch
    parts.append((cur.strip(), quoted))
    return parts if with_quotes else [p for p, _ in parts]


def build_sql(cfg: dict, table: str = "", query: str = "") -> str:
    """The SELECT to run: `SELECT * FROM <table>` (names quoted for the database) or a checked read-only query."""
    dialect = TYPES[cfg["type"]]["dialect"]
    if bool(table) == bool(query):
        raise DbError("Give either a table (schema.table) or a query, not both")
    if table:
        qparts = split_name(table, with_quotes=True)
        parts = [p for p, _ in qparts]
        was_quoted = {i: q for i, (_, q) in enumerate(qparts)}
        if not 1 <= len(parts) <= 3 or not all(re.match(r"^[\w$#@ \-]{1,128}$", p) for p in parts):
            raise DbError("The table must be written as table, schema.table or database.schema.table")

        def ident(i: int):  # a plain name stays unquoted (the database's case rules apply); a quoted one keeps its case
            p = parts[i]
            return exp.to_identifier(p, quoted=was_quoted[i] or not re.match(r"^[A-Za-z_][A-Za-z0-9_$]*$", p))

        n = len(parts)
        node = exp.Table(this=ident(n - 1))
        if n >= 2:
            node.set("db", ident(n - 2))
        if n == 3:
            node.set("catalog", ident(0))
        return exp.select("*").from_(node).sql(dialect=dialect)
    try:
        trees = [x for x in sqlglot.parse(query, read=dialect) if x is not None]
    except sqlglot.errors.SqlglotError as e:
        raise DbError(f"The query could not be read: {str(e).splitlines()[0][:200]}") from e
    if len(trees) != 1:
        raise DbError("Give exactly one SELECT statement")
    tree = trees[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Subquery)) and not (isinstance(tree, exp.Query)):
        raise DbError("Only a read-only SELECT query is allowed")
    bad = next((n for n in tree.walk() if isinstance(n, FORBIDDEN)), None)
    if bad is not None:
        raise DbError(f"Only a read-only SELECT query is allowed ({type(bad).__name__.upper()} found)")
    return query.strip().rstrip(";")


def _column(values: list) -> pa.Array:
    """An Arrow column with the database's type where it maps cleanly (numbers, decimals, dates, times, text)."""
    vals = [str(v) if isinstance(v, (bytes, bytearray, memoryview)) or type(v).__name__ == "UUID" else v for v in values]
    try:
        arr = pa.array(vals)
        if pa.types.is_decimal(arr.type) and arr.type.precision > 38:
            arr = pa.array([float(v) if v is not None else None for v in vals], pa.float64())
        return arr
    except (pa.ArrowInvalid, pa.ArrowTypeError, OverflowError):
        return pa.array([None if v is None else str(v) for v in vals], pa.string())


def fetch_to_parquet(cfg: dict, sql: str, out: Path, row_limit: int = DEFAULT_ROW_LIMIT) -> dict:
    """Run the SELECT and write its rows to Parquet. Refuses (rather than truncates) more than row_limit rows."""
    con = connect(cfg)
    try:
        cur = con.cursor()
        try:
            cur.execute(sql)
        except Exception as e:  # noqa: BLE001
            raise DbError(f"The query failed on {cfg.get('name')}: {_scrub(e, cfg)}", 422) from e
        return cursor_to_parquet(cur, out, row_limit)
    finally:
        con.close()


def cursor_to_parquet(cur, out: Path, row_limit: int = DEFAULT_ROW_LIMIT) -> dict:
    """The result set of an executed cursor, as Parquet with a type per column."""
    if not cur.description:
        raise DbError("The query returned no result set")
    names, seen = [], {}
    for d in cur.description:  # unique, non-blank column names
        n = str(d[0] or "").strip() or f"COLUMN_{len(names) + 1}"
        seen[n.upper()] = seen.get(n.upper(), 0) + 1
        names.append(n if seen[n.upper()] == 1 else f"{n}_{seen[n.upper()]}")
    cols: list[list] = [[] for _ in names]
    n = 0
    while True:
        batch = cur.fetchmany(20000)
        if not batch:
            break
        n += len(batch)
        if n > row_limit:
            raise DbError(f"The result has more than {row_limit:,} rows: filter it with a query or raise the row limit", 413)
        for r in batch:
            for i, v in enumerate(r):
                cols[i].append(v)
    table = pa.table({nm: _column(c) for nm, c in zip(names, cols, strict=True)}) if names else pa.table({})
    pq.write_table(table, out)
    return {"rows": n, "columns": names}


def preview(cfg: dict, sql: str, n: int = 20) -> dict:
    con = connect(cfg)
    try:
        cur = con.cursor()
        try:
            cur.execute(sql)
        except Exception as e:  # noqa: BLE001
            raise DbError(f"The query failed: {_scrub(e, cfg)}", 422) from e
        names = [str(d[0]) for d in cur.description or []]
        rows = [{k: _plain(v) for k, v in zip(names, r, strict=False)} for r in cur.fetchmany(n)]
        return {"columns": names, "rows": rows}
    finally:
        con.close()


def _plain(v):
    if v is None or isinstance(v, (int, float, str, bool)):
        return v
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date, time)):
        return v.isoformat()
    return str(v)


def snapshot(db: Session, spec: dict, storage_dir: Path) -> tuple[Path, str, dict]:
    """Read a table / query of a saved connection into a temporary Parquet file. Returns (path, name, facts)."""
    cfg = get_connection(db, spec["connection"])
    sql = build_sql(cfg, spec.get("table") or "", spec.get("query") or "")
    base = re.sub(r"[^A-Za-z0-9_]+", "_", (spec.get("table") or "query").split(".")[-1]).strip("_") or "query"
    tmp = Path(tempfile.mkstemp(dir=storage_dir, suffix=".parquet")[1])
    try:
        facts = fetch_to_parquet(cfg, sql, tmp, int(spec.get("row_limit") or DEFAULT_ROW_LIMIT))
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return tmp, f"{base}.parquet", {**facts, "sql": sql, "database": TYPES[cfg["type"]]["label"]}


def source_uri(spec: dict) -> str:
    return f"sql://{spec['connection']}/{spec.get('table') or 'query'}"


def add_dataset(db: Session, run, role: str, spec: dict, actor: str, label: str = "", alias: str = ""):
    """A source or the target read from a SQL table / query (a Parquet snapshot of its rows)."""
    from ..config import get_settings
    from . import runs as run_svc

    spec = {k: spec.get(k) for k in ("connection", "table", "query", "row_limit") if spec.get(k)}
    tmp, name, facts = snapshot(db, spec, get_settings().storage_dir)
    what = spec.get("table") or "query"
    if role == "SOURCE" and not alias:
        alias = re.sub(r"[^A-Za-z0-9_]", "_", split_name(spec["table"])[-1] if spec.get("table") else "query").lower()
    ds = run_svc.upload_dataset(db, run, tmp, name, role, actor, label or f"{what} ({spec['connection']})", alias, {}, source_uri(spec))
    ds.file_format = "sql"
    ds.filename = f"{what} @ {spec['connection']}"[:255]
    ds.parse_info = {
        **(ds.parse_info or {}),
        "format": "sql",
        "readable": True,
        "delimiter": None,
        "header": True,
        "sql": spec,
        "query_run": facts["sql"],
        "database": facts["database"],
    }
    audit(
        db,
        actor,
        "DATASET_READ_FROM_DATABASE",
        run.id,
        "DATASET",
        ds.id,
        connection=spec["connection"],
        table=spec.get("table"),
        rows=facts["rows"],
    )
    return ds
