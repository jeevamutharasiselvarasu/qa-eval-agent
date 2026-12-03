"""Column rules for standalone validation: how the expected value of one target column is computed from the
uploaded source columns, written by the user in one of four ways:

  DIRECT  the source column as it is (default)
  SQL     a row-level SQL expression, e.g. UPPER(TRIM(customers.NAME))
  VISUAL  a source column and a chain of steps (trim, upper, round, ...) compiled to SQL by the visual compiler
  PYTHON  a Python expression or function body over `value` (the input column) and `row` (all source columns),
          run per record in the same sandboxed worker as Python transformations

Rules are user-written only: nothing here generates logic. Every rule is checked before it is saved and works on one
record at a time (no aggregates, windows, subqueries, files or network).
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import sqlglot
from sqlglot import exp

from .transform.python_exec import execute_python, validate_python
from .transform.sql_exec import validate_sql
from .transform.visual import VisualSpecError, compile_expr

METHODS = ("DIRECT", "SQL", "VISUAL", "PYTHON")
CAST_TYPES = {"TEXT": "VARCHAR", "INTEGER": "BIGINT", "DECIMAL": "DOUBLE", "DATE": "DATE", "TIMESTAMP": "TIMESTAMP", "BOOLEAN": "BOOLEAN"}
# visual step -> (label, argument names)
VISUAL_OPS = {
    "TRIM": ("Trim spaces", []),
    "UPPER": ("Upper-case", []),
    "LOWER": ("Lower-case", []),
    "ROUND": ("Round", ["decimals"]),
    "ABS": ("Absolute value", []),
    "ADD": ("Add a number", ["number"]),
    "SUBTRACT": ("Subtract a number", ["number"]),
    "MULTIPLY": ("Multiply by", ["number"]),
    "DIVIDE": ("Divide by", ["number"]),
    "ADD_COLUMN": ("Add another column", ["column"]),
    "SUBTRACT_COLUMN": ("Subtract another column", ["column"]),
    "MULTIPLY_COLUMN": ("Multiply by another column", ["column"]),
    "DEFAULT": ("Replace empty with", ["value"]),
    "NULL_IF": ("Make empty when equal to", ["value"]),
    "REPLACE": ("Replace text", ["find", "replace with"]),
    "SUBSTRING": ("Part of the text", ["start", "length"]),
    "LEFT": ("First characters", ["count"]),
    "RIGHT": ("Last characters", ["count"]),
    "PAD_LEFT": ("Pad on the left", ["length", "character"]),
    "PREFIX": ("Add text before", ["text"]),
    "SUFFIX": ("Add text after", ["text"]),
    "CONCAT_COLUMN": ("Join another column", ["column", "separator"]),
    "MAP_VALUES": ("Map values", ["mapping", "otherwise"]),
    "TO_DATE": ("Read text as a date", ["format"]),
    "FORMAT_DATE": ("Write the date as text", ["format"]),
    "CAST": ("Convert type", ["type"]),
}


class RuleError(ValueError):
    pass


# ------------------------------------------------------------------ column references
def resolve(ref: str, cols_by_alias: dict[str, dict], union_base: str | None = None) -> tuple[str, str]:
    """'alias.COL' (or a unique 'COL') -> (alias, actual column name)."""
    ref = str(ref or "").strip()
    if "." in ref:
        alias, col = ref.split(".", 1)
        if alias not in cols_by_alias:
            raise RuleError(f"'{alias}' is not one of the compared source files")
        hit = next((c for c in cols_by_alias[alias] if c.upper() == col.upper()), None)
        if not hit:
            raise RuleError(f"Column '{col}' not found in source {alias}")
        return (union_base or alias), hit
    owners = [(a, c) for a, cols in cols_by_alias.items() for c in cols if c.upper() == ref.upper()]
    if not owners:
        raise RuleError(f"Column '{ref}' not found in the compared source files")
    if len({a for a, _ in owners}) > 1 and not union_base:
        raise RuleError(f"Column '{ref}' is in several source files: write it as source.{ref}")
    return (union_base or owners[0][0]), owners[0][1]


# ------------------------------------------------------------------ SQL rules
def check_sql(expr: str, cols_by_alias: dict[str, dict], union_base: str | None = None) -> tuple[str, list[str]]:
    """Validate a row-level SQL expression and qualify its columns. Returns (expression, ['alias.COL', ...])."""
    expr = (expr or "").strip().rstrip(";")
    if not expr:
        raise RuleError("Enter the SQL expression")
    if len(expr) > 4000:
        raise RuleError("The expression is too long")
    try:
        tree = sqlglot.parse_one(expr, read="duckdb")
    except Exception as e:  # noqa: BLE001
        raise RuleError(f"Not a valid SQL expression: {str(e).splitlines()[0][:160]}") from e
    if isinstance(tree, (exp.Query, exp.DDL, exp.DML)) or list(tree.find_all(exp.Subquery, exp.Select)):
        raise RuleError("Write one expression for one record (e.g. UPPER(TRIM(customers.NAME))), not a query")
    if list(tree.find_all(exp.AggFunc)) or list(tree.find_all(exp.Window)):
        raise RuleError("Aggregates and window functions are not allowed: a column rule works on one record at a time")
    used = []
    for c in list(tree.find_all(exp.Column)):
        alias, col = resolve(f"{c.table}.{c.name}" if c.table else c.name, cols_by_alias, union_base)
        c.set("table", exp.to_identifier(alias, quoted=True))
        c.set("this", exp.to_identifier(col, quoted=True))
        if f"{alias}.{col}" not in used:
            used.append(f"{alias}.{col}")
    sql = tree.sql("duckdb")
    tables = sorted({u.split(".", 1)[0] for u in used}) or sorted(cols_by_alias)[:1]
    errors, _, _ = validate_sql(f"SELECT {sql} FROM " + ", ".join(f'"{t}"' for t in tables), set(tables))
    if errors:
        raise RuleError(errors[0].message)
    if not used:
        raise RuleError("The expression uses no source column")
    return sql, used


# ------------------------------------------------------------------ visual rules
def _num(v, what):
    try:
        return float(v) if "." in str(v) else int(v)
    except (TypeError, ValueError) as e:
        raise RuleError(f"{what} must be a number") from e


def compile_visual(visual: dict, cols_by_alias: dict[str, dict], union_base: str | None = None) -> tuple[str, list[str]]:
    """{'source': 'alias.COL', 'steps': [{'op': 'TRIM'}, {'op': 'ROUND', 'args': [2]}, ...]} -> (SQL expression, inputs)."""
    alias, col = resolve((visual or {}).get("source"), cols_by_alias, union_base)
    used = [f"{alias}.{col}"]
    node: dict = {"col": f"{alias}.{col}"}

    def other(ref):
        a, c = resolve(ref, cols_by_alias, union_base)
        if f"{a}.{c}" not in used:
            used.append(f"{a}.{c}")
        return {"col": f"{a}.{c}"}

    for i, st in enumerate((visual or {}).get("steps") or [], 1):
        op = str(st.get("op") or "").upper()
        a = list(st.get("args") or [])
        if op not in VISUAL_OPS:
            raise RuleError(f"Step {i}: unknown step '{op}'")
        need = VISUAL_OPS[op][1]
        a += [None] * (len(need) - len(a))
        what = f"Step {i} ({VISUAL_OPS[op][0]})"
        if op in ("TRIM", "UPPER", "LOWER", "ABS"):
            node = {"fn": op, "args": [node]}
        elif op == "ROUND":
            node = {"fn": "ROUND", "args": [node, {"lit": int(_num(a[0] or 0, what))}]}
        elif op in ("ADD", "SUBTRACT", "MULTIPLY", "DIVIDE"):
            sym = {"ADD": "+", "SUBTRACT": "-", "MULTIPLY": "*", "DIVIDE": "/"}[op]
            n = _num(a[0], what)
            if op == "DIVIDE" and n == 0:
                raise RuleError(f"{what}: cannot divide by 0")
            node = {"op": sym, "args": [node, {"lit": n}]}
        elif op in ("ADD_COLUMN", "SUBTRACT_COLUMN", "MULTIPLY_COLUMN"):
            sym = {"ADD_COLUMN": "+", "SUBTRACT_COLUMN": "-", "MULTIPLY_COLUMN": "*"}[op]
            node = {"op": sym, "args": [node, other(a[0])]}
        elif op == "DEFAULT":
            node = {"fn": "COALESCE", "args": [node, {"lit": a[0]}]}
        elif op == "NULL_IF":
            node = {"fn": "NULLIF", "args": [node, {"lit": a[0]}]}
        elif op == "REPLACE":
            if a[0] in (None, ""):
                raise RuleError(f"{what}: enter the text to find")
            node = {"fn": "REPLACE", "args": [node, {"lit": str(a[0])}, {"lit": str(a[1] or "")}]}
        elif op == "SUBSTRING":
            node = {"fn": "SUBSTRING", "args": [node, {"lit": int(_num(a[0] or 1, what))}, {"lit": int(_num(a[1] or 1, what))}]}
        elif op in ("LEFT", "RIGHT"):
            node = {"fn": op, "args": [node, {"lit": int(_num(a[0], what))}]}
        elif op == "PAD_LEFT":
            node = {"fn": "LPAD", "args": [{"cast": node, "to": "VARCHAR"}, {"lit": int(_num(a[0], what))}, {"lit": str(a[1] or "0")[:1]}]}
        elif op == "PREFIX":
            node = {"fn": "CONCAT", "args": [{"lit": str(a[0] or "")}, node]}
        elif op == "SUFFIX":
            node = {"fn": "CONCAT", "args": [node, {"lit": str(a[0] or "")}]}
        elif op == "CONCAT_COLUMN":
            node = {"fn": "CONCAT", "args": [node, {"lit": str(a[1] or "")}, other(a[0])]}
        elif op == "MAP_VALUES":
            mapping = a[0] if isinstance(a[0], dict) else _parse_mapping(a[0], what)
            if not mapping:
                raise RuleError(f"{what}: give at least one value=result pair")
            node = {
                "case": [
                    {"when": {"op": "=", "args": [{"cast": node, "to": "VARCHAR"}, {"lit": str(k)}]}, "then": {"lit": v}}
                    for k, v in mapping.items()
                ],
                **({"else": {"lit": a[1]}} if a[1] not in (None, "") else {"else": node}),
            }
        elif op == "TO_DATE":
            if "%" not in str(a[0] or ""):
                raise RuleError(f"{what}: write the format with % codes, e.g. %d/%m/%Y")
            node = {"cast": {"fn": "STRPTIME", "args": [{"cast": node, "to": "VARCHAR"}, {"lit": str(a[0])}]}, "to": "DATE"}
        elif op == "FORMAT_DATE":
            if "%" not in str(a[0] or ""):
                raise RuleError(f"{what}: write the format with % codes, e.g. %Y-%m-%d")
            node = {"fn": "STRFTIME", "args": [node, {"lit": str(a[0])}]}
        elif op == "CAST":
            t = CAST_TYPES.get(str(a[0] or "").upper())
            if not t:
                raise RuleError(f"{what}: choose one of {', '.join(CAST_TYPES)}")
            node = {"cast": node, "to": t}
    try:
        sql = compile_expr(node)
    except VisualSpecError as e:
        raise RuleError(str(e)) from e
    return sql, used


def _parse_mapping(text, what) -> dict:
    """'A=Active, I=Inactive' -> {'A': 'Active', 'I': 'Inactive'}."""
    out = {}
    for part in str(text or "").split(","):
        if not part.strip():
            continue
        if "=" not in part:
            raise RuleError(f"{what}: write the mapping as value=result, value=result")
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip()
    return out


# ------------------------------------------------------------------ Python rules
def _body(code: str) -> str:
    """A Python expression or a function body (with return) -> the body of `def rule(row, value):`."""
    code = (code or "").strip("\n")
    if not code.strip():
        raise RuleError("Enter the Python rule")
    try:
        ast.parse(code.strip(), mode="eval")
        return f"    return ({code.strip()})\n"
    except SyntaxError:
        pass
    lines = code.splitlines()
    if not any("return" in ln for ln in lines):
        raise RuleError("Write an expression (e.g. value.strip().upper()) or statements ending with return")
    return "".join(f"    {ln}\n" for ln in lines)


def python_program(rules: list[dict], inputs: dict[str, str]) -> str:
    """The sandboxed program: computes each Python column on every record of the `stage` input.

    rules: [{'target', 'code', 'input': 'alias.COL'}]; inputs: hidden stage column -> 'alias.COL'."""
    out = ["import math\n\n"]
    for i, r in enumerate(rules):
        out.append(f"def rule_{i}(row, value):\n{_body(r['code'])}\n")
    out.append(
        "def clean(values):\n"
        "    nums = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values if v is not None)\n"
        "    strs = all(isinstance(v, str) for v in values if v is not None)\n"
        "    if nums or strs:\n"
        "        return [None if isinstance(v, float) and math.isnan(v) else v for v in values]\n"
        "    return [None if v is None else str(v) for v in values]\n\n"
    )
    out.append(f"INPUTS = {json.dumps(inputs)}\n")
    out.append(f"RULES = {json.dumps([[r['target'], r['input']] for r in rules])}\n\n")
    funcs = ", ".join(f"rule_{i}" for i in range(len(rules)))
    out.append(
        "def transform(sources):\n"
        "    df = sources['stage']\n"
        "    hidden = list(INPUTS)\n"
        "    raw = df[hidden].astype('object').where(df[hidden].notna(), None).to_dict('records')\n"
        "    short = {}\n"
        "    for full in INPUTS.values():\n"
        "        name = full.split('.', 1)[1]\n"
        "        short[name] = full if name not in short else None\n"
        f"    funcs = [{funcs}]\n"
        "    for (target, inp), fn in zip(RULES, funcs):\n"
        "        values = []\n"
        "        for n, rec in enumerate(raw, 1):\n"
        "            row = {INPUTS[k]: v for k, v in rec.items()}\n"
        "            for name, full in short.items():\n"
        "                if full:\n"
        "                    row[name] = row[full]\n"
        "            try:\n"
        "                values.append(fn(row, row.get(inp)))\n"
        "            except Exception as e:\n"
        "                raise ValueError('Python rule for ' + target + ' failed on record ' + str(n) + ': ' + repr(e))\n"
        "        df[target] = clean(values)\n"
        "    return df.drop(columns=hidden)\n"
    )
    return "".join(out)


def check_python(code: str, input_ref: str) -> None:
    prog = python_program([{"target": "T", "code": code, "input": input_ref}], {"qa_in_0": input_ref})
    errors, _ = validate_python(prog)
    if errors:
        e = errors[0]
        raise RuleError(f"Python rule: {e.message}")


def run_python(stage: Path, out: Path, rules: list[dict], inputs: dict[str, str], limit: int | None = None) -> None:
    prog = python_program(rules, inputs)
    errors, _, _, _, _ = execute_python(prog, {"stage": stage}, out, limit=limit)
    if errors:
        raise RuleError("; ".join(e.message for e in errors[:3]))
