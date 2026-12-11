"""Jira attachments: read them and find the requirements in them.

Read (up to the attachment size limit):
  tables   .csv .tsv .xlsx .xlsm, and the tables inside Word documents
  text     .docx (paragraphs), .pdf (per page), .txt .md .json
  SQL      .sql: shown on the SQL step as a hint only (the reference SQL stays independent of developer SQL)
Skipped with a reason: images, .xls (save it as .xlsx), anything else.

Mapping sheets: the header row and the role of each column (source table / column, target table / column, rule,
data type) are recognised from the usual names ("Source Field", "Target Column", "Transformation Logic" ...). A
person can confirm or correct them on the Requirements step (run setting `attachment_mapping`). A rule is used
as SQL when it is SQL, translated when it is a common phrase ("Trim and convert to upper case" -> UPPER(TRIM(x))),
and otherwise raised as a question.
"""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

TABLE_EXT = {".csv", ".tsv", ".xlsx", ".xlsm"}
TEXT_EXT = {".txt", ".md", ".json", ".docx", ".pdf"}
SQL_EXT = {".sql"}
SUPPORTED = TABLE_EXT | TEXT_EXT | SQL_EXT
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".svg", ".webp"}
MAX_ROWS = 3000
MAX_COLS = 60
MAX_TEXT = 300_000
MAX_SEGMENTS = 4000

ROLES = {
    "source_table": [
        "source table",
        "source dataset",
        "source entity",
        "source object",
        "source file",
        "src table",
        "source table name",
        "from table",
        "source system table",
        "source name",
        "source",
    ],
    "source_column": [
        "source column",
        "source field",
        "source attribute",
        "src column",
        "src field",
        "source col",
        "source column name",
        "from column",
        "source field name",
        "source fields",
        "source columns",
    ],
    "target_table": [
        "target table",
        "target entity",
        "target object",
        "tgt table",
        "destination table",
        "target table name",
        "target dataset",
    ],
    "target_column": [
        "target column",
        "target field",
        "target attribute",
        "tgt column",
        "tgt field",
        "destination column",
        "target col",
        "target column name",
        "target field name",
        "target",
    ],
    "rule": [
        "transformation",
        "transformation logic",
        "transformation rule",
        "transformation rules",
        "rule",
        "logic",
        "business rule",
        "business logic",
        "mapping logic",
        "mapping rule",
        "derivation",
        "derivation logic",
        "expression",
        "formula",
        "comments",
    ],
    "data_type": ["target data type", "data type", "datatype", "target datatype", "target type", "type"],
}
ROLE_LABEL = {
    "source_table": "Source table",
    "source_column": "Source column",
    "target_table": "Target table",
    "target_column": "Target column",
    "rule": "Rule / transformation",
    "data_type": "Target data type",
}


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


# ------------------------------------------------------------------ reading
def kind_of(filename: str) -> str | None:
    ext = Path(filename).suffix.lower()
    if ext in TABLE_EXT:
        return "TABLE"
    if ext in TEXT_EXT:
        return "TEXT"
    if ext in SQL_EXT:
        return "SQL"
    return None


def skip_reason(filename: str) -> str | None:
    ext = Path(filename).suffix.lower()
    if ext in SUPPORTED:
        return None
    if ext in IMAGE_EXT:
        return "Images are not read (they hold no text the agent can use)"
    if ext == ".xls":
        return "Old Excel format (.xls): save it as .xlsx and attach it again"
    if ext == ".doc":
        return "Old Word format (.doc): save it as .docx and attach it again"
    return f"Attachment type {ext or '(none)'} is not read"


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _grid_csv(text: str, ext: str) -> list[list[str]]:
    sample = text[:5000]
    delim = "\t" if ext == ".tsv" else max([",", ";", "\t", "|"], key=lambda d: sample.count(d))
    rows = []
    for r in csv.reader(io.StringIO(text), delimiter=delim):
        rows.append([_cell(c) for c in r[:MAX_COLS]])
        if len(rows) >= MAX_ROWS:
            break
    return rows


