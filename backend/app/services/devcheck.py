"""Dev code check: the developer's output for the golden pack, compared with the expected output.

One round = one output of the developer's code for the current golden pack. The output is either uploaded (the
developer ran their pipeline on the pack in their own environment, any technology) or produced here by running
their SQL / dbt code on the pack (devcode.py). Every test case of the run is then evaluated on
(pack sources, expected output, developer output) by the same validation engine as a normal run, and the whole
output is compared row by row. Failures are tagged with the planted record they come from and, when the code is
available, with the file and line that produces the column.

A failure is not a defect until a person decides (triage): a developer defect, an error in the reference (the
agent misread the requirement), or an unclear requirement (raised as an open question on the Requirements step).
Only developer defects become defect drafts; later rounds verify them (fixed / reopened).
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..core.common import audit, mask_records, run_dir
from ..models import Defect, DevCheck, DevCode, DevTriage, QARun, Requirement, RequirementGap, TestCase, utcnow
from . import coverage as cov
from . import golden
from .approvals import approval_state, current_version
from .synthetic import _q

TRIAGE = {
    "DEV_DEFECT": "Developer defect",
    "REFERENCE_ERROR": "Reference error (the agent misread the requirement)",
    "REQUIREMENT_UNCLEAR": "Requirement unclear",
}
FAILED = ("FAIL", "ERROR")
REFERENCE_FAILS = "REFERENCE_FAILS"  # the expected output fails the test too: the requirement leaves the case open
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
)


class DevCheckError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _lit(p) -> str:
    return "'" + str(p).replace("'", "''") + "'"


def checks(db: Session, run: QARun) -> list[DevCheck]:
    return list(db.scalars(select(DevCheck).where(DevCheck.run_id == run.id).order_by(DevCheck.round.desc())))


def current_pack(db: Session, run: QARun):
    pack = golden.latest(db, run)
    if not pack:
        raise DevCheckError("Generate the golden test pack first")
    if pack.basis != golden.basis(db, run):
        raise DevCheckError(
            "The golden pack is out of date (the requirements, SQL, data or tests changed since it was generated): generate it again"
        )
    return pack


# ------------------------------------------------------------------ output alignment and row comparison
def align(dev: Path, expected: Path, out: Path) -> dict:
    """The developer's output with its column names written like the expected ones (only the letter case may
    differ). Returns {rows, columns, renamed, missing, extra}."""
    with duckdb.connect(":memory:") as c:
        c.execute(f"CREATE VIEW d AS SELECT * FROM read_parquet({_lit(dev)})")
        c.execute(f"CREATE VIEW e AS SELECT * FROM read_parquet({_lit(expected)})")
        dcols = [r[0] for r in c.execute("DESCRIBE d").fetchall()]
        ecols = [r[0] for r in c.execute("DESCRIBE e").fetchall()]
        emap = {x.upper(): x for x in ecols}
        sel, renamed = [], []
        for x in dcols:
            name = emap.get(x.upper(), x)
            if name != x:
                renamed.append(f"{x} → {name}")
            sel.append(f"{_q(x)} AS {_q(name)}")
        c.execute(f"COPY (SELECT {', '.join(sel)} FROM d) TO {_lit(out)} (FORMAT PARQUET)")
        n = c.execute("SELECT COUNT(*) FROM d").fetchone()[0]
    dup = {x.upper() for x in dcols}
    return {
        "rows": n,
        "columns": dcols,
        "renamed": renamed,
        "missing": [x for x in ecols if x.upper() not in dup],
        "extra": [x for x in dcols if x.upper() not in emap],
    }


def _same(e: str, d: str, etype: str) -> str:
    """SQL: the expected value e and the developer's value d are the same (d read as the expected type)."""
    base = etype.split("(")[0].upper()
    if base in NUMERIC:
        return (
            f"(({e} IS NULL AND {d} IS NULL) OR (ABS(CAST({e} AS DOUBLE) - TRY_CAST({d} AS DOUBLE))"
            f" <= 1e-9 * GREATEST(1, ABS(CAST({e} AS DOUBLE)))))"
        )
    if base == "VARCHAR":
        return f"(CAST({d} AS VARCHAR) IS NOT DISTINCT FROM {e})"
    return f"(TRY_CAST({d} AS {etype}) IS NOT DISTINCT FROM {e} AND ({d} IS NULL) = ({e} IS NULL))"


