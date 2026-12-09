"""Verification / Validation classes of test cases, and the coverage percentages shown in the app and the report.

Verification asks "is the target file built right?": its structure. File checks (readable, not empty, header,
delimiter), row count, schema (column count, missing and unexpected columns, exact column names, order, data types),
the data type of every column's values, null checks per column, key uniqueness and not-null keys, duplicate rows.

Validation asks "is the data right?": target values compared with the expected / source values, missing and
additional records, business rules (filters, joins, CASE, rounding, defaults), edge cases, statistics and the
user's value rules. A test that looks only at the records of one edge case is always Validation.

Coverage (computed from the test pack and, when there is one, the latest finished execution):
  * requirement coverage (Jira runs): acceptance criteria and requirements with at least one test case, and with at
    least one PASS/FAIL result;
  * execution coverage: test cases that produced a PASS or FAIL result, out of all test cases in the pack;
  * edge-case coverage: edge-case tests whose situation exists in the uploaded data (PASS/FAIL), out of all
    edge-case tests (the rest are "not in this data", blocked or not run).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Execution, QARun, Requirement, TestCase, TestResult

VERIFICATION, VALIDATION = "VERIFICATION", "VALIDATION"
ORDER = (VALIDATION, VERIFICATION)  # validation first: it carries more weight
DEFAULT_WEIGHTS = {VALIDATION: 70, VERIFICATION: 30}
LABEL = {VERIFICATION: "Verification", VALIDATION: "Validation"}
STRUCTURE_CHECKS = {
    "FILE_CHECK",
    "SCHEMA_CHECK",
    "SCHEMA_MATCH",
    "SCHEMA_EXPECTED",
    "CONTRACT_SCHEMA",
    "ROW_COUNT",
    "KEY_UNIQUE",
    "NOT_NULL",
    "NULL_COUNT",
    "COLUMN_TYPE",
    "DUPLICATE_ROWS",
}
STRUCTURE_PROPERTIES = {"CASTABLE", "NOT_NULL"}
EVALUATED = ("PASS", "FAIL")
FINISHED = ("COMPLETED", "PARTIAL_SUCCESS", "FAILED")
STATUSES = ("PASS", "FAIL", "SKIPPED", "BLOCKED", "ERROR", "NOT_EXECUTED", "NOT_RUN")


def vv_class(validation: dict | None) -> str:
    v = validation or {}
    if v.get("scope"):
        return VALIDATION
    if v.get("contract"):  # checked against the agreed target structure
        return VERIFICATION
    t = v.get("type")
    if t in STRUCTURE_CHECKS:
        return VERIFICATION
    if t == "VALUE_PROPERTY" and v.get("property") in STRUCTURE_PROPERTIES:
        return VERIFICATION
    return VALIDATION


def of(tc: TestCase) -> str:
    return vv_class(tc.validation)


def pct(n: int, d: int) -> float | None:
    return round(100.0 * n / d, 1) if d else None


def latest_execution(db: Session, run_id: str) -> Execution | None:
    return db.scalars(
        select(Execution).where(Execution.run_id == run_id, Execution.status.in_(FINISHED)).order_by(Execution.created_at.desc())
    ).first()


def compute(db: Session, run: QARun, execution_id: str | None = None) -> dict:
    tcs = [t for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id)) if t.status != "REJECTED" and t.state != "EXCLUDED"]
    ex = db.get(Execution, execution_id) if execution_id else latest_execution(db, run.id)
    if ex is not None and ex.run_id != run.id:
        ex = None
    res = {r.test_case_id: r.status for r in db.scalars(select(TestResult).where(TestResult.execution_id == ex.id))} if ex else {}

    def status(t: TestCase) -> str:
        if t.id in res:
            return res[t.id]
        return "BLOCKED" if t.state == "BLOCKED" else "NOT_RUN"

    # test cases the uploaded data does not cover (no record in their situation) are left out of every result
    # percentage: they could not be evaluated, so they count neither for nor against the data
    data = data_coverage(db, run)
    not_cov = {i["test_case"] for i in data["not_covered"]} | {t.id for t in tcs if status(t) == "SKIPPED"}

    # --- verification / validation split
    classes = {}
    for cls in ORDER:
        group = [t for t in tcs if of(t) == cls]
        counts = {
            s: sum(1 for t in group if status(t) == s) for s in ("PASS", "FAIL", "SKIPPED", "BLOCKED", "ERROR", "NOT_EXECUTED", "NOT_RUN")
        }
        evaluated = counts["PASS"] + counts["FAIL"]
        n_nc = sum(1 for t in group if t.id in not_cov)
        classes[cls] = {
            "label": LABEL[cls],
            "test_cases": len(group),
            "not_covered": n_nc,
            "in_scope": len(group) - n_nc,
            "selected": sum(1 for t in group if t.selected is not False),
            "by_type": {k: sum(1 for t in group if t.test_type == k) for k in ("POSITIVE", "NEGATIVE", "EDGE", "GENERAL")},
            "results": counts,
            "evaluated": evaluated,
            "pass_rate": pct(counts["PASS"], evaluated),
            "executed_pct": pct(evaluated, len(group) - n_nc),
        }

    # --- execution coverage
    evaluated = sum(1 for t in tcs if status(t) in EVALUATED)
    in_scope = len(tcs) - len(not_cov)
    execution = {
        "test_cases": len(tcs),
        "not_covered": len(not_cov),
        "in_scope": in_scope,
        "selected": sum(1 for t in tcs if t.selected is not False),
        "evaluated": evaluated,
        "not_evaluated": {
            s.lower(): sum(1 for t in tcs if status(t) == s) for s in ("SKIPPED", "BLOCKED", "ERROR", "NOT_EXECUTED", "NOT_RUN")
        },
        "pct": pct(evaluated, in_scope) if ex else None,
    }

    # --- edge-case coverage
    edge = [t for t in tcs if (t.validation or {}).get("scope")]
    edge_eval = [t for t in edge if status(t) in EVALUATED]
    edge_cov = {
        "edge_case_tests": len(edge),
        "in_data": len(edge_eval),
        "not_in_data": sum(1 for t in edge if status(t) == "SKIPPED"),
        "blocked": sum(1 for t in edge if status(t) == "BLOCKED"),
        "not_run": sum(1 for t in edge if status(t) in ("NOT_RUN", "NOT_EXECUTED")),
        "pct": pct(len(edge_eval), len(edge)) if ex else None,
        "missing": [{"test_case": t.id, "edge_case": t.validation["scope"].get("desc", "")} for t in edge if status(t) == "SKIPPED"],
    }

    # --- requirement / acceptance-criteria coverage (Jira runs only)
    requirements = None
    if (run.mode or "JIRA") == "JIRA":
        reqs = list(db.scalars(select(Requirement).where(Requirement.run_id == run.id)))
        acs = [r for r in reqs if r.kind == "ACCEPTANCE_CRITERION" and r.status != "REJECTED"]
        others = [r for r in reqs if r.kind != "ACCEPTANCE_CRITERION" and r.status == "ACCEPTED"]

        def tests_for_ac(ac: Requirement) -> list[TestCase]:
            return [t for t in tcs if ac.ac_id and ac.ac_id in (t.ac_ids or [])]

        def tests_for_req(r: Requirement) -> list[TestCase]:
            return [t for t in tcs if r.id in (t.requirement_ids or [])]

        def item(ref: str, text: str, tests: list[TestCase]) -> dict:
            st = [status(t) for t in tests]
            ev = [s for s in st if s in EVALUATED]
            return {
                "ref": ref,
                "text": text,
                "test_cases": len(tests),
                "tested": bool(tests),
                "executed": bool(ev),
                "result": None if not ev else ("FAIL" if "FAIL" in ev else "PASS"),
            }

        ac_items = [item(a.ac_id or a.id, a.description, tests_for_ac(a)) for a in acs]
        req_items = [item(r.id, r.description, tests_for_req(r)) for r in others]
        requirements = {
            "acceptance_criteria": {
                "total": len(ac_items),
                "tested": sum(1 for i in ac_items if i["tested"]),
                "executed": sum(1 for i in ac_items if i["executed"]),
                "passed": sum(1 for i in ac_items if i["result"] == "PASS"),
                "tested_pct": pct(sum(1 for i in ac_items if i["tested"]), len(ac_items)),
                "executed_pct": pct(sum(1 for i in ac_items if i["executed"]), len(ac_items)) if ex else None,
                "items": ac_items,
            },
            "requirements": {
                "total": len(req_items),
                "tested": sum(1 for i in req_items if i["tested"]),
                "executed": sum(1 for i in req_items if i["executed"]),
                "tested_pct": pct(sum(1 for i in req_items if i["tested"]), len(req_items)),
                "executed_pct": pct(sum(1 for i in req_items if i["executed"]), len(req_items)) if ex else None,
                "untested": [{"ref": i["ref"], "text": i["text"]} for i in req_items if not i["tested"]],
            },
        }
    return {
        "mode": run.mode or "JIRA",
        "execution_id": ex.id if ex else None,
        "classes": classes,
        "weighted": weighted_score(classes, weights(run)),
        "data": data,
        "execution": execution,
        "edge_cases": edge_cov,
        "requirements": requirements,
    }


def weights(run: QARun) -> dict[str, int]:
    w = run.vv_weights or {}
    v = w.get(VALIDATION)
    return {VALIDATION: int(v), VERIFICATION: 100 - int(v)} if isinstance(v, (int, float)) else dict(DEFAULT_WEIGHTS)


def weighted_score(classes: dict, w: dict[str, int]) -> dict:
    """Weighted quality score: each class's pass rate (passed / passed + failed) times its weight.

    A class without any pass/fail result yet is left out and the other class carries the whole score, which is
    stated in `note`, so a missing class never counts as 0% or 100%."""
    parts = {k: classes[k]["pass_rate"] for k in ORDER if classes.get(k) and classes[k]["pass_rate"] is not None}
    total_w = sum(w[k] for k in parts)
    score = round(sum(parts[k] * w[k] for k in parts) / total_w, 1) if parts and total_w else None
    missing = [LABEL[k] for k in ORDER if k not in parts]
    return {
        "score": score,
        "weights": {k: w[k] for k in ORDER},
        "contributions": {k: round(parts[k] * w[k] / total_w, 1) for k in parts} if total_w else {},
        "formula": " + ".join(f"{w[k]}% × {LABEL[k].lower()} pass rate" for k in ORDER),
        "note": (
            f"No pass/fail result for {', '.join(missing).lower()} yet; the score uses the other class only." if parts and missing else None
        ),
    }


# ------------------------------------------------------------------ coverage by the uploaded data (no run needed)
COVERED, NOT_COVERED = "COVERED", "NOT_COVERED"


def source_views(db: Session, run: QARun) -> dict[str, str]:
    """alias -> parquet path of the uploaded sources the edge-case queries read (as src_<alias>)."""
    from ..models import Dataset

    ds = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "SOURCE")).all()
    if (run.mode or "JIRA") == "JIRA":
        ds = [d for d in ds if d.feeds_target]
    return {d.alias: d.parquet_path for d in ds}


def scope_counts(views: dict[str, str], scopes: dict[str, str]) -> dict[str, int | str]:
    """Run each edge-case query (test id -> SQL over src_<alias>) on the given sources: number of matching records,
    or an error message when the query cannot run on them."""
    import duckdb

    out: dict[str, int | str] = {}
    with duckdb.connect(":memory:") as c:
        for a, p in views.items():
            c.execute(f"CREATE VIEW \"src_{a}\" AS SELECT * FROM read_parquet('{str(p).replace(chr(39), chr(39) * 2)}')")
        for tid, sql in scopes.items():
            try:
                out[tid] = c.execute(f"SELECT COUNT(*) FROM ({sql}) AS s(k) WHERE k IS NOT NULL").fetchone()[0]
            except duckdb.Error as e:
                out[tid] = str(e).split("\n")[0][:200]
    return out


def data_coverage(db: Session, run: QARun) -> dict:
    """Which data-validation test cases the uploaded data covers.

    A validation test with an edge-case scope is covered when the uploaded sources contain at least one record in that
    situation; a validation test on the whole target is covered when the target has records. Verification tests check
    the files themselves, so they are covered once the files are uploaded. Overall coverage counts every test case."""
    from ..models import Dataset

    tcs = sorted(
        (t for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id)) if t.status != "REJECTED" and t.state != "EXCLUDED"),
        key=lambda t: t.id,
    )
    target = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
    views = source_views(db, run)
    scoped = {t.id: t.validation["scope"]["sql"] for t in tcs if of(t) == VALIDATION and (t.validation or {}).get("scope")}
    counts = scope_counts(views, scoped) if views and scoped else {}
    items = []
    for t in tcs:
        if of(t) != VALIDATION:
            continue
        scope = (t.validation or {}).get("scope")
        if scope:
            n = counts.get(t.id, 0)
            ok = isinstance(n, int) and n > 0
            why = "" if ok else (n if isinstance(n, str) else "no record in the uploaded data has this situation")
            records, situation = (n if isinstance(n, int) else None), scope.get("desc", "")
        else:
            ok = bool(target and target.row_count)
            records, situation, why = (target.row_count if target else 0), "whole target", "" if ok else "the target has no records"
        items.append(
            {
                "test_case": t.id,
                "title": t.title,
                "test_type": t.test_type,
                "situation": situation,
                "records": records,
                "status": COVERED if ok else NOT_COVERED,
                "why": why,
                "blocked": t.state == "BLOCKED",
            }
        )
    n_ver = sum(1 for t in tcs if of(t) == VERIFICATION)
    covered = [i for i in items if i["status"] == COVERED]
    return {
        "test_cases": len(tcs),
        "verification": n_ver,
        "validation": len(items),
        "covered": covered,
        "not_covered": [i for i in items if i["status"] == NOT_COVERED],
        "validation_pct": pct(len(covered), len(items)),
        "overall_pct": pct(n_ver + len(covered), len(tcs)),
    }
