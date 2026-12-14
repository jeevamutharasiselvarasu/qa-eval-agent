"""Standalone validation: ONE source file and ONE target file, no Jira, no requirements, no transformation logic.

It checks that the target holds the same data as the source: every target column is compared with one source column
as it is (only comparison options such as a tolerance, trimming or ignoring case). There are no column rules,
calculations, filters or combinations of several sources: for those, use a Jira-driven run with its SQL step.

The user saves a validation configuration (key, column pairs, comparison options, types, nullability, duplicate and
statistics checks, optional simple data-quality rules). From it this module

  * builds the test pack (file, schema, record, column, data-quality, rule and statistics checks, each with a
    measurable acceptance criterion), and
  * at execution time builds the EXPECTED data straight from the uploaded sources: the paired source columns,
    renamed to their target names. Nothing is calculated or derived, so this is not a transformation.

Both are then handled by the same validation engine, execution manager and report as Jira-driven runs.
Suggestions (pairs by column name, a key that is unique in both files) are only proposals: nothing is used
until the configuration is saved, and no business rule is assumed.
"""

from __future__ import annotations

import copy
import difflib
import re
from pathlib import Path

import duckdb
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import audit, run_dir, set_state, sha256_obj
from ..models import Dataset, DatasetProfile, QARun, TestCase
from . import testcase_text
from .contract import blank_is_null
from .keys import table_name
from .pymodels import best_match
from .validation import TYPES, _family, key_expr

