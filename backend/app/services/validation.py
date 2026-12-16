"""Deterministic ValidationEngine. Owns every PASS/FAIL decision. No AI is involved here.

Each check receives registered DuckDB views: `expected`, `actual` and `src_<alias>` (sources), and returns a
CheckOutcome. Technical problems raise and are recorded by the caller as ERROR (never as FAIL).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from .datasets import _jsonable

NUMERIC = (
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "HUGEINT",
    "FLOAT",
    "DOUBLE",
    "DECIMAL",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
    "REAL",
)


@dataclass
class CheckOutcome:
    status: str  # PASS | FAIL | BLOCKED | SKIPPED
    expected: str = ""
    actual: str = ""
    message: str = ""
    metrics: dict = field(default_factory=dict)
    evidence_columns: list[str] = field(default_factory=list)
    evidence_rows: list[dict] = field(default_factory=list)


class CheckError(Exception):
    """Technical failure (bad config, missing table) -> recorded as ERROR."""


def q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def lit(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def key_expr(cols: list[str], alias: str | None = None) -> str:
    """One text value for a (composite) key, so a scope can name records by several key columns; a null part is kept."""
    pre = f"{alias}." if alias else ""
    return "CONCAT(" + ", '\x1f', ".join(f"COALESCE(CAST({pre}{q(c)} AS VARCHAR), '\x00')" for c in cols) + ")"


class ValidationContext:
    def __init__(
        self, expected: Path | None, actual: Path | None, sources: dict[str, Path], max_rows: int = 200, files: dict | None = None
    ):
        self.files = files or {}  # view name -> how its file was read (format, delimiter, header, ...)
        self.con = duckdb.connect(":memory:")
        self.con.execute("SET threads=2")
        self.max_rows = max_rows
        self.paths: dict[str, Path] = {}
        if expected:
            self.paths["expected"] = expected
            self.con.execute(f"CREATE VIEW expected AS SELECT * FROM read_parquet({lit(str(expected))})")
        if actual:
            self.paths["actual"] = actual
            self.con.execute(f"CREATE VIEW actual AS SELECT * FROM read_parquet({lit(str(actual))})")
        for a, p in sources.items():
            self.paths["src_" + a] = p
            self.con.execute(f"CREATE VIEW {q('src_' + a)} AS SELECT * FROM read_parquet({lit(str(p))})")
        self._cols: dict[str, dict[str, str]] = {}

    def apply_scope(self, scope: dict) -> int:
        """Limit this check to the records that hit one edge case in the UPLOADED data.

        scope = {"sql": query over the src_ views returning key values, "restrict": {view: key column}}.
        The key values are computed first; then every listed view is redefined to those keys only.
        An empty `restrict` only requires the edge case to exist. Returns the number of matching keys."""
        self.con.execute(f"CREATE TEMP TABLE __scope AS SELECT DISTINCT * FROM ({scope['sql']}) AS s(k) WHERE k IS NOT NULL")
        n = self.one("SELECT COUNT(*) FROM __scope")[0]
        for view, key in (scope.get("restrict") or {}).items():
            keys = key if isinstance(key, list) else [key]  # a list: a composite key (the scope returns key_expr values)
            cs = [self.col(view, k) for k in keys]
            if not all(cs):
                raise CheckError(f"Scope key {', '.join(keys)} not found in {view}")
            ref = f"CAST({q(cs[0])} AS VARCHAR)" if len(cs) == 1 else key_expr(cs)
            self.con.execute(
                f"CREATE OR REPLACE VIEW {q(view)} AS SELECT * FROM read_parquet({lit(str(self.paths[view]))}) "
                f"WHERE {ref} IN (SELECT CAST(k AS VARCHAR) FROM __scope)"
            )
        self._cols.clear()
        return n

    def close(self):
        self.con.close()

    def cols(self, table: str) -> dict[str, str]:
        if table not in self._cols:
            try:
                rows = self.con.execute(f"DESCRIBE {q(table)}").fetchall()
            except duckdb.Error as e:
                raise CheckError(f"Table '{table}' is not available: {e}") from e
            self._cols[table] = {r[0]: r[1] for r in rows}
        return self._cols[table]

    def col(self, table: str, name: str) -> str | None:
        """Case-insensitive column resolution."""
        for c in self.cols(table):
            if c.upper() == name.upper():
                return c
        return None

    def one(self, sql: str):
        return self.con.execute(sql).fetchone()

    def rows(self, sql: str) -> tuple[list[str], list[dict]]:
        cur = self.con.execute(sql)
        names = [d[0] for d in cur.description]
        return names, [{k: _jsonable(v) for k, v in zip(names, r, strict=True)} for r in cur.fetchall()]


def _family(t: str) -> str:
    b = t.split("(")[0].upper()
    if b in NUMERIC:
        return "numeric"
    if b.startswith(("DATE", "TIMESTAMP", "TIME")):
        return "temporal"
    if b == "BOOLEAN":
        return "boolean"
    return "string"


def _keys(ctx: ValidationContext, spec: dict, table: str) -> list[str]:
    keys = spec.get("keys") or []
    if not keys:
        raise CheckError("No approved business key configured for this check")
    out = []
    for k in keys:
        c = ctx.col(table, k)
        if not c:
            raise CheckError(f"Key column '{k}' not found in {table}")
        out.append(c)
    return out


def _key_join(ek: list[str], ak: list[str], le: str = "e", la: str = "a") -> str:
    return " AND ".join(f"{le}.{q(x)} IS NOT DISTINCT FROM {la}.{q(y)}" for x, y in zip(ek, ak, strict=True))


def _where(table: str) -> str:
    return {"actual": "uploaded target", "expected": "expected target"}.get(table, table)


# ------------------------------------------------------------------ checks
def check_schema(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    e, a = ctx.cols("expected"), ctx.cols("actual")
    norm = (lambda s: s.upper()) if spec.get("case_insensitive", True) else (lambda s: s)
    en, an = {norm(k): (k, v) for k, v in e.items()}, {norm(k): (k, v) for k, v in a.items()}
    missing = [en[k][0] for k in en if k not in an]
    extra = [an[k][0] for k in an if k not in en]
    type_mm = [
        {"column": en[k][0], "expected_type": en[k][1], "actual_type": an[k][1]}
        for k in en
        if k in an and _family(en[k][1]) != _family(an[k][1])
    ]
    rows = (
        [{"issue": "MISSING_IN_TARGET", "column": c} for c in missing]
        + [{"issue": "UNEXPECTED_IN_TARGET", "column": c} for c in extra]
        + [{"issue": "TYPE_FAMILY_MISMATCH", **t} for t in type_mm]
    )
    ok = not missing and not extra and not type_mm
    return CheckOutcome(
        "PASS" if ok else "FAIL",
        ", ".join(f"{k}:{_family(v)}" for k, v in e.items()),
        ", ".join(f"{k}:{_family(v)}" for k, v in a.items()),
        "Schemas match" if ok else f"{len(missing)} missing, {len(extra)} unexpected, {len(type_mm)} type mismatches",
        {"missing": missing, "unexpected": extra, "type_mismatches": len(type_mm)},
        ["issue", "column", "expected_type", "actual_type"],
        rows,
    )


def check_row_count(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    e = ctx.one("SELECT COUNT(*) FROM expected")[0]
    a = ctx.one("SELECT COUNT(*) FROM actual")[0]
    return CheckOutcome(
        "PASS" if e == a else "FAIL",
        str(e),
        str(a),
        "Counts match" if e == a else f"The expected data has {e} records, the target has {a} (difference {a - e:+d})",
        {"expected_count": e, "actual_count": a, "difference": a - e},
    )


def check_key_unique(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    t = spec.get("table", "actual")
    cols = [ctx.col(t, c) or c for c in spec["columns"]]
    for c, raw in zip(cols, spec["columns"], strict=True):
        if c not in ctx.cols(t):
            raise CheckError(f"Column {raw} not found in the {_where(t)}")
    kc = ", ".join(q(c) for c in cols)
    names, rows = ctx.rows(
        f"SELECT {kc}, COUNT(*) AS occurrences FROM {q(t)} GROUP BY {kc} HAVING COUNT(*) > 1 ORDER BY occurrences DESC LIMIT {ctx.max_rows}"
    )
    n = ctx.one(f"SELECT COUNT(*) FROM (SELECT {kc} FROM {q(t)} GROUP BY {kc} HAVING COUNT(*) > 1)")[0]
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL",
        "0 duplicate keys",
        f"{n} duplicate key{'' if n == 1 else 's'}",
        "Key is unique" if n == 0 else f"{n} key value(s) occur more than once in the {_where(t)}",
        {"duplicate_keys": n},
        names,
        rows,
    )


def check_not_null(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    t = spec.get("table", "actual")
    total, details, ev = 0, {}, []
    for raw in spec["columns"]:
        c = ctx.col(t, raw)
        if not c:
            raise CheckError(f"Column {raw} not found in the {_where(t)}")
        blank = f" OR TRIM(CAST({q(c)} AS VARCHAR)) = ''" if spec.get("include_blank") else ""
        n = ctx.one(f"SELECT COUNT(*) FROM {q(t)} WHERE {q(c)} IS NULL{blank}")[0]
        details[c] = n
        total += n
        if n:
            _, rows = ctx.rows(f"SELECT * FROM {q(t)} WHERE {q(c)} IS NULL{blank} LIMIT {ctx.max_rows}")
            ev.extend({"column": c, **r} for r in rows)
    return CheckOutcome(
        "PASS" if total == 0 else "FAIL",
        "0 nulls",
        f"{total} nulls",
        "No nulls" if total == 0 else f"Null values found: {details}",
        {"null_counts": details},
        list(ev[0].keys()) if ev else [],
        ev[: ctx.max_rows],
    )


def _recon(ctx: ValidationContext, spec: dict, direction: str) -> CheckOutcome:
    E = spec.get("expected_table", "expected")
    ek, ak = _keys(ctx, spec, E), _keys(ctx, spec, "actual")
    src, other, sk, ok_ = (E, "actual", ek, ak) if direction == "missing" else ("actual", E, ak, ek)
    cond = _key_join(sk, ok_, "s", "o")
    base = f"FROM {src} s WHERE NOT EXISTS (SELECT 1 FROM {other} o WHERE {cond})"
    n = ctx.one(f"SELECT COUNT(*) {base}")[0]
    names, rows = ctx.rows(f"SELECT s.* {base} LIMIT {ctx.max_rows}")
    label = "missing from uploaded target" if direction == "missing" else "in uploaded target but not expected"
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL",
        "0 records",
        f"{n} record{'' if n == 1 else 's'}",
        f"No records {label}" if n == 0 else f"{n} record(s) {label}",
        {"count": n, "keys": sk},
        names,
        rows,
    )


def compare_targets(expected: Path, actual: Path, keys: list[str], limit: int = 2000) -> dict:
    """Column-by-column comparison of the expected target with the uploaded target, independent of any test case.

    Records are matched on the business key (keys that occur more than once on either side are left out, since they
    cannot be matched one-to-one). Every column present in both tables, other than the key, is compared once.
    Returns {"keys", "columns": [{column, compared, differences}], "differences": [one row per record and column],
    "total_differences", "truncated", "duplicate_keys_excluded"}."""
    ctx = ValidationContext(expected, actual, {})
    try:
        ek, ak = [], []
        for k in keys:
            e, a = ctx.col("expected", k), ctx.col("actual", k)
            if not e or not a:
                raise CheckError(f"Key column '{k}' not found in both targets")
            ek.append(e)
            ak.append(a)
        if not ek:
            raise CheckError("No business key, so records cannot be matched")

        def unique(t, kl):
            cols = ", ".join(q(k) for k in kl)
            return f"(SELECT * FROM {t} WHERE ({cols}) IN (SELECT ({cols}) FROM {t} GROUP BY ALL HAVING COUNT(*) = 1))"

        join = f"FROM {unique('expected', ek)} e JOIN {unique('actual', ak)} a ON {_key_join(ek, ak)}"
        compared = ctx.one(f"SELECT COUNT(*) {join}")[0]
        excluded = ctx.one(
            f"SELECT (SELECT COUNT(*) FROM expected) - (SELECT COUNT(*) FROM {unique('expected', ek)}) + "
            f"(SELECT COUNT(*) FROM actual) - (SELECT COUNT(*) FROM {unique('actual', ak)})"
        )[0]
        key_upper = {k.upper() for k in ek}
        acols = {c.upper(): c for c in ctx.cols("actual")}
        keysel = " || '|' || ".join(f"COALESCE(CAST(e.{q(k)} AS VARCHAR), '')" for k in ek)
        per_col, parts = [], []
        for ec, etype in ctx.cols("expected").items():
            if ec.upper() in key_upper or ec.upper() not in acols:
                continue
            ac = acols[ec.upper()]
            ev, av = f"e.{q(ec)}", f"a.{q(ac)}"
            fam = _family(etype)
            if fam == "numeric":
                avn = f"TRY_CAST({av} AS DOUBLE)"
                mismatch = (
                    f"NOT (({ev} IS NULL AND {av} IS NULL) OR ({ev} IS NOT NULL AND {avn} IS NOT NULL AND "
                    f"ABS(CAST({ev} AS DOUBLE) - {avn}) <= 1e-9))"
                )
                diff = f"ROUND({avn} - CAST({ev} AS DOUBLE), 6)"
            else:

                def norm(x, fam=fam):
                    x = f"CAST({x} AS VARCHAR)"
                    return f"CAST(TRY_CAST({x} AS TIMESTAMP) AS VARCHAR)" if fam == "temporal" else x

                mismatch = f"NOT ({norm(ev)} IS NOT DISTINCT FROM {norm(av)})"
                diff = "NULL"
            n = ctx.one(f"SELECT COUNT(*) {join} WHERE {mismatch}")[0]
            per_col.append({"column": ec, "compared": compared, "differences": n})
            if n:
                parts.append(
                    f'SELECT {keysel} AS business_key, {lit(ec)} AS "column", CAST({ev} AS VARCHAR) AS expected, '
                    f"CAST({av} AS VARCHAR) AS actual, CAST({diff} AS DOUBLE) AS difference {join} WHERE {mismatch}"
                )
        rows, diff_records = [], 0
        if parts:
            _, rows = ctx.rows(f'SELECT * FROM ({" UNION ALL ".join(parts)}) ORDER BY business_key, "column" LIMIT {limit}')
            diff_records = ctx.one(f"SELECT COUNT(DISTINCT business_key) FROM ({' UNION ALL '.join(parts)})")[0]
        total = sum(c["differences"] for c in per_col)
        ekl, akl = ", ".join(q(k) for k in ek), ", ".join(q(k) for k in ak)
        ed, ad = f"(SELECT DISTINCT {ekl} FROM expected)", f"(SELECT DISTINCT {akl} FROM actual)"
        matched = ctx.one(f"SELECT COUNT(*) FROM {ed} e WHERE EXISTS (SELECT 1 FROM {ad} a WHERE {_key_join(ek, ak)})")[0]
        missing = ctx.one(f"SELECT COUNT(*) FROM {ed} e WHERE NOT EXISTS (SELECT 1 FROM {ad} a WHERE {_key_join(ek, ak)})")[0]
        additional = ctx.one(f"SELECT COUNT(*) FROM {ad} a WHERE NOT EXISTS (SELECT 1 FROM {ed} e WHERE {_key_join(ek, ak)})")[0]
        dup_t = ctx.one(f"SELECT COUNT(*) FROM (SELECT {akl} FROM actual GROUP BY ALL HAVING COUNT(*) > 1)")[0]
        dup_e = ctx.one(f"SELECT COUNT(*) FROM (SELECT {ekl} FROM expected GROUP BY ALL HAVING COUNT(*) > 1)")[0]
        dup_rows = ctx.one("SELECT COUNT(*) - (SELECT COUNT(*) FROM (SELECT DISTINCT * FROM actual)) FROM actual")[0]
        return {
            "keys": ek,
            "columns": per_col,
            "differences": rows,
            "total_differences": total,
            "records_with_differences": diff_records,
            "truncated": total > len(rows),
            "duplicate_keys_excluded": excluded,
            "records": {
                "expected": ctx.one("SELECT COUNT(*) FROM expected")[0],
                "target": ctx.one("SELECT COUNT(*) FROM actual")[0],
                "matched_keys": matched,
                "missing_in_target": missing,
                "additional_in_target": additional,
                "duplicate_keys_in_target": dup_t,
                "duplicate_keys_in_expected": dup_e,
                "duplicate_rows_in_target": int(dup_rows),
            },
        }
    finally:
        ctx.close()


def check_column_match(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    E = spec.get("expected_table", "expected")
    ek, ak = _keys(ctx, spec, E), _keys(ctx, spec, "actual")
    ec, ac = ctx.col(E, spec["column"]), ctx.col("actual", spec["column"])
    if not ec:
        raise CheckError(f"Column {spec['column']} is not in the {_where(E)}")
    if not ac:
        return CheckOutcome(
            "FAIL",
            spec["column"],
            "column missing",
            f"Column {spec['column']} is missing from the uploaded target",
            {"missing_column": True},
        )
    fam = {"NUMBER": "numeric", "TEXT": "string", "DATE": "temporal"}.get(str(spec.get("compare") or "AUTO").upper())
    fam = fam or _family(ctx.cols(E)[ec])  # AUTO: compare the way the expected column is typed
    ekl, akl = ", ".join(q(k) for k in ek), ", ".join(q(k) for k in ak)
    eu = (
        f"(SELECT * FROM {E} WHERE ({ekl}) IN (SELECT ({ekl}) FROM {E} GROUP BY ALL HAVING COUNT(*) = 1))"
        if len(ek) > 1
        else f"(SELECT * FROM {E} WHERE {q(ek[0])} IN (SELECT {q(ek[0])} FROM {E} GROUP BY 1 HAVING COUNT(*) = 1))"
    )
    au = (
        f"(SELECT * FROM actual WHERE ({akl}) IN (SELECT ({akl}) FROM actual GROUP BY ALL HAVING COUNT(*) = 1))"
        if len(ak) > 1
        else f"(SELECT * FROM actual WHERE {q(ak[0])} IN (SELECT {q(ak[0])} FROM actual GROUP BY 1 HAVING COUNT(*) = 1))"
    )
    tol = float(spec.get("tolerance") or 0.0)
    ev, av = f"e.{q(ec)}", f"a.{q(ac)}"
    if fam == "numeric":
        evn, avn = f"TRY_CAST({ev} AS DOUBLE)", f"TRY_CAST({av} AS DOUBLE)"
        # equal: both null, both numbers within tolerance, or both non-numeric with the same text
        mismatch = (
            f"NOT (({ev} IS NULL AND {av} IS NULL) OR ({evn} IS NOT NULL AND {avn} IS NOT NULL AND ABS({evn} - {avn}) <= {tol} + 1e-9)"
            f" OR ({evn} IS NULL AND {avn} IS NULL AND {ev} IS NOT NULL AND {av} IS NOT NULL"
            f" AND TRIM(CAST({ev} AS VARCHAR)) = TRIM(CAST({av} AS VARCHAR))))"
        )
        diff = f"{avn} - {evn}"
    else:

        def norm(x):
            x = f"CAST({x} AS VARCHAR)"
            if fam == "temporal":  # same instant written differently is equal; text that is not a date compares as text
                x = f"COALESCE(CAST(TRY_CAST({x} AS TIMESTAMP) AS VARCHAR), {x})"
            if spec.get("trim"):
                x = f"TRIM({x})"
            if spec.get("case_insensitive"):
                x = f"UPPER({x})"
            return x

        mismatch = f"NOT ({norm(ev)} IS NOT DISTINCT FROM {norm(av)})"
        diff = "NULL"
    join = f"FROM {eu} e JOIN {au} a ON {_key_join(ek, ak)}"
    compared = ctx.one(f"SELECT COUNT(*) {join}")[0]
    n = ctx.one(f"SELECT COUNT(*) {join} WHERE {mismatch}")[0]
    dup_excl = ctx.one(f"SELECT (SELECT COUNT(*) FROM {E}) - (SELECT COUNT(*) FROM {eu})")[0]
    keysel = ", ".join(f"e.{q(k)} AS {q(k)}" for k in ek)
    names, rows = ctx.rows(
        f"SELECT {keysel}, {lit(ec)} AS column_name, {ev} AS expected, {av} AS actual, {diff} AS difference "
        f"{join} WHERE {mismatch} ORDER BY ALL LIMIT {ctx.max_rows}"
    )
    exp_rows = ctx.one(f"SELECT COUNT(*) FROM {E}")[0]
    metrics = {"compared": compared, "mismatches": n, "tolerance": tol, "family": fam, "duplicate_key_rows_excluded": dup_excl}
    if compared == 0 and exp_rows > 0:
        return CheckOutcome("BLOCKED", "", "", "No records with matching unique keys to compare", metrics)
    msg = f"All {compared} matched records agree" if n == 0 else f"{n} of {compared} matched records differ in {ec}"
    if dup_excl:
        msg += f" ({dup_excl} rows with duplicate keys excluded; see key uniqueness check)"
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL", f"{compared} matching values", f"{n} mismatch{'' if n == 1 else 'es'}", msg, metrics, names, rows
    )


def check_key_coverage(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    t = spec.get("table", "actual")
    base = "src_" + spec["base"]
    bk = ctx.col(base, spec["base_key"])
    tk = ctx.col(t, spec["key"])
    if not bk or not tk:
        raise CheckError("Key column not found for coverage check")
    sql = (
        f"FROM (SELECT DISTINCT {q(bk)} AS k FROM {q(base)} WHERE {q(bk)} IS NOT NULL) b "
        f"WHERE NOT EXISTS (SELECT 1 FROM {q(t)} x WHERE x.{q(tk)} = b.k)"
    )
    n = ctx.one(f"SELECT COUNT(*) {sql}")[0]
    total = ctx.one(f"SELECT COUNT(DISTINCT {q(bk)}) FROM {q(base)}")[0]
    names, rows = ctx.rows(f"SELECT b.k AS {q(spec['base_key'])} {sql} ORDER BY 1 LIMIT {ctx.max_rows}")
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL",
        f"{total} base keys present",
        f"{n} missing",
        f"All {total} {spec['base']}.{spec['base_key']} values appear in the {_where(t)}"
        if n == 0
        else f"{n} of {total} {spec['base']}.{spec['base_key']} values are missing from the {_where(t)}",
        {"missing": n, "base_keys": total},
        names,
        rows,
    )


def check_unmatched_defaults(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    t = spec.get("table", "actual")
    base, right = "src_" + spec["base"], "src_" + spec["right"]
    rf = spec.get("right_filter")
    where = ""
    if rf:
        c = ctx.col(right, rf["column"])
        where = f"WHERE {q(c)} {rf['op']} {lit(rf['value'])}"
    jk = spec["join_keys"]
    rk = spec.get("right_join_keys") or jk  # the matching columns of the right table (the names may differ)
    for k, r_ in zip(jk, rk, strict=False):
        if not ctx.col(base, k) or not ctx.col(right, r_):
            raise CheckError(f"Join column {spec['base']}.{k} or {spec['right']}.{r_} not found")
    cond = " AND ".join(f"r.{q(ctx.col(right, r_))} = b.{q(ctx.col(base, k))}" for k, r_ in zip(jk, rk, strict=False))
    tk = ctx.col(t, spec["key"])
    bk = ctx.col(base, spec["key"])
    unmatched = (
        f"SELECT DISTINCT b.{q(bk)} AS k FROM {q(base)} b "
        f"WHERE NOT EXISTS (SELECT 1 FROM (SELECT * FROM {q(right)} {where}) r WHERE {cond})"
    )
    viol = []
    for col, val in spec["defaults"].items():
        c = ctx.col(t, col)
        if not c:
            raise CheckError(f"Column {col} not found in the {_where(t)}")
        viol.append(f"NOT (x.{q(c)} IS NOT DISTINCT FROM {lit(val)})")
    sel = ", ".join(f"x.{q(ctx.col(t, col))}" for col in spec["defaults"])
    sql = f"FROM {q(t)} x JOIN ({unmatched}) u ON x.{q(tk)} = u.k WHERE {' OR '.join(viol)}"
    n = ctx.one(f"SELECT COUNT(*) {sql}")[0]
    total = ctx.one(f"SELECT COUNT(*) FROM ({unmatched})")[0]
    names, rows = ctx.rows(f"SELECT x.{q(tk)}, {sel} {sql} LIMIT {ctx.max_rows}")
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL",
        ", ".join(f"{k}={v}" for k, v in spec["defaults"].items()),
        f"{n} violations",
        f"{total} unmatched key(s) checked; {n} without the required defaults",
        {"unmatched_keys": total, "violations": n},
        names,
        rows,
    )


def check_duplicate_rows(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    t = spec.get("table", "actual")
    n = (
        ctx.one(f"SELECT COALESCE(SUM(c - 1), 0) FROM (SELECT COUNT(*) c FROM {q(t)} GROUP BY ALL HAVING COUNT(*) > 1)")[0]
        if False
        else ctx.one(f"SELECT COUNT(*) - (SELECT COUNT(*) FROM (SELECT DISTINCT * FROM {q(t)})) FROM {q(t)}")[0]
    )
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL",
        "0 duplicate rows",
        f"{n} duplicate row{'' if n == 1 else 's'}",
        "No fully duplicated rows" if n == 0 else f"{n} fully duplicated row(s)",
        {"duplicate_rows": int(n)},
    )


PROPERTY_SQL = {  # property: (violation predicate, what every value must be)
    "UPPER": ("{v} IS NOT NULL AND {v} <> UPPER({v})", "upper-case"),
    "LOWER": ("{v} IS NOT NULL AND {v} <> LOWER({v})", "lower-case"),
    "TRIMMED": ("{v} IS NOT NULL AND {v} <> TRIM({v})", "free of leading/trailing spaces"),
    "MAX_DECIMALS": (
        "{c} IS NOT NULL AND ABS(TRY_CAST({c} AS DOUBLE) - ROUND(TRY_CAST({c} AS DOUBLE), {a})) > 1e-9",
        "rounded to at most {a} decimal place(s)",
    ),
    "NOT_NULL": ("{c} IS NULL", "non-null"),
    "NON_NEGATIVE": ("TRY_CAST({c} AS DOUBLE) < 0", "0 or more"),
    "NON_NEGATIVE_INTEGER": (
        "{c} IS NULL OR TRY_CAST({c} AS DOUBLE) < 0 OR TRY_CAST({c} AS DOUBLE) <> FLOOR(TRY_CAST({c} AS DOUBLE))",
        "whole numbers of 0 or more",
    ),
    "MAX_LENGTH": ("LENGTH({v}) > {a}", "at most {a} characters long"),
    "MAX_DIGITS": (
        "{c} IS NOT NULL AND TRY_CAST({c} AS DOUBLE) IS NOT NULL AND ABS(TRY_CAST({c} AS DOUBLE)) >= POWER(10, {a})",
        "within the declared precision (at most {a} digit(s) before the decimal point)",
    ),
    "NOT_BLANK": ("{c} IS NULL OR TRIM({v}) = ''", "non-null and not blank"),
}
TYPES = {  # expected data type -> DuckDB type used for the conversion test
    "INTEGER": "BIGINT",
    "DECIMAL": "DOUBLE",
    "DATE": "DATE",
    "TIMESTAMP": "TIMESTAMP",
    "BOOLEAN": "BOOLEAN",
    "TEXT": "VARCHAR",
}


def check_value_property(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """A property every value must have because of the transformation logic (UPPER, TRIM, ROUND(x, n), COALESCE, ...)."""
    t = spec.get("table", "actual")
    c = ctx.col(t, spec["column"])
    if not c:
        raise CheckError(f"Column {spec['column']} not found in the {_where(t)}")
    prop, a = spec["property"], spec.get("arg")
    v = f"CAST({q(c)} AS VARCHAR)"
    if prop == "ALLOWED_VALUES":
        vals = ", ".join(lit(str(x)) for x in a)
        pred = f"{q(c)} IS NULL" if not spec.get("allow_null") else "FALSE"
        pred = f"({pred}) OR ({q(c)} IS NOT NULL AND {v} NOT IN ({vals}))"
        what = "one of " + ", ".join(str(x) for x in a) + (" (or NULL)" if spec.get("allow_null") else "")
    elif prop == "CASTABLE":
        t_ = TYPES.get(str(a).upper())
        if not t_:
            raise CheckError(f"Unknown data type {a}; use one of {', '.join(TYPES)}")
        pred = f"{q(c)} IS NOT NULL AND TRIM({v}) <> '' AND TRY_CAST({q(c)} AS {t_}) IS NULL"
        if t_ == "BIGINT":  # 12.5 is not an integer even though it casts to 12 or 13
            d = f"TRY_CAST({v} AS DOUBLE)"
            pred = f"({pred}) OR ({d} IS NOT NULL AND {d} <> FLOOR({d}))"
        what = f"valid {str(a).lower()} values"
    elif prop == "REGEX":
        pred = f"{q(c)} IS NOT NULL AND NOT regexp_full_match({v}, {lit(str(a))})"
        what = f"matching the pattern {a}"
    elif prop == "DATE_FORMAT":
        typ = _family(ctx.cols(t)[c])
        if typ == "temporal":  # already read as dates: compare how the file writes them (recorded at upload)
            info = ctx.files.get(t) or {}
            if info.get("format") in ("xlsx", "xls", "json", "parquet"):
                return CheckOutcome(
                    "PASS",
                    f"dates as {a}",
                    "typed dates",
                    f"{c} holds typed dates in a {info['format'].upper()} file; no text format applies",
                    {"violations": 0},
                )
            key = "timestamp_format" if ctx.cols(t)[c].upper().startswith("TIMESTAMP") else "date_format"
            got = info.get(key)
            if not got:
                raise CheckError(f"The written date format of the {_file_label(t)} was not recorded; upload it again")
            want = str(a)
            same = got == want or (key == "timestamp_format" and got.startswith(want))
            return CheckOutcome(
                "PASS" if same else "FAIL",
                f"dates written as {want}",
                f"written as {got}",
                f"{c} is written as {want} in the file" if same else f"{c} is written as {got} in the file; {want} is required",
                {"violations": 0 if same else 1, "file_format": got},
            )
        pred = f"{q(c)} IS NOT NULL AND TRIM({v}) <> '' AND try_strptime({v}, {lit(str(a))}) IS NULL"
        what = f"dates written as {a}"
    elif prop == "RANGE":
        rng = list(a or []) + [None, None]
        lo, hi = rng[0], rng[1]
        num = f"TRY_CAST({q(c)} AS DOUBLE)"
        parts = []
        if lo is not None:
            parts.append(f"{num} < {float(lo)!r}")
        if hi is not None:
            parts.append(f"{num} > {float(hi)!r}")
        parts.append(f"({q(c)} IS NOT NULL AND {num} IS NULL)")
        pred = " OR ".join(parts)
        what = "numbers " + (f"from {lo} " if lo is not None else "") + (f"up to {hi}" if hi is not None else "")
        what = what.strip()
    elif prop in PROPERTY_SQL:
        tmpl, what = PROPERTY_SQL[prop]
        pred = tmpl.format(c=q(c), v=v, a=int(a or 0))
        what = what.format(a=a)
    else:
        raise CheckError(f"Unknown property {prop}")
    n = ctx.one(f"SELECT COUNT(*) FROM {q(t)} WHERE {pred}")[0]
    total = ctx.one(f"SELECT COUNT(*) FROM {q(t)}")[0]
    names, rows = ctx.rows(f"SELECT * FROM {q(t)} WHERE {pred} LIMIT {ctx.max_rows}")
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL",
        f"all {c} values {what}",
        f"{n} violation(s)",
        f"All {total} values of {c} are {what}" if n == 0 else f"{n} of {total} values of {c} break the rule (must be {what})",
        {"violations": n, "rows": total, "property": prop},
        names,
        rows,
    )


def check_key_subset(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """Every key in `table` must come from the source records the logic allows (e.g. INNER JOIN matches, filtered rows)."""
    t = spec.get("table", "actual")
    k = ctx.col(t, spec["key"])
    if not k:
        raise CheckError(f"Key column {spec['key']} not found in the {_where(t)}")
    src = spec["source_sql"]
    sql = f"FROM {q(t)} x WHERE x.{q(k)} IS NOT NULL AND x.{q(k)} NOT IN (SELECT * FROM ({src}) s WHERE s IS NOT NULL)"
    try:
        n = ctx.one(f"SELECT COUNT(*) {sql}")[0]
    except duckdb.Error as e:
        raise CheckError(f"Could not evaluate the source records: {e}") from e
    names, rows = ctx.rows(f"SELECT x.* {sql} LIMIT {ctx.max_rows}")
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL",
        f"only {spec.get('source_desc', 'allowed records')}",
        f"{n} other record(s)",
        "Every record comes from " + spec.get("source_desc", "the allowed source records")
        if n == 0
        else f"{n} record(s) do not come from {spec.get('source_desc', 'the allowed source records')}",
        {"violations": n},
        names,
        rows,
    )


RUNTIME = re.compile(
    r"^\s*(?:CAST\s*\(\s*)?(CURRENT_DATE|CURRENT_TIMESTAMP|NOW|GETDATE|SYSDATE|TODAY|LOCALTIMESTAMP)\s*(?:\(\s*\))?"
    r"(?:\s+AS\s+\w+\s*\))?\s*$",
    re.I,
)


def runtime_kind(expression: str) -> str | None:
    """'date' / 'timestamp' when a column's rule is the moment the load ran (CURRENT_DATE, NOW() ...), else None."""
    m = RUNTIME.match(expression or "")
    if not m:
        return None
    return "date" if m.group(1).upper() in ("CURRENT_DATE", "TODAY") and "TIMESTAMP" not in (expression or "").upper() else "timestamp"


