"""The developer's SQL / dbt code: read it, run it on the golden pack here, and point to the lines behind a failure.

Sources of the code: files uploaded (.sql, or a .zip of them), SQL pasted in the browser, or files read from a
linked repository at a branch / commit (repos.py, read-only). Nothing is ever run on a real database: every
statement is translated (sqlglot) from the developer's dialect into DuckDB and run in an in-memory database that
only holds the golden pack, with file and network access switched off.

Supported:
  plain SQL      SELECT / CTE / CREATE TABLE|VIEW (AS) / SELECT INTO / temp tables / INSERT / UPDATE / DELETE /
                 MERGE / TRUNCATE / DROP, in SQL Server, Snowflake, PostgreSQL, MySQL, Spark SQL, BigQuery or DuckDB
  procedures     the body of a CREATE PROCEDURE without parameters or variables (the wrapper, GO, SET NOCOUNT,
                 transactions, PRINT, TRY blocks are ignored)
  dbt            models with ref(), source(), config(), var() with a default, is_incremental() (run as a full
                 load); other macros must be compiled first (dbt compile), the compiled files work as plain SQL
Not supported (upload the pipeline's output instead): dynamic SQL, variables and parameters, cursors, loops.

Line numbers: the code is never reformatted before it is read: anything that is skipped is blanked out with spaces,
so every line number reported is the line in the developer's own file.
"""

from __future__ import annotations

import hashlib
import io
import re
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import duckdb
import pyarrow.parquet as pq
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from ..config import get_settings
from .transform.sql_exec import FORBIDDEN_FUNC_PREFIXES

DIALECTS = {
    "tsql": "SQL Server / Azure SQL / Synapse",
    "snowflake": "Snowflake",
    "postgres": "PostgreSQL / Redshift",
    "mysql": "MySQL / MariaDB",
    "spark": "Spark SQL / Databricks",
    "bigquery": "BigQuery",
    "duckdb": "DuckDB",
}
KINDS = ("SQL", "DBT")
MAX_FILES = 300
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_STATEMENTS = 2000
CODE_EXT = (".sql",)
EXTRA_EXT = (".yml", ".yaml")
ALLOWED = (
    exp.Select,
    exp.Union,
    exp.Except,
    exp.Intersect,
    exp.Create,
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Drop,
    exp.TruncateTable,
    exp.Alter,
)
SKIP_LINE = re.compile(
    r"^\s*(GO|SET\s+(NOCOUNT|XACT_ABORT|ANSI_\w+|QUOTED_IDENTIFIER|ARITHABORT|DATEFORMAT|LANGUAGE|TRANSACTION\s+ISOLATION\s+LEVEL)\b.*"
    r"|BEGIN\s+(TRAN|TRANSACTION|DISTRIBUTED\s+TRAN)\b.*|COMMIT(\s+(TRAN|TRANSACTION|WORK))?\b.*|ROLLBACK\b.*|PRINT\b.*"
    r"|RETURN\s*;?|USE\s+(WAREHOUSE|ROLE|SCHEMA|DATABASE)?\s*[\w\[\]\".]+\s*;?|ALTER\s+SESSION\b.*|BEGIN\s+TRY|END\s+TRY)\s*;?\s*$",
    re.I,
)


class CodeError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class CodeFile:
    path: str
    text: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


# ------------------------------------------------------------------ reading files
def clean_path(name: str) -> str:
    parts = [p for p in PurePosixPath(name.replace("\\", "/")).parts if p not in ("", ".", "/")]
    if any(p == ".." for p in parts) or not parts:
        raise CodeError(f"Invalid file name: {name}")
    return "/".join(parts)[:300]


def _decode(raw: bytes, name: str) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            t = raw.decode(enc)
            if "\x00" not in t:
                return t.replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            continue
    raise CodeError(f"{name} is not a text file")


def read_uploads(items: list[tuple[str, bytes]]) -> list[CodeFile]:
    """.sql files and .zip archives of them (dbt projects included); other files are ignored."""
    out: dict[str, CodeFile] = {}
    total = 0

    def add(name: str, raw: bytes) -> None:
        nonlocal total
        low = name.lower()
        if not low.endswith(CODE_EXT + EXTRA_EXT):
            return
        if "/target/run/" in "/" + low or "/dbt_packages/" in "/" + low or "/.git/" in "/" + low:
            return
        if len(raw) > MAX_FILE_BYTES:
            raise CodeError(f"{name} is larger than 2 MB")
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            raise CodeError("The code is larger than 20 MB: upload only the files of this transformation")
        p = clean_path(name)
        out[p] = CodeFile(p, _decode(raw, p))
        if len(out) > MAX_FILES:
            raise CodeError(f"More than {MAX_FILES} files: upload only the files of this transformation")

    for name, raw in items:
        if name.lower().endswith(".zip"):
            try:
                z = zipfile.ZipFile(io.BytesIO(raw))
            except zipfile.BadZipFile as e:
                raise CodeError(f"{name} is not a valid zip file") from e
            for info in z.infolist():
                if not info.is_dir():
                    if info.file_size > MAX_FILE_BYTES and info.filename.lower().endswith(CODE_EXT):
                        raise CodeError(f"{info.filename} is larger than 2 MB")
                    add(info.filename, z.read(info) if info.filename.lower().endswith(CODE_EXT + EXTRA_EXT) else b"")
        else:
            add(name, raw)
    files = [f for f in out.values() if f.path.lower().endswith(CODE_EXT)]
    if not files:
        raise CodeError("No .sql file was found: upload .sql files, or a .zip of the project")
    return sorted(out.values(), key=lambda f: f.path)