def _trim(grid: list[list[str]]) -> list[list[str]]:
    while grid and not any(grid[-1]):
        grid.pop()
    return grid


def parse(filename: str, raw: bytes) -> dict:
    """{kind, sheets: [{name, rows}], segments: [{ref, text}], text, truncated, error}"""
    ext = Path(filename).suffix.lower()
    out: dict = {"kind": kind_of(filename), "sheets": [], "segments": [], "text": "", "truncated": False, "error": None}
    try:
        if ext in (".csv", ".tsv"):
            out["sheets"] = [{"name": Path(filename).stem, "rows": _trim(_grid_csv(_decode(raw), ext))}]
        elif ext in (".xlsx", ".xlsm"):
            from openpyxl import load_workbook

            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            for ws in wb.worksheets:
                if getattr(ws, "sheet_state", "visible") != "visible":
                    continue
                grid = []
                for row in ws.iter_rows(values_only=True):
                    grid.append([_cell(c) for c in list(row)[:MAX_COLS]])
                    if len(grid) >= MAX_ROWS:
                        out["truncated"] = True
                        break
                grid = _trim(grid)
                if grid:
                    out["sheets"].append({"name": ws.title, "rows": grid})
            wb.close()
        elif ext == ".docx":
            import docx

            d = docx.Document(io.BytesIO(raw))
            n = 0
            for p in d.paragraphs:
                t = p.text.strip()
                if t:
                    n += 1
                    out["segments"].append({"ref": f"paragraph {n}", "text": t})
            for i, t in enumerate(d.tables, 1):
                grid = [[_cell(c.text) for c in r.cells[:MAX_COLS]] for r in t.rows[:MAX_ROWS]]
                if grid:
                    out["sheets"].append({"name": f"Table {i}", "rows": _trim(grid)})
        elif ext == ".pdf":
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(raw))
            for pno, page in enumerate(reader.pages, 1):
                for line in (page.extract_text() or "").splitlines():
                    if line.strip():
                        out["segments"].append({"ref": f"page {pno}", "text": line.strip()})
        elif ext == ".json":
            try:
                text = json.dumps(json.loads(_decode(raw)), indent=1)
            except ValueError:
                text = _decode(raw)
            out["segments"] = [{"ref": f"line {i}", "text": ln.strip()} for i, ln in enumerate(text.splitlines(), 1) if ln.strip()]
        elif ext in (".txt", ".md"):
            out["segments"] = [{"ref": f"line {i}", "text": ln.strip()} for i, ln in enumerate(_decode(raw).splitlines(), 1) if ln.strip()]
        elif ext == ".sql":
            out["text"] = _decode(raw)[:MAX_TEXT]
    except Exception as e:  # noqa: BLE001 - a damaged or protected file is reported, not fatal
        out["error"] = f"The file could not be read: {str(e).splitlines()[0][:200] if str(e) else type(e).__name__}"
    if len(out["segments"]) > MAX_SEGMENTS:
        out["segments"], out["truncated"] = out["segments"][:MAX_SEGMENTS], True
    total = 0
    for i, s in enumerate(out["segments"]):
        total += len(s["text"])
        if total > MAX_TEXT:
            out["segments"], out["truncated"] = out["segments"][:i], True
            break
    return out


def enrich(item: dict, raw: bytes | None) -> dict:
    """Add what the agent read from an attachment's bytes to its Jira record."""
    if raw is None:
        return item
    item["parsed"] = parse(item["filename"], raw)
    if Path(item["filename"]).suffix.lower() in {".csv", ".tsv", ".txt", ".md", ".json", ".sql"}:
        item["content"] = _decode(raw)[:MAX_TEXT]
    if item["parsed"].get("error"):
        item["skipped_reason"] = item["parsed"]["error"]
    return item