def check_runtime_value(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """A column filled with the load date or time. Its value depends on when the load ran, so it is not compared with
    the reference (built now): every value must be a valid date / time, never empty, not in the future, and one load
    has one date (a timestamp may spread over at most one day)."""
    t = spec.get("table", "actual")
    c = ctx.col(t, spec["column"])
    if not c:
        raise CheckError(f"Column {spec['column']} not found in the {_where(t)}")
    v = f"TRY_CAST({q(c)} AS TIMESTAMP)"
    total, nulls, bad, future, days, lo, hi = ctx.one(
        f"SELECT COUNT(*), COUNT(*) - COUNT({q(c)}), SUM(CASE WHEN {q(c)} IS NOT NULL AND {v} IS NULL THEN 1 ELSE 0 END), "
        f"SUM(CASE WHEN {v} > CURRENT_TIMESTAMP + INTERVAL 1 DAY THEN 1 ELSE 0 END), COUNT(DISTINCT CAST({v} AS DATE)), "
        f"CAST(MIN({v}) AS VARCHAR), CAST(MAX({v}) AS VARCHAR) FROM {q(t)}"
    )
    bad, future = int(bad or 0), int(future or 0)
    spread = ctx.one(f"SELECT DATE_DIFF('hour', MIN({v}), MAX({v})) FROM {q(t)}")[0] or 0
    problems = []
    if nulls:
        problems.append(f"{nulls} empty")
    if bad:
        problems.append(f"{bad} not a valid date / time")
    if future:
        problems.append(f"{future} in the future")
    if spec.get("kind") == "date" and (days or 0) > 1:
        problems.append(f"{days} different dates in one load ({lo[:10]} to {hi[:10]})")
    if spec.get("kind") != "date" and spread > 24:
        problems.append(f"values spread over {spread} hours ({lo} to {hi})")
    pred = f"{q(c)} IS NULL OR {v} IS NULL OR {v} > CURRENT_TIMESTAMP + INTERVAL 1 DAY"
    names, rows = ctx.rows(f"SELECT * FROM {q(t)} WHERE {pred} LIMIT {ctx.max_rows}") if (nulls or bad or future) else ([], [])
    when = lo[:10] if lo and lo[:10] == (hi or "")[:10] else f"{(lo or '')[:19]} to {(hi or '')[:19]}"
    name = spec["column"]
    return CheckOutcome(
        "FAIL" if problems else "PASS",
        "the load date: never empty, not in the future, one per load",
        "; ".join(problems) if problems else f"{total} values, all {when}",
        (f"{name} holds the load date/time ({when}) on every record" if not problems else f"{name}: " + "; ".join(problems))
        + " (checked as the load date, not compared with today)",
        {"empty": nulls, "invalid": bad, "future": future, "dates": days or 0, "min": lo, "max": hi},
        names,
        rows,
    )


CHECKS = {
    "SCHEMA_MATCH": check_schema,
    "ROW_COUNT": check_row_count,
    "KEY_UNIQUE": check_key_unique,
    "RUNTIME_VALUE": check_runtime_value,
    "NOT_NULL": check_not_null,
    "RECON_MISSING": lambda c, s: _recon(c, s, "missing"),
    "RECON_EXTRA": lambda c, s: _recon(c, s, "extra"),
    "COLUMN_MATCH": check_column_match,
    "KEY_COVERAGE": check_key_coverage,
    "UNMATCHED_DEFAULTS": check_unmatched_defaults,
    "DUPLICATE_ROWS": check_duplicate_rows,
    "VALUE_PROPERTY": check_value_property,
    "KEY_SUBSET": check_key_subset,
    "FILE_CHECK": lambda c, s: check_file(c, s),
    "SCHEMA_CHECK": lambda c, s: check_schema_aspect(c, s),
    "AGGREGATE_MATCH": lambda c, s: check_aggregates(c, s),
    "ROW_RULE": lambda c, s: check_row_rule(c, s),
}


def evaluate_guards(ctx: ValidationContext, guards: list[dict], open_gaps: set[str]) -> str | None:
    """Runtime dependency guards: return a BLOCKED reason if an open gap affects data actually present."""
    for g in guards or []:
        if g["gap_id"] not in open_gaps:
            continue
        if g["when"] == "ALWAYS":
            return f"Blocked by unanswered requirement gap {g['gap_id']}"
        if g["when"] == "NULLS_IN_SOURCE":
            for ref in g["columns"]:
                alias, col = ref.split(".", 1)
                t = "src_" + alias
                try:
                    c = ctx.col(t, col)
                except CheckError:
                    continue
                if c and ctx.one(f"SELECT COUNT(*) FROM {q(t)} WHERE {q(c)} IS NULL")[0]:
                    return f"Blocked by unanswered gap {g['gap_id']}: {ref} contains nulls and null handling is not specified"
        if g["when"] == "NEGATIVE_IN_EXPECTED":
            c = ctx.col("expected", g["column"])
            if c and ctx.one(f"SELECT COUNT(*) FROM expected WHERE TRY_CAST({q(c)} AS DOUBLE) < 0")[0]:
                return (
                    f"Blocked by unanswered gap {g['gap_id']}: expected {g['column']} contains negative values "
                    "whose behaviour is unspecified"
                )
    return None


def run_check(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    fn = CHECKS.get(spec.get("type", ""))
    if not fn:
        raise CheckError(f"Unknown check type '{spec.get('type')}'")
    try:
        scope = spec.get("scope")
        if scope:
            n = ctx.apply_scope(scope)
            if n == 0:
                return CheckOutcome(
                    "SKIPPED",
                    "",
                    "",
                    f"Not applicable: no record in the uploaded data has {scope.get('desc', 'this edge case')}",
                    {"scope_records": 0},
                )
            out = fn(ctx, spec)
            if out.status == "PASS" and (out.metrics or {}).get("compared") == 0:  # nothing was compared: not a pass
                return CheckOutcome(
                    "SKIPPED",
                    "",
                    "",
                    f"Not applicable: the {n} record(s) with {scope.get('desc', 'this edge case')} do not reach the target "
                    "(none could be matched), so there is nothing to compare",
                    {"scope_records": n, "compared": 0},
                )
            out.message = f"Checked on the {n} record(s) with {scope.get('desc', 'the edge case')}: {out.message}"
            out.metrics = {**(out.metrics or {}), "scope_records": n}
            return out
        return fn(ctx, spec)
    except duckdb.Error as e:
        raise CheckError(f"Check execution failed: {str(e).splitlines()[0]}") from e


# ------------------------------------------------------------------ file, schema, statistics and row rules
def _file_label(table: str) -> str:
    return "target file" if table == "actual" else f"source file {table[4:]}" if table.startswith("src_") else table


def check_file(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """How the uploaded file was read: readable, not empty, a clean header row, one consistent delimiter."""
    t = spec.get("table", "actual")
    info = ctx.files.get(t)
    if info is None:
        raise CheckError(f"No file information was recorded for the {_file_label(t)}; upload it again")
    label, aspect, fmt = _file_label(t), spec["aspect"], info.get("format", "?")
    if fmt == "sql":  # read from a database table / query
        q = info.get("sql") or {}
        label = label.replace("file", "table") + (f" ({q.get('table') or 'query'} on {q.get('connection')})" if q else "")
    if aspect == "readable":
        ok = bool(info.get("readable")) and info.get("columns", 0) > 0
        return CheckOutcome(
            "PASS" if ok else "FAIL",
            "readable file with at least one column",
            f"{fmt.upper()}, {info.get('columns', 0)} columns, {info.get('rows', 0)} records, {info.get('size_bytes', 0):,} bytes",
            f"The {label} was read as {fmt.upper()}" if ok else f"The {label} could not be read",
            {k: info.get(k) for k in ("format", "columns", "rows", "size_bytes")},
        )
    if aspect == "not_empty":
        n = int(info.get("rows") or 0)
        return CheckOutcome(
            "PASS" if n > 0 else "FAIL",
            "at least 1 record",
            f"{n} record{'' if n == 1 else 's'}",
            f"The {label} has {n} record(s)" if n else f"The {label} has a header but no records",
            {"rows": n},
        )
    if aspect == "header":
        opts = info.get("options") or {}
        if info.get("header_auto"):  # no header row was found: the first row is a record, columns are named COL_1 ...
            if t == "actual":
                return CheckOutcome(
                    "FAIL",
                    "a header row with the column names",
                    "no header row",
                    f"The {label} has no header row: its first row is a record, so the columns were named COL_1, COL_2 ...",
                    {"header": False},
                )
            return CheckOutcome(
                "PASS",
                "column names",
                "no header row",
                f"The {label} has no header row; its columns are named COL_1, COL_2 ... and paired by their data",
                {},
            )
        if info.get("header") is False:
            return CheckOutcome(
                "PASS", "column names", "given at upload", f"The {label} has no header row; column names were given at upload", {}
            )
        dups, blanks = info.get("duplicate_columns") or [], info.get("blank_columns") or []
        looks_like_data = info.get("header_detected") is False and not opts.get("header")
        rows = [{"issue": "DUPLICATE_NAME", "column": d} for d in dups] + [{"issue": "BLANK_NAME", "position": b} for b in blanks]
        if looks_like_data:
            rows.append({"issue": "FIRST_ROW_LOOKS_LIKE_DATA", "column": ", ".join((info.get("original_columns") or [])[:8])})
        ok = not rows
        problems = []
        if dups:
            problems.append(f"duplicate column name(s): {', '.join(dups)}")
        if blanks:
            problems.append(f"blank column name(s) at position {', '.join(map(str, blanks))}")
        if looks_like_data:
            problems.append("the first row looks like data rather than column names")
        return CheckOutcome(
            "PASS" if ok else "FAIL",
            "unique, non-blank column names",
            "ok" if ok else "; ".join(problems),
            f"The {label} has a valid header row" if ok else f"The {label} header has " + "; ".join(problems),
            {"duplicate_columns": dups, "blank_columns": blanks},
            ["issue", "column", "position"],
            rows,
        )
    if aspect == "delimiter":
        if info.get("delimiter") is None:
            return CheckOutcome("PASS", "", fmt.upper(), f"The {label} is {fmt.upper()}, which has no delimiter", {"format": fmt})
        d = info["delimiter"]
        shown = "TAB" if d == "\t" else d
        want = spec.get("expected_delimiter") or ""
        bad_rows = int(info.get("inconsistent_rows") or 0)
        problems = []
        if want and want != d:
            problems.append(f"delimiter is '{shown}', expected '{'TAB' if want == chr(9) else want}'")
        if bad_rows:
            problems.append(f"{bad_rows} row(s) have a different number of fields than the header")
        ok = not problems
        return CheckOutcome(
            "PASS" if ok else "FAIL",
            f"delimiter '{'TAB' if want == chr(9) else want}', same field count on every row" if want else "one consistent delimiter",
            f"'{shown}', {bad_rows} inconsistent row(s)",
            f"The {label} uses '{shown}' consistently" if ok else f"The {label}: " + "; ".join(problems),
            {"delimiter": d, "inconsistent_rows": bad_rows},
        )
    raise CheckError(f"Unknown file check {aspect}")


def check_schema_aspect(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """Source vs target structure through the configured column pairs (names may differ between the two)."""
    aspect = spec["aspect"]
    pairs = spec.get("pairs") or []  # [{target, source: "alias.COL"}]
    tcols = ctx.cols("actual")
    tupper = {c.upper(): c for c in tcols}
    ign_t = {c.upper() for c in spec.get("ignore_target") or []}
    ign_s = {c.upper() for c in spec.get("ignore_source") or []}
    scols: list[str] = []
    for alias in spec.get("sources") or []:
        for c in ctx.cols("src_" + alias):
            ref = f"{alias}.{c}"
            if ref.upper() not in ign_s:
                scols.append(ref)
    if spec.get("combine") == "UNION":  # stacked files share their columns
        seen, merged = set(), []
        for ref in scols:
            if ref.split(".", 1)[1].upper() not in seen:
                seen.add(ref.split(".", 1)[1].upper())
                merged.append(ref)
        scols = merged
    paired_tgt = {p["target"].upper() for p in pairs}
    t_used = [c for c in tcols if c.upper() not in ign_t]

    def out(ok, exp, act, msg_ok, msg_bad, rows, cols, metrics):
        return CheckOutcome("PASS" if ok else "FAIL", exp, act, msg_ok if ok else msg_bad, metrics, cols, rows)

    if aspect == "missing":  # unpaired SOURCE columns are fine; every configured TARGET column must be in the file
        absent = [p for p in pairs if p["target"].upper() not in tupper]
        rows = [{"issue": "CONFIGURED_TARGET_COLUMN_ABSENT", "column": p["target"], "source": p["source"]} for p in absent]
        return out(
            not absent,
            "every configured target column present",
            f"{len(absent)} missing",
            f"All {len(pairs)} configured target columns are present in the target file",
            f"{len(absent)} configured target column(s) are not in the target file: " + ", ".join(p["target"] for p in absent)[:400],
            rows,
            ["issue", "column", "source"],
            {"missing": len(absent)},
        )
    if aspect == "extra":  # every target column needs a source column or a rule (or is explicitly ignored)
        extra = [c for c in t_used if c.upper() not in paired_tgt]
        return out(
            not extra,
            "every target column configured",
            f"{len(extra)} without source",
            "Every target column has a source column or a rule",
            f"{len(extra)} target column(s) have no source column or rule: {', '.join(extra)[:400]}",
            [{"issue": "TARGET_COLUMN_WITHOUT_SOURCE", "column": c} for c in extra],
            ["issue", "column"],
            {"additional": len(extra)},
        )
    if aspect == "count":  # source columns that are not used do not count
        ns, nt = len(pairs), len(t_used)
        computed = sum(1 for p in pairs if (p.get("method") or "DIRECT") != "DIRECT")
        basis = f" ({computed} computed by a rule)" if computed else ""
        return out(
            ns == nt,
            f"{ns} columns",
            f"{nt} columns",
            f"The target has the {nt} configured columns{basis}",
            f"The configuration has {ns} column(s){basis}, the target file has {nt} (ignored columns excluded)",
            [],
            [],
            {"configured_columns": ns, "target_columns": nt},
        )
    if aspect == "names":
        rows = []
        for p in pairs:
            if p["target"] in tcols:
                continue
            got = tupper.get(p["target"].upper())
            rows.append({"column": p["target"], "found": got or "", "issue": "CASE_DIFFERS" if got else "NOT_FOUND"})
        return out(
            not rows,
            "configured column names present exactly",
            f"{len(rows)} different",
            f"All {len(pairs)} configured target column names are present exactly as configured",
            f"{len(rows)} configured column name(s) differ in the target file: "
            + ", ".join(f"{r['column']} ({'found as ' + r['found'] if r['found'] else 'not found'})" for r in rows)[:400],
            rows,
            ["column", "found", "issue"],
            {"different": len(rows)},
        )
    if aspect == "order":
        src_pos = {r.upper(): i for i, r in enumerate(scols)}
        if spec.get("combine") == "UNION":
            src_pos = {r.split(".", 1)[1].upper(): i for i, r in enumerate(scols)}
        keyf = (lambda p: p["source"].split(".", 1)[1].upper()) if spec.get("combine") == "UNION" else (lambda p: p["source"].upper())
        present = [p for p in pairs if p["target"].upper() in tupper and keyf(p) in src_pos and (p.get("method") or "DIRECT") == "DIRECT"]
        want = [tupper[p["target"].upper()] for p in sorted(present, key=lambda p: src_pos[keyf(p)])]
        have = [c for c in tcols if c.upper() in {w.upper() for w in want}]
        rows = [{"position": i + 1, "expected": w, "actual": h} for i, (w, h) in enumerate(zip(want, have, strict=False)) if w != h]
        return out(
            not rows,
            ", ".join(want)[:300],
            ", ".join(have)[:300],
            "Target columns are in the same order as their source columns",
            f"{len(rows)} column position(s) differ from the source order",
            rows,
            ["position", "expected", "actual"],
            {"out_of_order": len(rows)},
        )
    if aspect == "types":
        etypes = {k.upper(): v for k, v in (spec.get("expected_types") or {}).items()}
        fam_of_type = {"INTEGER": "numeric", "DECIMAL": "numeric", "DATE": "temporal", "TIMESTAMP": "temporal", "BOOLEAN": "boolean"}
        rows = []
        for p in pairs:
            tc = tupper.get(p["target"].upper())
            if not tc or (p.get("method") or "DIRECT") != "DIRECT" and p["target"].upper() not in etypes:
                continue  # a computed column is compared by its value; only a configured type applies to it
            alias, col = p["source"].split(".", 1)
            sc = ctx.col("src_" + alias, col)
            if not sc:
                raise CheckError(f"Source column {p['source']} not found")
            st, tt = ctx.cols("src_" + alias)[sc], tcols[tc]
            want = etypes.get(p["target"].upper())
            want_fam = fam_of_type.get(want, "string") if want else _family(st)
            if want == "TEXT":
                want_fam = "string"
            if _family(tt) != want_fam:
                rows.append({"column": tc, "source": p["source"], "source_type": st, "target_type": tt, "expected": want or _family(st)})
        return out(
            not rows,
            "compatible data types",
            f"{len(rows)} type difference(s)",
            f"All {len(pairs)} column pairs have compatible data types",
            f"{len(rows)} column(s) have a different data type than expected: "
            + ", ".join(f"{r['column']} ({r['target_type']} vs {r['expected']})" for r in rows)[:400],
            rows,
            ["column", "source", "source_type", "target_type", "expected"],
            {"type_differences": len(rows)},
        )
    raise CheckError(f"Unknown schema check {aspect}")


def check_aggregates(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """Statistical comparison of one column: counts, distinct values and (for numbers) sum, minimum and maximum."""
    col = spec["column"]
    ec, ac = ctx.col("expected", col), ctx.col("actual", col)
    if not ec or not ac:
        raise CheckError(f"Column {col} is not in both the expected data and the target file")
    numeric = bool(spec.get("numeric"))
    tol = float(spec.get("tolerance") or 0.0)

    def stats(t, c):
        v = q(c)
        parts = [f"COUNT({v})", f"COUNT(DISTINCT CAST({v} AS VARCHAR))"]
        if numeric:
            n = f"TRY_CAST({v} AS DOUBLE)"
            parts += [f"SUM({n})", f"MIN({n})", f"MAX({n})"]
        return ctx.one(f"SELECT {', '.join(parts)} FROM {t}")

    names = ["non-null values", "distinct values"] + (["sum", "minimum", "maximum"] if numeric else [])
    se, sa = stats("expected", ec), stats("actual", ac)
    rows = []
    for name, a, b in zip(names, se, sa, strict=True):
        if a is None and b is None:
            continue
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and name in ("sum", "minimum", "maximum"):
            allowed = tol * (se[0] or 1 if name == "sum" else 1) + 1e-6 * max(1.0, abs(a))
            if abs(a - b) <= allowed:
                continue
        elif a == b:
            continue
        rows.append({"measure": name, "expected": a, "actual": b})
    shown = "; ".join(f"{n} {_fmt(v)}" for n, v in zip(names, sa, strict=True))
    return CheckOutcome(
        "PASS" if not rows else "FAIL",
        "; ".join(f"{n} {_fmt(v)}" for n, v in zip(names, se, strict=True)),
        shown,
        f"{col}: statistics match the source"
        if not rows
        else f"{col}: " + ", ".join(f"{r['measure']} {_fmt(r['expected'])} expected, {_fmt(r['actual'])} found" for r in rows),
        {"measures_differing": len(rows), "numeric": numeric},
        ["measure", "expected", "actual"],
        rows,
    )


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:,.6g}" if abs(v) < 1e15 else str(v)
    return str(v)


def check_row_rule(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """A user-defined condition every record must satisfy (validated as a safe expression when it was saved)."""
    t = spec.get("table", "actual")
    cond = spec["condition"]
    where = f"NOT COALESCE(({cond}), FALSE)"
    n = ctx.one(f"SELECT COUNT(*) FROM {q(t)} WHERE {where}")[0]
    total = ctx.one(f"SELECT COUNT(*) FROM {q(t)}")[0]
    names, rows = ctx.rows(f"SELECT * FROM {q(t)} WHERE {where} LIMIT {ctx.max_rows}")
    desc = spec.get("description") or cond
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL",
        f"every record satisfies: {cond}",
        f"{n} violation(s)",
        f"All {total} records satisfy the rule ({desc})" if n == 0 else f"{n} of {total} records break the rule ({desc})",
        {"violations": n, "rows": total},
        names,
        rows,
    )


# ------------------------------------------------------------------ verification: target structure vs the expected target
def check_schema_expected(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """Target columns compared with the expected target's columns: count, missing, extra, exact names, order, types."""
    aspect = spec["aspect"]
    ign = {c.upper() for c in spec.get("ignore") or []}
    e = {k: v for k, v in ctx.cols("expected").items() if k.upper() not in ign}
    a = {k: v for k, v in ctx.cols("actual").items() if k.upper() not in ign}
    eu, au = {k.upper(): k for k in e}, {k.upper(): k for k in a}

    def out(ok, exp, act, msg_ok, msg_bad, metrics, cols=(), rows=()):
        return CheckOutcome("PASS" if ok else "FAIL", exp, act, msg_ok if ok else msg_bad, metrics, list(cols), list(rows))

    if aspect == "count":
        return out(
            len(e) == len(a),
            f"{len(e)} columns",
            f"{len(a)} columns",
            f"The target has {len(a)} columns, as expected",
            f"The expected target has {len(e)} column(s), the target file has {len(a)}",
            {"expected_columns": len(e), "target_columns": len(a)},
        )
    if aspect == "missing":
        miss = [e[k] for k in [x.upper() for x in e] if k not in au]
        return out(
            not miss,
            "every expected column present",
            f"{len(miss)} missing",
            f"All {len(e)} expected columns are in the target file",
            f"{len(miss)} expected column(s) are not in the target file: {', '.join(miss)[:400]}",
            {"missing": len(miss)},
            ["issue", "column"],
            [{"issue": "MISSING_IN_TARGET", "column": c} for c in miss],
        )
    if aspect == "extra":
        extra = [a[k] for k in [x.upper() for x in a] if k not in eu]
        return out(
            not extra,
            "no unexpected columns",
            f"{len(extra)} unexpected",
            "The target file has no unexpected columns",
            f"{len(extra)} column(s) in the target file are not expected: {', '.join(extra)[:400]}",
            {"unexpected": len(extra)},
            ["issue", "column"],
            [{"issue": "UNEXPECTED_IN_TARGET", "column": c} for c in extra],
        )
    if aspect == "names":
        rows = [{"column": c, "found": au[c.upper()], "issue": "CASE_DIFFERS"} for c in e if c.upper() in au and au[c.upper()] != c]
        return out(
            not rows,
            "column names spelled exactly as expected",
            f"{len(rows)} different",
            "Every column name is spelled exactly as expected (including upper / lower case)",
            f"{len(rows)} column name(s) differ in case: " + ", ".join(f"{r['column']} (found as {r['found']})" for r in rows)[:400],
            {"different": len(rows)},
            ["column", "found", "issue"],
            rows,
        )
    if aspect == "order":
        want = [c for c in e if c.upper() in au]
        have = [c for c in a if c.upper() in eu]
        rows = [
            {"position": i + 1, "expected": w, "actual": h}
            for i, (w, h) in enumerate(zip(want, have, strict=False))
            if w.upper() != h.upper()
        ]
        return out(
            not rows,
            ", ".join(want)[:300],
            ", ".join(have)[:300],
            "The columns are in the expected order",
            f"{len(rows)} column position(s) differ from the expected order",
            {"out_of_order": len(rows)},
            ["position", "expected", "actual"],
            rows,
        )
    if aspect == "types":
        rows = [
            {"column": au[k.upper()], "expected_type": e[k], "target_type": a[au[k.upper()]]}
            for k in e
            if k.upper() in au and _family(e[k]) != _family(a[au[k.upper()]])
        ]
        return out(
            not rows,
            ", ".join(f"{k}:{_family(v)}" for k, v in e.items())[:300],
            ", ".join(f"{k}:{_family(v)}" for k, v in a.items())[:300],
            "Every column has the expected data type",
            f"{len(rows)} column(s) have a different data type: "
            + ", ".join(f"{r['column']} ({_family(r['target_type'])}, expected {_family(r['expected_type'])})" for r in rows)[:400],
            {"type_differences": len(rows)},
            ["column", "expected_type", "target_type"],
            rows,
        )
    raise CheckError(f"Unknown schema check {aspect}")


_CAST = {"numeric": "DOUBLE", "temporal": "TIMESTAMP", "boolean": "BOOLEAN"}
INTEGER_TYPES = {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT"}


def check_column_type(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """Every value of a target column is valid for the data type of the expected column (numbers, dates, booleans)."""
    col = spec["column"]
    ec, ac = ctx.col("expected", col), ctx.col("actual", col)
    if not ac:
        raise CheckError(f"Column {col} is not in the target file")
    if not ec:
        raise CheckError(f"Column {col} is not in the expected data")
    et, at = ctx.cols("expected")[ec], ctx.cols("actual")[ac]
    fam = _family(et)
    total = ctx.one("SELECT COUNT(*) FROM actual")[0]
    if fam == "string":
        return CheckOutcome(
            "PASS", "text", f"{at}", f"{ac} is a text column: every value is valid", {"violations": 0, "rows": total, "expected_type": et}
        )
    v = f"CAST({q(ac)} AS VARCHAR)"
    pred = f"{q(ac)} IS NOT NULL AND TRIM({v}) <> '' AND TRY_CAST({q(ac)} AS {_CAST[fam]}) IS NULL"
    integer = et.split("(")[0].upper() in (
        "TINYINT",
        "SMALLINT",
        "INTEGER",
        "BIGINT",
        "HUGEINT",
        "UTINYINT",
        "USMALLINT",
        "UINTEGER",
        "UBIGINT",
    )
    if integer:
        d = f"TRY_CAST({v} AS DOUBLE)"
        pred = f"({pred}) OR ({d} IS NOT NULL AND {d} <> FLOOR({d}))"
    what = "whole numbers" if integer else {"numeric": "numbers", "temporal": "dates / timestamps", "boolean": "true / false values"}[fam]
    n = ctx.one(f"SELECT COUNT(*) FROM actual WHERE {pred}")[0]
    names, rows = ctx.rows(f"SELECT * FROM actual WHERE {pred} LIMIT {ctx.max_rows}")
    return CheckOutcome(
        "PASS" if n == 0 else "FAIL",
        f"{what} ({et})",
        f"{n} invalid value(s), read as {at}",
        f"All {total} values of {ac} are valid {what}" if n == 0 else f"{n} of {total} values of {ac} are not valid {what} ({et})",
        {"violations": n, "rows": total, "expected_type": et, "target_type": at},
        names,
        rows,
    )


def check_null_count(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """Null (and blank) values of a target column compared with the expected data: none when none are expected,
    otherwise the same number."""
    col = spec["column"]
    ec, ac = ctx.col("expected", col), ctx.col("actual", col)
    if not ac:
        raise CheckError(f"Column {col} is not in the target file")
    if not ec:
        raise CheckError(f"Column {col} is not in the expected data")

    blank = spec.get("include_blank", True)  # a run setting: does blank text count as null in this column?

    def cond(c):
        return f"{q(c)} IS NULL" + (f" OR TRIM(CAST({q(c)} AS VARCHAR)) = ''" if blank else "")

    def nulls(t, c):
        return ctx.one(f"SELECT COUNT(*) FROM {t} WHERE {cond(c)}")[0]

    ne, na = nulls("expected", ec), nulls("actual", ac)
    pred = cond(ac)
    names, rows = ctx.rows(f"SELECT * FROM actual WHERE {pred} LIMIT {ctx.max_rows}") if na and na != ne else ([], [])
    w = "null or blank" if blank else "null"
    if ne == 0:
        msg_ok, msg_bad = f"{ac} has no {w} values", f"{ac} has {na} {w} value(s); none are expected"
    else:
        msg_ok = f"{ac} has {na} {w} value(s), the same as expected"
        msg_bad = f"{ac} has {na} {w} value(s); {ne} expected (difference {na - ne:+d})"
    return CheckOutcome(
        "PASS" if na == ne else "FAIL",
        f"{ne} {w}",
        f"{na} {w}",
        msg_ok if na == ne else msg_bad,
        {"expected_nulls": ne, "actual_nulls": na, "difference": na - ne},
        names,
        rows,
    )


def check_contract_schema(ctx: ValidationContext, spec: dict) -> CheckOutcome:
    """Target columns compared with the columns of the target data contract: count, missing, extra, exact names, order."""
    aspect, want = spec["aspect"], list(spec["columns"])
    have = list(ctx.cols("actual"))
    wu, hu = {c.upper(): c for c in want}, {c.upper(): c for c in have}
    src = spec.get("source") or "the data contract"

    def out(ok, exp, act, msg_ok, msg_bad, metrics, cols=(), rows=()):
        return CheckOutcome("PASS" if ok else "FAIL", exp, act, msg_ok if ok else msg_bad, metrics, list(cols), list(rows))

    if aspect == "count":
        return out(
            len(want) == len(have),
            f"{len(want)} columns",
            f"{len(have)} columns",
            f"The target has the {len(have)} columns of the data contract",
            f"The data contract ({src}) has {len(want)} column(s), the target file has {len(have)}",
            {"contract_columns": len(want), "target_columns": len(have)},
        )
    if aspect == "missing":
        miss = [c for c in want if c.upper() not in hu]
        return out(
            not miss,
            "every contract column present",
            f"{len(miss)} missing",
            f"All {len(want)} contract columns are in the target file",
            f"{len(miss)} contract column(s) are not in the target file: {', '.join(miss)[:400]}",
            {"missing": len(miss)},
            ["issue", "column"],
            [{"issue": "MISSING_IN_TARGET", "column": c} for c in miss],
        )
    if aspect == "extra":
        extra = [c for c in have if c.upper() not in wu]
        return out(
            not extra,
            "no columns outside the contract",
            f"{len(extra)} unexpected",
            "The target file has no columns outside the data contract",
            f"{len(extra)} column(s) in the target file are not in the data contract: {', '.join(extra)[:400]}",
            {"unexpected": len(extra)},
            ["issue", "column"],
            [{"issue": "NOT_IN_CONTRACT", "column": c} for c in extra],
        )
    if aspect == "names":
        rows = [{"column": c, "found": hu[c.upper()], "issue": "CASE_DIFFERS"} for c in want if c.upper() in hu and hu[c.upper()] != c]
        return out(
            not rows,
            "names exactly as in the contract",
            f"{len(rows)} different",
            "Every column name is spelled exactly as in the data contract",
            f"{len(rows)} column name(s) differ in case: " + ", ".join(f"{r['column']} (found as {r['found']})" for r in rows)[:400],
            {"different": len(rows)},
            ["column", "found", "issue"],
            rows,
        )
    if aspect == "order":
        w = [c for c in want if c.upper() in hu]
        h = [c for c in have if c.upper() in wu]
        rows = [
            {"position": i + 1, "expected": a, "actual": b} for i, (a, b) in enumerate(zip(w, h, strict=False)) if a.upper() != b.upper()
        ]
        return out(
            not rows,
            ", ".join(w)[:300],
            ", ".join(h)[:300],
            "The columns are in the data contract's order",
            f"{len(rows)} column position(s) differ from the data contract",
            {"out_of_order": len(rows)},
            ["position", "expected", "actual"],
            rows,
        )
    raise CheckError(f"Unknown contract check {aspect}")


CHECKS.update(
    {
        "SCHEMA_EXPECTED": check_schema_expected,
        "COLUMN_TYPE": check_column_type,
        "NULL_COUNT": check_null_count,
        "CONTRACT_SCHEMA": check_contract_schema,
    }
)