COMPARE = ("AUTO", "NUMBER", "TEXT", "DATE")
RULE_KINDS = ("REGEX", "RANGE", "ALLOWED_VALUES", "MAX_LENGTH", "DATE_FORMAT", "NOT_BLANK", "UNIQUE")
ONE_SOURCE = (
    "Validation without Jira compares one source file with one target file. Remove the extra source file(s), or use a "
    "Jira-driven run to combine several sources."
)
NO_RULES = (
    "Validation without Jira compares each target column with one source column as it is: column rules, calculations, "
    "filters and conditions are not available. Use a Jira-driven run (SQL step) for transformed data."
)
DEFAULT_CHECKS = {"record_count": True, "column_order": True, "duplicate_rows": True, "statistics": True, "edge_cases": True}
GROUPS = {  # group code -> category shown in the UI and the report
    "FILE": "File validation",
    "SCH": "Schema validation",
    "REC": "Record comparison",
    "COL": "Column comparison",
    "DQ": "Data quality",
    "TYPE": "Data type",
    "NULL": "Null check",
    "CON": "Data contract",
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


def _single(db: Session, run: QARun) -> tuple[str, Dataset, Dataset]:
    """(alias, source, target); raises ConfigError unless exactly one source and one target are uploaded."""
    sources, target = _files(db, run)
    if not sources or not target:
        raise ConfigError("Upload the source file and the target file first")
    if len(sources) > 1:
        raise ConfigError(ONE_SOURCE)
    alias, src = next(iter(sources.items()))
    return alias, src, target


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
SAMPLE_VALUES = 1000  # distinct values per column compared when looking for the column that holds the same data


def overlap_matrix(a: Dataset, b: Dataset) -> dict[tuple[str, str], float]:
    """For every column pair (a column, b column): the share of up to 1,000 distinct values of the a column that occur in
    the b column, compared as numbers when either column is numeric (100 = 100.0), otherwise as trimmed text ignoring
    case (' Asha Rao ' = 'ASHA RAO'). One pass over each b column instead of one query per pair, so wide or large files stay fast."""
    acols, bcols = _cols(a), _cols(b)
    pa_, pb = str(a.parquet_path).replace("'", "''"), str(b.parquet_path).replace("'", "''")

    def txt(c: str) -> str:
        return f"UPPER(TRIM(CAST({q(c)} AS VARCHAR)))"

    def num(c: str) -> str:
        return f"CAST(TRY_CAST(TRIM(CAST({q(c)} AS VARCHAR)) AS DOUBLE) AS VARCHAR)"

    out: dict[tuple[str, str], float] = {}
    try:
        with duckdb.connect(":memory:") as con:
            con.execute(f"CREATE VIEW A AS SELECT * FROM read_parquet('{pa_}')")
            con.execute(f"CREATE VIEW B AS SELECT * FROM read_parquet('{pb}')")
            con.execute("CREATE TABLE s (acol VARCHAR, mode VARCHAR, v VARCHAR)")
            for c in acols:
                for mode, expr in (("t", txt(c)), ("n", num(c))):
                    con.execute(
                        f"INSERT INTO s SELECT ?, '{mode}', v FROM (SELECT DISTINCT {expr} v FROM A WHERE {q(c)} IS NOT NULL) "
                        f"WHERE v IS NOT NULL AND v <> '' LIMIT {SAMPLE_VALUES}",
                        [c],
                    )
            size = {(c, m): n for c, m, n in con.execute("SELECT acol, mode, COUNT(*) FROM s GROUP BY 1, 2").fetchall()}
            for bc in bcols:
                con.execute(f"CREATE OR REPLACE TEMP TABLE bv AS SELECT DISTINCT {txt(bc)} t, {num(bc)} n FROM B WHERE {q(bc)} IS NOT NULL")
                hits = {
                    (c, m): n
                    for c, m, n in con.execute(
                        "SELECT acol, mode, COUNT(*) FROM s WHERE (mode = 't' AND v IN (SELECT t FROM bv)) "
                        "OR (mode = 'n' AND v IN (SELECT n FROM bv WHERE n IS NOT NULL)) GROUP BY 1, 2"
                    ).fetchall()
                }
                for ac, at in acols.items():
                    fams = {_family(at), _family(bcols[bc])}
                    m = "n" if "numeric" in fams and fams <= {"numeric", "string"} else "t"
                    n = size.get((ac, m), 0)
                    out[(ac, bc)] = hits.get((ac, m), 0) / n if n else 0.0
    except duckdb.Error:
        return {}
    return out


def row_agreement(target: Dataset, src: Dataset, tkey: str, skey: str, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], float]:
    """For each (target column, source column) pair: the share of records, matched by the key (up to 50,000), whose two
    values are equal (compared like overlap_matrix; both empty counts as equal). Tells apart columns that hold the same
    set of values (two status columns) but not record by record."""
    if not pairs:
        return {}
    tcols, scols = _cols(target), _cols(src)
    pt, ps = str(target.parquet_path).replace("'", "''"), str(src.parquet_path).replace("'", "''")

    def norm(alias: str, c: str, numeric: bool) -> str:
        x = f"{alias}.{q(c)}"
        return f"TRY_CAST(TRIM(CAST({x} AS VARCHAR)) AS DOUBLE)" if numeric else f"UPPER(TRIM(CAST({x} AS VARCHAR)))"

    out: dict[tuple[str, str], float] = {}
    try:
        with duckdb.connect(":memory:") as con:
            # the two files may share column names: give each side its own prefix
            tsel = ", ".join(f"{q(c)} AS {q('t_' + c)}" for c in tcols)
            ssel = ", ".join(f"{q(c)} AS {q('s_' + c)}" for c in scols)
            con.execute(
                f"CREATE TEMP TABLE j AS SELECT * FROM (SELECT {tsel} FROM read_parquet('{pt}')) t "
                f"JOIN (SELECT {ssel} FROM read_parquet('{ps}')) s ON {norm('t', 't_' + tkey, False)} = {norm('s', 's_' + skey, False)} "
                "LIMIT 50000"
            )
            n = con.execute("SELECT COUNT(*) FROM j").fetchone()[0]
            if not n:
                return {}
            for i in range(0, len(pairs), 100):
                chunk = pairs[i : i + 100]
                exprs = []
                for tc, sc in chunk:
                    fams = {_family(tcols[tc]), _family(scols[sc])}
                    numeric = "numeric" in fams and fams <= {"numeric", "string"}
                    a, b = norm("j", "t_" + tc, numeric), norm("j", "s_" + sc, numeric)
                    exprs.append(f"SUM(CASE WHEN {a} IS NOT DISTINCT FROM {b} THEN 1 ELSE 0 END)")
                got = con.execute(f"SELECT {', '.join(exprs)} FROM j").fetchone()
                for (tc, sc), hit in zip(chunk, got, strict=True):
                    out[(tc, sc)] = (hit or 0) / n
    except duckdb.Error:
        return {}
    return out


