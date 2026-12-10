"""Target data contract: the agreed structure of the target table, uploaded as a schema sheet (CSV / Excel) or a
CREATE TABLE script. When a run has one, verification checks the target file against it (declared data types,
text length, decimal precision and scale, NOT NULL, primary key, allowed values, date format, column names and
order) instead of only against the expected target the SQL builds or the source file. Optional; both modes.
"""

from __future__ import annotations

import csv
import io
import re

CONTRACT_TYPES = ("INTEGER", "DECIMAL", "TEXT", "DATE", "TIMESTAMP", "BOOLEAN")
HEADERS = {  # sheet header (normalised) -> field
    "column": "name",
    "columnname": "name",
    "name": "name",
    "field": "name",
    "fieldname": "name",
    "targetcolumn": "name",
    "datatype": "type",
    "type": "type",
    "length": "length",
    "maxlength": "length",
    "size": "length",
    "precision": "precision",
    "scale": "scale",
    "decimals": "scale",
    "nullable": "nullable",
    "isnullable": "nullable",
    "null": "nullable",
    "nulls": "nullable",
    "notnull": "not_null",
    "mandatory": "not_null",
    "required": "not_null",
    "primarykey": "primary_key",
    "pk": "primary_key",
    "key": "primary_key",
    "iskey": "primary_key",
    "allowedvalues": "allowed_values",
    "values": "allowed_values",
    "validvalues": "allowed_values",
    "format": "format",
    "dateformat": "format",
}
TYPE_WORDS = [  # (pattern on the base type name, contract type)
    (r"^(TINYINT|SMALLINT|INT|INTEGER|BIGINT|HUGEINT|INT\d|SERIAL|BIGSERIAL|LONG)$", "INTEGER"),
    (r"^(DECIMAL|NUMERIC|NUMBER|DEC|MONEY|SMALLMONEY|FLOAT|FLOAT\d|DOUBLE|REAL|DOUBLEPRECISION)$", "DECIMAL"),
    (r"^(DATE)$", "DATE"),
    (r"^(TIMESTAMP|DATETIME|DATETIME2|SMALLDATETIME|TIMESTAMPTZ|TIMESTAMP_NTZ|TIMESTAMP_LTZ|TIMESTAMP_TZ)$", "TIMESTAMP"),
    (r"^(BOOLEAN|BOOL|BIT)$", "BOOLEAN"),
    (r"^(VARCHAR|NVARCHAR|CHAR|NCHAR|CHARACTER|VARCHAR2|NVARCHAR2|TEXT|NTEXT|STRING|CLOB|UUID|CHARACTERVARYING)$", "TEXT"),
]
TRUE = {"Y", "YES", "TRUE", "1", "X", "PK", "NOT NULL", "MANDATORY", "REQUIRED"}
FALSE = {"N", "NO", "FALSE", "0", "", "NULL", "OPTIONAL"}


class ContractError(ValueError):
    """The uploaded contract cannot be read (message says what is wrong)."""


def _norm(h: str) -> str:
    return re.sub(r"[^a-z]", "", str(h or "").lower())


def _flag(v) -> bool | None:
    s = str(v if v is not None else "").strip().upper()
    if s in TRUE:
        return True
    if s in FALSE:
        return False if s else None
    return None


def _int(v) -> int | None:
    s = str(v if v is not None else "").strip()
    if not s or s.upper() == "MAX":
        return None
    try:
        return int(float(s))
    except ValueError as e:
        raise ContractError(f"'{s}' is not a whole number") from e


def parse_type(raw: str) -> dict:
    """'VARCHAR(50)' -> {type: TEXT, length: 50}; 'NUMBER(12,2)' -> {type: DECIMAL, precision: 12, scale: 2}."""
    s = str(raw or "").strip().upper()
    if not s:
        raise ContractError("a data type is missing")
    m = re.fullmatch(r"([A-Z_][A-Z0-9_ ]*?)\s*(?:\(\s*(MAX|\d+)\s*(?:,\s*(\d+)\s*)?\))?(?:\s+UNSIGNED)?", s)
    if not m:
        raise ContractError(f"unknown data type '{raw}'")
    base = re.sub(r"\s+", "", m.group(1))
    a, b = m.group(2), m.group(3)
    kind = next((t for p, t in TYPE_WORDS if re.match(p, base)), None)
    if not kind:
        raise ContractError(f"unknown data type '{raw}'; use e.g. INTEGER, DECIMAL(12,2), VARCHAR(50), DATE, TIMESTAMP, BOOLEAN")
    out = {"type": kind, "declared": str(raw).strip()}
    if kind == "TEXT" and a and a != "MAX":
        out["length"] = int(a)
    if kind == "DECIMAL" and a and a != "MAX" and base in ("NUMBER", "NUMERIC", "DECIMAL", "DEC"):
        out["precision"], out["scale"] = int(a), int(b) if b is not None else 0
        if out["scale"] == 0:
            out["type"] = "INTEGER"  # DECIMAL(10) / NUMBER(10,0) hold whole numbers
    return out


