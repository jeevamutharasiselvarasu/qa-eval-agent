"""Standalone validation: source and target files only, no Jira, no requirements, no transformation logic.

The user saves a validation configuration (key, column pairs, comparison options, types, nullability, duplicate and
statistics checks, optional rules). From it this module

  * builds the test pack (file, schema, record, column, data-quality, rule and statistics checks, each with a
    measurable acceptance criterion), and
  * at execution time builds the EXPECTED data straight from the uploaded sources: the paired source columns,
    renamed to their target names. Nothing is calculated or derived, so this is not a transformation.

Both are then handled by the same validation engine, execution manager and report as Jira-driven runs.
Suggestions (pairs by column name, a key that is unique in both files) are only proposals: nothing is used
until the configuration is saved, and no business rule is assumed.
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path

import duckdb
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import audit, run_dir, set_state, sha256_obj
from ..models import Dataset, DatasetProfile, QARun, TestCase
from . import column_rules, testcase_text
from .validation import TYPES, _family

COMPARE = ("AUTO", "NUMBER", "TEXT", "DATE")
COMBINE = ("SINGLE", "UNION", "LOOKUP")
RULE_KINDS = ("REGEX", "RANGE", "ALLOWED_VALUES", "MAX_LENGTH", "DATE_FORMAT", "NOT_BLANK", "UNIQUE", "CONDITION")
DEFAULT_CHECKS = {"record_count": True, "column_order": True, "duplicate_rows": True, "statistics": True, "edge_cases": True}
GROUPS = {  # group code -> category shown in the UI and the report
    "FILE": "File validation",
    "SCH": "Schema validation",
    "REC": "Record comparison",
    "COL": "Column comparison",
    "DQ": "Data quality",
    "RULE": "User rules",
    "STAT": "Statistical validation",
}


class ConfigError(ValueError):
    """The configuration does not fit the uploaded files (message lists every problem)."""


def q(n: str) -> str:
    return '"' + str(n).replace('"', '""') + '"'


def _norm(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(name).upper())


# ------------------------------------------------------------------ inputs
def _files(db: Session, run: QARun) -> tuple[dict[str, Dataset], Dataset | None]:
    ds = list(
        db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role.in_(["SOURCE", "TARGET"])).order_by(Dataset.created_at))
    )
    return {d.alias: d for d in ds if d.role == "SOURCE"}, next((d for d in ds if d.role == "TARGET"), None)


def _cols(d: Dataset) -> dict[str, str]:
    return {c["name"]: c["type"] for c in d.columns}


def _ci(cols, name: str) -> str | None:
    for c in cols:
        if c.upper() == str(name).upper():
            return c
    return None


def _profile(db: Session, d: Dataset) -> dict:
    p = db.scalars(select(DatasetProfile).where(DatasetProfile.dataset_id == d.id).order_by(DatasetProfile.created_at.desc())).first()
    return p.profile if p else {}


# ------------------------------------------------------------------ suggestions (proposals only)
def _overlap(a: Dataset, acol: str, b: Dataset, bcol: str) -> float:
    """Share of the distinct values of a.acol (up to 5,000, as trimmed text) that also occur in b.bcol."""
    pa_, pb = str(a.parquet_path).replace("'", "''"), str(b.parquet_path).replace("'", "''")
    sql = (
        f"WITH x AS (SELECT DISTINCT TRIM(CAST({q(acol)} AS VARCHAR)) v FROM read_parquet('{pa_}') "
        f"WHERE {q(acol)} IS NOT NULL LIMIT 5000), "
        f"y AS (SELECT DISTINCT TRIM(CAST({q(bcol)} AS VARCHAR)) v FROM read_parquet('{pb}') WHERE {q(bcol)} IS NOT NULL) "
        "SELECT COUNT(*), COUNT(y.v) FROM x LEFT JOIN y ON x.v = y.v"
    )
    try:
        with duckdb.connect(":memory:") as con:
            n, hit = con.execute(sql).fetchone()
    except duckdb.Error:
        return 0.0
    return hit / n if n else 0.0


def suggest(db: Session, run: QARun) -> dict:
    sources, target = _files(db, run)
    if not sources or not target:
        raise ConfigError("Upload at least one source file and the target file first")
    tcols = _cols(target)
    scols = {a: _cols(d) for a, d in sources.items()}

    def best_match(tc: str, order: list[str]) -> tuple[str, str, str] | None:
        for a in order:  # same name (ignoring case, spaces and underscores)
            for c in scols[a]:
                if _norm(c) == _norm(tc):
                    return a, c, "same name"
        cand = [(a, c) for a in order for c in scols[a]]
        names = {f"{a}.{c}": (a, c) for a, c in cand}
        close = difflib.get_close_matches(_norm(tc), [_norm(c) for _, c in cand], n=1, cutoff=0.85)
        if close:
            for a, c in cand:
                if _norm(c) == close[0]:
                    return a, c, "similar name"
        del names
        return None

    aliases = list(sources)
    matches = {a: sum(1 for tc in tcols if any(_norm(tc) == _norm(c) for c in scols[a])) for a in aliases}
    base = max(aliases, key=lambda a: (matches[a], -aliases.index(a)))
    same_shape = len(aliases) > 1 and all({_norm(c) for c in scols[a]} == {_norm(c) for c in scols[base]} for a in aliases)
    combine = "SINGLE" if len(aliases) == 1 else "UNION" if same_shape else "LOOKUP"
    order = [base] + [a for a in aliases if a != base]
    notes = []

    # key: a column that is unique and non-null in the base source and whose values the target holds (still only a proposal;
    # the target may well have duplicates: that is what the key tests check)
    keys = []
    sprof = _profile(db, sources[base])
    s_keys = [k[0] for k in (sprof.get("candidate_keys") or []) if len(k) == 1]
    for sk in s_keys:
        tc_ = next((t for t in tcols if _norm(t) == _norm(sk)), None)
        why = "same name"
        if not tc_:
            scored = sorted(((_overlap(target, t, sources[base], sk), t) for t in tcols), reverse=True)
            if scored and scored[0][0] >= 0.6:
                tc_, why = scored[0][1], f"{scored[0][0]:.0%} of the target values are in the source"
        if tc_:
            keys = [{"target": tc_, "source": sk}]
            notes.append(
                f"Suggested key {tc_} ↔ {base}.{sk} ({why}; unique and non-null in the source). Confirm it is the business key: "
                "uniqueness is only checked for columns configured as the key."
            )
            break
    if not keys:
        notes.append("No key was suggested: no column is unique in both files. Choose the key (or composite key) yourself.")

    lookup_keys, ignore_source = {}, []
    if combine == "LOOKUP" and keys:
        for a in order[1:]:
            lk = [_ci(scols[a], k["source"]) for k in keys]
            if all(lk):
                lookup_keys[a] = lk
                ignore_source += [f"{a}.{c}" for c in lk]
            else:
                notes.append(f"Source {a} has no column named {', '.join(k['source'] for k in keys)}; its columns are not used.")
    usable = [base] + (list(lookup_keys) if combine == "LOOKUP" else order[1:] if combine == "UNION" else [])

    key_targets = {k["target"].upper() for k in keys}
    used = {f"{base}.{k['source']}".upper() for k in keys} | {x.upper() for x in ignore_source}
    columns, unpaired = [], []
    found = {}
    for tc in tcols:
        if tc.upper() not in key_targets:
            m = best_match(tc, usable)
            if m and f"{m[0]}.{m[1]}".upper() not in used:
                found[tc] = m
                used.add(f"{m[0]}.{m[1]}".upper())
    for tc, tt in tcols.items():  # different names: a free source column of the same kind holding the same values
        if tc.upper() in key_targets or tc in found:
            continue
        best = None
        for a in usable:
            for c, st in scols[a].items():
                if f"{a}.{c}".upper() in used or (_family(st) != _family(tt) and "string" not in (_family(st), _family(tt))):
                    continue
                r = _overlap(target, tc, sources[a], c)
                if r >= 0.6 and (not best or r > best[0]):
                    best = (r, a, c)
        if best:
            found[tc] = (best[1], best[2], f"{best[0]:.0%} of its values are in the source")
            used.add(f"{best[1]}.{best[2]}".upper())
    for tc, tt in tcols.items():
        if tc.upper() in key_targets:
            continue
        m = found.get(tc)
        if not m:
            unpaired.append(tc)
            continue
        a, c, why = m
        st = scols[a][c]
        fams = {_family(st), _family(tt)}
        compare = "NUMBER" if "numeric" in fams else "DATE" if "temporal" in fams else "TEXT"
        columns.append(
            {
                "target": tc,
                "source": f"{a}.{c}",
                "compare": compare,
                "tolerance": 0.0,
                "trim": False,
                "case_insensitive": False,
                "suggested_by": why,
            }
        )
    if unpaired:
        notes.append(f"No source column found for: {', '.join(unpaired)}. Pair them yourself or mark them as ignored.")
    if combine == "UNION":
        notes.append(f"The {len(aliases)} source files have the same columns, so they are read as one stacked table.")
    elif combine == "LOOKUP":
        notes.append(f"{base} is the main source (one expected record per row); the other sources add columns by the key.")
    return {
        "sources": order if combine != "LOOKUP" else [base] + list(lookup_keys),
        "combine": combine,
        "keys": keys,
        "lookup_keys": lookup_keys,
        "columns": columns,
        "ignore_target": [],
        "ignore_source": ignore_source,
        "expected_types": {},
        "not_null": [],
        "checks": dict(DEFAULT_CHECKS),
        "expected_delimiter": "",
        "source_filter": "",
        "rules": [],
        "notes": notes,
    }


# ------------------------------------------------------------------ validation of a configuration
def normalize(db: Session, run: QARun, cfg: dict) -> dict:
    """Check the configuration against the uploaded files; return it normalised or raise ConfigError with every problem."""
    sources, target = _files(db, run)
    if not sources or not target:
        raise ConfigError("Upload at least one source file and the target file first")
    errs: list[str] = []
    tcols = _cols(target)
    scols = {a: _cols(d) for a, d in sources.items()}
    srcs = [a for a in cfg.get("sources") or [] if a]
    for a in srcs:
        if a not in sources:
            errs.append(f"Unknown source '{a}'")
    srcs = [a for a in srcs if a in sources]
    if not srcs:
        errs.append("Choose at least one source file to compare")
    combine = str(cfg.get("combine") or ("SINGLE" if len(srcs) <= 1 else "LOOKUP")).upper()
    if combine not in COMBINE:
        errs.append(f"combine must be one of {', '.join(COMBINE)}")
    if combine == "SINGLE" and len(srcs) > 1:
        errs.append("More than one source is selected: choose how to combine them (UNION or LOOKUP)")
    base = srcs[0] if srcs else None

    def tcol(name, what):
        c = _ci(tcols, name or "")
        if not c:
            errs.append(f"{what}: target column '{name}' not found in the target file")
        return c

    def scol(alias, name, what):
        if alias not in scols:
            errs.append(f"{what}: source '{alias}' is not one of the compared sources")
            return None
        c = _ci(scols[alias], name or "")
        if not c:
            errs.append(f"{what}: column '{name}' not found in source {alias}")
        return c

    keys = []
    for k in cfg.get("keys") or []:
        t = tcol(k.get("target"), "Key")
        if combine == "UNION":
            ss = [scol(a, k.get("source"), "Key") for a in srcs]
            s = ss[0] if ss and all(ss) else None
        else:
            s = scol(base, k.get("source"), "Key") if base else None
        if t and s:
            keys.append({"target": t, "source": s})
    if len({k["target"].upper() for k in keys}) != len(keys):
        errs.append("A target column is used twice in the key")

    lookup_keys = {}
    if combine == "LOOKUP":
        for a in srcs[1:]:
            lk = (cfg.get("lookup_keys") or {}).get(a) or []
            if not keys:
                errs.append(f"Source {a} can only add columns by the key: configure the key first")
                continue
            if len(lk) != len(keys):
                errs.append(f"Source {a}: give one key column for each of the {len(keys)} key column(s)")
                continue
            got = [scol(a, c, f"Key of source {a}") for c in lk]
            if all(got):
                lookup_keys[a] = got

    ref_ok = set(srcs)
    columns, seen = [], {k["target"].upper() for k in keys}
    cols_by_alias = {a: scols[a] for a in srcs}
    union_base = base if combine == "UNION" else None
    for p in cfg.get("columns") or []:
        t = tcol(p.get("target"), "Column pair")
        method = str(p.get("method") or "DIRECT").upper()
        if method not in column_rules.METHODS:
            errs.append(f"{p.get('target')}: the rule type must be one of {', '.join(column_rules.METHODS)}")
            continue
        rule: dict = {"method": method}
        try:
            if method == "DIRECT":
                ref = str(p.get("source") or "")
                if "." not in ref:
                    errs.append(f"Column pair for {p.get('target')}: choose a source column as source.COLUMN")
                    continue
                if ref.split(".", 1)[0] not in ref_ok:
                    errs.append(f"Column pair for {p.get('target')}: source '{ref.split('.', 1)[0]}' is not one of the compared sources")
                    continue
                a, c = column_rules.resolve(ref, cols_by_alias)
                inputs = [f"{a}.{c}"]
            elif method == "SQL":
                rule["expression"], inputs = column_rules.check_sql(p.get("expression") or "", cols_by_alias, union_base)
            elif method == "VISUAL":
                vis = p.get("visual") or {}
                rule["expression"], inputs = column_rules.compile_visual(vis, cols_by_alias, union_base)
                rule["visual"] = {"source": inputs[0], "steps": list(vis.get("steps") or [])}
            else:  # PYTHON: the input column is passed as `value`; `row` holds every column of the compared sources
                a, c = column_rules.resolve(p.get("source") or "", cols_by_alias)
                inputs = [f"{a}.{c}"]
                column_rules.check_python(p.get("python") or "", inputs[0])
                rule["python"] = str(p.get("python") or "").strip("\n")
        except column_rules.RuleError as e:
            errs.append(f"Rule for {p.get('target')}: {e}")
            continue
        if not t:
            continue
        if t.upper() in seen:
            errs.append(f"Target column {t} is paired more than once (or is also a key column)")
            continue
        seen.add(t.upper())
        cmp_ = str(p.get("compare") or "AUTO").upper()
        if cmp_ not in COMPARE:
            errs.append(f"{t}: compare must be one of {', '.join(COMPARE)}")
        tol = p.get("tolerance") or 0.0
        try:
            tol = float(tol)
            if tol < 0:
                raise ValueError
        except (TypeError, ValueError):
            errs.append(f"{t}: tolerance must be a number of 0 or more")
            tol = 0.0
        columns.append(
            {
                "target": t,
                "source": inputs[0],
                "uses": inputs,
                **rule,
                "compare": cmp_,
                "tolerance": tol,
                "trim": bool(p.get("trim")),
                "case_insensitive": bool(p.get("case_insensitive")),
            }
        )

    ignore_target = [c for c in (tcol(x, "Ignored target column") for x in cfg.get("ignore_target") or []) if c]
    ignore_source = []
    for ref in cfg.get("ignore_source") or []:
        if "." not in str(ref):
            errs.append(f"Ignored source column '{ref}' must be written as source.COLUMN")
            continue
        a, c = str(ref).split(".", 1)
        got = scol(a, c, "Ignored source column") if a in scols else None
        if a not in scols:
            errs.append(f"Ignored source column '{ref}': unknown source")
        if got:
            ignore_source.append(f"{a}.{got}")

    expected_types = {}
    for k, v in (cfg.get("expected_types") or {}).items():
        if not v:
            continue
        t = tcol(k, "Expected data type")
        if str(v).upper() not in TYPES:
            errs.append(f"{k}: data type must be one of {', '.join(TYPES)}")
        elif t:
            expected_types[t] = str(v).upper()
    not_null = [c for c in (tcol(x, "Not-null column") for x in cfg.get("not_null") or []) if c]

    checks = {**DEFAULT_CHECKS, **{k: bool(v) for k, v in (cfg.get("checks") or {}).items() if k in DEFAULT_CHECKS}}
    delim = str(cfg.get("expected_delimiter") or "")
    if delim in ("\\t", "TAB", "tab"):
        delim = "\t"
    if len(delim) > 1:
        errs.append("The expected delimiter must be one character")

    sf = str(cfg.get("source_filter") or "").strip().rstrip(";")
    if sf and base:
        cols = scols[base] if combine != "UNION" else {c: t for a in srcs for c, t in scols[a].items()}
        err = check_condition(sf, cols, "src_" + base)
        if err:
            errs.append(f"Source filter: {err}")

    rules = []
    for i, r in enumerate(cfg.get("rules") or [], 1):
        kind = str(r.get("kind") or "").upper()
        rid = str(r.get("id") or f"R{i}")[:16]
        if kind not in RULE_KINDS:
            errs.append(f"Rule {rid}: kind must be one of {', '.join(RULE_KINDS)}")
            continue
        value = r.get("value")
        col = None
        if kind == "CONDITION":
            cond = str(value or "").strip().rstrip(";")
            err = check_condition(cond, tcols, "actual") if cond else "enter a condition"
            if err:
                errs.append(f"Rule {rid}: {err}")
            value = cond
        else:
            col = tcol(r.get("column"), f"Rule {rid}")
            if kind == "REGEX":
                try:
                    re.compile(str(value or ""))
                    if not value:
                        raise re.error("empty")
                except re.error:
                    errs.append(f"Rule {rid}: '{value}' is not a valid regular expression")
            elif kind == "RANGE":
                rng = list(value or []) + [None, None]
                lo, hi = rng[0], rng[1]
                try:
                    lo = None if lo in (None, "") else float(lo)
                    hi = None if hi in (None, "") else float(hi)
                    if lo is None and hi is None:
                        raise ValueError
                    if lo is not None and hi is not None and lo > hi:
                        errs.append(f"Rule {rid}: the minimum is larger than the maximum")
                except (TypeError, ValueError):
                    errs.append(f"Rule {rid}: give a minimum and/or a maximum number")
                value = [lo, hi]
            elif kind == "ALLOWED_VALUES":
                vals = value if isinstance(value, list) else [x.strip() for x in str(value or "").split(",")]
                value = [str(x) for x in vals if str(x) != ""]
                if not value:
                    errs.append(f"Rule {rid}: list the allowed values")
            elif kind == "MAX_LENGTH":
                try:
                    value = int(value)
                    if value <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    errs.append(f"Rule {rid}: the maximum length must be a whole number above 0")
            elif kind == "DATE_FORMAT":
                if "%" not in str(value or ""):
                    errs.append(f"Rule {rid}: write the date format with % codes, e.g. %Y-%m-%d")
        rules.append({"id": rid, "kind": kind, "column": col, "value": value, "description": str(r.get("description") or "")[:300]})
    if errs:
        raise ConfigError("; ".join(dict.fromkeys(errs)))
    return {
        "sources": srcs,
        "combine": combine if len(srcs) > 1 else "SINGLE",
        "keys": keys,
        "lookup_keys": lookup_keys,
        "columns": columns,
        "ignore_target": ignore_target,
        "ignore_source": ignore_source,
        "expected_types": expected_types,
        "not_null": not_null,
        "checks": checks,
        "expected_delimiter": delim,
        "source_filter": sf,
        "rules": rules,
    }


def check_condition(cond: str, cols: dict, table: str) -> str | None:
    """A user condition must be one safe SQL expression over the given columns (no queries, files or settings)."""
    import sqlglot
    from sqlglot import exp

    from .transform.sql_exec import validate_sql

    if len(cond) > 2000:
        return "the condition is too long"
    try:
        tree = sqlglot.parse_one(cond, read="duckdb")
    except Exception as e:  # noqa: BLE001
        return f"not a valid SQL condition ({str(e).splitlines()[0][:120]})"
    if isinstance(tree, (exp.Query, exp.DDL, exp.DML)) or list(tree.find_all(exp.Subquery, exp.Select)):
        return "write one condition (e.g. AMOUNT >= 0 AND STATUS <> 'X'), not a query"
    errors, _, _ = validate_sql(f"SELECT * FROM {q(table)} WHERE {cond}", {table})
    if errors:
        return errors[0].message
    known = {c.upper() for c in cols}
    unknown = sorted({c.name for c in tree.find_all(exp.Column) if c.name.upper() not in known})
    if unknown:
        return f"unknown column(s) {', '.join(unknown)}"
    return None


# ------------------------------------------------------------------ schema analysis (shown before and after saving)
def schema_analysis(db: Session, run: QARun, cfg: dict | None = None) -> dict:
    sources, target = _files(db, run)
    if not target:
        return {"target": None, "sources": [], "rows": [], "summary": {}}
    cfg = cfg or run.comparison or {}
    tcols = _cols(target)
    srcs = [a for a in cfg.get("sources") or [] if a in sources]
    cols_by_alias = {a: _cols(sources[a]) for a in srcs}
    union_base = srcs[0] if cfg.get("combine") == "UNION" and srcs else None

    def uses(p: dict) -> list[str]:  # the source columns a (possibly half-edited) rule reads
        m = str(p.get("method") or "DIRECT").upper()
        try:
            if m == "SQL":
                return column_rules.check_sql(p.get("expression") or "", cols_by_alias, union_base)[1]
            if m == "VISUAL":
                return column_rules.compile_visual(p.get("visual") or {}, cols_by_alias, union_base)[1]
        except column_rules.RuleError:
            return []
        return [p["source"]] if "." in str(p.get("source") or "") else []

    pairs = {}
    for p in cfg.get("columns") or []:
        u = p.get("uses") if p.get("uses") and (p.get("method") or "DIRECT") != "DIRECT" else uses(p)
        if p.get("target") and u:
            pairs[p["target"].upper()] = {**p, "source": u[0], "uses": u}
    pairs.update(
        {
            k["target"].upper(): {"target": k["target"], "source": f"{(cfg.get('sources') or [''])[0]}.{k['source']}", "key": True}
            for k in cfg.get("keys") or []
            if k.get("target") and k.get("source")
        }
    )
    ign_t = {c.upper() for c in cfg.get("ignore_target") or []}
    rows, used = [], set()
    for i, (tc, tt) in enumerate(tcols.items(), 1):
        p = pairs.get(tc.upper())
        if p:
            alias, sc = p["source"].split(".", 1)
            st = sources[alias].columns if alias in sources else []
            stype = next((c["type"] for c in st if c["name"].upper() == sc.upper()), None)
            for u in p.get("uses") or [p["source"]]:
                used.add(u.upper())
                if cfg.get("combine") == "UNION":
                    used |= {f"{a}.{u.split('.', 1)[1]}".upper() for a in cfg.get("sources") or []}
            method = str(p.get("method") or "DIRECT").upper()
            if method != "DIRECT":
                status = "COMPUTED"
            else:
                status = "TYPE_DIFFERS" if stype and _family(stype) != _family(tt) else "MATCHED" if sc.upper() == tc.upper() else "RENAMED"
            rows.append(
                {
                    "position": i,
                    "target": tc,
                    "target_type": tt,
                    "source": ", ".join(p.get("uses") or [p["source"]]),
                    "source_type": stype if method == "DIRECT" else f"{method.lower()} rule",
                    "key": bool(p.get("key")),
                    "method": method,
                    "status": status,
                }
            )
        else:
            rows.append(
                {
                    "position": i,
                    "target": tc,
                    "target_type": tt,
                    "source": None,
                    "source_type": None,
                    "key": False,
                    "status": "IGNORED" if tc.upper() in ign_t else "NO_SOURCE",
                }
            )
    # source columns without a target column are simply not used: mapping every source column is not required
    summary = {
        s: sum(1 for r in rows if r["status"] == s) for s in ("MATCHED", "RENAMED", "COMPUTED", "TYPE_DIFFERS", "NO_SOURCE", "IGNORED")
    }
    return {
        "target": {"alias": "target", "file": target.filename, "rows": target.row_count, "columns": len(tcols), "info": target.parse_info},
        "sources": [
            {"alias": a, "file": d.filename, "rows": d.row_count, "columns": len(d.columns), "info": d.parse_info}
            for a, d in sources.items()
        ],
        "rows": rows,
        "summary": summary,
    }


# ------------------------------------------------------------------ the expected data (paired source columns, renamed)
PY_PREFIX = "qa_in_"  # hidden stage columns that carry the inputs of Python rules


def python_inputs(cfg: dict) -> dict[str, str]:
    """Hidden stage column -> 'alias.COL' for every column of the compared sources (Python rules see the whole row)."""
    refs: list[str] = []
    for p in cfg.get("columns") or []:
        if p.get("method") == "PYTHON":
            refs += [r for r in p.get("all_inputs") or p.get("uses") or [] if r not in refs]
    return {f"{PY_PREFIX}{i}": r for i, r in enumerate(refs)}


def expected_sql(cfg: dict, py_inputs: dict[str, str] | None = None) -> str:
    """The expected data: key and paired columns renamed to their target names; DIRECT columns as they are, SQL and
    VISUAL rules as their (validated) expression. Python columns are filled afterwards in the sandbox."""
    srcs, combine, keys = cfg["sources"], cfg.get("combine") or "SINGLE", cfg.get("keys") or []
    base = srcs[0]
    if combine == "UNION":
        rel = "(" + " UNION ALL BY NAME ".join(f"SELECT * FROM {q('src_' + a)}" for a in srcs) + ")"
    else:
        rel = q("src_" + base)
    where = f" WHERE ({cfg['source_filter']})" if cfg.get("source_filter") else ""
    joins = []
    if combine == "LOOKUP":
        for a in srcs[1:]:
            lk = cfg["lookup_keys"][a]
            cols = ", ".join(q(c) for c in lk)
            uniq = (
                f"(SELECT * FROM {q('src_' + a)} WHERE ({cols}) IN (SELECT ({cols}) FROM {q('src_' + a)} GROUP BY ALL HAVING COUNT(*) = 1))"
            )
            cond = " AND ".join(f"{q(a)}.{q(c)} = {q(base)}.{q(k['source'])}" for c, k in zip(lk, keys, strict=True))
            joins.append(f"LEFT JOIN {uniq} {q(a)} ON {cond}")

    def ref(r: str) -> str:
        a, c = r.split(".", 1)
        return f"{q(base if combine == 'UNION' else a)}.{q(c)}"

    sel = [f"{q(base)}.{q(k['source'])} AS {q(k['target'])}" for k in keys]
    for p in cfg.get("columns") or []:
        m = p.get("method") or "DIRECT"
        if m in ("SQL", "VISUAL"):
            sel.append(f"({p['expression']}) AS {q(p['target'])}")
        elif m == "PYTHON":
            sel.append(f"NULL AS {q(p['target'])}")
        else:
            sel.append(f"{ref(p['source'])} AS {q(p['target'])}")
    for hidden, r in (py_inputs or {}).items():
        sel.append(f"{ref(r)} AS {q(hidden)}")
    return f"SELECT {', '.join(sel)} FROM (SELECT * FROM {rel}{where}) {q(base)} {' '.join(joins)}".strip()


def _materialize(sources: dict[str, Dataset], cfg: dict, out: Path, limit: int | None = None) -> tuple[int, list[dict]]:
    """Write the expected data to `out` (SQL stage in DuckDB, then the Python rules in the sandbox if there are any)."""
    py = [p for p in cfg.get("columns") or [] if p.get("method") == "PYTHON"]
    if py:  # Python rules may read any column of the compared sources through `row`
        cfg = {
            **cfg,
            "columns": [
                {**p, "all_inputs": [f"{a}.{c['name']}" for a in cfg["sources"] for c in sources[a].columns]}
                if p.get("method") == "PYTHON"
                else p
                for p in cfg["columns"]
            ],
        }
    py_inputs = python_inputs(cfg)
    stage = out.with_name(out.stem + "_stage.parquet") if py else out
    lit_path = lambda p: "'" + str(p).replace("'", "''") + "'"  # noqa: E731
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET threads = 2")
        for a in cfg["sources"]:
            con.execute(f"CREATE VIEW {q('src_' + a)} AS SELECT * FROM read_parquet({lit_path(sources[a].parquet_path)})")
        sql = expected_sql(cfg, py_inputs)
        if limit:
            sql = f"SELECT * FROM ({sql}) LIMIT {int(limit)}"
        con.execute(f"COPY ({sql}) TO {lit_path(stage)} (FORMAT PARQUET)")
    except duckdb.Error as e:
        raise ConfigError(f"The expected data could not be built from the source files: {str(e).splitlines()[0]}") from e
    finally:
        con.close()
    if py:
        try:
            column_rules.run_python(
                stage, out, [{"target": p["target"], "code": p["python"], "input": p["source"]} for p in py], py_inputs, limit
            )
        except column_rules.RuleError as e:
            raise ConfigError(f"A Python column rule failed: {e}") from e
        finally:
            stage.unlink(missing_ok=True)
    with duckdb.connect(":memory:") as con:
        n = con.execute(f"SELECT COUNT(*) FROM read_parquet({lit_path(out)})").fetchone()[0]
        cols = [{"name": r[0], "type": r[1]} for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({lit_path(out)})").fetchall()]
    return n, cols


def preview_column(db: Session, run: QARun, cfg: dict, pair: dict, limit: int = 15) -> dict:
    """Try one column rule on the first records: input values, the expected value it gives, and the target value."""
    import tempfile

    norm = normalize(db, run, {**cfg, "columns": [pair], "rules": [], "not_null": [], "expected_types": {}, "ignore_target": []})
    p = norm["columns"][0]
    sources, target = _files(db, run)
    with tempfile.TemporaryDirectory(dir=run_dir(run.id, "expected")) as td:
        out = Path(td) / "preview.parquet"
        _materialize(sources, {**norm, "columns": [p]}, out, limit=limit)
        keys = [k["target"] for k in norm["keys"]]
        tp, ep = str(target.parquet_path).replace("'", "''"), str(out).replace("'", "''")
        con = duckdb.connect(":memory:")
        try:
            con.execute(f"CREATE VIEW e AS SELECT * FROM read_parquet('{ep}')")
            con.execute(f"CREATE VIEW t AS SELECT * FROM read_parquet('{tp}')")
            tcol = _ci([c["name"] for c in target.columns], p["target"])
            if keys:
                tk = [_ci([c["name"] for c in target.columns], k) for k in keys]
                on = " AND ".join(f"CAST(e.{q(k)} AS VARCHAR) = CAST(t.{q(x)} AS VARCHAR)" for k, x in zip(keys, tk, strict=True))
                sql = (
                    f"SELECT {', '.join(f'e.{q(k)}' for k in keys)}, e.{q(p['target'])} AS expected, "
                    f"(SELECT ANY_VALUE(t.{q(tcol)}) FROM t WHERE {on}) AS target FROM e"
                )
            else:
                sql = f"SELECT e.{q(p['target'])} AS expected, NULL AS target FROM e"
            cur = con.execute(sql)
            names = [d[0] for d in cur.description]
            rows = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
        finally:
            con.close()
    from .datasets import _jsonable

    rows = [{k: _jsonable(v) for k, v in r.items()} for r in rows]
    for r in rows:
        r["match"] = None if not keys else (str(r["expected"]) == str(r["target"]))
    return {"rule": {k: p.get(k) for k in ("method", "source", "uses", "expression", "python", "visual")}, "keys": keys, "rows": rows}


def build_expected(db: Session, run: QARun, execution_id: str, actor: str) -> Dataset:
    """Materialise the expected data for one execution from the uploaded sources and the saved column rules."""
    cfg = run.comparison
    if not cfg:
        raise ConfigError("Save the validation configuration first")
    sources, _ = _files(db, run)
    out = run_dir(run.id, "expected", execution_id) / "expected_from_sources.parquet"
    n, cols = _materialize(sources, cfg, out)
    from ..core.common import sha256_file

    ds = Dataset(
        run_id=run.id,
        role="ACTUAL_EXPECTED",
        track="ACTUAL",
        alias="expected",
        label="Expected data: source columns and the configured column rules, named as the target",
        filename=out.name,
        file_format="parquet",
        size_bytes=out.stat().st_size,
        parquet_path=str(out),
        fingerprint=sha256_file(out),
        row_count=n,
        columns=cols,
        execution_id=execution_id,
    )
    db.add(ds)
    db.flush()
    audit(db, actor, "EXPECTED_DATA_BUILT", run.id, "DATASET", ds.id, rows=n, execution_id=execution_id, mode="STANDALONE")
    return ds


# ------------------------------------------------------------------ test pack
def rule_text(p: dict, full: bool = False) -> str:
    """How the expected value of a column is obtained, for titles and descriptions."""
    m = p.get("method") or "DIRECT"
    if m == "DIRECT":
        return p["source"]
    if m == "PYTHON":
        code = (p.get("python") or "").strip()
        return f"the Python rule on {p['source']}" + (f" ({code})" if full and len(code) <= 200 else "")
    expr = (p.get("expression") or "").replace('"', "")
    short = expr if len(expr) <= 80 or full else expr[:77] + "…"
    return f"{short}" if m == "SQL" else f"{p['source']} through the visual steps" + (f" ({expr})" if full else "")


class _Pack:
    def __init__(self, run: QARun):
        self.run, self.out, self.n = run, [], {}

    def add(
        self,
        group: str,
        test_type: str,
        title: str,
        v: dict,
        *,
        expected: str,
        severity: str = "MAJOR",
        priority: str = "P2",
        blocked: str | None = None,
        description: str = "",
    ):
        self.n[group] = self.n.get(group, 0) + 1
        tc = TestCase(
            id=f"TC-{group}-{self.n[group]:02d}",
            run_id=self.run.id,
            track="ACTUAL",
            category=GROUPS[group],
            test_type=test_type,
            basis="STANDALONE",
            title=title,
            description=description or title,
            preconditions=testcase_text.preconditions("STANDALONE", v),
            steps=testcase_text.steps(v, "STANDALONE"),
            expected_result=expected,
            acceptance=testcase_text.acceptance(v),
            validation=v,
            ac_ids=[],
            requirement_ids=[],
            mapping_ids=[],
            rationale="Derived from the saved validation configuration and the uploaded files (no Jira requirement).",
            priority=priority,
            severity=severity,
            state="BLOCKED" if blocked else "READY",
            blocked_reason=blocked,
            status="ACCEPTED",
        )
        self.out.append(tc)
        return tc


def _edge_scopes(cfg: dict, sources: dict[str, Dataset], p: dict) -> list[tuple[str, str]]:
    """(SQL condition on the source column, description) for the source values worth checking separately."""
    a, c = p["source"].split(".", 1)
    typ = next((x["type"] for x in sources[a].columns if x["name"] == c), "VARCHAR")
    fam = _family(typ)
    v = f"x.{q(c)}"
    out = [(f"{v} IS NULL", f"an empty (null) {p['source']}")]
    if fam == "string":
        out += [
            (f"{v} IS NOT NULL AND TRIM(CAST({v} AS VARCHAR)) = ''", f"a blank {p['source']}"),
            (f"{v} IS NOT NULL AND CAST({v} AS VARCHAR) <> TRIM(CAST({v} AS VARCHAR))", f"leading or trailing spaces in {p['source']}"),
        ]
    elif fam == "numeric":
        out += [
            (f"TRY_CAST({v} AS DOUBLE) = 0", f"a zero {p['source']}"),
            (f"TRY_CAST({v} AS DOUBLE) < 0", f"a negative {p['source']}"),
        ]
    return out


def generate(db: Session, run: QARun, actor: str) -> list[TestCase]:
    cfg = run.comparison
    if not cfg:
        raise ConfigError("Save the validation configuration first")
    sources, target = _files(db, run)
    if not target:
        raise ConfigError("Upload the target file first")
    deselected = set()
    for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id)):
        if t.selected is False:
            deselected.add(t.id)
        db.delete(t)
    db.flush()
    b = _Pack(run)
    keys = cfg.get("keys") or []
    tkeys = [k["target"] for k in keys]
    no_key = None if keys else "No key is configured, so target and source records cannot be matched. Configure a key or composite key."
    pairs = cfg.get("columns") or []
    key_pairs = [{"target": k["target"], "source": f"{cfg['sources'][0]}.{k['source']}"} for k in keys]
    schema_spec = {
        "pairs": key_pairs
        + [
            {"target": p["target"], "source": p["source"], "uses": p.get("uses") or [p["source"]], "method": p.get("method") or "DIRECT"}
            for p in pairs
        ],
        "sources": cfg["sources"],
        "combine": cfg.get("combine"),
        "ignore_target": cfg.get("ignore_target") or [],
        "ignore_source": cfg.get("ignore_source") or [],
    }
    checks = cfg.get("checks") or DEFAULT_CHECKS

    # --- file validation
    b.add(
        "FILE",
        "POSITIVE",
        f"Target file {target.filename} is readable",
        {"type": "FILE_CHECK", "table": "actual", "aspect": "readable"},
        expected="File is read; at least 1 column",
        severity="CRITICAL",
        priority="P1",
    )
    b.add(
        "FILE",
        "NEGATIVE",
        "Target file is not empty",
        {"type": "FILE_CHECK", "table": "actual", "aspect": "not_empty"},
        expected="At least 1 record",
        severity="CRITICAL",
        priority="P1",
    )
    b.add(
        "FILE",
        "NEGATIVE",
        "Target header has no duplicate or blank column names",
        {"type": "FILE_CHECK", "table": "actual", "aspect": "header"},
        expected="Unique, non-blank column names",
        priority="P1",
    )
    b.add(
        "FILE",
        "POSITIVE",
        "Target file uses one consistent delimiter",
        {"type": "FILE_CHECK", "table": "actual", "aspect": "delimiter", "expected_delimiter": cfg.get("expected_delimiter") or ""},
        expected="Same number of fields on every row" + (" with the expected delimiter" if cfg.get("expected_delimiter") else ""),
    )
    for a in cfg["sources"]:
        b.add(
            "FILE",
            "NEGATIVE",
            f"Source file {sources[a].filename} has a valid header row",
            {"type": "FILE_CHECK", "table": "src_" + a, "aspect": "header"},
            expected="Unique, non-blank column names",
            priority="P2",
        )

    # --- schema
    b.add(
        "SCH",
        "POSITIVE",
        "Target has exactly the configured columns",
        {"type": "SCHEMA_CHECK", "aspect": "count", **schema_spec},
        expected="Equal column counts (ignored columns excluded)",
        priority="P2",
    )
    b.add(
        "SCH",
        "NEGATIVE",
        "Every configured target column is present in the target file",
        {"type": "SCHEMA_CHECK", "aspect": "missing", **schema_spec},
        expected="0 missing columns",
        severity="CRITICAL",
        priority="P1",
    )
    b.add(
        "SCH",
        "NEGATIVE",
        "Every target column has a source column or a rule",
        {"type": "SCHEMA_CHECK", "aspect": "extra", **schema_spec},
        expected="0 additional columns",
        priority="P2",
    )
    b.add(
        "SCH",
        "POSITIVE",
        "Configured target column names are present exactly",
        {"type": "SCHEMA_CHECK", "aspect": "names", **schema_spec},
        expected="All configured names found",
        priority="P2",
    )
    if checks.get("column_order"):
        b.add(
            "SCH",
            "POSITIVE",
            "Target columns are in the same order as the source columns",
            {"type": "SCHEMA_CHECK", "aspect": "order", **schema_spec},
            expected="Same relative order",
            severity="MINOR",
            priority="P3",
        )
    b.add(
        "SCH",
        "POSITIVE",
        "Paired columns have compatible data types",
        {"type": "SCHEMA_CHECK", "aspect": "types", **schema_spec, "expected_types": cfg.get("expected_types") or {}},
        expected="0 type differences",
        priority="P2",
    )

    # --- records
    if checks.get("record_count"):
        b.add(
            "REC",
            "POSITIVE",
            "Target record count equals the source record count",
            {"type": "ROW_COUNT"},
            expected="Equal counts" + (" (after the source filter)" if cfg.get("source_filter") else ""),
            severity="CRITICAL",
            priority="P1",
        )
    b.add(
        "REC",
        "NEGATIVE",
        "No source record is missing from the target",
        {"type": "RECON_MISSING", "keys": tkeys},
        expected="0 missing records",
        severity="CRITICAL",
        priority="P1",
        blocked=no_key,
    )
    b.add(
        "REC",
        "NEGATIVE",
        "Target contains no additional records",
        {"type": "RECON_EXTRA", "keys": tkeys},
        expected="0 additional records",
        severity="CRITICAL",
        priority="P1",
        blocked=no_key,
    )
    b.add(
        "REC",
        "NEGATIVE",
        "Key is unique in the target",
        {"type": "KEY_UNIQUE", "table": "actual", "columns": tkeys or ["?"]},
        expected="0 duplicate keys",
        severity="CRITICAL",
        priority="P1",
        blocked=no_key,
    )
    b.add(
        "REC",
        "NEGATIVE",
        "Key is unique in the source, so records match one-to-one",
        {"type": "KEY_UNIQUE", "table": "expected", "columns": tkeys or ["?"]},
        expected="0 duplicate keys",
        priority="P1",
        blocked=no_key,
    )
    b.add(
        "REC",
        "NEGATIVE",
        "Key columns are never empty in the target",
        {"type": "NOT_NULL", "table": "actual", "columns": tkeys or ["?"]},
        expected="0 null keys",
        severity="CRITICAL",
        priority="P1",
        blocked=no_key,
    )
    for a in cfg.get("lookup_keys") or {}:
        b.add(
            "REC",
            "NEGATIVE",
            f"Source {a} has one row per key (needed to compare its columns)",
            {"type": "KEY_UNIQUE", "table": "src_" + a, "columns": cfg["lookup_keys"][a]},
            expected="0 duplicate keys",
            priority="P2",
        )

    # --- column comparison
    single_key = tkeys[0] if len(tkeys) == 1 else None
    for p in pairs:
        v = {
            "type": "COLUMN_MATCH",
            "column": p["target"],
            "keys": tkeys,
            "compare": p.get("compare") or "AUTO",
            "tolerance": p.get("tolerance") or 0.0,
            "trim": p.get("trim", False),
            "case_insensitive": p.get("case_insensitive", False),
        }
        b.add(
            "COL",
            "POSITIVE",
            f"{p['target']} equals {rule_text(p)} for every matched record",
            v,
            expected="0 differing records",
            blocked=no_key,
            description=f"{p['target']} in the target is compared with {rule_text(p, full=True)}, record by record on the key.",
        )
        if checks.get("edge_cases") and single_key and p["target"] not in tkeys:
            a, _ = p["source"].split(".", 1)
            src_key = keys[0]["source"] if a == cfg["sources"][0] or cfg.get("combine") == "UNION" else cfg["lookup_keys"][a][0]
            views = cfg["sources"] if cfg.get("combine") == "UNION" else [a]
            for cond, desc in _edge_scopes(cfg, sources, p):
                sql = " UNION ".join(f"SELECT x.{q(src_key)} FROM {q('src_' + s)} x WHERE {cond}" for s in views)
                b.add(
                    "COL",
                    "NEGATIVE",
                    f"{p['target']} is {'carried over' if (p.get('method') or 'DIRECT') == 'DIRECT' else 'computed'} correctly "
                    f"for records with {desc}",
                    {**v, "scope": {"sql": sql, "desc": desc, "restrict": {"actual": single_key, "expected": single_key}}},
                    expected="0 differing records among those records (not evaluable if there are none)",
                    severity="MINOR",
                    priority="P3",
                )

    # --- data quality
    for c in cfg.get("not_null") or []:
        b.add(
            "DQ",
            "NEGATIVE",
            f"{c} is never empty in the target",
            {"type": "NOT_NULL", "table": "actual", "columns": [c]},
            expected="0 null values",
            priority="P2",
        )
    for c, t in (cfg.get("expected_types") or {}).items():
        b.add(
            "DQ",
            "NEGATIVE",
            f"Every {c} value is a valid {t.lower()}",
            {"type": "VALUE_PROPERTY", "table": "actual", "column": c, "property": "CASTABLE", "arg": t},
            expected=f"0 values that are not {t.lower()}",
            priority="P2",
        )
    if checks.get("duplicate_rows"):
        b.add(
            "DQ",
            "NEGATIVE",
            "Target contains no fully duplicated records",
            {"type": "DUPLICATE_ROWS", "table": "actual"},
            expected="0 duplicate records",
            severity="MINOR",
            priority="P3",
        )

    # --- user rules (exactly what the user configured)
    for r in cfg.get("rules") or []:
        what = r.get("description")
        if r["kind"] == "CONDITION":
            v = {"type": "ROW_RULE", "table": "actual", "condition": r["value"], "description": what}
            title = f"Rule {r['id']}: every record satisfies {r['value']}"
        elif r["kind"] == "UNIQUE":
            v = {"type": "KEY_UNIQUE", "table": "actual", "columns": [r["column"]]}
            title = f"Rule {r['id']}: {r['column']} is unique"
        else:
            prop = {
                "REGEX": "REGEX",
                "RANGE": "RANGE",
                "ALLOWED_VALUES": "ALLOWED_VALUES",
                "MAX_LENGTH": "MAX_LENGTH",
                "DATE_FORMAT": "DATE_FORMAT",
                "NOT_BLANK": "NOT_BLANK",
            }[r["kind"]]
            v = {
                "type": "VALUE_PROPERTY",
                "table": "actual",
                "column": r["column"],
                "property": prop,
                "arg": r.get("value"),
                "allow_null": True,
            }
            title = f"Rule {r['id']}: every {r['column']} value is {testcase_text._prop(v)}"
        b.add("RULE", "NEGATIVE", title + (f" ({what})" if what else ""), v, expected="0 violations", priority="P2")

    # --- statistics
    if checks.get("statistics"):
        for p in pairs:
            a, c = p["source"].split(".", 1)
            styp = next((x["type"] for x in sources[a].columns if x["name"] == c), "VARCHAR")
            numeric = _family(styp) == "numeric" or p.get("compare") == "NUMBER"
            b.add(
                "STAT",
                "POSITIVE",
                f"{p['target']}: counts{', sum, minimum and maximum' if numeric else ' and distinct values'} match the source",
                {"type": "AGGREGATE_MATCH", "column": p["target"], "numeric": numeric, "tolerance": p.get("tolerance") or 0.0},
                expected="Equal statistics",
                severity="MINOR",
                priority="P3",
            )

    for t in b.out:
        t.selected = t.id not in deselected
        db.add(t)
    set_state(db, run, "TEST_CASES_GENERATED", actor)
    audit(
        db,
        actor,
        "TEST_PACK_GENERATED",
        run.id,
        "QA_RUN",
        run.id,
        mode="STANDALONE",
        count=len(b.out),
        by_type={k: sum(1 for t in b.out if t.test_type == k) for k in ("POSITIVE", "NEGATIVE")},
        blocked=[t.id for t in b.out if t.state == "BLOCKED"],
    )
    return b.out


# ------------------------------------------------------------------ status and saving
def basis(db: Session, run: QARun) -> str:
    """Inputs the pack is built from: the files, the configuration and the run settings."""
    sources, target = _files(db, run)
    files = sorted((d.alias, d.role, d.fingerprint) for d in [*sources.values(), *([target] if target else [])])
    return sha256_obj({"files": files, "config": run.comparison, "settings": run.settings or {}})


def save(db: Session, run: QARun, cfg: dict, actor: str) -> dict:
    norm = normalize(db, run, cfg)
    run.comparison = norm
    set_state(db, run, "VALIDATION_CONFIGURED", actor)
    audit(
        db,
        actor,
        "VALIDATION_CONFIGURED",
        run.id,
        "QA_RUN",
        run.id,
        keys=[k["target"] for k in norm["keys"]],
        pairs=len(norm["columns"]),
        rules=len(norm["rules"]),
    )
    tcs = generate(db, run, actor)
    db.flush()
    run.test_pack_basis = basis(db, run)
    return {"config": norm, "test_cases": len(tcs), **status(db, run)}


def rebuild(db: Session, run: QARun, actor: str) -> dict:
    if not run.comparison:
        raise ConfigError("Save the validation configuration first")
    run.comparison = normalize(db, run, run.comparison)  # still fits the (possibly replaced) files?
    generate(db, run, actor)
    db.flush()
    run.test_pack_basis = basis(db, run)
    return status(db, run)


def status(db: Session, run: QARun) -> dict:
    sources, target = _files(db, run)
    tcs = list(db.scalars(select(TestCase).where(TestCase.run_id == run.id)))
    problems = []
    if run.comparison:
        try:
            normalize(db, run, run.comparison)
        except ConfigError as e:
            problems = str(e).split("; ")
    built = run.test_pack_basis is not None and bool(tcs)
    stale = built and run.test_pack_basis != basis(db, run)
    selected = [t for t in tcs if t.selected is not False]
    blockers = []
    if not sources or not target:
        blockers.append("Upload the source file(s) and the target file")
    if not run.comparison:
        blockers.append("Save the validation configuration (step 1)")
    elif problems:
        blockers.append("The configuration no longer fits the uploaded files: " + problems[0])
    elif not built:
        blockers.append("The test pack has not been built")
    elif stale:
        blockers.append("Files or configuration changed since the test pack was built: rebuild it")
    return {
        "mode": "STANDALONE",
        "configured": bool(run.comparison),
        "config_problems": problems,
        "built": built,
        "stale": stale,
        "transformation": "NOT_APPLICABLE",
        "pack_approved": built and not stale and not problems,  # standalone runs need no approval
        "approval_required": False,
        "test_cases": len(tcs),
        "by_type": {k: sum(1 for t in tcs if t.test_type == k) for k in ("POSITIVE", "NEGATIVE", "EDGE", "GENERAL")},
        "by_category": {g: sum(1 for t in tcs if t.category == g) for g in GROUPS.values()},
        "by_basis": {"STANDALONE": len(tcs)},
        "selected": len(selected),
        "selected_runnable": sum(1 for t in selected if t.state == "READY"),
        "blocked_tests": sum(1 for t in tcs if t.state == "BLOCKED"),
        "ignored_requirements": [],
        "ignored_mappings": [],
        "logic_note": None,
        "artifacts": {},
        "can_approve": False,
        "can_run": not blockers and bool(selected),
        "blockers": blockers,
    }


def after_data_change(db: Session, run: QARun, actor: str) -> None:
    """A source or the target changed: keep the configuration if it still fits and rebuild the pack, else mark it."""
    if not run.comparison or run.test_pack_basis is None:
        return
    try:
        rebuild(db, run, actor)
    except ConfigError as e:
        audit(db, actor, "VALIDATION_CONFIG_OUTDATED", run.id, "QA_RUN", run.id, problems=str(e)[:500])


def file_facts(db: Session, run: QARun) -> dict[str, dict]:
    """View name -> how its file was read, for the file checks."""
    sources, target = _files(db, run)
    out = {"src_" + a: {**(d.parse_info or {}), "file": d.filename} for a, d in sources.items()}
    if target:
        out["actual"] = {**(target.parse_info or {}), "file": target.filename}
    return out


def expected_path(ds: Dataset) -> Path:
    return Path(ds.parquet_path)