def save_files(folder: Path, files: list[CodeFile]) -> None:
    for f in files:
        dst = folder.joinpath(*f.path.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(f.text, encoding="utf-8")


def load_files(folder: Path, listing: list[dict]) -> list[CodeFile]:
    return [CodeFile(x["path"], folder.joinpath(*x["path"].split("/")).read_text(encoding="utf-8")) for x in listing]


# ------------------------------------------------------------------ detecting kind and dialect
def guess_kind(files: list[CodeFile]) -> str:
    sql = [f for f in files if f.path.lower().endswith(".sql")]
    if any(f.path.lower().endswith("dbt_project.yml") for f in files):
        return "DBT"
    if any(re.search(r"\{\{\s*(ref|source)\s*\(", f.text) for f in sql):
        return "DBT"
    return "SQL"


def guess_dialect(files: list[CodeFile]) -> str:
    text = "\n".join(f.text for f in files if f.path.lower().endswith(".sql"))[:400_000]
    score = {
        "tsql": len(
            re.findall(r"\bGO\b|\[[A-Za-z_][\w ]*\]|#\w+|\bTOP\s+\d|\bISNULL\s*\(|\bGETDATE\s*\(|\bNVARCHAR\b|\bNOLOCK\b", text, re.I)
        ),
        "snowflake": len(
            re.findall(r"\bIFF\s*\(|\bQUALIFY\b|\bNVL\s*\(|\bVARIANT\b|\bCREATE\s+OR\s+REPLACE\s+TRANSIENT\b|\bTO_VARCHAR\b", text, re.I)
        ),
        "postgres": len(re.findall(r"::\w+|\bILIKE\b|\bSERIAL\b|\bTEXT\[\]|\bNOW\s*\(\)", text, re.I)) // 2,
        "mysql": len(re.findall(r"`\w+`|\bIFNULL\s*\(|\bAUTO_INCREMENT\b", text, re.I)),
        "spark": len(re.findall(r"\bUSING\s+DELTA\b|\bINSERT\s+OVERWRITE\b|\bLATERAL\s+VIEW\b", text, re.I)),
        "bigquery": len(re.findall(r"`[\w-]+\.[\w-]+\.[\w-]+`|\bSAFE_CAST\b|\bSTRUCT<", text, re.I)),
    }
    best = max(score, key=score.get)
    return best if score[best] else "tsql"


# ------------------------------------------------------------------ preprocessing (blanking only: line numbers stay)
def _blank(s: str) -> str:
    return re.sub(r"[^\n]", " ", s)


def _strip_procedure(text: str) -> str:
    m = re.search(r"^\s*CREATE\s+(OR\s+(ALTER|REPLACE)\s+)?PROC(EDURE)?\s+[^\n]*?(\([^)]*\))?[\s\S]*?\bAS\b", text, re.I | re.M)
    if not m:
        return text
    head = text[m.start() : m.end()]
    if re.search(r"@\w+\s+\w+", head.split("AS")[0], re.I) and re.search(r"PROC(EDURE)?\s+[\w.\[\]\"]+\s*\(?\s*@", head, re.I):
        raise CodeError("The procedure has parameters: run it in your environment on the golden pack and upload its output instead")
    text = text[: m.start()] + _blank(head) + text[m.end() :]
    b = re.search(r"\A[\s;]*BEGIN\b", text[m.end() :], re.I)
    if b:
        start = m.end() + b.start()
        end_m = list(re.finditer(r"\bEND\b[\s;]*\Z", text, re.I))
        text = text[:start] + _blank(text[start : m.end() + b.end()]) + text[m.end() + b.end() :]
        if end_m:
            e = end_m[-1]
            text = text[: e.start()] + _blank(text[e.start() : e.end()]) + text[e.end() :]
    return text


def preprocess_sql(text: str) -> str:
    """Blank out what is not part of the transformation: GO, SET NOCOUNT, transactions, PRINT, the procedure wrapper,
    CATCH blocks. Every line keeps its number."""
    text = re.sub(r"BEGIN\s+CATCH\b[\s\S]*?END\s+CATCH\s*;?", lambda m: _blank(m.group(0)), text, flags=re.I)
    lines = text.split("\n")
    text = "\n".join((";" + " " * (len(ln) - 1) if ln.strip() else ln) if SKIP_LINE.match(ln) else ln for ln in lines)
    return _strip_procedure(text)


JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
INCREMENTAL = re.compile(
    r"\{%-?\s*if\s+(not\s+)?is_incremental\(\)\s*-?%\}([\s\S]*?)(\{%-?\s*else\s*-?%\}([\s\S]*?))?\{%-?\s*endif\s*-?%\}", re.I
)


def render_dbt(text: str, path: str) -> tuple[str, list[str]]:
    """dbt model -> SQL with the same line numbers. Returns (sql, refs)."""
    refs: list[str] = []

    def inc(m: re.Match) -> str:
        neg, body, other = m.group(1), m.group(2), m.group(4) or ""
        keep = body if neg else other  # a full load: is_incremental() is false
        start = m.group(0).find(body) if keep is body else (m.group(0).rfind(other) if other else -1)
        if not keep or start < 0:
            return _blank(m.group(0))
        s = m.group(0)
        return _blank(s[:start]) + keep + _blank(s[start + len(keep) :])

    text = INCREMENTAL.sub(inc, text)

    def one(m: re.Match) -> str:
        tag = m.group(0)
        inner = tag[2:-2].strip().strip("-").strip()
        if tag.startswith("{#"):
            return _blank(tag)
        if tag.startswith("{%"):
            if re.match(r"^(set|macro|for|if|call|do)\b", inner):
                raise _Unsupported(tag)
            return _blank(tag)
        r = re.match(r"^ref\(\s*['\"]([^'\"]+)['\"]\s*(,\s*['\"]([^'\"]+)['\"]\s*)?(,\s*\w+\s*=.*)?\)$", inner)
        if r:
            name = r.group(3) or r.group(1)
            refs.append(name)
            return _pad(_q(name), tag)
        r = re.match(r"^source\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)$", inner)
        if r:
            return _pad(f"{_q(r.group(1))}.{_q(r.group(2))}", tag)
        if re.match(r"^config\(", inner):
            return _blank(tag)
        r = re.match(r"^var\(\s*['\"](\w+)['\"]\s*,\s*(.+)\)$", inner, re.S)
        if r:
            return _pad(r.group(2).strip(), tag)
        if inner == "this":
            return _pad(_q(PurePosixPath(path).stem), tag)
        raise _Unsupported(tag)

    try:
        out = JINJA.sub(one, text)
    except _Unsupported as e:
        line = text[: text.find(e.tag)].count("\n") + 1
        raise CodeError(
            f"{path} line {line}: {e.tag.strip()[:80]} is a dbt macro this check cannot expand. Run `dbt compile` and upload the"
            " compiled files from target/compiled/ (they work as plain SQL), or upload the model's output instead"
        ) from None
    return out, refs


class _Unsupported(Exception):
    def __init__(self, tag: str):
        super().__init__(tag)
        self.tag = tag


def _pad(s: str, tag: str) -> str:
    """The replacement followed by the newlines of the tag, so the following lines keep their numbers."""
    return s + "\n" * tag.count("\n")


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# ------------------------------------------------------------------ the script
@dataclass
class Stmt:
    file: str
    index: int
    node: exp.Expression
    line: int | None
    end_line: int | None
    kind: str
    writes: str | None = None  # table it creates / writes (normalised name)
    creates: bool = False
    reads: set[str] = field(default_factory=set)
    note: str = ""


def tname(t: exp.Table) -> str:
    return ".".join(p for p in (t.catalog, t.db, t.name) if p).lower()


def _lines(node: exp.Expression) -> tuple[int | None, int | None]:
    ls = [n.meta["line"] for n in node.walk() if n.meta and n.meta.get("line")]
    return (min(ls), max(ls)) if ls else (None, None)


def _ctes(node: exp.Expression) -> set[str]:
    return {c.alias_or_name.lower() for c in node.find_all(exp.CTE)}


def _target_table(node: exp.Expression) -> exp.Table | None:
    t = node.this if isinstance(node, (exp.Insert, exp.Create, exp.Update, exp.Delete, exp.Merge, exp.TruncateTable, exp.Drop)) else None
    if isinstance(node, exp.TruncateTable):
        t = (node.expressions or [None])[0]
    if isinstance(t, exp.Schema):
        t = t.this
    return t if isinstance(t, exp.Table) else None


@dataclass
class Script:
    kind: str
    dialect: str
    files: list[CodeFile]
    stmts: list[Stmt]
    models: dict[str, Stmt]  # dbt: model name -> its SELECT
    warnings: list[str]
    errors: list[str]

    def created(self) -> set[str]:
        return {s.writes for s in self.stmts if s.creates and s.writes} | set(self.models)

    def written(self) -> list[str]:
        out: list[str] = []
        for s in self.stmts:
            if s.writes and s.kind not in ("DROP",) and s.writes not in out:
                out.append(s.writes)
        return out

    def external(self) -> list[str]:
        made = self.created()
        out: list[str] = []
        for s in self.stmts:
            for r in sorted(s.reads):
                if r not in made and r not in out:
                    out.append(r)
        return out


def parse(files: list[CodeFile], kind: str, dialect: str) -> Script:
    if dialect not in DIALECTS:
        raise CodeError(f"Unknown SQL dialect '{dialect}'")
    if kind not in KINDS:
        raise CodeError(f"Unknown code kind '{kind}'")
    stmts: list[Stmt] = []
    models: dict[str, Stmt] = {}
    warnings: list[str] = []
    errors: list[str] = []
    sql_files = [f for f in files if f.path.lower().endswith(".sql")]
    if kind == "DBT":
        sql_files = [f for f in sql_files if not re.search(r"(^|/)(macros|tests|analyses|seeds|snapshots)/", f.path)] or sql_files
    for f in sql_files:
        try:
            text = render_dbt(f.text, f.path)[0] if kind == "DBT" else preprocess_sql(f.text)
        except CodeError as e:
            errors.append(str(e))
            continue
        try:
            nodes = [n for n in sqlglot.parse(text, read=dialect) if n is not None]
        except ParseError as e:
            det = (e.errors or [{}])[0]
            errors.append(
                f"{f.path} line {det.get('line', '?')}: this is not valid {DIALECTS[dialect]} SQL ({det.get('description', str(e))[:200]})"
            )
            continue
        if kind == "DBT":
            selects = [n for n in nodes if isinstance(n, (exp.Select, exp.Union, exp.Except, exp.Intersect))]
            if len(selects) != 1:
                errors.append(f"{f.path}: a dbt model must be a single SELECT")
                continue
            n = selects[0]
            name = PurePosixPath(f.path).stem.lower()
            a, b = _lines(n)
            s = Stmt(f.path, 0, n, a, b, "MODEL", writes=name, creates=True)
            s.reads = {tname(t) for t in n.find_all(exp.Table) if t.name and not (not t.db and t.name.lower() in _ctes(n))}
            models[name] = s
            stmts.append(s)
            continue
        for i, n in enumerate(nodes):
            a, b = _lines(n)
            where = f"{f.path} line {a}" if a else f.path
            if isinstance(n, (exp.Command, exp.Declare, exp.Execute)) or type(n).__name__ in (
                "Declare",
                "Execute",
                "Command",
                "Set",
                "Use",
            ):
                if isinstance(n, exp.Set) or type(n).__name__ in ("Set", "Use"):
                    warnings.append(f"{where}: {n.sql(dialect=dialect)[:80]} is ignored")
                    continue
                errors.append(
                    f"{where}: {(n.sql(dialect=dialect) or type(n).__name__)[:80]} (variables, EXEC and dynamic SQL) cannot run here:"
                    " run the code in your environment on the golden pack and upload its output instead"
                )
                continue
            if not isinstance(n, ALLOWED):
                errors.append(f"{where}: {type(n).__name__} statements are not supported")
                continue
            if isinstance(n, exp.Create) and str(n.args.get("kind") or "").upper() not in ("TABLE", "VIEW"):
                if str(n.args.get("kind") or "").upper() in ("SCHEMA", "DATABASE"):
                    warnings.append(f"{where}: CREATE {n.args.get('kind')} is ignored")
                    continue
                errors.append(f"{where}: CREATE {n.args.get('kind')} is not supported")
                continue
            s = Stmt(f.path, i, n, a, b, type(n).__name__.upper())
            tgt = _target_table(n)
            into = None
            if isinstance(n, exp.Select) and n.args.get("into"):
                into = n.args["into"].this
                into = into.this if isinstance(into, exp.Schema) else into
                s.writes, s.creates, s.kind = tname(into), True, "SELECT_INTO"
            elif tgt is not None:
                s.writes = tname(tgt)
                s.creates = isinstance(n, exp.Create)
                if isinstance(n, exp.Drop):
                    s.kind = "DROP"
            skip = tgt if tgt is not None else (into if s.kind == "SELECT_INTO" else None)
            ctes = _ctes(n)
            for t in n.find_all(exp.Table):
                if t is skip or not t.name or (not t.db and not t.catalog and t.name.lower() in ctes):
                    continue
                s.reads.add(tname(t))
            stmts.append(s)
    if len(stmts) > MAX_STATEMENTS:
        errors.append(f"More than {MAX_STATEMENTS} statements")
    if not stmts and not errors:
        errors.append("No SQL statement was found in the files")
    return Script(kind, dialect, files, stmts, models, warnings, errors)


# ------------------------------------------------------------------ suggestions
def _norm(name: str) -> str:
    n = name.split(".")[-1].lower().strip('"[]`')
    n = re.sub(r"^(tbl|src|stg|raw|ods|lnd|land|in|input|t|v|vw)_", "", n)
    n = re.sub(r"_(tbl|src|stg|raw|data|table|v\d+)$", "", n)
    return re.sub(r"[^a-z0-9]", "", n)


def _similar(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a.rstrip("s") == b.rstrip("s"):
        return 0.95
    if a in b or b in a:
        return 0.7
    import difflib

    return difflib.SequenceMatcher(None, a, b).ratio() * 0.8


def suggest(script: Script, sources: dict[str, dict], target_names: list[str]) -> dict:
    """Table mapping (code table -> pack source) and the output table, by name and column similarity.
    sources: alias -> {"names": [alias, label, file stem], "columns": [...]}"""
    mapping: dict[str, str] = {}
    taken: set[str] = set()
    for t in script.external():
        used = _columns_used(script, t)
        best, score = None, 0.0
        for alias, info in sources.items():
            sc = max(_similar(t, n) for n in info.get("names") or [alias])
            cols = {c.upper() for c in info.get("columns") or []}
            if used and cols:
                sc += 0.3 * len(used & cols) / max(1, len(used))
            if alias in taken:
                sc -= 0.2
            if sc > score:
                best, score = alias, sc
        if best and score >= 0.55:
            mapping[t] = best
            taken.add(best)
    outs = output_candidates(script)
    out = None
    if outs:

        def sim(o: dict) -> float:
            ref = o["value"].split(":", 1)[1]
            return max([_similar(ref, n) for n in target_names] or [0.0])

        top = max(outs, key=sim)
        out = top["value"] if sim(top) >= 0.6 else outs[-1]["value"]
    return {"mapping": mapping, "output": out}


def _columns_used(script: Script, table: str) -> set[str]:
    cols: set[str] = set()
    for s in script.stmts:
        if table in s.reads:
            cols |= {c.name.upper() for c in s.node.find_all(exp.Column) if c.name}
    return cols


def output_candidates(script: Script) -> list[dict]:
    out: list[dict] = []
    if script.kind == "DBT":
        used = {r for s in script.models.values() for r in s.reads}
        leaves = [m for m in script.models if m not in used]
        for m in [*sorted(set(script.models) - set(leaves)), *leaves]:
            out.append({"value": f"model:{m}", "label": f"dbt model {m}"})
        return out
    created = script.created()
    for t in script.written():
        out.append({"value": f"table:{t}", "label": f"{t} ({'created in the code' if t in created else 'written by the code'})"})
    last = script.stmts[-1] if script.stmts else None
    if last is not None and isinstance(last.node, (exp.Select, exp.Union, exp.Except, exp.Intersect)) and last.kind != "SELECT_INTO":
        out.append({"value": f"select:{last.file}:{last.index}", "label": f"the final SELECT ({last.file} line {last.line})"})
    return out


def analysis(script: Script, sources: dict[str, list[str]], target_names: list[str]) -> dict:
    sug = suggest(script, sources, target_names) if not script.errors else {"mapping": {}, "output": None}
    return {
        "kind": script.kind,
        "dialect": script.dialect,
        "files": [{"path": f.path, "lines": f.text.count("\n") + 1} for f in script.files if f.path.lower().endswith(".sql")],
        "statements": len(script.stmts),
        "models": sorted(script.models),
        "external_tables": script.external(),
        "created_tables": sorted(script.created()),
        "outputs": output_candidates(script),
        "suggested_mapping": sug["mapping"],
        "suggested_output": sug["output"],
        "warnings": script.warnings,
        "errors": script.errors,
        "dialect_notes": dialect_notes(script) if not script.errors else [],
        "case_insensitive": script.dialect in CASE_INSENSITIVE,
    }


# ------------------------------------------------------------------ how the developer's database behaves
INT_DIV = {"tsql", "postgres"}  # whole number / whole number is a whole number (truncated)
CASE_INSENSITIVE = {"tsql", "mysql"}  # the default collation compares text ignoring upper / lower case
INT_TYPES = "'TINYINT','SMALLINT','INTEGER','BIGINT','HUGEINT','UTINYINT','USMALLINT','UINTEGER','UBIGINT'"
DIV_MACRO = (
    f"CREATE MACRO __qa_div(a, b) AS CASE WHEN typeof(a) IN ({INT_TYPES}) AND typeof(b) IN ({INT_TYPES})"
    " THEN trunc(a::DOUBLE / b) ELSE a / b END"
)
STRINGISH = (exp.Upper, exp.Lower, exp.Trim, exp.Substring, exp.Concat, exp.ConcatWs, exp.DPipe, exp.Left, exp.Right)


def _is_text(e: exp.Expression) -> bool:
    if isinstance(e, exp.Literal) and e.is_string:
        return True
    if isinstance(e, (exp.Cast, exp.TryCast)) and e.to.is_type(*exp.DataType.TEXT_TYPES):
        return True
    if isinstance(e, exp.Add):
        return _is_text(e.this) or _is_text(e.expression)
    return isinstance(e, STRINGISH) or (isinstance(e, exp.Anonymous) and str(e.this).upper() in ("REPLACE", "LTRIM", "RTRIM", "FORMAT"))


def dialect_notes(script: Script) -> list[dict]:
    """How the developer's database behaves differently from the engine the code runs in here, and what is done
    about it: emulated (handled automatically) or to check."""
    d = script.dialect
    notes: list[dict] = []
    seen: set = set()

    def add(st: Stmt, node, text: str, emulated: bool) -> None:
        line = _lines(node)[0] if node is not None else st.line
        k = (st.file, line, text)
        if k not in seen:
            seen.add(k)
            notes.append({"file": st.file, "line": line, "note": text, "emulated": emulated})

    for st in script.stmts:
        n = st.node
        for x in n.find_all(exp.Div):
            if d in INT_DIV and x.args.get("typed"):
                add(st, x, f"{DIALECTS[d]} divides whole numbers as whole numbers (5 / 2 = 2): done the same way here", True)
        if d == "tsql":
            for x in n.find_all(exp.Length):
                add(st, x, "LEN ignores trailing spaces in SQL Server: done the same way here", True)
            for x in n.find_all(exp.Add):
                if _is_text(x.this) or _is_text(x.expression):
                    add(st, x, "+ joins text in SQL Server (NULL + text is NULL): done the same way here", True)
                elif all(isinstance(y, exp.Column) for y in (x.this, x.expression)):
                    add(
                        st,
                        x,
                        "+ between two columns: if they are text, write CONCAT() or the code fails here; numbers are added as usual",
                        False,
                    )
            for x in n.find_all(exp.Convert if hasattr(exp, "Convert") else exp.Cast):
                if x.args.get("style"):
                    add(st, x, "CONVERT with a style code: the date / number format is translated; check the result format", False)
        for x in n.find_all(exp.Anonymous):
            nm = str(x.this)
            if not nm.startswith("__qa"):
                add(st, x, f"{nm}() is not a function the check knows: it may fail or behave differently here", False)
    if d == "tsql" and script.stmts:
        st = script.stmts[0]
        notes.append(
            {
                "file": st.file,
                "line": None,
                "note": "SQL Server ignores trailing spaces when it compares text ('A' = 'A  ' is true); here it does not. If a test with "
                "trailing spaces fails on a join or filter, check it on the database (run on a development database)",
                "emulated": False,
            }
        )
    return notes


def emulate(node: exp.Expression, dialect: str, case_insensitive: bool) -> exp.Expression:
    """Rewrite the statement (still in the developer's dialect) so it behaves here as on their database."""
    if dialect in INT_DIV:
        for x in sorted((x for x in node.find_all(exp.Div) if x.args.get("typed")), key=lambda x: -x.depth):
            x.replace(exp.Anonymous(this="__qa_div", expressions=[x.this.copy(), x.expression.copy()]))
    if dialect == "tsql":
        for x in list(node.find_all(exp.Length)):
            x.set("this", exp.Anonymous(this="RTRIM", expressions=[x.this.copy()]))
        for x in sorted(node.find_all(exp.Add), key=lambda x: -x.depth):
            if _is_text(x.this) or _is_text(x.expression):
                x.replace(exp.DPipe(this=x.this.copy(), expression=x.expression.copy()))
    if case_insensitive:
        for x in list(node.find_all(exp.Like)):
            x.replace(exp.ILike(this=x.this.copy(), expression=x.expression.copy()))
    return node


# ------------------------------------------------------------------ running on the pack
def _flat(name: str) -> str:
    return "t__" + re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_")[:60]


FORBIDDEN_NODES = {"Copy", "Pragma", "Command", "Attach", "Detach", "Install", "Export", "Set", "Use", "LoadData", "Execute"}


def _check_safe(n: exp.Expression, where: str, extra_funcs: tuple = ()) -> None:
    """Belt and braces: the database also runs with file and network access switched off."""
    for x in n.walk():
        if type(x).__name__ in FORBIDDEN_NODES:
            raise CodeError(f"{where}: {type(x).__name__.upper()} is not allowed here")
        if isinstance(x, exp.Func):
            nm = (str(x.this) if isinstance(x, exp.Anonymous) else x.sql_name()).lower()
            if nm.startswith(FORBIDDEN_FUNC_PREFIXES + extra_funcs):
                raise CodeError(f"{where}: the function {nm} is not allowed here")
        if isinstance(x, exp.Table) and isinstance(x.this, exp.Literal):
            raise CodeError(f"{where}: reading files is not allowed here")


@dataclass
class RunResult:
    rows: int
    columns: list[dict]
    log: list[str]
    seconds: float


@dataclass
class Plan:
    """What runs, in which order, and which table name each name in the code becomes."""

    script: Script
    mapping: dict[str, str]
    out_kind: str
    out_ref: str
    order: list[Stmt]
    empty_output: bool  # the output table is only written by the code: it is created empty first

    def flat(self, name: str) -> str:
        if name in self.mapping:
            return f"src__{self.mapping[name]}"
        return _flat("model." + name) if name in self.script.models else _flat(name)

    def skipped(self, st: Stmt) -> bool:
        """A write to a table that is not part of the check (an audit log, a control table)."""
        return bool(
            st.writes
            and not st.creates
            and st.writes not in self.script.created()
            and st.writes not in self.mapping
            and not (self.out_kind == "table" and st.writes == self.out_ref)
        )

    def rename(self, node: exp.Expression, table) -> exp.Expression:
        """Every table name of the statement -> table(flat name); a table used without an alias keeps its old name
        as alias, so column references like customers.ID still work."""
        ctes = _ctes(node)
        for t in list(node.find_all(exp.Table)):
            if not t.name or (not t.db and not t.catalog and t.name.lower() in ctes):
                continue
            orig = t.name
            new = table(self.flat(tname(t)))
            if isinstance(t.parent, (exp.From, exp.Join)) and not t.alias:
                t.set("alias", exp.TableAlias(this=exp.to_identifier(orig)))
            t.set("catalog", new.args.get("catalog"))
            t.set("db", new.args.get("db"))
            t.set("this", new.this)
        return node

    def prepare(self, st: Stmt, table, select_into: bool) -> exp.Expression:
        """The statement, renamed; SELECT INTO becomes CREATE TABLE AS unless the database has SELECT INTO."""
        node = st.node.copy()
        if st.kind == "SELECT_INTO" and not select_into:
            into = node.args["into"].this
            into = into.this if isinstance(into, exp.Schema) else into
            node.set("into", None)
            node = exp.Create(this=into.copy(), kind="TABLE", expression=node)
        node = self.rename(node, table)
        if isinstance(node, exp.Drop):
            node.set("exists", True)
        if st.kind == "MODEL":
            node = exp.Create(this=table(self.flat(st.writes)), kind="VIEW", expression=node)
        return node

    def output_node(self, table) -> exp.Expression:
        """The query that reads the output (still in the developer's dialect)."""
        if self.out_kind == "select":
            last = next((x for x in self.script.stmts if f"{x.file}:{x.index}" == self.out_ref), None)
            if last is None:
                raise CodeError("The chosen final SELECT is no longer in the code")
            return self.rename(last.node.copy(), table)
        if self.out_kind == "model" and self.out_ref not in self.script.models:
            raise CodeError(f"There is no dbt model called {self.out_ref}")
        return exp.select("*").from_(table(self.flat(self.out_ref)))


def plan(script: Script, mapping: dict[str, str], output: str, aliases) -> Plan:
    if script.errors:
        raise CodeError(script.errors[0])
    mapping = {k.lower(): v for k, v in (mapping or {}).items() if v}
    for t, a in mapping.items():
        if a not in aliases:
            raise CodeError(f"{t} is mapped to '{a}', which is not a table of the golden pack")
    out_kind, _, out_ref = output.partition(":")
    if out_kind not in ("table", "model", "select"):
        raise CodeError("Choose the table (or dbt model / final SELECT) that holds the output")
    order = _dbt_order(script) if script.kind == "DBT" else script.stmts
    needed = {r for st in order for r in st.reads}
    missing = [t for t in script.external() if t not in mapping and t != out_ref and t in needed]
    if missing:
        raise CodeError(
            f"Map {', '.join(missing)} to a table of the golden pack (the code reads {'it' if len(missing) == 1 else 'them'}"
            " but does not create it)"
        )
    empty = out_kind == "table" and out_ref not in script.created() and out_ref not in mapping
    return Plan(script, mapping, out_kind, out_ref, order, empty)


def _duck_table(name: str) -> exp.Table:
    return exp.Table(this=exp.to_identifier(name, quoted=True))


def run(
    script: Script,
    mapping: dict[str, str],
    output: str,
    pack_sources: dict[str, Path],
    expected: Path,
    out_path: Path,
    timeout_s: int = 120,
    case_insensitive: bool | None = None,
) -> RunResult:
    """Run the developer's code on the golden pack (in memory) and write its output to `out_path` (Parquet)."""
    pl = plan(script, mapping, output, pack_sources)
    ci = script.dialect in CASE_INSENSITIVE if case_insensitive is None else case_insensitive
    log: list[str] = []
    s = get_settings()
    con = duckdb.connect(":memory:")
    timer = threading.Timer(timeout_s, con.interrupt)
    t0 = time.perf_counter()
    try:
        con.execute(f"SET memory_limit='{s.sql_memory_limit}'")
        con.execute(f"SET threads={int(s.sql_threads)}")
        con.execute("SET autoinstall_known_extensions=false")
        con.execute("SET autoload_known_extensions=false")
        for a, p in pack_sources.items():
            con.execute(f'CREATE TABLE "src__{a}" AS SELECT * FROM read_parquet(?)', [str(p)])
        if pl.empty_output:
            con.execute(f"CREATE TABLE {_q(pl.flat(pl.out_ref))} AS SELECT * FROM read_parquet(?) LIMIT 0", [str(expected)])
            log.append(f"{pl.out_ref} is not created by the code: it starts empty, with the expected columns")
        con.execute(DIV_MACRO)
        if ci:
            con.execute("SET default_collation='nocase'")
            log.append("Text is compared ignoring upper / lower case, like the database's default collation")
        con.execute("SET enable_external_access=false")
        con.execute("SET lock_configuration=true")
        timer.start()
        for st in pl.order:
            where = f"{st.file} line {st.line}" if st.line else st.file
            if pl.skipped(st):
                log.append(f"{where}: skipped: it writes {st.writes}, which is not part of the check")
                continue
            node = emulate(pl.prepare(st, _duck_table, select_into=False), script.dialect, ci)
            _check_safe(node, where)
            try:
                sql = node.sql(dialect="duckdb")
            except Exception as e:  # noqa: BLE001
                raise CodeError(f"{where}: this statement cannot be translated to run here ({e})") from e
            try:
                con.execute(sql)
            except duckdb.InterruptException as e:
                raise CodeError(f"The code ran longer than {timeout_s}s on the golden pack and was stopped") from e
            except duckdb.Error as e:
                msg = str(e).splitlines()[0][:400]
                if "+(VARCHAR" in msg or "No function matches the given name and argument types '+(" in msg:
                    msg += " (SQL Server joins text with +: write CONCAT() or ||, or run it on a development database)"
                raise CodeError(f"{where}: {msg}") from e
            log.append(f"{where}: {st.kind.lower().replace('_', ' ')}{' ' + st.writes if st.writes else ''}")
        q = emulate(pl.output_node(_duck_table), script.dialect, ci).sql(dialect="duckdb")
        try:
            tbl = con.execute(q).to_arrow_table()
        except duckdb.Error as e:
            raise CodeError(f"The output {pl.out_ref} could not be read: {str(e).splitlines()[0][:300]}") from e
        pq.write_table(tbl, out_path)
        return RunResult(tbl.num_rows, [{"name": f.name, "type": str(f.type)} for f in tbl.schema], log, round(time.perf_counter() - t0, 2))
    finally:
        timer.cancel()
        con.close()


def _dbt_order(script: Script) -> list[Stmt]:
    done: list[str] = []
    seen: set[str] = set()

    def visit(m: str, path: tuple = ()) -> None:
        if m in done:
            return
        if m in path:
            raise CodeError(f"The dbt models refer to each other in a loop: {' -> '.join([*path, m])}")
        for r in sorted(script.models[m].reads):
            if r in script.models:
                visit(r, (*path, m))
        done.append(m)
        seen.add(m)

    for m in sorted(script.models):
        visit(m)
    return [script.models[m] for m in done]


# ------------------------------------------------------------------ pointing at the code
def _expr_location(script: Script, st: Stmt, node: exp.Expression, note: str) -> dict | None:
    a, b = _lines(node)
    if not a:
        return None
    f = next(x for x in script.files if x.path == st.file)
    lines = f.text.split("\n")
    b = min(b or a, a + 8)
    return {"file": st.file, "line": a, "end_line": b, "text": "\n".join(lines[a - 1 : b]), "note": note}


def _projection(sel: exp.Expression, column: str) -> exp.Expression | None:
    s = sel if isinstance(sel, exp.Select) else sel.find(exp.Select)
    if s is None:
        return None
    for p in s.expressions:
        if (p.alias_or_name or "").upper() == column.upper():
            return p
    return None


def _output_stmts(script: Script, output: str) -> list[Stmt]:
    kind, _, ref = output.partition(":")
    if kind == "model":
        return [script.models[ref]] if ref in script.models else []
    if kind == "select":
        return [s for s in script.stmts if f"{s.file}:{s.index}" == ref]
    return [s for s in script.stmts if s.writes == ref and s.kind != "DROP"]


def _defining(script: Script, st: Stmt, column: str) -> exp.Expression | None:
    n = st.node
    if isinstance(n, exp.Insert):
        cols = [c.name.upper() for c in (n.this.expressions if isinstance(n.this, exp.Schema) else [])]
        sel = n.expression
        if cols and column.upper() in cols and isinstance(sel, exp.Select):
            i = cols.index(column.upper())
            return sel.expressions[i] if i < len(sel.expressions) else None
        return _projection(sel, column) if sel is not None else None
    if isinstance(n, exp.Update):
        for e in n.expressions:
            if isinstance(e, exp.EQ) and isinstance(e.this, exp.Column) and e.this.name.upper() == column.upper():
                return e
        return None
    if isinstance(n, exp.Merge):
        for w in n.find_all(exp.When):
            for e in w.find_all(exp.EQ):
                if isinstance(e.this, exp.Column) and e.this.name.upper() == column.upper() and e.find_ancestor(exp.Update):
                    return e
            ins = w.find(exp.Insert)
            if ins is not None:
                cols = [
                    c.name.upper() for c in (ins.this.expressions if isinstance(ins.this, exp.Tuple) else [ins.this] if ins.this else [])
                ]
                vals = ins.expression.expressions if isinstance(ins.expression, exp.Tuple) else []
                if column.upper() in cols and cols.index(column.upper()) < len(vals):
                    return vals[cols.index(column.upper())]
        return None
    if isinstance(n, exp.Create):
        return _projection(n.expression, column) if n.expression is not None else None
    return _projection(n, column)


def _star_source(script: Script, st: Stmt, column: str) -> tuple[Stmt, exp.Expression] | None:
    """INSERT INTO t (a, b, c) SELECT * FROM x, with x made by the code: the expression of x that fills the column."""
    n = st.node
    sel = n.expression if isinstance(n, (exp.Insert, exp.Create)) else n
    if not isinstance(sel, exp.Select) or len(sel.expressions) != 1 or not isinstance(sel.expressions[0], exp.Star):
        return None
    frm = sel.args.get("from_") or sel.args.get("from")
    t = frm.this if frm is not None else None
    if not isinstance(t, exp.Table):
        return None
    src = [s for s in script.stmts if s.writes == tname(t) and s.creates]
    if not src:
        return None
    up = src[-1]
    cols = [c.name.upper() for c in (n.this.expressions if isinstance(n, exp.Insert) and isinstance(n.this, exp.Schema) else [])]
    if cols and column.upper() in cols:
        body = up.node.expression if isinstance(up.node, exp.Create) else up.node
        body = body if isinstance(body, exp.Select) else (body.find(exp.Select) if body is not None else None)
        i = cols.index(column.upper())
        if body is not None and i < len(body.expressions) and not isinstance(body.expressions[0], exp.Star):
            return up, body.expressions[i]
    node = _defining(script, up, column)
    return (up, node) if node is not None else None


def _upstream(script: Script, st: Stmt, node: exp.Expression) -> list[tuple[Stmt, str]]:
    """(statement, column) pairs a pass-through column comes from: a temp table, CTE result or dbt model of the code."""
    inner = node.this if isinstance(node, exp.Alias) else node
    if not isinstance(inner, exp.Column):
        return []
    col = inner.name
    tables = [t for t in st.node.find_all(exp.Table) if t.name]
    qual = inner.table.lower() if inner.table else ""
    if qual:
        tables = [t for t in tables if (t.alias_or_name or "").lower() == qual or t.name.lower() == qual]
    out = []
    for t in tables:
        name = tname(t)
        src = [s for s in script.stmts if s.writes == name and s.creates]
        if src:
            out.append((src[-1], col))
    return out


def locate(script: Script, output: str, column: str | None, validation: dict, reference_sql: str | None = None) -> dict:
    """Where in the developer's code the failing column (or, for record-level tests, the record selection) is built."""
    outs = _output_stmts(script, output)
    if not outs:
        return {"locations": [], "note": "The output statement was not found in the code"}
    locs: list[dict] = []
    dev_expr = None
    if column:
        for st in outs:
            node = _defining(script, st, column)
            hops = []
            if node is None:  # INSERT ... SELECT * FROM a table of the code: the column comes from that table
                star = _star_source(script, st, column)
                if star is None:
                    continue
                hops.append((st, st.node))
                st, node = star
            dev_expr = dev_expr or node.sql(dialect=script.dialect)
            hops.append((st, node))
            for _ in range(3):  # follow a pass-through column into the temp table / model it comes from
                ups = _upstream(script, hops[-1][0], hops[-1][1])
                if not ups:
                    break
                ust, ucol = ups[0]
                unode = _defining(script, ust, ucol)
                if unode is None:
                    break
                hops.append((ust, unode))
            for i, (s_, n_) in enumerate(reversed(hops)):
                if n_ is s_.node and i:  # the whole INSERT ... SELECT *: point to its SELECT line
                    n_ = s_.node.expression if isinstance(s_.node, exp.Insert) and s_.node.expression is not None else n_
                loc = _expr_location(script, s_, n_, "builds the value" if i == 0 else f"passes it on to {column}")
                if loc and loc not in locs:
                    locs.append(loc)
            if len(hops) > 1:
                dev_expr = hops[-1][1].sql(dialect=script.dialect)
        if not locs:
            return {
                "locations": [],
                "note": f"{column} is not built by the output statement of the code",
                "reference": _ref_expr(reference_sql, column),
            }
    else:
        seen: set[int] = set()
        todo = list(outs)
        while todo and len(seen) < 6:  # the output statement and the temp tables / models it reads from
            st = todo.pop(0)
            if id(st) in seen:
                continue
            seen.add(id(st))
            found = False
            for k, note in (
                (exp.Where, "filters the records"),
                (exp.Join, "joins"),
                (exp.Group, "groups"),
                (exp.Qualify, "keeps one record per group"),
            ):
                for x in st.node.find_all(k):
                    loc = _expr_location(script, st, x, note)
                    if loc and loc not in locs:
                        locs.append(loc)
                        found = True
            if not found and st in outs:
                loc = _expr_location(script, st, st.node, "selects the records")
                if loc:
                    locs.append(loc)
            made = {s.writes: s for s in script.stmts if s.creates and s.writes}
            todo += [made[r] for r in sorted(st.reads) if r in made]
    return {"locations": locs[:6], "dev": dev_expr, "reference": _ref_expr(reference_sql, column) if column else None}


def _ref_expr(sql: str | None, column: str | None) -> str | None:
    if not sql or not column:
        return None
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except ParseError:
        return None
    p = _projection(tree, column)
    if p is None:
        return None
    return (p.this if isinstance(p, exp.Alias) else p).sql(dialect="duckdb", pretty=False)