def text_of(item: dict) -> str:
    """All readable text of an attachment (for the prompt-injection check and the AI review)."""
    p = item.get("parsed") or {}
    parts = [s["text"] for s in p.get("segments") or []]
    for sh in p.get("sheets") or []:
        parts += [" | ".join(c for c in r if c) for r in sh["rows"]]
    if not parts and item.get("content"):
        parts = [item["content"]]
    return "\n".join(parts)


# ------------------------------------------------------------------ mapping sheets
def _role_of(header: str) -> tuple[str | None, int]:
    h = _norm(header)
    if not h:
        return None, 0
    best, score = None, 0
    for role, names in ROLES.items():
        for i, n in enumerate(names):
            if h == n:
                s = 100 - i  # exact names first, in the order listed
            elif len(n) > 6 and (h.startswith(n + " ") or h.endswith(" " + n)):
                s = 50 - i
            else:
                continue
            if s > score:
                best, score = role, s
    return best, score


def detect(rows: list[list[str]]) -> dict:
    """The header row and the role of each column of a mapping sheet. {header_row, columns, roles, score}"""
    best = {"header_row": None, "columns": [], "roles": {}, "score": 0}
    for i, row in enumerate(rows[:15]):
        roles: dict[str, str] = {}
        scores: dict[str, int] = {}
        for c in row:
            role, s = _role_of(c)
            if role and s > scores.get(role, 0):
                roles[role], scores[role] = c, s
        # a bare "Source" / "Target" header names the table when a column header exists, else the column
        if roles.get("source_table") and _norm(roles["source_table"]) == "source" and "source_column" not in roles:
            roles["source_column"] = roles.pop("source_table")
        if roles.get("target_column") and _norm(roles["target_column"]) == "target" and "target_table" not in roles:
            pass
        score = len(roles) + (2 if "target_column" in roles else 0)
        if "target_column" in roles and ("source_column" in roles or "rule" in roles) and score > best["score"]:
            best = {"header_row": i, "columns": [c for c in row if c], "roles": roles, "score": score}
    return best


def target_tables(rows: list[list[str]], header_row: int, roles: dict) -> list[str]:
    col = roles.get("target_table")
    if header_row is None or not col:
        return []
    hdr = rows[header_row]
    if col not in hdr:
        return []
    i = hdr.index(col)
    seen: dict[str, int] = {}
    for r in rows[header_row + 1 :]:
        v = r[i] if i < len(r) else ""
        if v:
            seen[v] = seen.get(v, 0) + 1
    return sorted(seen, key=lambda k: -seen[k])


def mapping_rows(rows: list[list[str]], header_row: int, roles: dict, target_table: str | None = None) -> list[tuple[int, dict]]:
    """(sheet row number, {role: value}) for every row below the header that names a target column."""
    hdr = rows[header_row]
    idx = {role: hdr.index(col) for role, col in roles.items() if col in hdr}
    out = []
    last_tt = ""
    for n, r in enumerate(rows[header_row + 1 :], header_row + 2):
        vals = {role: (r[i] if i < len(r) else "").strip() for role, i in idx.items()}
        if vals.get("target_table"):
            last_tt = vals["target_table"]
        else:
            vals["target_table"] = last_tt  # merged cells: the table is written once for its rows
        if not vals.get("target_column"):
            continue
        if target_table and vals.get("target_table") and _norm(vals["target_table"]) != _norm(target_table):
            continue
        out.append((n, vals))
    return out


