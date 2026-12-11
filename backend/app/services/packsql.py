"""SQL scripts that load golden-pack tables into a database: CREATE TABLE plus INSERT batches, per SQL dialect.

Used for the load scripts in the pack download (so a developer loads the pack in one step, with blanks, nulls,
dates and accents exactly as the agent uses them) and by the sandbox run on a development database (devsandbox.py).
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import duckdb

DIALECTS = {
    "tsql": "SQL Server / Azure SQL / Synapse",
    "snowflake": "Snowflake",
    "postgres": "PostgreSQL / Redshift",
    "mysql": "MySQL / MariaDB",
    "spark": "Databricks / Spark SQL",
}
FILES = {"tsql": "sqlserver.sql", "snowflake": "snowflake.sql", "postgres": "postgres.sql", "mysql": "mysql.sql", "spark": "databricks.sql"}
SIMPLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
BATCH = 500  # SQL Server accepts at most 1000 rows in one VALUES list


def ident(name: str, dialect: str) -> str:
    if dialect == "tsql":
        return "[" + name.replace("]", "]]") + "]"
    if dialect in ("mysql", "spark"):
        return "`" + name.replace("`", "``") + "`"
    # PostgreSQL / Snowflake: plain names stay unquoted so the database's own case rules apply, like in the dev code
    return name if SIMPLE.match(name) else '"' + name.replace('"', '""') + '"'


def qualified(schema: str | None, table: str, dialect: str) -> str:
    return f"{ident(schema, dialect)}.{ident(table, dialect)}" if schema else ident(table, dialect)


def _text_len(n: int) -> int:
    for k in (50, 255, 1000, 4000):
        if n <= k:
            return k
    return 4000


def col_type(duck: str, max_len: int, dialect: str) -> str:
    t = duck.upper()
    base = t.split("(")[0]
    if base in ("VARCHAR", "TEXT", "STRING", "CHAR", "UUID"):
        n = _text_len(max_len)
        return {"tsql": f"NVARCHAR({n})", "spark": "STRING"}.get(dialect, f"VARCHAR({n})")
    if base in ("TINYINT", "SMALLINT", "INTEGER", "UTINYINT", "USMALLINT"):
        return "NUMBER(38,0)" if dialect == "snowflake" else "INT"
    if base in ("BIGINT", "HUGEINT", "UINTEGER", "UBIGINT"):
        return "NUMBER(38,0)" if dialect == "snowflake" else "BIGINT"
    if base == "DECIMAL":
        m = re.search(r"\((\d+),\s*(\d+)\)", t)
        p, s = (m.group(1), m.group(2)) if m else ("18", "4")
        return f"NUMBER({p},{s})" if dialect == "snowflake" else f"DECIMAL({p},{s})"
    if base in ("DOUBLE", "FLOAT", "REAL"):
        return {"tsql": "FLOAT", "postgres": "DOUBLE PRECISION", "snowflake": "FLOAT", "mysql": "DOUBLE", "spark": "DOUBLE"}[dialect]
    if base == "DATE":
        return "DATE"
    if base.startswith("TIMESTAMP"):
        return {"tsql": "DATETIME2", "snowflake": "TIMESTAMP_NTZ", "mysql": "DATETIME(6)"}.get(dialect, "TIMESTAMP")
    if base == "BOOLEAN":
        return "BIT" if dialect == "tsql" else "BOOLEAN"
    if base == "TIME":
        return "TIME"
    n = _text_len(max_len)
    return {"tsql": f"NVARCHAR({n})", "spark": "STRING"}.get(dialect, f"VARCHAR({n})")


def literal(v, dialect: str) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return ("1" if v else "0") if dialect == "tsql" else ("TRUE" if v else "FALSE")
    if isinstance(v, (int, Decimal)):
        return str(v)
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return "NULL"
        return repr(v)
    if isinstance(v, datetime):
        s = v.isoformat(sep=" ")
        return f"'{s}'" if dialect == "tsql" else f"TIMESTAMP '{s}'"
    if isinstance(v, date):
        return f"'{v.isoformat()}'" if dialect == "tsql" else f"DATE '{v.isoformat()}'"
    s = str(v).replace("'", "''")
    if dialect == "mysql":
        s = s.replace("\\", "\\\\")
    return f"N'{s}'" if dialect == "tsql" else f"'{s}'"


def table_statements(parquet: Path, schema: str | None, table: str, dialect: str, with_rows: bool = True) -> list[str]:
    """DROP + CREATE TABLE + INSERT batches for one Parquet file."""
    with duckdb.connect(":memory:") as c:
        c.execute("CREATE VIEW t AS SELECT * FROM read_parquet('" + str(parquet).replace("'", "''") + "')")
        cols = [(r[0], r[1]) for r in c.execute("DESCRIBE t").fetchall()]
        lens = {}
        for n, typ in cols:
            if typ.upper().split("(")[0] in ("VARCHAR",):
                q = '"' + n.replace('"', '""') + '"'
                lens[n] = c.execute(f"SELECT COALESCE(MAX(LENGTH({q})), 1) FROM t").fetchone()[0]
        rows = c.execute("SELECT * FROM t").fetchall() if with_rows else []
    name = qualified(schema, table, dialect)
    out = [f"DROP TABLE IF EXISTS {name}"]
    defs = ",\n  ".join(f"{ident(n, dialect)} {col_type(t, lens.get(n, 1), dialect)}" for n, t in cols)
    out.append(f"CREATE TABLE {name} (\n  {defs}\n)")
    names = ", ".join(ident(n, dialect) for n, _ in cols)
    for i in range(0, len(rows), BATCH):
        vals = ",\n  ".join("(" + ", ".join(literal(v, dialect) for v in r) + ")" for r in rows[i : i + BATCH])
        out.append(f"INSERT INTO {name} ({names}) VALUES\n  {vals}")
    return out


def create_schema(schema: str, dialect: str) -> str:
    if dialect == "tsql":
        return f"IF SCHEMA_ID('{schema}') IS NULL EXEC('CREATE SCHEMA {ident(schema, dialect)}')"
    if dialect == "mysql":
        return f"CREATE DATABASE IF NOT EXISTS {ident(schema, dialect)}"
    return f"CREATE SCHEMA IF NOT EXISTS {ident(schema, dialect)}"


def load_script(tables: dict[str, Path], dialect: str, header: str, schema: str = "qa_pack") -> str:
    """The whole script: create the schema, then every table with its rows."""
    lines = [
        f"-- {header}",
        f"-- {DIALECTS[dialect]}: creates the golden-pack tables in the schema {schema} (change the name to suit).",
        "",
    ]
    stmts = [create_schema(schema, dialect)]
    for table, path in tables.items():
        stmts += table_statements(path, schema, table, dialect)
    sep = ";\nGO\n" if dialect == "tsql" else ";\n"
    return "\n".join(lines) + sep.join(stmts) + ";\n"