def row_diff(expected: Path, dev: Path, keys: list[str], tags: dict[str, list[str]], samples: int = 5) -> dict:
    """Whole-output comparison: missing / extra records (on the key), and per column the records whose values
    differ, with a few examples tagged with the planted record they come from."""
    with duckdb.connect(":memory:") as c:
        c.execute(f"CREATE VIEW e AS SELECT * FROM read_parquet({_lit(expected)})")
        c.execute(f"CREATE VIEW d AS SELECT * FROM read_parquet({_lit(dev)})")
        etypes = {r[0]: r[1] for r in c.execute("DESCRIBE e").fetchall()}
        dnames = {r[0].upper(): r[0] for r in c.execute("DESCRIBE d").fetchall()}
        ne = c.execute("SELECT COUNT(*) FROM e").fetchone()[0]
        nd = c.execute("SELECT COUNT(*) FROM d").fetchone()[0]
        out = {"expected_rows": ne, "dev_rows": nd, "keys": [], "columns": {}, "missing": 0, "extra": 0, "matched": 0}
        keys = [k for k in (next((x for x in etypes if x.upper() == k.upper()), None) for k in keys) if k and k.upper() in dnames]
        common = [x for x in etypes if x.upper() in dnames and x not in keys]
        if not keys:  # no key: whole records compared as text
            cols = [x for x in etypes if x.upper() in dnames]
            if not cols:
                return out
            ce = ", ".join(f"CAST({_q(x)} AS VARCHAR)" for x in cols)
            cd = ", ".join(f"CAST({_q(dnames[x.upper()])} AS VARCHAR)" for x in cols)
            out["missing"] = c.execute(f"SELECT COUNT(*) FROM (SELECT {ce} FROM e EXCEPT ALL SELECT {cd} FROM d)").fetchone()[0]
            out["extra"] = c.execute(f"SELECT COUNT(*) FROM (SELECT {cd} FROM d EXCEPT ALL SELECT {ce} FROM e)").fetchone()[0]
            out["matched"] = ne - out["missing"]
            out["note"] = "No business key is known: whole records were compared"
            return out
        out["keys"] = keys
        sep, null = " ‖ ", "∅"

        def kexpr(cols: list[str]) -> str:
            return f" || '{sep}' || ".join(f"COALESCE(CAST({_q(k)} AS VARCHAR), '{null}')" for k in cols)

        ke, kd = kexpr(keys), kexpr([dnames[k.upper()] for k in keys])
        # records with the same key are paired in the order of their values, so identical ones always pair up
        oe = ", ".join(f"CAST({_q(x)} AS VARCHAR) NULLS FIRST" for x in common) or "1"
        od = ", ".join(f"CAST({_q(dnames[x.upper()])} AS VARCHAR) NULLS FIRST" for x in common) or "1"
        c.execute(f"CREATE TEMP TABLE ee AS SELECT *, {ke} AS __k, ROW_NUMBER() OVER (PARTITION BY {ke} ORDER BY {oe}) AS __n FROM e")
        c.execute(f"CREATE TEMP TABLE dd AS SELECT *, {kd} AS __k, ROW_NUMBER() OVER (PARTITION BY {kd} ORDER BY {od}) AS __n FROM d")
        join = "FROM ee JOIN dd ON ee.__k = dd.__k AND ee.__n = dd.__n"
        out["matched"] = c.execute(f"SELECT COUNT(*) {join}").fetchone()[0]
        out["missing"] = ne - out["matched"]
        out["extra"] = nd - out["matched"]

        def keyval(k: str) -> str:
            return k.replace(sep, " | ").replace(null, "null")

        def tag(k: str) -> list[str]:
            return tags.get(k.split(sep)[0], [])

        for side, other, label in (("ee", "dd", "missing_samples"), ("dd", "ee", "extra_samples")):
            rows = c.execute(
                f"SELECT __k FROM {side} WHERE NOT EXISTS (SELECT 1 FROM {other} o WHERE o.__k = {side}.__k AND o.__n = {side}.__n)"
                f" ORDER BY __k LIMIT {samples * 2}"
            ).fetchall()
            out[label] = [{"key": keyval(r[0]), "planted": tag(r[0])} for r in rows]
        for x in common:
            dx = dnames[x.upper()]
            same = _same(f"ee.{_q(x)}", f"dd.{_q(dx)}", etypes[x])
            n = c.execute(f"SELECT COUNT(*) {join} WHERE NOT {same}").fetchone()[0]
            if not n:
                continue
            ex = c.execute(
                f"SELECT ee.__k, CAST(ee.{_q(x)} AS VARCHAR), CAST(dd.{_q(dx)} AS VARCHAR) {join}"
                f" WHERE NOT {same} ORDER BY ee.__k LIMIT {samples}"
            ).fetchall()
            out["columns"][x] = {
                "records": n,
                "examples": [{"key": keyval(k), "expected": a, "dev": b, "planted": tag(k)} for k, a, b in ex],
            }
        return out


