"""Run the developer's code on the golden pack in a development database (the database's own behaviour, exactly).

Only on a connection an admin marked as a development sandbox (Settings → Database connections). Each run:
  1. creates a new schema qa_pack_<random> (MySQL: a database),
  2. loads the golden-pack tables into it (packsql.py),
  3. runs the developer's statements in their own dialect, with EVERY table name rewritten into that schema (a
     statement that is not fully understood, dynamic SQL, EXEC, file or server functions are refused before
     anything runs, so the code cannot reach other tables),
  4. reads the output, and
  5. drops the schema and everything in it, also when a statement fails.
Use a login that may create schemas in a development database only, never production.
"""

from __future__ import annotations

import secrets
import time
from pathlib import Path

from sqlglot import exp

from . import dbconn, packsql
from .devcode import CodeError, RunResult, Script, _check_safe, plan

DIALECT = {"sqlserver": "tsql", "snowflake": "snowflake", "postgres": "postgres", "mysql": "mysql"}
EXTRA_FORBIDDEN = (
    "openrowset",
    "openquery",
    "opendatasource",
    "openxml",
    "xp_",
    "sp_",
    "dblink",
    "pg_read",
    "pg_ls",
    "pg_stat_file",
    "lo_",
    "pg_terminate",
    "pg_cancel",
    "load_file",
    "sys_exec",
    "system$",
    "get_presigned",
    "build_scoped",
    "external_",
)


def _table(schema: str, dialect: str):
    def make(name: str) -> exp.Table:
        return exp.Table(this=exp.to_identifier(name, quoted=dialect != "postgres"), db=exp.to_identifier(schema, quoted=False))

    return make


def _timeout(cur, dialect: str, seconds: int) -> None:
    try:
        if dialect == "postgres":
            cur.execute(f"SET statement_timeout = '{int(seconds)}s'")
        elif dialect == "snowflake":
            cur.execute(f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {int(seconds)}")
        elif dialect == "mysql":
            cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {int(seconds) * 1000}")
    except Exception:  # noqa: BLE001 - a missing privilege for the timeout is not a reason to stop
        pass


def _drop(cur, schema: str, dialect: str) -> None:
    if dialect == "mysql":
        cur.execute(f"DROP DATABASE IF EXISTS {packsql.ident(schema, dialect)}")
    elif dialect == "tsql":
        cur.execute(
            "SELECT o.name, o.type FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id "
            f"WHERE s.name = '{schema}' AND o.type IN ('U', 'V')"
        )
        for name, typ in cur.fetchall():
            kind = "VIEW" if str(typ).strip() == "V" else "TABLE"
            cur.execute(f"DROP {kind} IF EXISTS {packsql.qualified(schema, name, dialect)}")
        cur.execute(f"DROP SCHEMA IF EXISTS {packsql.ident(schema, dialect)}")
    else:
        cur.execute(f"DROP SCHEMA IF EXISTS {packsql.ident(schema, dialect)} CASCADE")


def run(
    cfg: dict,
    script: Script,
    mapping: dict[str, str],
    output: str,
    pack_sources: dict[str, Path],
    expected: Path,
    out_path: Path,
    timeout_s: int = 300,
) -> RunResult:
    if not cfg.get("dev_sandbox"):
        raise CodeError(
            f"'{cfg.get('name')}' is not marked as a development sandbox: an admin allows it on Settings → Database connections", 403
        )
    dialect = DIALECT.get(cfg.get("type"))
    if dialect is None:
        raise CodeError(f"Running code on a {cfg.get('type')} connection is not supported")
    if script.dialect != dialect:
        raise CodeError(
            f"The code is read as {script.dialect} SQL but '{cfg.get('name')}' is a {dbconn.TYPES[cfg['type']]['label']} database"
        )
    pl = plan(script, mapping, output, pack_sources)
    table = _table("x", dialect)  # checked first, before anything is created
    prepared = []
    for st in pl.order:
        where = f"{st.file} line {st.line}" if st.line else st.file
        if pl.skipped(st):
            prepared.append((st, where, None))
            continue
        node = _no_temp(pl.prepare(st, table, select_into=dialect == "tsql"))
        _check_safe(node, where, EXTRA_FORBIDDEN)
        if any(
            isinstance(x, exp.Table) and not x.db for x in node.find_all(exp.Table) if x.name and x.name.lower() not in _cte_names(node)
        ):
            raise CodeError(f"{where}: a table name could not be placed in the sandbox schema")
        prepared.append((st, where, node))
    schema = f"qa_pack_{secrets.token_hex(4)}"
    table = _table(schema, dialect)
    log: list[str] = [f"Sandbox schema {schema} on {cfg.get('name')}"]
    t0 = time.perf_counter()
    con = dbconn.connect(cfg, writable=True)
    try:
        if hasattr(con, "autocommit") and not callable(con.autocommit):
            con.autocommit = True
        elif callable(getattr(con, "autocommit", None)):
            con.autocommit(True)
        cur = con.cursor()
        _timeout(cur, dialect, timeout_s)
        created = False
        try:
            cur.execute(packsql.create_schema(schema, dialect))
            created = True
            for alias, path in pack_sources.items():
                for sql in packsql.table_statements(path, schema, f"src__{alias}", dialect):
                    cur.execute(sql)
            if pl.empty_output:
                for sql in packsql.table_statements(expected, schema, pl.flat(pl.out_ref), dialect, with_rows=False):
                    cur.execute(sql)
                log.append(f"{pl.out_ref} is not created by the code: it starts empty, with the expected columns")
            for st, where, _ in prepared:
                if _ is None:
                    log.append(f"{where}: skipped: it writes {st.writes}, which is not part of the check")
                    continue
                node = _no_temp(pl.prepare(st, table, select_into=dialect == "tsql"))
                sql = node.sql(dialect=dialect)
                try:
                    cur.execute(sql)
                except Exception as e:  # noqa: BLE001 - every driver has its own error classes
                    raise CodeError(f"{where}: {dbconn._scrub(e, cfg)[:400]}") from e
                log.append(f"{where}: {st.kind.lower().replace('_', ' ')}{' ' + st.writes if st.writes else ''}")
            cur.execute(pl.output_node(table).sql(dialect=dialect))
            facts = dbconn.cursor_to_parquet(cur, out_path)
        finally:
            if created:
                try:
                    _drop(cur, schema, dialect)
                    log.append(f"Sandbox schema {schema} dropped")
                except Exception as e:  # noqa: BLE001 - reported: the schema may need dropping by hand
                    log.append(f"The sandbox schema {schema} could not be dropped: {dbconn._scrub(e, cfg)[:200]}")
        import pyarrow.parquet as pq

        schema_ = pq.read_schema(out_path)
        return RunResult(facts["rows"], [{"name": f.name, "type": str(f.type)} for f in schema_], log, round(time.perf_counter() - t0, 2))
    finally:
        con.close()


def _cte_names(node: exp.Expression) -> set[str]:
    return {c.alias_or_name.lower() for c in node.find_all(exp.CTE)}


def _no_temp(node: exp.Expression) -> exp.Expression:
    """A temporary table becomes an ordinary table of the sandbox schema (dropped with it at the end)."""
    for c in node.find_all(exp.Create):
        props = c.args.get("properties")
        if props is not None:
            for x in list(props.expressions):
                if isinstance(x, (exp.TemporaryProperty, exp.TransientProperty)):
                    x.pop()
    return node
