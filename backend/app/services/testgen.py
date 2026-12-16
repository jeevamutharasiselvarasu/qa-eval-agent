"""TestCaseGenerator: test cases organised per Jira acceptance criterion, plus test cases derived from the
transformation logic itself (logic_tests.py, group TL) and general reconciliation checks (group GEN).

Every test checks the UPLOADED target (the developer's output) against the expected target that the approved
reference SQL produces from the uploaded sources. For every acceptance criterion:
  * POSITIVE cases check the whole target against the rule;
  * NEGATIVE and EDGE cases check the target on exactly the records in the uploaded data that hit an edge case
    (no match in a join, several matches, rows the filter excludes, null / zero / negative / high-precision inputs,
    unusual strings, duplicate or null source keys). The records are found with a query over the uploaded sources
    (the test's "scope"). When the uploaded data has no such records the test is SKIPPED ("not in this data"),
    never passed.
Unknown behaviour (an unanswered question) produces BLOCKED cases, never invented expectations.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import audit, set_state
from ..models import ColumnMapping, Dataset, QARun, Requirement, RequirementGap, TestCase
from . import testcase_text
from .contract import blank_is_null, semantics, test_specs
from .keys import table_name
from .rule_model import base_key, build_model, right_key
from .validation import key_expr, runtime_kind

OPEN = ("OPEN", "BLOCKED", "ACCEPTED_LIMITATION")  # a limitation keeps dependent tests BLOCKED


def _q(n: str) -> str:
    return '"' + str(n).replace('"', '""') + '"'


def _lit(v) -> str:
    if isinstance(v, (int, float)) or re.fullmatch(r"-?\d+(\.\d+)?", str(v)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


class _Ctx:
    def __init__(self, db: Session, run: QARun):
        self.run = run
        self.reqs = {r.id: r for r in db.scalars(select(Requirement).where(Requirement.run_id == run.id)) if r.status == "ACCEPTED"}
        self.acs = [
            r
            for r in db.scalars(select(Requirement).where(Requirement.run_id == run.id, Requirement.kind == "ACCEPTANCE_CRITERION"))
            if r.status != "REJECTED"
        ]
        self.maps = [m for m in db.scalars(select(ColumnMapping).where(ColumnMapping.run_id == run.id)) if m.status == "ACCEPTED"]
        self.gaps = list(db.scalars(select(RequirementGap).where(RequirementGap.run_id == run.id)))
        self.target = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
        keyreq = [r for r in self.reqs.values() if r.kind == "BUSINESS_KEY"] or [r for r in self.reqs.values() if r.kind == "UNIQUE_KEY"]
        self.keys = keyreq[0].spec.get("columns", []) if keyreq else [m.target_column for m in self.maps if m.is_key and m.target_column]
        self.key_reqs = [r.id for r in keyreq]
        self.model = build_model(db, run.id)

    def ac_of(self, req_ids) -> list[str]:
        return sorted({self.reqs[r].ac_id for r in req_ids if r in self.reqs and self.reqs[r].ac_id})

    def mapping_for(self, target: str) -> ColumnMapping | None:
        return next((m for m in self.maps if m.target_column and m.target_column.upper() == target.upper()), None)

    def unanswered(self, topic: str, cols: set[str]) -> RequirementGap | None:
        cu = {c.upper() for c in cols}
        return next(
            (
                g
                for g in self.ctx_gaps()
                if g.affected.get("topic", g.gap_type) == topic and cu & {c.upper() for c in g.affected.get("columns", []) if c}
            ),
            None,
        )

    def ctx_gaps(self):
        return [g for g in self.gaps if g.status in OPEN]


class _Scopes:
    """Queries over the uploaded sources (src_<alias> views) that return the KEYS of the records hitting an edge case.
    Available only when one business key identifies a record in both the base source and the target."""

    def __init__(self, ctx: _Ctx):
        m = ctx.model
        self.m = m
        self.base = m.base
        self.bk = base_key(m)
        self.tk = ctx.keys[0] if len(ctx.keys) == 1 else None
        self.right = m.join["right"] if m.join else None
        self.rk = right_key(m)
        self.ok = bool(self.bk and self.tk)
        # a composite target key whose every column comes straight from a base-source column: record-level edge cases
        # name records by all key columns (key_expr); the key-structure tests stay single-key only
        self.tkeys = list(ctx.keys)
        self.bkeys = self._base_cols(ctx) if len(self.tkeys) > 1 else None
        self.composite = bool(self.bkeys)
        self.ok_rows = self.ok or self.composite
        bcols = [c["name"] for c in m.columns.get(m.base, [])] if m.base else []
        jk = (m.join or {}).get("keys") or []
        self.bj = next((c for c in bcols if jk and c.upper() == jk[0].upper()), None)  # base column of the join

    def _base_cols(self, ctx: _Ctx) -> list[str] | None:
        out = []
        bcols = {c["name"].upper(): c["name"] for c in self.m.columns.get(self.base, [])} if self.base else {}
        find = getattr(ctx, "mapping_for", None)
        if not find:
            return None
        for k in self.tkeys:
            mp = find(k)
            src = mp.source_columns if mp else []
            if len(src) != 1 or "." not in src[0] or src[0].split(".", 1)[0] != self.base:
                return None
            col = bcols.get(src[0].split(".", 1)[1].upper())
            if not col:
                return None
            out.append(col)
        return out

    def kx(self, a: str) -> str:
        return key_expr(self.bkeys, a) if self.composite else f"{a}.{_q(self.bk)}"

    def restrict(self) -> dict:
        k = self.tkeys if self.composite else self.tk
        return {"actual": k, "expected": k}

    def keys_where(self, alias: str, pred: str) -> str | None:
        """Keys of records whose `alias` rows satisfy pred (pred uses x.<column>)."""
        if alias == self.base:
            return f"SELECT {self.kx('x')} FROM {_q('src_' + alias)} x WHERE {pred}"
        if alias == self.right and self.rk:
            if self.composite:
                if not self.bj:
                    return None
                return (
                    f"SELECT {self.kx('b')} FROM {_q('src_' + self.base)} b WHERE b.{_q(self.bj)} IN "
                    f"(SELECT x.{_q(self.rk)} FROM {_q('src_' + alias)} x WHERE {pred})"
                )
            return f"SELECT x.{_q(self.rk)} FROM {_q('src_' + alias)} x WHERE {pred}"
        return None

    def no_match(self) -> str | None:
        if not (self.right and self.rk):
            return None
        if self.composite:
            if not self.bj:
                return None
            return (
                f"SELECT {self.kx('b')} FROM {_q('src_' + self.base)} b WHERE NOT EXISTS (SELECT 1 FROM "
                f"{_q('src_' + self.right)} r WHERE r.{_q(self.rk)} = b.{_q(self.bj)})"
            )
        return (
            f"SELECT b.{_q(self.bk)} FROM {_q('src_' + self.base)} b WHERE NOT EXISTS (SELECT 1 FROM "
            f"{_q('src_' + self.right)} r WHERE r.{_q(self.rk)} = b.{_q(self.bk)})"
        )

    def multi_match(self) -> str | None:
        if not (self.right and self.rk) or self.m.right_unique:
            return None
        if self.composite:
            if not self.bj:
                return None
            return (
                f"SELECT {self.kx('b')} FROM {_q('src_' + self.base)} b WHERE b.{_q(self.bj)} IN "
                f"(SELECT {_q(self.rk)} FROM {_q('src_' + self.right)} GROUP BY 1 HAVING COUNT(*) > 1)"
            )
        return f"SELECT {_q(self.rk)} FROM {_q('src_' + self.right)} GROUP BY 1 HAVING COUNT(*) > 1"

    def duplicate_base(self) -> str:
        return f"SELECT {_q(self.bk)} FROM {_q('src_' + self.base)} GROUP BY 1 HAVING COUNT(*) > 1"

    def null_base_key(self) -> str:
        return f"SELECT 1 FROM {_q('src_' + self.base)} WHERE {_q(self.bk)} IS NULL"

    def filter_pred(self) -> str | None:
        f = self.m.filter
        return f"x.{_q(f['column'])} {f['op']} {_lit(f['value'])}" if f else None


def _scope(sql: str, desc: str, restrict: dict) -> dict:
    return {"sql": sql, "desc": desc, "restrict": restrict}


def _guards(ctx: _Ctx, m: ColumnMapping) -> tuple[list[dict], str | None]:
    """Gap dependencies for an actual-data column check: runtime guards where the data decides, static block otherwise."""
    guards, blocked = [], None
    tcols = {m.target_column.upper()} if m.target_column else set()
    scols = {s.split(".")[-1].upper() for s in m.source_columns}
    for g in ctx.gaps:
        if g.status not in OPEN:
            continue
        gcols = {c.upper() for c in g.affected.get("columns", []) if c}
        topic = g.affected.get("topic", g.gap_type)
        if not (gcols & (tcols | scols)):
            continue
        if topic == "NULL_HANDLING":
            guards.append(
                {"gap_id": g.id, "when": "NULLS_IN_SOURCE", "columns": [s for s in m.source_columns if s.split(".")[-1].upper() in gcols]}
            )
        elif topic == "NEGATIVE_VALUES":
            guards.append({"gap_id": g.id, "when": "NEGATIVE_IN_EXPECTED", "column": m.target_column})
        else:
            blocked = f"Blocked by unanswered requirement gap {g.id}: {g.description}"
    return guards, blocked


class _Builder:
    def __init__(self, ctx: _Ctx, ids=None):
        self.ctx = ctx
        self.ids = ids
        self.out: list[TestCase] = []
        self.counters: dict[str, int] = {}
        self.seen: set[tuple] = set()
        self.covered: set[tuple] = set()  # what earlier whole-target tests already check (key unique, never null)

    def add(
        self,
        group: str,
        test_type: str,
        track: str,
        category: str,
        title: str,
        validation: dict,
        *,
        req_ids=(),
        map_ids=(),
        expected: str = "",
        rationale: str = "",
        blocked: str | None = None,
        priority: str = "P2",
        severity: str = "MAJOR",
        description: str = "",
        basis: str | None = None,
    ) -> TestCase | None:
        scope = validation.get("scope")
        sig = (
            group,
            validation.get("type"),
            str(validation.get("columns") or validation.get("column")),
            validation.get("aspect"),
            validation.get("property"),
            validation.get("table"),
            scope["sql"] if scope else None,
        )
        if sig in self.seen:
            return None
        gives, redundant_if = semantics(validation)
        if not scope and redundant_if and redundant_if <= self.covered:
            return None  # the same check already exists (from an acceptance criterion or the transformation logic)
        self.seen.add(sig)
        if not scope:
            self.covered |= gives
        n = self.counters[group] = self.counters.get(group, 0) + 1
        tid = self.ids.id_for(group, validation) if self.ids else f"TC-{group}-{n:02d}"
        req_ids = sorted(set(req_ids))
        ac_ids = [group] if group.startswith("AC") else []  # general and logic checks stay in their own groups
        steps = testcase_text.steps(validation, "JIRA")
        tc = TestCase(
            id=tid,
            run_id=self.ctx.run.id,
            scenario_id=None,
            track="ACTUAL",
            category=category,
            test_type=test_type,
            title=testcase_text.phrase(title, validation),
            description=description or testcase_text.phrase(title, validation),
            scenario=testcase_text.scenario(validation, category),
            validation=validation,
            ac_ids=ac_ids,
            requirement_ids=req_ids,
            mapping_ids=sorted(set(map_ids)),
            expected_result=testcase_text.expected_text(expected, validation),
            priority=priority,
            severity=severity,
            rationale=rationale,
            state="BLOCKED" if blocked else "READY",
            blocked_reason=blocked,
            status="ACCEPTED",
            preconditions=testcase_text.preconditions("JIRA", validation),
            acceptance=testcase_text.acceptance(validation),
            steps=testcase_text.tidy_steps(steps),
            basis=basis or ("ACCEPTANCE_CRITERIA" if group.startswith("AC") else "GENERAL"),
        )
        self.out.append(tc)
        return tc


VER_CATEGORY = {
    "file": "File validation",
    "count": "Record count",
    "schema": "Schema validation",
    "type": "Data type",
    "null": "Null check",
    "dup": "Duplicate check",
}


def _verification(b: _Builder, ctx: _Ctx, sources: list) -> None:
    """Verification (group VER): is the uploaded target file built right? File, record count, schema, data type of every
    column, null values per column, duplicates. The expected target that the SQL builds is the reference."""
    col_maps = [m for m in ctx.maps if m.target_column and m.mapping_type != "UNMAPPED_TARGET"]
    reqs = sorted({r for m in col_maps for r in m.requirement_ids})
    V, C, tgt = "VER", VER_CATEGORY, ctx.target.filename

    def add(cat, test_type, title, v, expected, priority="P2", severity="MAJOR", **kw):
        b.add(V, test_type, "ACTUAL", C[cat], title, v, expected=expected, priority=priority, severity=severity, **kw)

    contract = ctx.run.target_contract

    add(
        "file",
        "POSITIVE",
        f"Target file {tgt} is readable",
        {"type": "FILE_CHECK", "table": "actual", "aspect": "readable"},
        "File is read; at least 1 column",
        "P1",
        "CRITICAL",
    )
    add(
        "file",
        "NEGATIVE",
        "Target file is not empty",
        {"type": "FILE_CHECK", "table": "actual", "aspect": "not_empty"},
        "At least 1 record",
        "P1",
        "CRITICAL",
    )
    add(
        "file",
        "NEGATIVE",
        "Target header has no duplicate or blank column names",
        {"type": "FILE_CHECK", "table": "actual", "aspect": "header"},
        "Unique, non-blank column names",
        "P1",
    )
    add(
        "file",
        "POSITIVE",
        "Target file uses one consistent delimiter",
        {"type": "FILE_CHECK", "table": "actual", "aspect": "delimiter"},
        "Same number of fields on every row",
    )
    for d in sources:
        add(
            "file",
            "NEGATIVE",
            f"Source file {d.filename} has a valid header row",
            {"type": "FILE_CHECK", "table": "src_" + d.alias, "aspect": "header"},
            "Unique, non-blank column names",
        )
    add(
        "count",
        "POSITIVE",
        "Target record count equals the expected record count",
        {"type": "ROW_COUNT"},
        "Equal counts (after approved joins, filters and aggregation)",
        "P1",
        "CRITICAL",
    )
    if contract:  # the agreed structure: declared types, length, precision, NOT NULL, key, allowed values, names, order
        for t in test_specs(contract, ctx.run.settings):
            b.add(
                V,
                t["test_type"],
                "ACTUAL",
                t["category"],
                t["title"],
                t["validation"],
                expected=t["expected"],
                priority=t["priority"],
                severity=t["severity"],
                req_ids=reqs,
            )
        b.covered |= {("TYPE", c["name"].upper()) for c in contract["columns"]}  # declared types replace inferred ones
    for aspect, test_type, title, expected, pr, sev in (
        ()
        if contract
        else (
            ("count", "POSITIVE", "Target has the expected number of columns", "Equal column counts", "P2", "MAJOR"),
            ("missing", "NEGATIVE", "Every expected column is present in the target file", "0 missing columns", "P1", "CRITICAL"),
            ("extra", "NEGATIVE", "Target file has no unexpected columns", "0 unexpected columns", "P2", "MAJOR"),
            ("names", "POSITIVE", "Column names are spelled exactly as expected", "0 name differences", "P2", "MAJOR"),
            ("order", "POSITIVE", "Columns are in the expected order", "Same order", "P3", "MINOR"),
            ("types", "POSITIVE", "Every column has the expected data type", "0 type differences", "P2", "MAJOR"),
        )
    ):
        add(
            "schema",
            test_type,
            title,
            {"type": "SCHEMA_EXPECTED", "aspect": aspect},
            expected,
            pr,
            sev,
            req_ids=reqs,
            map_ids=[m.id for m in col_maps],
        )
    keys = {k.upper() for k in ctx.keys}
    for m in col_maps:
        add(
            "type",
            "POSITIVE",
            f"Every {m.target_column} value has the expected data type",
            {"type": "COLUMN_TYPE", "column": m.target_column},
            "0 invalid values",
            map_ids=[m.id],
            req_ids=m.requirement_ids,
        )
    for m in col_maps:
        if m.target_column.upper() in keys:
            continue  # key columns: "never null" is tested once, for the key
        add(
            "null",
            "NEGATIVE",
            f"{m.target_column} has the expected number of null"
            + (" or blank values" if blank_is_null(ctx.run.settings, m.target_column) else " values (blank text is a value)"),
            {"type": "NULL_COUNT", "column": m.target_column}
            | ({} if blank_is_null(ctx.run.settings, m.target_column) else {"include_blank": False}),
            "Same null count as expected (0 when none are expected)",
            map_ids=[m.id],
            req_ids=m.requirement_ids,
        )
    if ctx.keys:  # skipped automatically when an acceptance criterion already tests them
        add(
            "dup",
            "NEGATIVE",
            f"{' + '.join(ctx.keys)} is unique in the uploaded target ({table_name(ctx.target)})",
            {"type": "KEY_UNIQUE", "table": "actual", "columns": ctx.keys},
            "0 duplicate keys",
            "P1",
            "CRITICAL",
            req_ids=ctx.key_reqs,
        )
        add(
            "null",
            "NEGATIVE",
            f"{' + '.join(ctx.keys)} is never null in the uploaded target",
            {"type": "NOT_NULL", "table": "actual", "columns": ctx.keys},
            "0 null keys",
            "P1",
            "CRITICAL",
            req_ids=ctx.key_reqs,
        )
    add(
        "dup",
        "NEGATIVE",
        "Target contains no fully duplicated rows",
        {"type": "DUPLICATE_ROWS", "table": "actual"},
        "0 duplicate rows",
        "P3",
        "MINOR",
    )


def _general(b: _Builder, ctx: _Ctx) -> None:
    no_key = None if ctx.keys else "No approved business key; record-level reconciliation cannot be performed"
    G = "GEN"
    b.add(
        G,
        "GENERAL",
        "ACTUAL",
        "RECONCILIATION",
        "No expected record is missing from the uploaded target",
        {"type": "RECON_MISSING", "keys": ctx.keys},
        req_ids=ctx.key_reqs,
        expected="0 missing records",
        blocked=no_key,
        priority="P1",
        severity="CRITICAL",
        rationale="General reconciliation check.",
    )
    b.add(
        G,
        "GENERAL",
        "ACTUAL",
        "RECONCILIATION",
        "Uploaded target contains no unexpected records",
        {"type": "RECON_EXTRA", "keys": ctx.keys},
        req_ids=ctx.key_reqs,
        expected="0 unexpected records",
        blocked=no_key,
        priority="P1",
        severity="CRITICAL",
        rationale="General reconciliation check.",
    )


def _colspec(ctx: _Ctx, target: str) -> tuple[dict | None, ColumnMapping | None, str | None]:
    """COLUMN_MATCH spec for a target column (uploaded target vs the reference SQL), its mapping, and a block reason."""
    m = ctx.mapping_for(target)
    if not m:
        return None, None, f"No accepted rule for {target}"
    prec = next(
        (ctx.reqs[r].spec.get("precision") for r in m.requirement_ids if r in ctx.reqs and ctx.reqs[r].spec.get("precision") is not None),
        None,
    )
    pm = re.search(r"ROUND\(.*,\s*(\d+)\)", m.expression)
    if prec is None and pm:
        prec = int(pm.group(1))
    tol = 0.5 / (10**prec) if prec is not None else float((ctx.run.settings or {}).get("default_numeric_tolerance", 0.0))
    guards, blocked = _guards(ctx, m)
    if not ctx.keys:
        blocked = "No approved business key; record-level comparison cannot be performed"
    sc = (ctx.run.settings or {}).get("string_compare", {})
    rk = runtime_kind(m.expression)
    if rk:  # the load date / time: checked as such, never compared with the date the reference is built
        return {"type": "RUNTIME_VALUE", "column": target, "kind": rk, "guards": guards}, m, blocked
    return (
        {
            "type": "COLUMN_MATCH",
            "column": target,
            "keys": ctx.keys,
            "tolerance": tol,
            "trim": bool(sc.get("trim")),
            "case_insensitive": bool(sc.get("case_insensitive")),
            "guards": guards,
        },
        m,
        blocked,
    )


def _column_cases(b: _Builder, ctx: _Ctx, g: str, r: Requirement, title: str) -> None:
    """POSITIVE whole-target comparison plus NEGATIVE / EDGE comparisons on the records that hit an edge case."""
    t = r.spec["target"]
    spec, mp, blocked = _colspec(ctx, t)
    rid = [r.id] + (mp.requirement_ids if mp else [])
    mids = [mp.id] if mp else []
    tol = spec["tolerance"] if spec else 0
    b.add(
        g,
        "POSITIVE",
        "ACTUAL",
        "AGGREGATION" if mp and mp.mapping_type == "AGGREGATED" else "TRANSFORMATION",
        title,
        spec or {"type": "COLUMN_MATCH", "column": t},
        req_ids=rid,
        map_ids=mids,
        expected=(
            f"{t} holds the load date on every record: never empty, not in the future, one date per load"
            if spec and spec.get("type") == "RUNTIME_VALUE"
            else f"Every uploaded {t} equals the value the rule produces" + (f" (±{tol:g})" if tol else "")
        ),
        blocked=blocked,
        priority="P1",
    )
    S = _Scopes(ctx)
    if not spec or not S.ok_rows or spec.get("type") == "RUNTIME_VALUE":  # the load date has no edge cases of its source
        return
    restrict = S.restrict()

    def scoped(ttype, sql, desc, ttl, why="", block=None, extra_req=()):
        if not sql:
            return
        b.add(
            g,
            ttype,
            "ACTUAL",
            "EDGE_CASE",
            ttl,
            {**spec, "scope": _scope(sql, desc, restrict)},
            req_ids=rid + list(extra_req),
            map_ids=mids,
            expected=f"{t} equals the rule's result for those records (not run if the data has none)",
            rationale=why,
            blocked=block or blocked,
        )

    m = S.m
    agg = bool(r.spec.get("aggregate"))
    srcs = [(s.split(".")[0], s.split(".")[1]) for s in (mp.source_columns if mp else []) if "." in s]
    if agg and S.right:
        scoped(
            "POSITIVE",
            S.multi_match(),
            f"several matching {S.right} rows",
            f"{t} adds up every matching {S.right} row (records with several matches)",
        )
    if S.right and m.join and m.join["type"] in ("LEFT", "FULL"):
        d = next((ctx.reqs[x].spec.get("defaults", {}) for x in ctx.reqs if ctx.reqs[x].kind == "DEFAULT_WHEN_UNMATCHED"), {})
        dv = next((v for k, v in d.items() if k.upper() == t.upper()), None)
        scoped(
            "NEGATIVE",
            S.no_match(),
            f"no matching {S.right} row",
            f"{t} for {S.base} records with no matching {S.right}" + (f" is {dv}" if dv is not None else ""),
        )
    for a, c in srcs:
        if a not in (S.base, S.right):
            continue
        gap = ctx.unanswered("NULL_HANDLING", {c})
        scoped(
            "NEGATIVE",
            S.keys_where(a, f"x.{_q(c)} IS NULL"),
            f"a null {a}.{c}",
            f"{t} when {c} is null",
            block=(f"Null handling for {a}.{c} is not answered (gap {gap.id}); the expected value is unknown" if gap else None),
        )
    num = [rr for rr in m.numeric_rules if rr["target"].upper() == t.upper()]
    for rr in num:
        for a, c in rr["cols"]:
            scoped("EDGE", S.keys_where(a, f"TRY_CAST(x.{_q(c)} AS DOUBLE) = 0"), f"a zero {a}.{c}", f"{t} when {c} is zero")
        for (a1, c1), (a2, c2) in rr["minus"]:
            if a1 == a2:
                gap = ctx.unanswered("NEGATIVE_VALUES", {t, c1, c2})
                scoped(
                    "NEGATIVE",
                    S.keys_where(a1, f"TRY_CAST(x.{_q(c2)} AS DOUBLE) > TRY_CAST(x.{_q(c1)} AS DOUBLE)"),
                    f"{c2} larger than {c1}",
                    f"{t} when {c2} is larger than {c1} (negative result)",
                    block=(f"Behaviour for a negative {t} is not answered (gap {gap.id})" if gap else None),
                )
        p = r.spec.get("precision")
        if p is None:
            pm = re.search(r"ROUND\(.*,\s*(\d+)\)", mp.expression if mp else "")
            p = int(pm.group(1)) if pm else None
        if p is not None:
            for a, c in rr["cols"][:2]:
                scoped(
                    "EDGE",
                    S.keys_where(
                        a, f"x.{_q(c)} IS NOT NULL AND ROUND(TRY_CAST(x.{_q(c)} AS DOUBLE), {p}) <> TRY_CAST(x.{_q(c)} AS DOUBLE)"
                    ),
                    f"a {a}.{c} value with more than {p} decimals",
                    f"{t} rounds to {p} decimals correctly when {c} has more decimals",
                    extra_req=[x.id for x in ctx.reqs.values() if x.kind == "ROUNDING_MODE"],
                )
    if (
        re.search(r"UPPER|LOWER|TRIM|CONCAT|REPLACE", r.spec.get("expression", "") or (mp.expression if mp else ""), re.I)
        or r.kind == "DIRECT_MAPPING"
    ):
        for a, c in srcs:
            if _is_string(ctx, a, c):
                scoped(
                    "EDGE",
                    S.keys_where(
                        a,
                        f"x.{_q(c)} IS NOT NULL AND (x.{_q(c)} <> TRIM(x.{_q(c)}) OR TRIM(x.{_q(c)}) = '' "
                        f"OR regexp_matches(x.{_q(c)}, '[^\\x20-\\x7E]') OR x.{_q(c)} LIKE '%''%')",
                    ),
                    f"unusual {a}.{c} text (surrounding spaces, blank, accents or apostrophes)",
                    f"{t} handles unusual text: spaces, blanks, accents, apostrophes",
                )


def _is_string(ctx: _Ctx, alias: str, col: str) -> bool:
    t = next((c["type"] for c in ctx.model.columns.get(alias, []) if c["name"].upper() == col.upper()), "")
    return not any(x in t.lower() for x in ("int", "double", "decimal", "float", "date", "time", "bool"))


def _rule_cases(b: _Builder, ctx: _Ctx, g: str, r: Requirement) -> None:
    m = ctx.model
    S = _Scopes(ctx)
    rid = [r.id]
    jl = m.join
    right = jl["right"] if jl else None
    if r.kind in ("UNIQUE_KEY", "BUSINESS_KEY"):
        cols = r.spec.get("columns", [])
        if r.kind == "BUSINESS_KEY" and any(x.kind == "UNIQUE_KEY" and x.ac_id == r.ac_id for x in ctx.reqs.values()):
            return
        why = "" if r.kind == "UNIQUE_KEY" else "A business key identifies each record, so it must be unique."
        v = {"type": "KEY_UNIQUE", "columns": cols, "table": "actual"}
        b.add(
            g,
            "POSITIVE",
            "ACTUAL",
            "KEY",
            f"{' + '.join(cols)} is unique in the uploaded target ({table_name(ctx.target)})",
            v,
            req_ids=rid,
            expected="0 duplicate keys",
            priority="P1",
            severity="CRITICAL",
            rationale=why,
        )
        if S.ok and len(cols) == 1:
            b.add(
                g,
                "NEGATIVE",
                "ACTUAL",
                "EDGE_CASE",
                f"{S.base} records with a duplicated {S.bk} in the source give one target row",
                {**v, "scope": _scope(S.duplicate_base(), f"a {S.bk} that appears more than once in {S.base}", {"actual": S.tk})},
                req_ids=rid,
                expected="0 duplicate keys for those records (not run if the data has none)",
                severity="CRITICAL",
            )
            if S.right:
                b.add(
                    g,
                    "EDGE",
                    "ACTUAL",
                    "EDGE_CASE",
                    f"Records with several matching {S.right} rows still have one target row",
                    {**v, "scope": _scope(S.multi_match(), f"several matching {S.right} rows", {"actual": S.tk})},
                    req_ids=rid + jl["req"],
                    expected="0 duplicate keys for those records (not run if the data has none)",
                )
    elif r.kind == "NOT_NULL":
        cols = r.spec.get("columns", [])
        v = {"type": "NOT_NULL", "columns": cols, "table": "actual"}
        b.add(
            g,
            "POSITIVE",
            "ACTUAL",
            "KEY",
            f"{', '.join(cols)} is never null in the uploaded target",
            v,
            req_ids=rid,
            expected="0 nulls",
            priority="P1",
            severity="CRITICAL",
        )
        if S.ok and [c.upper() for c in cols] == [S.tk.upper()]:
            b.add(
                g,
                "NEGATIVE",
                "ACTUAL",
                "EDGE_CASE",
                f"Source records with a null {S.bk} do not produce a null {cols[0]}",
                {**v, "scope": _scope(S.null_base_key(), f"a null {S.base}.{S.bk}", {})},
                req_ids=rid,
                expected="0 nulls (skipped if the source has no null keys)",
                severity="CRITICAL",
            )
    elif r.kind == "DIRECT_MAPPING":
        t = r.spec["target"]
        _column_cases(b, ctx, g, r, f"{t} in the uploaded target equals {r.spec.get('source_dataset')}.{r.spec.get('source_column')}")
    elif r.kind == "DERIVED_COLUMN":
        t = r.spec["target"]
        _column_cases(b, ctx, g, r, f"{t} in the uploaded target follows {r.spec.get('expression')}")
    elif r.kind == "FILTER":
        f = m.filter
        val = r.spec["value"]
        shown = val if re.fullmatch(r"-?\d+(\.\d+)?", str(val)) else f"'{val}'"
        cond = f"{r.spec['column']} {r.spec['op']} {shown}"
        if not f or not S.ok:
            b.add(
                g,
                "POSITIVE",
                "ACTUAL",
                "FILTER",
                f"Only records with {cond} are included",
                {"type": "MANUAL"},
                req_ids=rid,
                blocked="The filter could not be related to the business key; verify it manually",
            )
            return
        pred = S.filter_pred()
        fail = f"NOT ({pred}) OR x.{_q(f['column'])} IS NULL"
        if f["alias"] == S.base:  # the filter decides which records exist in the target
            passing = S.keys_where(S.base, pred)
            b.add(
                g,
                "POSITIVE",
                "ACTUAL",
                "FILTER",
                f"Every {S.base} record with {cond} is in the uploaded target",
                {
                    "type": "KEY_COVERAGE",
                    "base": S.base,
                    "base_key": S.bk,
                    "key": S.tk,
                    "table": "actual",
                    "scope": _scope(passing, f"{cond}", {"src_" + S.base: S.bk}),
                },
                req_ids=rid,
                expected="0 missing records",
            )
            b.add(
                g,
                "NEGATIVE",
                "ACTUAL",
                "FILTER",
                f"{S.base} records that fail {cond} are not in the uploaded target",
                {
                    "type": "KEY_SUBSET",
                    "table": "actual",
                    "key": S.tk,
                    "source_sql": passing,
                    "source_desc": f"{S.base} records with {cond}",
                },
                req_ids=rid,
                expected="0 records that fail the filter",
            )
            return
        cols = [
            mm.target_column
            for mm in ctx.maps
            if mm.target_column
            and mm.mapping_type != "UNMAPPED_TARGET"
            and mm.target_column not in ctx.keys
            and any(s.split(".")[0] == f["alias"] for s in mm.source_columns)
        ]
        if not cols:
            b.add(
                g,
                "POSITIVE",
                "ACTUAL",
                "FILTER",
                f"Only records with {cond} are included",
                {"type": "MANUAL"},
                req_ids=rid,
                blocked="No target column depends on the filtered data",
            )
            return
        fails = S.keys_where(f["alias"], fail)
        passes = S.keys_where(f["alias"], pred)
        all_fail = f"{fails} EXCEPT {passes}" if fails and passes else None
        restrict = S.restrict()
        for c in cols:
            spec, mp, blocked = _colspec(ctx, c)
            if not spec:
                continue
            mids = [mp.id]
            b.add(
                g,
                "POSITIVE",
                "ACTUAL",
                "FILTER",
                f"{c} counts the {f['alias']} rows with {cond}",
                {**spec, "scope": _scope(passes, f"{f['alias']} rows with {cond}", restrict)},
                req_ids=rid,
                map_ids=mids,
                expected=f"{c} equals the rule's result for those records",
                blocked=blocked,
            )
            b.add(
                g,
                "NEGATIVE",
                "ACTUAL",
                "FILTER",
                f"{c} ignores {f['alias']} rows that fail {cond}",
                {**spec, "scope": _scope(fails, f"{f['alias']} rows that fail {cond}", restrict)},
                req_ids=rid,
                map_ids=mids,
                expected=f"{c} equals the rule's result for those records (not run if the data has none)",
                blocked=blocked,
            )
            if all_fail:
                b.add(
                    g,
                    "EDGE",
                    "ACTUAL",
                    "FILTER",
                    f"{c} for records whose {f['alias']} rows all fail {cond}",
                    {**spec, "scope": _scope(all_fail, f"only {f['alias']} rows that fail {cond}", restrict)},
                    req_ids=rid,
                    map_ids=mids,
                    expected=f"{c} equals the rule's result (defaults apply; not run if the data has none)",
                    blocked=blocked,
                )
    elif r.kind == "JOIN":
        jt = r.spec.get("type", "")
        if not S.ok or not S.right:
            return
        if jt in ("LEFT", "FULL"):
            cov = {"type": "KEY_COVERAGE", "base": S.base, "base_key": S.bk, "key": S.tk, "table": "actual"}
            b.add(
                g,
                "POSITIVE",
                "ACTUAL",
                "JOIN",
                f"Every {S.base}.{S.bk} appears in the uploaded target",
                cov,
                req_ids=rid,
                expected="0 base keys missing",
                priority="P1",
                severity="CRITICAL",
            )
            b.add(
                g,
                "NEGATIVE",
                "ACTUAL",
                "JOIN",
                f"{S.base} records with no matching {S.right} are kept",
                {**cov, "scope": _scope(S.no_match(), f"no matching {S.right} row", {"src_" + S.base: S.bk})},
                req_ids=rid,
                expected="0 of those records missing (skipped if every record has a match)",
            )
            if S.multi_match():
                b.add(
                    g,
                    "EDGE",
                    "ACTUAL",
                    "JOIN",
                    f"{S.base} records with several matching {S.right} rows are kept once",
                    {
                        "type": "KEY_UNIQUE",
                        "columns": [S.tk],
                        "table": "actual",
                        "scope": _scope(S.multi_match(), f"several matching {S.right} rows", {"actual": S.tk}),
                    },
                    req_ids=rid,
                    expected="0 duplicate keys for those records",
                )
        else:
            matched = (
                f"SELECT b.{_q(S.bk)} FROM {_q('src_' + S.base)} b WHERE EXISTS (SELECT 1 FROM {_q('src_' + S.right)} r "
                f"WHERE r.{_q(S.rk)} = b.{_q(S.bk)})"
            )
            b.add(
                g,
                "POSITIVE",
                "ACTUAL",
                "JOIN",
                f"Every {S.base} record with a matching {S.right} is in the uploaded target",
                {
                    "type": "KEY_COVERAGE",
                    "base": S.base,
                    "base_key": S.bk,
                    "key": S.tk,
                    "table": "actual",
                    "scope": _scope(matched, f"a matching {S.right} row", {"src_" + S.base: S.bk}),
                },
                req_ids=rid,
                expected="0 missing records",
            )
            b.add(
                g,
                "NEGATIVE",
                "ACTUAL",
                "JOIN",
                f"{S.base} records with no matching {S.right} are dropped ({jt} join)",
                {
                    "type": "KEY_SUBSET",
                    "table": "actual",
                    "key": S.tk,
                    "source_sql": matched,
                    "source_desc": f"{S.base} records with a matching {S.right}",
                },
                req_ids=rid,
                expected="0 unmatched records",
            )
    elif r.kind == "DEFAULT_WHEN_UNMATCHED" and jl and S.ok:
        rf = (
            {"column": m.filter["column"], "op": m.filter["op"], "value": m.filter["value"]}
            if m.filter and m.filter["alias"] == right
            else None
        )
        v = {
            "type": "UNMATCHED_DEFAULTS",
            "base": m.base,
            "right": right,
            "join_keys": jl["keys"],
            "right_join_keys": jl.get("right_keys") or jl["keys"],
            "right_filter": rf,
            "key": ctx.keys[0],
            "defaults": r.spec["defaults"],
            "table": "actual",
        }
        d = ", ".join(f"{k} = {x}" for k, x in r.spec["defaults"].items())
        b.add(
            g,
            "POSITIVE",
            "ACTUAL",
            "BUSINESS_RULE",
            f"Unmatched records in the uploaded target have {d}",
            v,
            req_ids=rid,
            expected="0 violations",
        )
        b.add(
            g,
            "NEGATIVE",
            "ACTUAL",
            "BUSINESS_RULE",
            f"{m.base} records with no {right} at all get {d}",
            {**{**v, "right_filter": None}, "scope": _scope(S.no_match(), f"no {right} row at all", {"actual": S.tk})},
            req_ids=rid,
            expected="0 violations (skipped if every record has a match)",
        )


def generate_test_pack(db: Session, run: QARun, actor: str) -> list[TestCase]:
    """(Re)build all test cases from the acceptance criteria, the transformation logic and the general checks."""
    ctx = _Ctx(db, run)
    if not ctx.target:
        raise ValueError("Upload the target dataset first")
    from .test_ids import IdAllocator

    deselected = set()
    old = list(db.scalars(select(TestCase).where(TestCase.run_id == run.id)))
    ids = IdAllocator(run, old)
    for t in old:
        if t.selected is False:
            deselected.add(t.id)
        db.delete(t)
    db.flush()
    b = _Builder(ctx, ids)
    _general(b, ctx)
    by_ac: dict[str, list[Requirement]] = {}
    for r in ctx.reqs.values():
        if r.ac_id and r.kind not in ("ACCEPTANCE_CRITERION", "MAPPING_SPEC"):
            by_ac.setdefault(r.ac_id, []).append(r)
    order = {
        "BUSINESS_KEY": 0,
        "UNIQUE_KEY": 1,
        "NOT_NULL": 2,
        "DIRECT_MAPPING": 3,
        "DERIVED_COLUMN": 4,
        "FILTER": 5,
        "JOIN": 6,
        "DEFAULT_WHEN_UNMATCHED": 7,
    }
    for ac in sorted(ctx.acs, key=lambda a: (len(a.ac_id or ""), a.ac_id or "")):
        rules = sorted(by_ac.get(ac.ac_id, []), key=lambda x: (order.get(x.kind, 9), x.id))
        before = len(b.out)
        for r in rules:
            _rule_cases(b, ctx, ac.ac_id, r)
        if len(b.out) == before:
            gap = next((x for x in ctx.gaps if x.gap_type == "UNPARSED_RULE" and ac.ac_id in x.description), None)
            why = (
                f"Open gap {gap.id}: " if gap else ""
            ) + "This acceptance criterion could not be turned into an automated check. Add a structured rule or verify it manually."
            b.add(
                ac.ac_id,
                "POSITIVE",
                "ACTUAL",
                "REQUIREMENT",
                f"{ac.ac_id}: {ac.description[:150]}",
                {"type": "MANUAL"},
                req_ids=[ac.id],
                blocked=why,
            )
    from . import logic_tests
    from .approvals import current_version

    logic_tests.generate(b, ctx, current_version(db, run.id))
    # verification last: checks an acceptance criterion or the logic already covers are not repeated
    _verification(b, ctx, [d for d in db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "SOURCE"))])
    ids.save()
    for t in b.out:
        t.selected = t.id not in deselected  # a rebuilt pack keeps the user's choice (test IDs are stable)
        db.add(t)
    set_state(db, run, "TEST_CASES_GENERATED", actor)
    counts = {k: sum(1 for t in b.out if t.test_type == k) for k in ("POSITIVE", "NEGATIVE", "EDGE", "GENERAL")}
    audit(
        db,
        actor,
        "TEST_PACK_GENERATED",
        run.id,
        "QA_RUN",
        run.id,
        count=len(b.out),
        by_type=counts,
        blocked=[t.id for t in b.out if t.state == "BLOCKED"],
    )
    return b.out