def _no_header(d: Dataset) -> bool:
    return bool((d.parse_info or {}).get("header_auto"))


def name_suggestions(db: Session, run: QARun, d: Dataset) -> dict:
    """Names for the columns of a source without a header row, taken from the target column holding the same data
    (or, failing that, the target column at the same position when both have as many columns). Only a proposal."""
    _, target = _files(db, run)
    scols = list(_cols(d))
    out = {"dataset": d.id, "no_header": _no_header(d), "columns": [], "names": ""}
    if not target or d.role != "SOURCE":
        return out
    tcols = _cols(target)
    m = overlap_matrix(d, target)
    pairs = sorted(
        (
            (m.get((c, t), 0.0), c, t)
            for c in scols
            for t in tcols
            if _family(_cols(d)[c]) == _family(tcols[t]) or "string" in (_family(_cols(d)[c]), _family(tcols[t]))
        ),
        key=lambda x: -x[0],
    )
    got: dict[str, tuple[str, str, float]] = {}
    taken: set[str] = set()
    for r, c, t in pairs:
        if r < 0.6 or c in got or t in taken:
            continue
        got[c] = (t, f"{r:.0%} of its values are in the target column", r)
        taken.add(t)
    if len(scols) == len(tcols):
        for i, (c, t) in enumerate(zip(scols, tcols, strict=True)):
            if c not in got and t not in taken:
                got[c] = (t, f"same position (column {i + 1})", 0.0)
                taken.add(t)
    for c in scols:
        t = got.get(c)
        out["columns"].append(
            {
                "column": c,
                "suggested": t[0] if t else None,
                "why": t[1] if t else "no target column holds this data",
                "score": round(t[2], 3) if t else 0.0,
            }
        )
    out["names"] = ", ".join(x["suggested"] or x["column"] for x in out["columns"])
    return out


_SUGGESTIONS: dict[tuple[str, str], dict] = {}


def suggest(db: Session, run: QARun) -> dict:
    """The suggested configuration (cached per run and set of files, so opening the Configure page again is instant)."""
    alias, src, target = _single(db, run)
    key = (run.id, sha256_obj([src.fingerprint, target.fingerprint, src.alias, src.id, target.id, run.settings or {}]))
    if key not in _SUGGESTIONS:
        if len(_SUGGESTIONS) > 100:
            _SUGGESTIONS.clear()
        _SUGGESTIONS[key] = _suggest(db, run, alias, src, target)
    return copy.deepcopy(_SUGGESTIONS[key])