def planted_tags(records: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in records or []:
        k = r.get("key")
        if k not in (None, ""):
            out.setdefault(str(k), []).append(f"{r.get('kind')}: {r.get('case')}")
    return out


# ------------------------------------------------------------------ evaluation
def _requirements(db: Session, run: QARun, tc: TestCase) -> list[str]:
    ids = tc.requirement_ids or []
    if not ids:
        return []
    reqs = {r.id: r for r in db.scalars(select(Requirement).where(Requirement.run_id == run.id))}
    return [f"{i}: {reqs[i].description}" for i in ids if i in reqs]


def _evaluate_all(db: Session, run: QARun, tcs: list[TestCase], unit: dict, per_test: dict, file_checks: str = "RUN") -> dict[str, dict]:
    """file_checks: RUN (the output is a file), SKIP (a table: no file to check) or PASS (the expected output)."""
    from .execution import _evaluate

    open_gaps = {
        g.id
        for g in db.scalars(
            select(RequirementGap).where(
                RequirementGap.run_id == run.id, RequirementGap.status.in_(["OPEN", "BLOCKED", "ACCEPTED_LIMITATION"])
            )
        )
    }
    out: dict[str, dict] = {}
    todo = []
    for tc in tcs:
        c = per_test.get(tc.id) or {}
        if c and not c.get("covered", True):
            out[tc.id] = {"status": "NOT_COVERED", "message": f"Not in the golden pack: {c.get('why') or 'no record has this situation'}"}
        elif tc.state == "BLOCKED":
            out[tc.id] = {"status": "BLOCKED", "message": tc.blocked_reason or "Blocked"}
        elif (tc.validation or {}).get("type") == "FILE_CHECK" and file_checks != "RUN":
            out[tc.id] = {
                "status": "SKIPPED" if file_checks == "SKIP" else "PASS",
                "message": "The output is a table, not a file: there is no file to check" if file_checks == "SKIP" else "",
            }
        else:
            todo.append(tc)
    with ThreadPoolExecutor(max_workers=max(1, get_settings().validation_workers)) as pool:
        futs = {tc.id: pool.submit(_evaluate, {"id": tc.id, "validation": tc.validation}, unit, open_gaps, 20) for tc in todo}
        for tid, f in futs.items():
            out[tid] = f.result()
    return out


def _clean(v, n: int = 600) -> str:
    return "" if v is None else str(v)[:n]


def run_check(
    db: Session,
    run: QARun,
    dev_output: Path,
    output: dict,
    actor: str,
    method: str = "OUTPUT",
    code: DevCode | None = None,
    code_meta: dict | None = None,
    locator=None,
) -> DevCheck:
    """Compare one output of the developer's code with the expected output of the current golden pack."""
    pack = current_pack(db, run)
    p = golden.paths(pack)
    n = (db.scalar(select(func.max(DevCheck.round)).where(DevCheck.run_id == run.id)) or 0) + 1
    v = None if (run.mode or "JIRA") == "STANDALONE" else current_version(db, run.id)
    approved = None if v is None else approval_state(db, run.id).get("TRANSFORMATION", {}).get("status") == "APPROVED"
    chk = DevCheck(
        run_id=run.id,
        round=n,
        pack_id=pack.id,
        pack_version=pack.version,
        method=method,
        code_id=code.id if code else None,
        code=code_meta or {},
        output=output,
        reference={"sql_version": v.version if v else None, "sql_hash": v.content_hash if v else None, "approved": approved},
        created_by=actor,
        results=[],
        summary={},
        diff={},
    )
    db.add(chk)
    db.flush()
    t0 = time.perf_counter()
    d = run_dir(run.id, "devcheck", chk.id)
    aligned = d / "output.parquet"
    shape = align(dev_output, p["expected"], aligned)
    chk.output = {**output, **shape}
    text_file = bool((output.get("parse_info") or {}).get("delimiter"))
    expected = p["expected_csv"] if text_file and p["expected_csv"].exists() else p["expected"]
    chk.output = {**chk.output, "blank_equals_null": text_file}
    files = {**p["files"], "actual": {**(output.get("parse_info") or {}), "file": output.get("file") or "output"}}
    unit = {"expected": expected, "actual": aligned, "sources": p["sources"], "expected_id": None, "files": files}
    tcs = golden.active_tests(db, run)
    per_test = pack.summary.get("per_test") or {}
    is_file = output.get("from") == "UPLOAD"
    outs = _evaluate_all(db, run, tcs, unit, per_test, "RUN" if is_file else "SKIP")
    # the same tests on the expected output itself: a test the expected output fails too is not the developer's to fix
    base = _evaluate_all(db, run, tcs, {**unit, "actual": expected}, per_test, "PASS")
    mask = pack.origin != "GENERATED" and (run.settings or {}).get("mask_sensitive_in_reports", True)
    from .reports import _business_key

    tags = planted_tags(pack.records)
    diff = row_diff(expected, aligned, _business_key(db, run), tags)
    if mask:
        for col, info in diff["columns"].items():
            info["examples"] = [{**e, **mask_records([{col: e["expected"]}])[0]} for e in info["examples"]]
    results = []
    for tc in tcs:
        o = outs[tc.id]
        v_ = tc.validation or {}
        col = v_.get("column")
        rows = (o.get("ev_rows") or [])[:5]
        r = {
            "test_case": tc.id,
            "title": tc.title,
            "vv": cov.of(tc),
            "category": tc.category,
            "type": v_.get("type"),
            "column": col,
            "severity": tc.severity,
            "status": REFERENCE_FAILS if base[tc.id]["status"] in FAILED else o["status"],
            "dev_status": o["status"],
            "reference_message": _clean(base[tc.id].get("message"), 600) if base[tc.id]["status"] in FAILED else "",
            "expected": _clean(o.get("expected")),
            "actual": _clean(o.get("actual")),
            "message": _clean(o.get("message"), 1500),
            "situation": (per_test.get(tc.id) or {}).get("situation", ""),
            "records_in_pack": (per_test.get(tc.id) or {}).get("records"),
            "samples": mask_records(rows) if mask else rows,
            "scenario": tc.scenario or "",
            "expected_result": tc.expected_result or "",
            "requirements": _requirements(db, run, tc),
        }
        if r["status"] in FAILED or r["status"] == REFERENCE_FAILS:
            if col and col in diff["columns"]:
                r["planted"] = sorted({t for e in diff["columns"][col]["examples"] for t in e.get("planted", [])})[:6]
            if locator is not None:
                try:
                    r["code"] = locator(col, v_)
                except Exception as e:  # noqa: BLE001 - locating is a help, never a failure of the check
                    r["code"] = {"note": f"The code location could not be found: {e}"}
        results.append(r)
    results += _output_differences(results, diff, locator)
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    chk.results = results
    chk.diff = diff
    chk.summary = {
        "total": len(results),
        **{k: counts.get(k, 0) for k in ("PASS", "FAIL", "ERROR", "BLOCKED", "SKIPPED", "NOT_COVERED", REFERENCE_FAILS)},
        "verdict": "FAIL" if counts.get("FAIL") or counts.get("ERROR") else "PASS",
        "duration_ms": int((time.perf_counter() - t0) * 1000),
    }
    verify_defects(db, run, chk, actor)
    audit(
        db,
        actor,
        "DEV_CHECK_RUN",
        run.id,
        "DEV_CHECK",
        chk.id,
        round=chk.round,
        method=method,
        pack_version=pack.version,
        commit=(code_meta or {}).get("commit"),
        passed=counts.get("PASS", 0),
        failed=counts.get("FAIL", 0) + counts.get("ERROR", 0),
    )
    return chk


RECORD_TESTS = {"RECON_MISSING", "RECON_EXTRA", "ROW_COUNT", "KEY_COVERAGE"}


def _output_differences(results: list[dict], diff: dict, locator) -> list[dict]:
    """Differences in the whole output that no test case reported: still failures (a column the requirements build
    but no test looks at, records that are missing or extra while every record test passed)."""
    failed_cols = {str(r.get("column") or "").upper() for r in results if r["status"] in FAILED}
    record_failed = any(r["status"] in FAILED and r.get("type") in RECORD_TESTS for r in results)
    out = []

    def item(tid: str, title: str, col: str | None, expected: str, actual: str, message: str, planted: list[str]) -> dict:
        r = {
            "test_case": tid[:32],
            "title": title,
            "vv": "VALIDATION",
            "category": "OUTPUT_COMPARISON",
            "type": "OUTPUT_COMPARISON",
            "column": col,
            "severity": "MAJOR",
            "status": "FAIL",
            "dev_status": "FAIL",
            "reference_message": "",
            "expected": expected,
            "actual": actual,
            "message": message,
            "situation": "whole output",
            "records_in_pack": diff.get("expected_rows"),
            "samples": [],
            "scenario": "",
            "expected_result": "Every record of the developer's output equals the expected output.",
            "requirements": [],
            "planted": planted,
            "added_by": "output comparison",
        }
        if locator is not None:
            try:
                r["code"] = locator(col, {"type": "COLUMN_MATCH" if col else "RECON_MISSING"})
            except Exception as e:  # noqa: BLE001
                r["code"] = {"note": f"The code location could not be found: {e}"}
        return r

    for col, info in (diff.get("columns") or {}).items():
        if col.upper() in failed_cols:
            continue
        ex = info.get("examples") or []
        out.append(
            item(
                f"OUT-{col}",
                f"Validate that {col} equals the expected output for every record.",
                col,
                f"{diff.get('matched')} matching values",
                f"{info['records']} record(s) differ",
                f"{info['records']} record(s) differ in {col} and no test case covers it: "
                + "; ".join(f"{e['key']}: expected {e['expected']!r}, developer {e['dev']!r}" for e in ex[:3]),
                sorted({t for e in ex for t in e.get("planted") or []})[:6],
            )
        )
    if (diff.get("missing") or diff.get("extra")) and not record_failed:
        ms, es = diff.get("missing_samples") or [], diff.get("extra_samples") or []
        out.append(
            item(
                "OUT-RECORDS",
                "Validate that the developer's output has exactly the expected records.",
                None,
                f"{diff.get('expected_rows')} records",
                f"{diff.get('missing')} missing, {diff.get('extra')} extra",
                "Missing: " + (", ".join(x["key"] for x in ms) or "–") + ". Extra: " + (", ".join(x["key"] for x in es) or "–"),
                sorted({t for x in ms + es for t in x.get("planted") or []})[:6],
            )
        )
    return out


def failed_check(db: Session, run: QARun, actor: str, method: str, error: str, code: DevCode | None, code_meta: dict) -> DevCheck:
    """A round whose code could not run on the pack: kept so the history shows it."""
    pack = current_pack(db, run)
    n = (db.scalar(select(func.max(DevCheck.round)).where(DevCheck.run_id == run.id)) or 0) + 1
    chk = DevCheck(
        run_id=run.id,
        round=n,
        pack_id=pack.id,
        pack_version=pack.version,
        method=method,
        code_id=code.id if code else None,
        code=code_meta,
        output={},
        reference={},
        status="FAILED",
        error=error[:4000],
        summary={"verdict": "ERROR"},
        results=[],
        diff={},
        created_by=actor,
    )
    db.add(chk)
    db.flush()
    audit(db, actor, "DEV_CHECK_FAILED", run.id, "DEV_CHECK", chk.id, round=n, error=error[:300])
    return chk


# ------------------------------------------------------------------ rounds
def compare(prev: DevCheck | None, cur: DevCheck) -> dict | None:
    """What changed since the previous completed round: fixed, still failing, newly failing."""
    if prev is None or prev.status != "COMPLETED" or cur.status != "COMPLETED":
        return None
    a = {r["test_case"]: r["status"] for r in prev.results}
    b = {r["test_case"]: r["status"] for r in cur.results}
    fixed = sorted(t for t, s in b.items() if s == "PASS" and a.get(t) in FAILED)
    still = sorted(t for t, s in b.items() if s in FAILED and a.get(t) in FAILED)
    new = sorted(t for t, s in b.items() if s in FAILED and a.get(t) not in FAILED)
    return {"previous": prev.id, "previous_round": prev.round, "fixed": fixed, "still_failing": still, "new_failures": new}


# ------------------------------------------------------------------ triage
def triage_map(db: Session, run: QARun) -> dict[str, DevTriage]:
    return {t.test_case_id: t for t in db.scalars(select(DevTriage).where(DevTriage.run_id == run.id))}


def decide(db: Session, run: QARun, test_case_id: str, decision: str, note: str, actor: str) -> DevTriage:
    if decision not in TRIAGE and decision != "CLEAR":
        raise DevCheckError(f"Choose one of: {', '.join(TRIAGE)}", 400)
    latest = next((c for c in checks(db, run) if c.status == "COMPLETED"), None)
    if not latest:
        raise DevCheckError("Run the dev code check first")
    res = next((r for r in latest.results if r["test_case"] == test_case_id), None)
    if not res:
        raise DevCheckError(f"{test_case_id} is not in the latest round", 404)
    t = db.get(DevTriage, {"run_id": run.id, "test_case_id": test_case_id})
    if decision == "CLEAR":
        if t:
            db.delete(t)
            audit(db, actor, "DEV_TRIAGE_CLEARED", run.id, "TEST_CASE", test_case_id)
        return None
    if res["status"] not in (*FAILED, REFERENCE_FAILS):
        raise DevCheckError(f"{test_case_id} did not fail in round {latest.round}: there is nothing to decide", 409)
    if t is None:
        t = DevTriage(run_id=run.id, test_case_id=test_case_id, decision=decision, check_id=latest.id, decided_by=actor, history=[])
        db.add(t)
    t.decision, t.note, t.check_id, t.decided_by, t.decided_at = decision, (note or "").strip()[:4000], latest.id, actor, utcnow()
    t.history = [*(t.history or []), {"at": utcnow().isoformat(), "by": actor, "decision": decision, "round": latest.round, "note": t.note}]
    if decision == "REQUIREMENT_UNCLEAR" and (run.mode or "JIRA") == "JIRA" and not t.gap_id:
        t.gap_id = _raise_question(db, run, res, t.note, actor)
    audit(db, actor, "DEV_TRIAGE", run.id, "TEST_CASE", test_case_id, decision=decision, round=latest.round, gap=t.gap_id)
    db.flush()
    return t


def _raise_question(db: Session, run: QARun, res: dict, note: str, actor: str) -> str:
    """An open question on the Requirements step for a requirement the dev code and the reference read differently."""
    gid = f"GAP-DEV-{res['test_case']}"[:32]
    g = db.get(RequirementGap, {"id": gid, "run_id": run.id})
    desc = f"The developer's code and the reference read this differently: {res['title']}"
    ev = f"Dev code check: expected {res['expected'] or '-'}, developer output {res['actual'] or '-'}"
    if g is None:
        g = RequirementGap(
            id=gid,
            run_id=run.id,
            description=desc[:2000],
            detail=(note or "Clarify the requirement, then rebuild the SQL and the golden pack if it changes.")[:4000],
            gap_type="AMBIGUOUS",
            affected={"columns": [res["column"]] if res.get("column") else [], "requirements": [], "topic": "DEV_CODE_CHECK"},
            evidence=ev,
            provenance="DEV_CODE_CHECK",
            status="OPEN",
            updated_by=actor,
        )
        db.add(g)
    else:
        g.status, g.evidence, g.updated_by = "OPEN", ev, actor
    return gid


# ------------------------------------------------------------------ defects
def _group(r: dict) -> str:
    loc = (r.get("code") or {}).get("locations") or []
    where = f"{loc[0]['file']}:{loc[0]['line']}" if loc else ""
    subject = str(r.get("column") or "RECORDS").upper()
    return f"DEV|{subject}|{where}"[:200]


def _defect_text(run: QARun, chk: DevCheck, items: list[dict], code: DevCode | None) -> tuple[str, str, str]:
    r0 = items[0]
    subject = r0.get("column") or "Records"
    loc = ((r0.get("code") or {}).get("locations") or [None])[0]
    title = f"{subject}: {r0['title']}" if not loc else f"{subject}: differs from the requirement ({loc['file']} line {loc['line']})"
    sev = min((i.get("severity") or "MAJOR" for i in items), key=lambda s: {"CRITICAL": 0, "MAJOR": 1, "MINOR": 2}.get(s, 9))
    origin = chk.code.get("origin") or {}
    where = f"Jira {run.jira_key}" if run.jira_key else "standalone validation"
    lines = [
        f"Found by the S2T QA Agent dev code check ({where}, run {run.id}, round {chk.round}, golden pack v{chk.pack_version}).",
    ]
    if origin.get("repo"):
        lines.append(f"Code: {origin.get('repo')} @ {origin.get('commit') or origin.get('ref')}")
    lines += ["", "Requirement:"]
    reqs = [x for i in items for x in i.get("requirements") or []]
    lines += [f"- {x}" for x in dict.fromkeys(reqs)] or ["- (see the test cases below)"]
    lines += ["", "Failed tests:"]
    for i in items:
        lines.append(f"- {i['test_case']} {i['title']}")
        lines.append(f"  expected: {i['expected'] or '-'} | developer output: {i['actual'] or '-'}")
        if i.get("planted"):
            lines.append(f"  test records: {'; '.join(i['planted'][:3])}")
    if loc:
        lines += ["", "Where in the code:"]
        for lc in (r0.get("code") or {}).get("locations")[:3]:
            lines.append(f"- {lc['file']} line {lc['line']}: {lc.get('text', '').strip()[:300]}")
        if (r0.get("code") or {}).get("reference"):
            lines.append(f"- the reference computes it as: {r0['code']['reference'][:300]}")
    lines += [
        "",
        "Steps to reproduce:",
        f"- Download golden pack v{chk.pack_version} from run {run.id} (Dev code check tab)",
        "- Run the code on the files in sources/ and compare the output with expected/ for the records above",
    ]
    return title[:300], "\n".join(lines), sev


def draft_defects(db: Session, run: QARun, actor: str) -> dict:
    """A defect draft for the failures a person marked as developer defects in the latest round."""
    chk = next((c for c in checks(db, run) if c.status == "COMPLETED"), None)
    if not chk:
        raise DevCheckError("Run the dev code check first")
    tri = triage_map(db, run)
    items = [r for r in chk.results if r["status"] in FAILED and getattr(tri.get(r["test_case"]), "decision", None) == "DEV_DEFECT"]
    if not items:
        raise DevCheckError("Mark at least one failure of the latest round as a developer defect first")
    code = db.get(DevCode, chk.code_id) if chk.code_id else None
    groups: dict[str, list[dict]] = {}
    for r in items:
        groups.setdefault(_group(r), []).append(r)
    existing = {d.group_key: d for d in db.scalars(select(Defect).where(Defect.run_id == run.id, Defect.source == "DEV_CHECK"))}
    created = updated = 0
    for key, its in groups.items():
        title, desc, sev = _defect_text(run, chk, its, code)
        d = existing.get(key)
        event = {"at": utcnow().isoformat(), "by": actor, "event": "Drafted from the dev code check", "execution": chk.id}
        if d is None:
            d = Defect(
                run_id=run.id,
                group_key=key,
                execution_id=chk.id,
                source="DEV_CHECK",
                test_case_ids=[i["test_case"] for i in its],
                title=title,
                description=desc,
                severity=sev,
                likely_cause=((its[0].get("code") or {}).get("locations") or [{}])[0].get("text", "")[:500],
                history=[event],
                created_by=actor,
            )
            db.add(d)
            created += 1
            continue
        d.test_case_ids = sorted({*(d.test_case_ids or []), *(i["test_case"] for i in its)})
        d.execution_id = chk.id
        if d.status == "FIXED":
            d.status = "REOPENED"
        if not d.edited and d.status in ("DRAFT", "REOPENED"):
            d.title, d.description, d.severity = title, desc, sev
        d.history = [*(d.history or []), {**event, "event": "Updated from the dev code check"}]
        d.updated_at = utcnow()
        updated += 1
    db.flush()
    audit(db, actor, "DEV_DEFECTS_DRAFTED", run.id, "DEV_CHECK", chk.id, created=created, updated=updated)
    return {"created": created, "updated": updated}


def verify_defects(db: Session, run: QARun, chk: DevCheck, actor: str) -> None:
    """Open dev-check defects whose tests all pass in this round are fixed; fixed ones that fail again reopen."""
    status = {r["test_case"]: r["status"] for r in chk.results}
    for d in db.scalars(select(Defect).where(Defect.run_id == run.id, Defect.source == "DEV_CHECK")):
        ran = [status.get(t) for t in d.test_case_ids or []]
        if not ran or any(s is None for s in ran):
            continue
        ev = {"at": utcnow().isoformat(), "by": actor, "execution": chk.id}
        if d.status in ("DRAFT", "POSTED", "REOPENED") and all(s == "PASS" for s in ran):
            d.status, d.execution_id = "FIXED", chk.id
            d.history = [*(d.history or []), {**ev, "event": f"Verified fixed in round {chk.round}: all {len(ran)} test(s) pass"}]
        elif d.status == "FIXED" and any(s in FAILED for s in ran):
            d.status, d.execution_id = "REOPENED", chk.id
            d.history = [*(d.history or []), {**ev, "event": f"Fails again in round {chk.round}: reopened"}]


# ------------------------------------------------------------------ views
def view(db: Session, run: QARun, chk: DevCheck) -> dict:
    tri = triage_map(db, run)
    prev = db.scalars(
        select(DevCheck)
        .where(DevCheck.run_id == run.id, DevCheck.round < chk.round, DevCheck.status == "COMPLETED")
        .order_by(DevCheck.round.desc())
    ).first()
    out = {c.name: getattr(chk, c.name) for c in chk.__table__.columns}
    out["results"] = [
        {
            **r,
            "triage": {
                "decision": t.decision,
                "label": TRIAGE[t.decision],
                "note": t.note,
                "by": t.decided_by,
                "at": t.decided_at,
                "round": next((h.get("round") for h in reversed(t.history or [])), None),
                "gap_id": t.gap_id,
            }
            if (t := tri.get(r["test_case"]))
            else None,
        }
        for r in chk.results
    ]
    out["compare"] = compare(prev, chk)
    return out


def summary(db: Session, run: QARun) -> dict:
    """The dev code check part of the run report (None when it was never run)."""
    cs = checks(db, run)
    done = [c for c in cs if c.status == "COMPLETED"]
    if not cs:
        return None
    c = done[0] if done else cs[0]
    tri = triage_map(db, run)
    failed = [r for r in c.results if r["status"] in FAILED]
    decided = {k: sum(1 for r in failed if getattr(tri.get(r["test_case"]), "decision", None) == k) for k in TRIAGE}
    pack = golden.latest(db, run)
    sql_now = current_version(db, run.id) if (run.mode or "JIRA") == "JIRA" else None
    first_code = db.scalars(select(DevCode).where(DevCode.run_id == run.id).order_by(DevCode.created_at)).first()
    changed_after = bool(sql_now and first_code and sql_now.created_at and _aware(sql_now.created_at) > _aware(first_code.created_at))
    return {
        "round": c.round,
        "id": c.id,
        "status": c.status,
        "error": c.error,
        "method": c.method,
        "when": c.created_at,
        "by": c.created_by,
        "code": c.code.get("origin") if c.code else None,
        "output": {k: c.output.get(k) for k in ("file", "rows", "from")} if c.output else {},
        "pack_version": c.pack_version,
        "pack_coverage": (pack.summary.get("coverage") if pack else None),
        "summary": c.summary,
        "rows": {k: (c.diff or {}).get(k) for k in ("expected_rows", "dev_rows", "matched", "missing", "extra")},
        "columns_differing": sorted((c.diff or {}).get("columns", {})),
        "triage": {**decided, "undecided": len(failed) - sum(decided.values())},
        "reference": c.reference,
        "reference_changed_after_code": changed_after,
        "rounds": len(cs),
        "failures": [
            {
                "test_case": r["test_case"],
                "title": r["title"],
                "expected": r["expected"],
                "actual": r["actual"],
                "decision": TRIAGE.get(getattr(tri.get(r["test_case"]), "decision", None), "Not decided yet"),
                "where": "; ".join(f"{x['file']}:{x['line']}" for x in ((r.get("code") or {}).get("locations") or [])[:2]),
            }
            for r in failed
        ],
    }


def _aware(d):
    from datetime import UTC

    return d if d.tzinfo else d.replace(tzinfo=UTC)