# ------------------------------------------------------------------ rules in words
DIRECT = re.compile(
    r"^(direct(ly)?( (move|map|mapping|copy|load|pull))?|as[ -]?is|1\s*[:\-]\s*1|one[ -]to[ -]one|straight( (move|pull|map|load))?"
    r"|move( as[ -]?is)?|no (transformation|change|logic)|none|pass[ -]?through|copy|same( as (the )?source)?|-+|n/?a)\.?$",
    re.I,
)
FILLER = {
    "and",
    "then",
    "convert",
    "converted",
    "to",
    "case",
    "the",
    "value",
    "values",
    "of",
    "if",
    "is",
    "null",
    "nulls",
    "with",
    "remove",
    "removed",
    "spaces",
    "space",
    "leading",
    "trailing",
    "whitespace",
    "field",
    "column",
    "from",
    "source",
    "make",
    "into",
    "on",
    "apply",
    "by",
    "a",
    "an",
    "it",
    "in",
    "as",
    "all",
    "letters",
    "characters",
    "be",
    "should",
    "must",
    "after",
    "before",
    "default",
    "replace",
    "when",
    "empty",
    "blank",
    "set",
    "decimal",
    "decimals",
    "places",
    "place",
    "digits",
    "type",
    "data",
    "number",
    "datatype",
    "cast",
    "format",
    "string",
    "text",
    "change",
    "load",
    "map",
    "trimmed",
    "rounded",
    "round",
    "trim",
    "upper",
    "uppercase",
    "lower",
    "lowercase",
    "sum",
    "total",
    "count",
    "concatenate",
    "concat",
    "combine",
    "join",
    "joined",
    "separated",
    "separator",
    "date",
    "integer",
    "int",
    "use",
    "both",
    "sides",
    "ends",
}


def rule_from_words(rule: str, source_cols: list[str]) -> str | None:
    """A common mapping-sheet phrase as SQL over the source column(s); None when the words are not fully understood."""
    if not source_cols:
        return None
    t = rule.strip().lower()
    c = source_cols[0]
    words = re.findall(r"[a-z]+|\d+(?:\.\d+)?|'[^']*'", t)
    known = set()
    expr = c
    if len(source_cols) > 1 and re.search(r"\b(concat\w*|combine|join(ed)?)\b", t):
        sep = " " if re.search(r"\bspace\b", t) else ""
        expr = f"CONCAT_WS('{sep}', {', '.join(source_cols)})" if sep else f"CONCAT({', '.join(source_cols)})"
        known |= {x.lower() for x in source_cols}
    elif len(source_cols) > 1:
        return None
    if re.search(r"\btrim", t):
        expr = f"TRIM({expr})"
    if re.search(r"\b(upper|uppercase|capital)", t):
        expr = f"UPPER({expr})"
    elif re.search(r"\b(lower|lowercase)\b", t):
        expr = f"LOWER({expr})"
    m = re.search(r"\b(?:cast|convert(?:ed)?)\b.*?\b(?:to|as)\s+(date|integer|int|decimal\s*\(\s*\d+\s*,\s*\d+\s*\)|timestamp)\b", t)
    if m:
        typ = {"int": "INTEGER", "integer": "INTEGER"}.get(m.group(1), m.group(1).upper().replace(" ", ""))
        expr = f"CAST({expr} AS {typ})"
        known |= set(re.findall(r"[a-z]+|\d+", m.group(1)))
    if re.search(r"\b(sum|total)\b", t):
        expr = f"SUM({expr})"
    elif re.search(r"\bcount\b", t):
        expr = f"COUNT({expr})"
    m = re.search(r"\bround(?:ed)?\b(?:\s+\w+){0,2}?\s+(\d+)\s+decimal", t)
    if m:
        expr = f"ROUND({expr}, {m.group(1)})"
        known.add(m.group(1))
    m = re.search(r"\b(?:default|replace\w*|if (?:it is )?(?:null|empty|blank)|nvl|coalesce)\b.*?(-?\d+(?:\.\d+)?|'[^']*')", t)
    if m and re.search(r"\b(null|empty|blank|default|nvl|coalesce)\b", t):
        v = m.group(1)
        expr = f"COALESCE({expr}, {v})"
        known.add(v.strip("'") if v.startswith("'") else v)
    if expr == c:
        return None
    rest = [w for w in words if w not in FILLER and w not in known and w.strip("'") not in known]
    return None if rest else expr