def _suggest(db: Session, run: QARun, alias: str, src: Dataset, target: Dataset) -> dict:
    tcols, scols = _cols(target), _cols(src)
    notes = []
    matrix: dict[tuple[str, str], float] | None = None

    def ov(tc: str, sc: str) -> float:  # share of the target column's values found in the source column
        nonlocal matrix
        if matrix is None:
            matrix = overlap_matrix(target, src)
        return matrix.get((tc, sc), 0.0)

    # key: a column that is unique and non-null in the source and whose values the target holds (only a proposal;
    # the target may well have duplicates: that is what the key tests check)
    keys = []
    for sk in [k[0] for k in (_profile(db, src).get("candidate_keys") or []) if len(k) == 1]:
        tc_ = next((t for t in tcols if _norm(t) == _norm(sk)), None)
        why = "same name"
        if not tc_:
            scored = sorted(((ov(t, sk), t) for t in tcols), reverse=True)
            if scored and scored[0][0] >= 0.6:
                tc_, why = scored[0][1], f"{scored[0][0]:.0%} of the target values are in the source"
        if tc_:
            keys = [{"target": tc_, "source": sk}]
            notes.append(
                f"Suggested key: target {table_name(target)}.{tc_} ↔ source {table_name(src)}.{sk} ({why}; unique and non-null in the "
                "source). Confirm it is the business key: "
                "uniqueness is only checked for columns configured as the key."
            )
            break
    if _no_header(src):
        notes.append(
            f"{alias} has no header row, so its columns are named COL_1, COL_2 ... and were paired with the target columns by their "
            "data. Check the pairs; on the Data files tab you can also give the columns their real names."
        )
    if not keys:
        notes.append("No key was suggested: no column is unique in both files. Choose the key (or composite key) yourself.")

    key_targets = {k["target"].upper() for k in keys}
    used = {k["source"].upper() for k in keys}
    found: dict[str, dict] = {}  # target column -> {source, why, confidence, alternatives}
    for tc in tcols:  # same name (ignoring case, spaces and underscores), then a very similar name
        if tc.upper() in key_targets:
            continue
        c = next((c for c in scols if _norm(c) == _norm(tc) and c.upper() not in used), None)
        why, conf = "same name", "HIGH"
        if not c:
            free = [c for c in scols if c.upper() not in used]
            close = difflib.get_close_matches(_norm(tc), [_norm(c) for c in free], n=1, cutoff=0.85)
            c = next((x for x in free if close and _norm(x) == close[0]), None)
            why, conf = "similar name", "MEDIUM"
            if not c and (hit := best_match(tc, free, cutoff=0.9)):  # CUST_NM ~ CUSTOMER_NAME (Python column-name model)
                c, why = hit[0], f"alike name ({hit[1]:.0%}, column-name model)"
        if c:
            found[tc] = {"source": c, "why": why, "confidence": conf, "alternatives": []}
            used.add(c.upper())

    # different names: a free source column of the same kind holding the same values. With a key, the records are
    # matched and the pair whose values agree record by record wins, so two columns with the same set of values (a status
    # and a type, say) are told apart; the best pairs are taken first.
    cands = []
    for tc, tt in tcols.items():
        if tc.upper() in key_targets or tc in found:
            continue
        for c, st in scols.items():
            if c.upper() in used or (_family(st) != _family(tt) and "string" not in (_family(st), _family(tt))):
                continue
            r = ov(tc, c)
            if r >= 0.6:
                cands.append((tc, c, r))
    named = [(tc, f["source"]) for tc, f in found.items() if f["confidence"] != "HIGH"]
    agree = row_agreement(target, src, keys[0]["target"], keys[0]["source"], [(tc, c) for tc, c, _ in cands] + named) if keys else {}
    score = {(tc, c): (agree.get((tc, c), r) if agree else r) for tc, c, r in cands}
    for tc, c, r in sorted(cands, key=lambda x: (-score[(x[0], x[1])], -x[2])):
        if tc in found or c.upper() in used:
            continue
        s_ = score[(tc, c)]
        why = f"{r:.0%} of its values are in the source"
        if agree:
            why += f"; {agree.get((tc, c), 0):.0%} of the records match by the key"
        rivals = [c2 for t2, c2, _ in cands if t2 == tc and c2 != c and abs(score[(tc, c2)] - s_) <= 0.02]
        conf = "HIGH" if s_ >= 0.9 and (agree or r >= 0.95) else "MEDIUM" if s_ >= 0.75 else "LOW"
        if rivals:
            conf = "LOW"
        found[tc] = {"source": c, "why": why, "confidence": conf, "alternatives": rivals}
        used.add(c.upper())
    for tc, c in named:  # a similar name whose values also agree record by record is a sure pair
        if agree.get((tc, c), 0) >= 0.9:
            found[tc]["confidence"] = "HIGH"
    if _no_header(src) and len(scols) == len(tcols):
        # a source without a header row and as many columns as the target: what is left is paired by position
        snames = list(scols)
        for i, (tc, tt) in enumerate(tcols.items()):
            c = snames[i]
            if tc.upper() in key_targets or tc in found or c.upper() in used:
                continue
            if _family(scols[c]) == _family(tt) or "string" in (_family(scols[c]), _family(tt)):
                found[tc] = {
                    "source": c,
                    "why": f"same position (column {i + 1}; the source has no header row)",
                    "confidence": "LOW",
                    "alternatives": [],
                }
                used.add(c.upper())
    columns, unpaired = [], []
    for tc, tt in tcols.items():
        if tc.upper() in key_targets:
            continue
        if tc not in found:
            unpaired.append(tc)
            continue
        f = found[tc]
        c = f["source"]
        fams = {_family(scols[c]), _family(tt)}
        compare = "NUMBER" if "numeric" in fams else "DATE" if "temporal" in fams else "TEXT"
        col = {
            "target": tc,
            "source": f"{alias}.{c}",
            "compare": compare,
            "tolerance": 0.0,
            "trim": False,
            "case_insensitive": False,
            "suggested_by": f["why"],
            "confidence": f["confidence"],
        }
        if f["alternatives"]:
            col["alternatives"] = [f"{alias}.{x}" for x in f["alternatives"]]
        columns.append(col)
    check = [c for c in columns if c["confidence"] == "LOW"]
    if check:
        notes.append(
            f"{len(check)} pair(s) need a check ({', '.join(c['target'] for c in check)}): they were found by position or another "
            "source column fits equally well. They are marked on the list below."
        )
    if unpaired:
        notes.append(f"No source column found for: {', '.join(unpaired)}. Pair them yourself or mark them as ignored.")
    return {
        "sources": [alias],
        "keys": keys,
        "columns": columns,
        "ignore_target": [],
        "ignore_source": [],
        "expected_types": {},
        "not_null": [],
        "checks": dict(DEFAULT_CHECKS),
        "expected_delimiter": "",
        "rules": [],
        "notes": notes,
    }