def _from_rows(rows: list[dict]) -> list[dict]:
    if not rows:
        raise ContractError("The contract has no rows")
    fields = {k: HEADERS.get(_norm(k)) for k in rows[0]}
    if "name" not in fields.values() or "type" not in fields.values():
        raise ContractError("The contract needs at least a column-name column and a data-type column (e.g. 'column' and 'data_type')")
    out, problems = [], []
    for i, r in enumerate(rows, 2):
        vals = {f: r.get(k) for k, f in fields.items() if f}
        name = str(vals.get("name") or "").strip()
        if not name:
            continue
        try:
            col = {"name": name, **parse_type(vals.get("type"))}
            for f in ("length", "precision", "scale"):
                if _int(vals.get(f)) is not None:
                    col[f] = _int(vals.get(f))
            if col["type"] == "INTEGER" and col.get("scale"):
                col["type"] = "DECIMAL"
            nn = _flag(vals.get("not_null"))
            nullable = _flag(vals.get("nullable"))
            pk = bool(_flag(vals.get("primary_key")))
            col["nullable"] = not (pk or nn or nullable is False)
            col["primary_key"] = pk
            av = str(vals.get("allowed_values") or "").strip()
            if av:
                col["allowed_values"] = [x.strip() for x in re.split(r"[|;,]", av) if x.strip()]
            fmt = str(vals.get("format") or "").strip()
            if fmt:
                col["format"] = fmt
            out.append(col)
        except ContractError as e:
            problems.append(f"row {i} ({name}): {e}")
    if problems:
        raise ContractError("The contract has problems: " + "; ".join(problems[:10]))
    _unique(out)
    return out


def _csv_rows(text: str, dialect) -> list[dict]:
    """CSV rows as dicts; an unquoted DECIMAL(12,2) split by a comma delimiter is joined back together."""
    rows = [r for r in csv.reader(io.StringIO(text), dialect=dialect) if any(x.strip() for x in r)]
    if not rows:
        return []
    head, out = [h.strip() for h in rows[0]], []
    for r in rows[1:]:
        fixed: list[str] = []
        for cell in r:
            if fixed and fixed[-1].count("(") > fixed[-1].count(")"):
                fixed[-1] += "," + cell
            else:
                fixed.append(cell)
        out.append(dict(zip(head, fixed, strict=False)))
    return out


def _unique(cols: list[dict]) -> None:
    seen = set()
    for c in cols:
        if c["name"].upper() in seen:
            raise ContractError(f"Column {c['name']} is listed twice")
        seen.add(c["name"].upper())
    if not cols:
        raise ContractError("The contract lists no columns")


def _from_ddl(text: str) -> tuple[str | None, list[dict]]:
    import sqlglot
    from sqlglot import exp

    create, dialect, first_error = None, None, None
    for d in (None, "tsql", "snowflake", "oracle", "postgres", "mysql", "bigquery", "databricks"):  # the first that reads it
        try:
            trees = [t for t in sqlglot.parse(text, read=d) if t is not None]
        except sqlglot.errors.SqlglotError as e:
            first_error = first_error or e
            continue
        create = next((t for t in trees if isinstance(t, exp.Create) and isinstance(t.this, exp.Schema)), None)
        if create:
            dialect = d
            break
    if not create:
        why = f": {str(first_error).splitlines()[0][:200]}" if first_error else ""
        raise ContractError("No CREATE TABLE statement with columns could be read" + why)
    schema = create.this
    table = schema.this.name if schema.this is not None else None
    pk_cols: set[str] = set()
    for c in schema.expressions:
        if isinstance(c, exp.PrimaryKey):
            pk_cols |= {e.name.upper() for e in c.expressions}
    cols = []
    for c in schema.expressions:
        if not isinstance(c, exp.ColumnDef):
            continue
        kind = c.args.get("kind")
        if kind is None:
            raise ContractError(f"Column {c.name} has no data type")
        col = {"name": c.name, **parse_type(re.sub(r"[\[\]`\"]", "", kind.sql(dialect=dialect)))}
        cons = [k.kind for k in c.constraints or []]
        pk = any(isinstance(k, exp.PrimaryKeyColumnConstraint) for k in cons) or c.name.upper() in pk_cols
        nn = any(isinstance(k, exp.NotNullColumnConstraint) and not k.args.get("allow_null") for k in cons)
        col["primary_key"] = pk
        col["nullable"] = not (pk or nn)
        cols.append(col)
    _unique(cols)
    return table, cols


