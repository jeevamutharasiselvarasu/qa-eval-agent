"""Re-test after a fix: compare an execution with the previous one (fixed / still failing / new failures), and run
the failed tests again together with the tests related to them (same column, same acceptance criterion, same
defect)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import audit
from ..models import Defect, Execution, QARun, TestCase, TestResult

FINISHED = ("COMPLETED", "PARTIAL_SUCCESS", "FAILED")
BAD = ("FAIL", "ERROR")


def finished(db: Session, run: QARun) -> list[Execution]:
    return list(
        db.scalars(
            select(Execution).where(Execution.run_id == run.id, Execution.status.in_(FINISHED)).order_by(Execution.created_at.desc())
        )
    )


def compare(db: Session, run: QARun, head_id: str | None = None, base_id: str | None = None) -> dict:
    exs = finished(db, run)
    head = next((e for e in exs if e.id == head_id), None) if head_id else (exs[0] if exs else None)
    if head is None:
        return {"head": None, "base": None}
    older = [e for e in exs if e.created_at < head.created_at]
    base = next((e for e in exs if e.id == base_id), None) if base_id else (older[0] if older else None)
    if base is None:
        return {"head": head.id, "base": None}

    def res(e):
        return {r.test_case_id: r for r in db.scalars(select(TestResult).where(TestResult.execution_id == e.id))}

    h, b = res(head), res(base)
    titles = {t.id: t.title for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id))}
    groups = {"fixed": [], "still_failing": [], "new_failures": [], "still_passing": [], "not_run_again": [], "newly_run": []}
    for tid in sorted(set(h) | set(b)):
        before, after = (b[tid].status if tid in b else None), (h[tid].status if tid in h else None)
        item = {
            "test_case": tid,
            "title": titles.get(tid, ""),
            "before": before,
            "after": after,
            "message": h[tid].message if tid in h else "",
        }
        if after is None:
            groups["not_run_again"].append(item)
        elif before is None:
            groups["newly_run" if after not in BAD else "new_failures"].append(item)
        elif before in BAD and after == "PASS":
            groups["fixed"].append(item)
        elif before in BAD and after in BAD:
            groups["still_failing"].append(item)
        elif before not in BAD and after in BAD:
            groups["new_failures"].append(item)
        else:
            groups["still_passing"].append(item)
    fb, fh = base.input_fingerprints or {}, head.input_fingerprints or {}
    changed = sorted(k for k in set(fb) | set(fh) if fb.get(k) != fh.get(k))
    return {
        "head": head.id,
        "base": base.id,
        "head_at": head.created_at.isoformat() if head.created_at else None,
        "base_at": base.created_at.isoformat() if base.created_at else None,
        "inputs_changed": changed,
        "same_sql": base.transformation_version_id == head.transformation_version_id,
        "counts": {k: len(v) for k, v in groups.items()},
        **groups,
    }


def related(db: Session, run: QARun, failed: set[str]) -> set[str]:
    """The failed tests plus the tests on the same column, the same acceptance criterion or in the same defect."""
    tcs = {t.id: t for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id)) if t.status != "REJECTED"}
    cols = {str((tcs[t].validation or {}).get("column") or "").upper() for t in failed if t in tcs} - {""}
    acs = {a for t in failed if t in tcs for a in tcs[t].ac_ids or []}
    out = set(failed)
    for t in tcs.values():
        if str((t.validation or {}).get("column") or "").upper() in cols or set(t.ac_ids or []) & acs:
            out.add(t.id)
    for d in db.scalars(select(Defect).where(Defect.run_id == run.id)):
        if set(d.test_case_ids or []) & failed:
            out |= set(d.test_case_ids or [])
    return {t for t in out if t in tcs}


def retest(db: Session, run: QARun, actor: str) -> dict:
    """Select the failed tests of the latest execution and their related tests, and run them (always a new run)."""
    from . import testpack

    exs = finished(db, run)
    if not exs:
        raise ValueError("Run the tests first")
    failed = {r.test_case_id for r in db.scalars(select(TestResult).where(TestResult.execution_id == exs[0].id)) if r.status in BAD}
    if not failed:
        raise ValueError("Nothing to re-test: no test failed in the latest run")
    if (run.mode or "JIRA") != "STANDALONE" and testpack.status(db, run).get("stale"):
        testpack.build(db, run, actor)  # new files: rebuild (test IDs stay the same, so the comparison holds)
    chosen = related(db, run, failed)
    for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id)):
        t.selected = t.id in chosen
    db.flush()
    audit(db, actor, "RETEST_STARTED", run.id, "QA_RUN", run.id, failed=len(failed), selected=len(chosen), previous=exs[0].id)
    execs = testpack.start_validation(db, run, actor, force=True)
    return {"failed": sorted(failed), "selected": sorted(chosen), "executions": [e.id for e in execs], "previous": exs[0].id}