def reusable(db: Session, run: QARun) -> dict | None:
    """The most recent saved configuration of another standalone run in the same project whose files have the same layout
    (the same target columns and the same source columns), adapted to this run's files; None when there is none.
    Only offered: it is used when the user takes it and saves it."""
    try:
        alias, src, target = _single(db, run)
    except ConfigError:
        return None
    layout = ({c.upper() for c in _cols(target)}, {c.upper() for c in _cols(src)})
    others = db.scalars(
        select(QARun)
        .where(QARun.mode == "STANDALONE", QARun.project == run.project, QARun.id != run.id, QARun.comparison.is_not(None))
        .order_by(QARun.updated_at.desc())
        .limit(50)
    )
    for o in others:
        sources, tgt = _files(db, o)
        if len(sources) != 1 or not tgt:
            continue
        ((oalias, osrc),) = sources.items()
        if ({c.upper() for c in _cols(tgt)}, {c.upper() for c in _cols(osrc)}) != layout:
            continue
        cfg = copy.deepcopy(o.comparison)
        cfg["sources"] = [alias]
        for c in cfg.get("columns") or []:
            if str(c.get("source", "")).startswith(f"{oalias}."):
                c["source"] = f"{alias}." + c["source"].split(".", 1)[1]
        try:
            norm = normalize(db, run, cfg)
        except ConfigError:
            continue
        return {"run_id": o.id, "name": o.name, "saved_at": o.updated_at.isoformat() if o.updated_at else None, "config": norm}
    return None