def parse(filename: str, data: bytes) -> dict:
    """Read a contract file: CSV / Excel schema sheet, or a .sql / .ddl / .txt file with CREATE TABLE."""
    name = filename.lower()
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook

        try:
            ws = load_workbook(io.BytesIO(data), read_only=True, data_only=True).active
        except Exception as e:  # noqa: BLE001 - any unreadable workbook
            raise ContractError(f"The Excel file could not be read: {e}") from e
        it = ws.iter_rows(values_only=True)
        head = [str(h or "").strip() for h in next(it, [])]
        rows = [dict(zip(head, ["" if v is None else v for v in r], strict=False)) for r in it if any(v not in (None, "") for v in r)]
        table, cols = None, _from_rows(rows)
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        if name.endswith((".sql", ".ddl")) or re.match(r"\s*(--[^\n]*\n\s*)*CREATE\s", text, re.I):
            table, cols = _from_ddl(text)
        elif name.endswith((".csv", ".txt", ".tsv")):
            sample = text[:4096]
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
            except csv.Error:
                dialect = csv.excel
            table, cols = None, _from_rows(_csv_rows(text, dialect))
        else:
            raise ContractError("Upload a CSV or Excel schema sheet, or a .sql file with CREATE TABLE")
    return {"file": filename, "table": table, "columns": cols}


def describe(c: dict) -> str:
    """Readable declared type: DECIMAL(12,2), TEXT(50) ..."""
    t = c["type"]
    if t == "TEXT" and c.get("length"):
        return f"TEXT({c['length']})"
    if t in ("DECIMAL", "INTEGER") and c.get("precision"):
        return f"{t}({c['precision']},{c.get('scale', 0)})" if t == "DECIMAL" else f"INTEGER({c['precision']})"
    return t


def semantics(v: dict) -> tuple[set, set]:
    """(what a whole-target test checks, what makes it redundant), so the same check is not generated twice."""
    t, table = v.get("type"), v.get("table", "actual")
    if t == "KEY_UNIQUE":
        k = {("UNIQUE", table, tuple(sorted(c.upper() for c in v.get("columns") or [])))}
        return k, k
    if t == "NOT_NULL" and not v.get("include_blank"):
        k = {("NOT_NULL", table, c.upper()) for c in v.get("columns") or []}
        return k, k
    if t == "VALUE_PROPERTY" and v.get("property") in ("NOT_NULL", "NOT_BLANK"):
        k = {("NOT_NULL", table, str(v.get("column")).upper())}
        return k, k
    if t == "NULL_COUNT":  # a column that must never be null is already checked more strictly
        return set(), {("NOT_NULL", "actual", str(v.get("column")).upper())}
    if t == "COLUMN_TYPE":  # a declared contract type is stricter than the inferred expected type
        return set(), {("TYPE", str(v.get("column")).upper())}
    if t == "VALUE_PROPERTY" and v.get("property") == "CASTABLE":
        return {("TYPE", str(v.get("column")).upper())}, set()
    return set(), set()


def blank_is_null(settings: dict | None, column: str) -> bool:
    """Do the null checks count a blank text value as null in this column? (run settings; default yes)"""
    s = settings or {}
    if not s.get("blank_is_null", True):
        return False
    return column.upper() not in {c.upper() for c in s.get("blank_allowed_columns") or []}