def classify_rule(rule: str, source_cols: list[str]) -> tuple[str, str | None]:
    """('DIRECT' | 'SQL' | 'WORDS' | 'UNREAD', expression)"""
    import sqlglot
    from sqlglot import exp

    r = (rule or "").strip()
    if not r or DIRECT.match(r):
        return "DIRECT", None
    if re.search(r"[()=+*/<>]|\bCASE\b|\bWHEN\b", r, re.I):
        try:
            tree = sqlglot.parse_one(r, read="duckdb")
            if tree.find(exp.Func) or tree.find(exp.Binary) or tree.find(exp.Case):
                return "SQL", r
        except Exception:  # noqa: BLE001 - not SQL: words
            pass
    w = rule_from_words(r, source_cols)
    if w:
        return "WORDS", w
    return "UNREAD", None


# ------------------------------------------------------------------ what the Requirements step shows
def overview(db, run) -> list[dict]:
    from sqlalchemy import select

    from ..models import JiraIssue, Requirement, RequirementGap
    from .requirements import mapping_choice

    issue = db.scalars(select(JiraIssue).where(JiraIssue.run_id == run.id).order_by(JiraIssue.retrieved_at.desc())).first()
    if not issue:
        return []
    doc = issue.payload or {}
    overrides = (run.settings or {}).get("attachment_mapping") or {}
    ticket = "\n".join([doc.get("summary", ""), doc.get("description", "")])
    reqs = list(db.scalars(select(Requirement).where(Requirement.run_id == run.id)))
    gaps = list(db.scalars(select(RequirementGap).where(RequirementGap.run_id == run.id)))
    out = []
    for a in doc.get("attachments") or []:
        fn = a["filename"]
        p = a.get("parsed")
        if p is None and a.get("content") and fn.lower().endswith((".csv", ".tsv")):
            p = parse(fn, a["content"].encode())
        pre = f"attachment:{fn}#"
        item = {
            "id": str(a["id"]),
            "filename": fn,
            "size": a.get("size"),
            "kind": (p or {}).get("kind") or kind_of(fn),
            "status": "SKIPPED" if a.get("skipped_reason") else "READ",
            "reason": a.get("skipped_reason"),
            "truncated": bool((p or {}).get("truncated")),
            "rules": sum(1 for r in reqs if (r.source_ref or "").startswith(pre)),
            "questions": sum(1 for g in gaps if (g.evidence or "").startswith(pre[:-1]) and g.status == "OPEN"),
            "segments": len((p or {}).get("segments") or []),
            "pages": len({s["ref"] for s in (p or {}).get("segments") or [] if s["ref"].startswith("page")}),
            "sql_lines": ((p or {}).get("text") or "").count("\n") + 1 if (p or {}).get("kind") == "SQL" else 0,
            "sheets": [],
        }
        for sh in (p or {}).get("sheets") or []:
            ch = mapping_choice(a, sh, overrides, ticket)
            hr = ch.get("header_row")
            item["sheets"].append(
                {
                    "name": sh["name"],
                    "rows": len(sh["rows"]),
                    "use": bool(ch.get("use")) and hr is not None,
                    "confirmed": ch.get("confirmed", False),
                    "header_row": hr,
                    "roles": ch.get("roles") or {},
                    "target_table": None if ch.get("target_table") == "__ASK__" else ch.get("target_table"),
                    "needs_table": ch.get("target_table") == "__ASK__",
                    "target_tables": ch.get("target_tables") or [],
                    "grid": sh["rows"][:40],
                }
            )
        out.append(item)
    return out


def sql_text(db, run, att_id: str) -> dict:
    from sqlalchemy import select

    from ..models import JiraIssue

    issue = db.scalars(select(JiraIssue).where(JiraIssue.run_id == run.id).order_by(JiraIssue.retrieved_at.desc())).first()
    for a in (issue.payload or {}).get("attachments") or [] if issue else []:
        if str(a["id"]) == str(att_id) and (a.get("parsed") or {}).get("kind") == "SQL":
            return {"filename": a["filename"], "text": a["parsed"].get("text") or a.get("content") or ""}
    raise ValueError("There is no SQL attachment with this id")