# ------------------------------------------------------------------ validation of a configuration
def normalize(db: Session, run: QARun, cfg: dict) -> dict:
    """Check the configuration against the uploaded files; return it normalised or raise ConfigError with every problem."""
    alias, src, target = _single(db, run)
    errs: list[str] = []
    tcols, scols = _cols(target), {alias: _cols(src)}
    known = {alias, *[a for a in cfg.get("sources") or [] if a]}  # a replaced source file may have another name
    if len(known - {alias}) > 1:
        errs.append(ONE_SOURCE)
    if str(cfg.get("combine") or "SINGLE").upper() != "SINGLE" or cfg.get("lookup_keys"):
        errs.append(ONE_SOURCE)
    if str(cfg.get("source_filter") or "").strip():
        errs.append(NO_RULES)
    srcs = [alias]

    def tcol(name, what):
        c = _ci(tcols, name or "")
        if not c:
            errs.append(f"{what}: target column '{name}' not found in the target file")
        return c

    def scol(name, what):
        c = _ci(scols[alias], name or "")
        if not c:
            errs.append(f"{what}: column '{name}' not found in the source file")
        return c

    keys = []
    for k in cfg.get("keys") or []:
        t, sc = tcol(k.get("target"), "Key"), scol(k.get("source"), "Key")
        if t and sc:
            keys.append({"target": t, "source": sc})
    if len({k["target"].upper() for k in keys}) != len(keys):
        errs.append("A target column is used twice in the key")

    columns, seen = [], {k["target"].upper() for k in keys}
    for p in cfg.get("columns") or []:
        if str(p.get("method") or "DIRECT").upper() != "DIRECT" or p.get("expression") or p.get("python") or p.get("visual"):
            errs.append(f"{p.get('target')}: {NO_RULES}")
            continue
        t = tcol(p.get("target"), "Column pair")
        ref = str(p.get("source") or "")
        if "." in ref and ref.split(".", 1)[0] in known and not _ci(scols[alias], ref):
            ref = ref.split(".", 1)[1]
        if not ref:
            errs.append(f"Column pair for {p.get('target')}: choose a source column")
            continue
        c = scol(ref, f"Column pair for {p.get('target')}")
        if not t or not c:
            continue
        key_src = next((k["source"] for k in keys if k["target"].upper() == t.upper()), None)
        if key_src is not None and key_src.upper() == c.upper():
            continue  # the same pair as the key: the key already compares these two columns
        if key_src is not None:
            errs.append(f"{t} is a key column paired with {key_src}, but its column pair uses {c}: use one source column for it")
            continue
        if t.upper() in seen:
            errs.append(f"Target column {t} is paired more than once")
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
                "source": f"{alias}.{c}",
                "compare": cmp_,
                "tolerance": tol,
                "trim": bool(p.get("trim")),
                "case_insensitive": bool(p.get("case_insensitive")),
            }
        )

    ignore_target = [c for c in (tcol(x, "Ignored target column") for x in cfg.get("ignore_target") or []) if c]
    ignore_source = []
    for ref in cfg.get("ignore_source") or []:
        ref = str(ref)
        c = ref.split(".", 1)[1] if "." in ref and ref.split(".", 1)[0] in known and not _ci(scols[alias], ref) else ref
        got = scol(c, "Ignored source column")
        if got:
            ignore_source.append(f"{alias}.{got}")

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

    rules = []
    for i, r in enumerate(cfg.get("rules") or [], 1):
        kind = str(r.get("kind") or "").upper()
        rid = str(r.get("id") or f"R{i}")[:16]
        if kind == "CONDITION":
            errs.append(f"Rule {rid}: {NO_RULES}")
            continue
        if kind not in RULE_KINDS:
            errs.append(f"Rule {rid}: kind must be one of {', '.join(RULE_KINDS)}")
            continue
        value = r.get("value")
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
        "keys": keys,
        "columns": columns,
        "ignore_target": ignore_target,
        "ignore_source": ignore_source,
        "expected_types": expected_types,
        "not_null": not_null,
        "checks": checks,
        "expected_delimiter": delim,
        "rules": rules,
    }