def test_specs(contract: dict, settings: dict | None = None) -> list[dict]:
    """The verification tests a contract defines: {category, test_type, title, validation, expected, priority, severity}."""
    cols = contract["columns"]
    names = [c["name"] for c in cols]
    src = contract.get("file") or "the contract"
    out: list[dict] = []

    def add(cat, test_type, title, v, expected, priority="P2", severity="MAJOR"):
        out.append(
            {
                "category": cat,
                "test_type": test_type,
                "title": title,
                "validation": {**v, "contract": True},
                "expected": expected,
                "priority": priority,
                "severity": severity,
            }
        )

    for aspect, tt, title, expected, pr, sev in (
        ("count", "POSITIVE", f"Target has the {len(cols)} columns of the data contract", f"{len(cols)} columns", "P2", "MAJOR"),
        ("missing", "NEGATIVE", "Every contract column is present in the target file", "0 missing columns", "P1", "CRITICAL"),
        ("extra", "NEGATIVE", "Target file has no columns outside the data contract", "0 unexpected columns", "P2", "MAJOR"),
        ("names", "POSITIVE", "Column names are spelled exactly as in the data contract", "0 name differences", "P2", "MAJOR"),
        ("order", "POSITIVE", "Columns are in the data contract's order", "Same order", "P3", "MINOR"),
    ):
        add(
            "Schema validation",
            tt,
            title,
            {"type": "CONTRACT_SCHEMA", "aspect": aspect, "columns": names, "source": src},
            expected,
            pr,
            sev,
        )
    for c in cols:
        n = c["name"]
        if c["type"] != "TEXT":
            add(
                "Data type",
                "POSITIVE",
                f"Every {n} value is a valid {c['type'].lower()} ({c.get('declared') or describe(c)})",
                {"type": "VALUE_PROPERTY", "column": n, "property": "CASTABLE", "arg": c["type"]},
                "0 invalid values",
            )
        if c["type"] == "TEXT" and c.get("length"):
            add(
                "Length and precision",
                "NEGATIVE",
                f"{n} is at most {c['length']} characters long",
                {"type": "VALUE_PROPERTY", "column": n, "property": "MAX_LENGTH", "arg": c["length"]},
                f"0 values longer than {c['length']}",
            )
        if c["type"] == "DECIMAL" and c.get("scale") is not None and c.get("precision"):
            add(
                "Length and precision",
                "NEGATIVE",
                f"{n} has at most {c['scale']} decimal place(s)",
                {"type": "VALUE_PROPERTY", "column": n, "property": "MAX_DECIMALS", "arg": c["scale"]},
                f"0 values with more than {c['scale']} decimals",
            )
        if c["type"] in ("DECIMAL", "INTEGER") and c.get("precision"):
            digits = c["precision"] - (c.get("scale") or 0)
            add(
                "Length and precision",
                "NEGATIVE",
                f"{n} fits {describe(c)} (at most {digits} digit(s) before the decimal point)",
                {"type": "VALUE_PROPERTY", "column": n, "property": "MAX_DIGITS", "arg": digits},
                "0 values too large for the declared precision",
            )
        if c.get("format") and c["type"] in ("DATE", "TIMESTAMP"):
            add(
                "Data type",
                "POSITIVE",
                f"{n} is written as {c['format']}",
                {"type": "VALUE_PROPERTY", "column": n, "property": "DATE_FORMAT", "arg": _strptime(c["format"])},
                "0 values in another format",
            )
        if not c.get("nullable", True) and not c.get("primary_key"):  # a key's NOT NULL is tested with the key
            blank = blank_is_null(settings, n) and c["type"] == "TEXT"
            add(
                "Null check",
                "NEGATIVE",
                f"{n} is never null{' or blank' if blank else ''} (NOT NULL in the data contract)",
                {"type": "VALUE_PROPERTY", "column": n, "property": "NOT_BLANK" if blank else "NOT_NULL"},
                f"0 null{' or blank' if blank else ''} values",
                "P1",
            )
        if c.get("allowed_values"):
            add(
                "Allowed values",
                "NEGATIVE",
                f"{n} only contains the allowed values ({', '.join(c['allowed_values'])[:80]})",
                {
                    "type": "VALUE_PROPERTY",
                    "column": n,
                    "property": "ALLOWED_VALUES",
                    "arg": c["allowed_values"],
                    "allow_null": c.get("nullable", True),
                },
                "0 other values",
            )
    pk = [c["name"] for c in cols if c.get("primary_key")]
    if pk:
        add(
            "Duplicate check",
            "NEGATIVE",
            f"Primary key {' + '.join(pk)} is unique in the target",
            {"type": "KEY_UNIQUE", "table": "actual", "columns": pk},
            "0 duplicate keys",
            "P1",
            "CRITICAL",
        )
        add(
            "Null check",
            "NEGATIVE",
            f"Primary key {' + '.join(pk)} is never null in the target",
            {"type": "NOT_NULL", "table": "actual", "columns": pk},
            "0 null keys",
            "P1",
            "CRITICAL",
        )
    return out


def _strptime(fmt: str) -> str:
    """'YYYY-MM-DD' / 'dd/MM/yyyy HH:mm:ss' -> strptime format; a value that already has % is kept."""
    if "%" in fmt:
        return fmt
    out = fmt
    for a, b in (
        ("YYYY", "%Y"),
        ("yyyy", "%Y"),
        ("YY", "%y"),
        ("yy", "%y"),
        ("MM", "%m"),
        ("DD", "%d"),
        ("dd", "%d"),
        ("HH", "%H"),
        ("hh", "%H"),
        ("mm", "%M"),
        ("SS", "%S"),
        ("ss", "%S"),
    ):
        out = out.replace(a, b)
    return out


TEMPLATE = (
    "column,data_type,nullable,primary_key,allowed_values,format\n"
    "CUSTOMER_ID,VARCHAR(10),N,Y,,\n"
    "CUSTOMER_NAME,VARCHAR(100),N,N,,\n"
    "SEGMENT,VARCHAR(20),Y,N,RETAIL|SMB|ENTERPRISE,\n"
    "NET_AMOUNT,DECIMAL(12,2),N,N,,\n"
    "TXN_COUNT,INTEGER,N,N,,\n"
    "JOINED_ON,DATE,Y,N,,YYYY-MM-DD\n"
)