# ------------------------------------------------------------------ schema analysis (shown before and after saving)
def schema_analysis(db: Session, run: QARun, cfg: dict | None = None) -> dict:
    sources, target = _files(db, run)
    if not target:
        return {"target": None, "sources": [], "rows": [], "summary": {}}
    cfg = cfg or run.comparison or {}
    tcols = _cols(target)
    src = next(iter(sources.values()), None)
    scols = _cols(src) if src else {}
    pairs = {}
    for p in cfg.get("columns") or []:
        ref = str(p.get("source") or "")
        if p.get("target") and ref:
            pairs[p["target"].upper()] = {**p, "column": ref.split(".", 1)[-1]}
    for k in cfg.get("keys") or []:
        if k.get("target") and k.get("source"):
            pairs[k["target"].upper()] = {"target": k["target"], "column": k["source"], "key": True}
    ign_t = {c.upper() for c in cfg.get("ignore_target") or []}
    rows = []
    for i, (tc, tt) in enumerate(tcols.items(), 1):
        p = pairs.get(tc.upper())
        sc = _ci(scols, p["column"]) if p else None
        if p:
            stype = scols.get(sc) if sc else None
            status = (
                "NO_SOURCE"
                if not sc
                else "TYPE_DIFFERS"
                if _family(stype) != _family(tt)
                else "MATCHED"
                if sc.upper() == tc.upper()
                else "RENAMED"
            )
            rows.append(
                {
                    "position": i,
                    "target": tc,
                    "target_type": tt,
                    "source": sc or p["column"],
                    "source_type": stype,
                    "key": bool(p.get("key")),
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
    summary = {s_: sum(1 for r in rows if r["status"] == s_) for s_ in ("MATCHED", "RENAMED", "TYPE_DIFFERS", "NO_SOURCE", "IGNORED")}
    return {
        "target": {"alias": "target", "file": target.filename, "rows": target.row_count, "columns": len(tcols), "info": target.parse_info},
        "sources": [
            {"alias": a, "file": d.filename, "rows": d.row_count, "columns": len(d.columns), "info": d.parse_info}
            for a, d in sources.items()
        ],
        "rows": rows,
        "summary": summary,
        "one_source_problem": ONE_SOURCE if len(sources) > 1 else None,
    }


# ------------------------------------------------------------------ the expected data (paired source columns, renamed)
def expected_sql(cfg: dict) -> str:
    """The expected data: the key and paired source columns as they are, renamed to their target names."""
    alias = cfg["sources"][0]
    sel = [f"{q(k['source'])} AS {q(k['target'])}" for k in cfg.get("keys") or []]
    sel += [f"{q(p['source'].split('.', 1)[1])} AS {q(p['target'])}" for p in cfg.get("columns") or []]
    return f"SELECT {', '.join(sel) or '*'} FROM {q('src_' + alias)}"


def _materialize(sources: dict[str, Dataset], cfg: dict, out: Path) -> tuple[int, list[dict]]:
    lit_path = lambda p: "'" + str(p).replace("'", "''") + "'"  # noqa: E731
    alias = cfg["sources"][0]
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET threads = 2")
        con.execute(f"CREATE VIEW {q('src_' + alias)} AS SELECT * FROM read_parquet({lit_path(sources[alias].parquet_path)})")
        con.execute(f"COPY ({expected_sql(cfg)}) TO {lit_path(out)} (FORMAT PARQUET)")
        n = con.execute(f"SELECT COUNT(*) FROM read_parquet({lit_path(out)})").fetchone()[0]
        cols = [{"name": r[0], "type": r[1]} for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({lit_path(out)})").fetchall()]
    except duckdb.Error as e:
        raise ConfigError(f"The source columns could not be read: {str(e).splitlines()[0]}") from e
    finally:
        con.close()
    return n, cols


def build_expected(db: Session, run: QARun, execution_id: str, actor: str) -> Dataset:
    """Materialise the expected data for one execution: the paired source columns, named as the target."""
    cfg = run.comparison
    if not cfg:
        raise ConfigError("Save the validation configuration first")
    cfg = normalize(db, run, cfg)  # one source, direct pairs only
    sources, _ = _files(db, run)
    out = run_dir(run.id, "expected", execution_id) / "expected_from_sources.parquet"
    n, cols = _materialize(sources, cfg, out)
    from ..core.common import sha256_file

    ds = Dataset(
        run_id=run.id,
        role="ACTUAL_EXPECTED",
        track="ACTUAL",
        alias="expected",
        label="Expected data: the paired source columns, named as the target",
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
def rule_text(p: dict) -> str:
    """The source column a target column is compared with (as it is)."""
    return p["source"].split(".", 1)[1]


class _Pack:
    def __init__(self, run: QARun, ids=None):
        self.run, self.out, self.n, self.ids = run, [], {}, ids
        self.covered: set[tuple] = set()  # what earlier tests already check (key unique, never null, declared type)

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
        category: str | None = None,
    ):
        from .contract import semantics

        gives, redundant_if = semantics(v)
        if not v.get("scope") and redundant_if and redundant_if <= self.covered:
            return None  # the same check already exists
        if not v.get("scope"):
            self.covered |= gives
        self.n[group] = self.n.get(group, 0) + 1
        tc = TestCase(
            id=self.ids.id_for(group, v) if self.ids else f"TC-{group}-{self.n[group]:02d}",
            run_id=self.run.id,
            track="ACTUAL",
            category=category or GROUPS[group],
            test_type=test_type,
            basis="STANDALONE",
            title=testcase_text.phrase(title, v),
            description=description or testcase_text.phrase(title, v),
            scenario=testcase_text.scenario(v, category or GROUPS[group]),
            preconditions=testcase_text.preconditions("STANDALONE", v),
            steps=testcase_text.tidy_steps(testcase_text.steps(v, "STANDALONE")),
            expected_result=testcase_text.expected_text(expected, v),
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
    p = {**p, "source": c}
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
    cfg = normalize(db, run, cfg)
    from .test_ids import IdAllocator

    deselected = set()
    old = list(db.scalars(select(TestCase).where(TestCase.run_id == run.id)))
    ids = IdAllocator(run, old)
    for t in old:
        if t.selected is False:
            deselected.add(t.id)
        db.delete(t)
    db.flush()
    b = _Pack(run, ids)
    keys = cfg.get("keys") or []
    tkeys = [k["target"] for k in keys]
    no_key = None if keys else "No key is configured, so target and source records cannot be matched. Configure a key or composite key."
    pairs = cfg.get("columns") or []
    key_pairs = [{"target": k["target"], "source": f"{cfg['sources'][0]}.{k['source']}"} for k in keys]
    schema_spec = {
        "pairs": key_pairs + [{"target": p["target"], "source": p["source"]} for p in pairs],
        "sources": cfg["sources"],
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
        "Every target column has a source column",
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
            expected="Equal counts",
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
        f"Key {' + '.join(tkeys)} is unique in the target ({table_name(target)})" if tkeys else "Key is unique in the target",
        {"type": "KEY_UNIQUE", "table": "actual", "columns": tkeys or ["?"]},
        expected="0 duplicate keys",
        severity="CRITICAL",
        priority="P1",
        blocked=no_key,
    )
    b.add(
        "REC",
        "NEGATIVE",
        (
            f"Key {' + '.join(k['source'] for k in keys)} is unique in the source ({table_name(next(iter(sources.values()), None))}), "
            "so records match one-to-one"
            if keys
            else "Key is unique in the source, so records match one-to-one"
        ),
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
    # --- the target data contract, when there is one (verification against the agreed structure)
    if run.target_contract:
        from .contract import test_specs

        for t in test_specs(run.target_contract, run.settings):
            b.add(
                "CON",
                t["test_type"],
                t["title"],
                t["validation"],
                expected=t["expected"],
                severity=t["severity"],
                priority=t["priority"],
                category=t["category"],
            )
        b.covered |= {("TYPE", c["name"].upper()) for c in run.target_contract["columns"]}  # declared types replace inferred ones
    # --- data type and null values of every compared column (verification)
    for p in pairs:
        b.add(
            "TYPE",
            "POSITIVE",
            f"Every {p['target']} value has the data type of the source column {rule_text(p)}",
            {"type": "COLUMN_TYPE", "column": p["target"]},
            expected="0 invalid values",
        )
    for p in pairs:
        b.add(
            "NULL",
            "NEGATIVE",
            f"{p['target']} has as many null{' or blank' if blank_is_null(run.settings, p['target']) else ''} values "
            f"as the source column {rule_text(p)}",
            {"type": "NULL_COUNT", "column": p["target"]} | ({} if blank_is_null(run.settings, p["target"]) else {"include_blank": False}),
            expected="Same null count as the source (0 when the source has none)",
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
            f"{p['target']} equals the source column {rule_text(p)} for every matched record",
            v,
            expected="0 differing records",
            blocked=no_key,
            description=f"{p['target']} in the target is compared with the source column {rule_text(p)} as it is, record by record.",
        )
        if checks.get("edge_cases") and tkeys and p["target"] not in tkeys:
            # one key column: its values name the records; a composite key: all its columns together (key_expr)
            kx = f"x.{q(keys[0]['source'])}" if single_key else key_expr([k["source"] for k in keys], "x")
            rk = single_key or tkeys
            for cond, desc in _edge_scopes(cfg, sources, p):
                sql = f"SELECT {kx} FROM {q('src_' + cfg['sources'][0])} x WHERE {cond}"
                b.add(
                    "COL",
                    "NEGATIVE",
                    f"{p['target']} is carried over correctly for records with {desc}",
                    {**v, "scope": {"sql": sql, "desc": desc, "restrict": {"actual": rk, "expected": rk}}},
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
        if r["kind"] == "UNIQUE":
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

    ids.save()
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
    extra = {"contract": run.target_contract} if run.target_contract else {}  # absent: the same basis as before contracts existed
    return sha256_obj({"files": files, "config": run.comparison, "settings": run.settings or {}, **extra})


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
        blockers.append("Upload the source file and the target file")
    elif len(sources) > 1:
        blockers.append(ONE_SOURCE)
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
