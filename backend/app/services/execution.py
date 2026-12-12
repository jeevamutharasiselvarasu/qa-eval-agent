"""ExecutionManager: approval-gated, idempotent, checkpointed execution of the selected test cases on the uploaded data.
Both tracks call the same transformation engine (studio.run_version) and the same ValidationEngine."""

from __future__ import annotations

import csv
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..core.common import audit, mask_records, record_error, run_dir, set_state, sha256_obj
from ..db import session_scope
from ..models import Dataset, Evidence, Execution, FailureAnalysis, LLMCall, QARun, RequirementGap, TestCase, TestResult, utcnow
from .approvals import approval_state, current_version
from .llm import get_llm, timed
from .studio import actual_inputs, run_version
from .validation import CheckError, ValidationContext, evaluate_guards, run_check

TERMINAL = ("PASS", "FAIL", "BLOCKED", "SKIPPED")
_threads: dict[str, threading.Thread] = {}


class ExecutionError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def selected_ids(db: Session, run: QARun, track: str) -> list[str]:
    return sorted(
        t.id for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id, TestCase.track == track)) if t.selected is not False
    )


def idempotency_key(db: Session, run: QARun, track: str) -> str:
    if run.mode == "STANDALONE":
        from . import standalone

        tests = [[t.id, t.validation, t.state] for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id).order_by(TestCase.id))]
        return sha256_obj(
            {"mode": "STANDALONE", "basis": standalone.basis(db, run), "tests": tests, "selected": selected_ids(db, run, track)}
        )
    st = approval_state(db, run.id)
    v = current_version(db, run.id)
    fps = sorted(
        (d.alias, d.role, d.fingerprint)
        for d in db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role.in_(["SOURCE", "TARGET"])))
    )
    parts = {
        "track": track,
        "tv": v.content_hash if v else None,
        "datasets": fps,
        "tests": st["TEST_CASES"]["current_hash"],
        "settings": st["EXECUTION_SETTINGS"]["current_hash"],
        "mappings": st["MAPPINGS"]["current_hash"],
        "reqs": st["REQUIREMENTS"]["current_hash"],
    }
    parts["selected"] = selected_ids(db, run, track)
    return sha256_obj(parts)


def start(db: Session, run: QARun, track: str, actor: str, force: bool = False) -> tuple[Execution, bool]:
    """Create (or reuse) an execution. Returns (execution, reused)."""
    if track != "ACTUAL":
        raise ExecutionError("Only the uploaded-data track exists", 400)
    if run.mode == "STANDALONE":  # no approvals; the saved configuration and an up-to-date pack are required
        from . import standalone

        st = standalone.status(db, run)
        if st["blockers"]:
            raise ExecutionError("The validation cannot run yet: " + "; ".join(st["blockers"]))
    else:  # approvals are an optional sign-off (shown in the report); a valid SQL and an up-to-date pack are required
        from . import testpack

        v = current_version(db, run.id)
        if not v:
            raise ExecutionError("There is no SQL yet: complete the requirements and it is generated automatically")
        if not (v.validation or {}).get("valid", True):
            raise ExecutionError(f"SQL v{v.version} does not validate; fix it on the SQL step first")
        ps = testpack.status(db, run)
        if not ps["built"] or ps["stale"]:
            raise ExecutionError("The test pack is not up to date with the requirements, data and SQL: rebuild it first")
    if track == "ACTUAL" and not db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first():
        raise ExecutionError("Upload the target dataset first", 400)
    chosen = selected_ids(db, run, track)
    if not chosen:
        raise ExecutionError("Select at least one test case to run", 400)
    # test cases whose situation is not in the uploaded data are not executed (see the Not covered data tab)
    from .coverage import data_coverage

    not_covered = {i["test_case"] for i in data_coverage(db, run)["not_covered"]}
    chosen = [c for c in chosen if c not in not_covered]
    if not chosen:
        raise ExecutionError("None of the selected test cases is covered by the uploaded data (see the Not covered data tab)", 400)
    key = idempotency_key(db, run, track)
    running = db.scalars(
        select(Execution).where(Execution.run_id == run.id, Execution.track == track, Execution.status.in_(["QUEUED", "RUNNING"]))
    ).first()
    if running:
        raise ExecutionError(f"Execution {running.id} for this track is already {running.status}; duplicate execution prevented")
    done = db.scalars(
        select(Execution)
        .where(Execution.run_id == run.id, Execution.idempotency_key == key, Execution.status == "COMPLETED")
        .order_by(Execution.created_at.desc())
    ).first()
    if done and not force:
        audit(db, actor, "EXECUTION_REUSED", run.id, "EXECUTION", done.id, track=track)
        return done, True
    v = current_version(db, run.id) if run.mode != "STANDALONE" else None
    ex = Execution(
        run_id=run.id,
        track=track,
        mode=run.mode or "JIRA",
        status="QUEUED",
        idempotency_key=key,
        transformation_version_id=v.id if v else None,
        settings=dict(run.settings or {}),
        started_by=actor,
        selected_test_ids=chosen,
        input_fingerprints={
            d.alias + ":" + d.role: d.fingerprint
            for d in db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role.in_(["SOURCE", "TARGET"])))
        },
    )
    db.add(ex)
    db.flush()
    audit(db, actor, "EXECUTION_STARTED", run.id, "EXECUTION", ex.id, mode=ex.mode, track=track, key=key, forced=force)
    return ex, False


def launch(execution_id: str) -> None:
    t = threading.Thread(target=run_execution, args=(execution_id,), daemon=True, name=f"exec-{execution_id}")
    _threads[execution_id] = t
    t.start()


def retry(db: Session, ex: Execution, actor: str) -> Execution:
    if ex.status not in ("PARTIAL_SUCCESS", "FAILED", "INTERRUPTED", "CANCELLED"):
        raise ExecutionError(f"Only failed, partial, interrupted or cancelled executions can be retried (status {ex.status})")
    run = db.get(QARun, ex.run_id)
    if idempotency_key(db, run, ex.track) != ex.idempotency_key:
        raise ExecutionError("Inputs, code, tests or settings changed since this execution; start a new execution instead")
    removed = 0
    for r in db.scalars(select(TestResult).where(TestResult.execution_id == ex.id, TestResult.status.in_(["ERROR", "NOT_EXECUTED"]))):
        db.delete(r)
        removed += 1
    ex.status, ex.attempt, ex.cancel_requested, ex.error, ex.ended_at = "QUEUED", ex.attempt + 1, False, None, None
    audit(db, actor, "EXECUTION_RETRY", run.id, "EXECUTION", ex.id, attempt=ex.attempt, reset_results=removed)
    return ex


def cancel(db: Session, ex: Execution, actor: str) -> None:
    if ex.status not in ("QUEUED", "RUNNING"):
        raise ExecutionError(f"Execution is {ex.status}; nothing to cancel")
    ex.cancel_requested = True
    audit(db, actor, "EXECUTION_CANCEL_REQUESTED", ex.run_id, "EXECUTION", ex.id)


def recover_interrupted() -> int:
    """Called at startup: anything RUNNING/QUEUED was interrupted by a restart; completed checkpoints are kept."""
    n = 0
    with session_scope() as db:
        for ex in db.scalars(select(Execution).where(Execution.status.in_(["RUNNING", "QUEUED"]))):
            ex.status, ex.error = "INTERRUPTED", "Service restarted during execution; completed results were preserved. Retry to resume."
            n += 1
    return n


# ------------------------------------------------------------------ worker
def _expected_actual(db: Session, run: QARun, ex: Execution, actor: str) -> dict[str, dict]:
    """Produce (or reuse checkpointed) expected/actual/sources per evaluation unit. Returns unit -> paths."""
    units: dict[str, dict] = {}
    ids = dict(ex.expected_dataset_ids or {})
    if run.mode == "STANDALONE":
        from . import standalone

        set_state(db, run, "VALIDATION_IN_PROGRESS", actor)
        sources, target = standalone._files(db, run)
        exp = db.get(Dataset, ids["ACTUAL"]) if ids.get("ACTUAL") else None
        if not exp or not Path(exp.parquet_path).exists():
            try:
                exp = standalone.build_expected(db, run, ex.id, actor)
            except standalone.ConfigError as e:
                raise RuntimeError(f"EXPECTED_DATA_FAILED: {e}") from e
            ids["ACTUAL"] = exp.id
            ex.expected_dataset_ids = ids
            db.commit()
        units["ACTUAL"] = {
            "expected": Path(exp.parquet_path),
            "actual": Path(target.parquet_path),
            "sources": {a: Path(d.parquet_path) for a, d in sources.items()},
            "expected_id": exp.id,
            "files": standalone.file_facts(db, run),
        }
        return units
    v = current_version(db, run.id)
    if ex.track == "ACTUAL":  # the only track
        set_state(db, run, "ACTUAL_TRANSFORMATION_IN_PROGRESS", actor)
        inputs = actual_inputs(db, run.id)
        target = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
        exp = db.get(Dataset, ids["ACTUAL"]) if ids.get("ACTUAL") else None
        if not exp or not Path(exp.parquet_path).exists():
            res, exp = run_version(
                db,
                run,
                v,
                inputs,
                purpose="ACTUAL_EXPECTED",
                role="ACTUAL_EXPECTED",
                track="ACTUAL",
                actor=actor,
                execution_id=ex.id,
                out_dir=run_dir(run.id, "expected", ex.id),
            )
            if res.status != "SUCCESS":
                raise RuntimeError("TRANSFORMATION_FAILED: " + "; ".join(e.message for e in res.errors))
            ids["ACTUAL"] = exp.id
            ex.expected_dataset_ids = ids
            db.commit()  # checkpoint
        units["ACTUAL"] = {
            "expected": Path(exp.parquet_path),
            "actual": Path(target.parquet_path),
            "sources": {a: Path(d.parquet_path) for a, d in inputs.items()},
            "expected_id": exp.id,
            "files": {"actual": {**(target.parse_info or {}), "file": target.filename}}
            | {"src_" + a: {**(d.parse_info or {}), "file": d.filename} for a, d in inputs.items()},
        }
    return units


def _evaluate(tc: dict, unit: dict, open_gaps: set[str], max_rows: int) -> dict:
    t0 = time.perf_counter()
    started = utcnow()
    try:
        ctx = ValidationContext(unit["expected"], unit["actual"], unit["sources"], max_rows, unit.get("files"))
        try:
            reason = evaluate_guards(ctx, tc["validation"].get("guards", []), open_gaps)
            if reason:
                out = {"status": "BLOCKED", "message": reason}
            else:
                o = run_check(ctx, tc["validation"])
                out = {
                    "status": o.status,
                    "expected": o.expected,
                    "actual": o.actual,
                    "message": o.message,
                    "metrics": o.metrics,
                    "ev_cols": o.evidence_columns,
                    "ev_rows": o.evidence_rows,
                }
        finally:
            ctx.close()
    except CheckError as e:
        out = {"status": "ERROR", "message": str(e)}
    except Exception as e:  # noqa: BLE001 - technical errors are ERROR, never FAIL
        out = {"status": "ERROR", "message": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-3000:]}
    out["duration_ms"] = int((time.perf_counter() - t0) * 1000)
    out["started_at"] = started
    out["ended_at"] = utcnow()
    return out


def run_execution(execution_id: str) -> None:
    s = get_settings()
    with session_scope() as db:
        ex = db.get(Execution, execution_id)
        if not ex or ex.status not in ("QUEUED",):
            return
        run = db.get(QARun, ex.run_id)
        actor = ex.started_by
        ex.status, ex.started_at = "RUNNING", ex.started_at or utcnow()
        db.commit()
        try:
            units = _expected_actual(db, run, ex, actor)
            set_state(db, run, "VALIDATION_IN_PROGRESS", actor)
            db.commit()
            tcs = list(db.scalars(select(TestCase).where(TestCase.run_id == run.id, TestCase.track == ex.track).order_by(TestCase.id)))
            if ex.selected_test_ids is not None:  # only the test cases chosen for this run
                chosen = set(ex.selected_test_ids)
                tcs = [t for t in tcs if t.id in chosen]
            done = {r.test_case_id for r in db.scalars(select(TestResult).where(TestResult.execution_id == ex.id))}
            open_gaps = {
                g.id
                for g in db.scalars(
                    select(RequirementGap).where(
                        RequirementGap.run_id == run.id, RequirementGap.status.in_(["OPEN", "BLOCKED", "ACCEPTED_LIMITATION"])
                    )
                )
            }
            max_rows = int((ex.settings or {}).get("max_evidence_rows", 200))
            todo = []
            for tc in tcs:
                if tc.id in done:
                    continue  # checkpointed result from a previous attempt
                unit_key = "ACTUAL"
                unit = units.get(unit_key)
                if tc.status == "REJECTED":
                    _store(db, ex, run, tc, {"status": "SKIPPED", "message": "Rejected by reviewer"}, None)
                elif tc.state == "BLOCKED":
                    _store(db, ex, run, tc, {"status": "BLOCKED", "message": tc.blocked_reason or "Blocked"}, None)
                elif tc.state == "EXCLUDED":
                    _store(db, ex, run, tc, {"status": "SKIPPED", "message": "Excluded by configuration"}, None)
                elif unit is None:
                    _store(db, ex, run, tc, {"status": "BLOCKED", "message": "No expected target was produced"}, None)
                elif "error" in unit:
                    _store(db, ex, run, tc, {"status": "ERROR", "message": "Re-execution failed: " + unit["error"]}, None)
                else:
                    todo.append((tc, unit))
            db.commit()
            cancelled = False
            with ThreadPoolExecutor(max_workers=max(1, s.validation_workers)) as pool:
                futs = {
                    pool.submit(_evaluate, {"id": tc.id, "validation": tc.validation}, unit, open_gaps, max_rows): tc for tc, unit in todo
                }
                for f in as_completed(futs):
                    tc = futs[f]
                    _store(db, ex, run, tc, f.result(), units.get("ACTUAL"))
                    db.commit()  # checkpoint every result
                    db.refresh(ex)
                    if ex.cancel_requested and not cancelled:
                        cancelled = True
                        for other in futs:
                            other.cancel()
            if cancelled:
                stored = {r.test_case_id for r in db.scalars(select(TestResult).where(TestResult.execution_id == ex.id))}
                for tc in tcs:
                    if tc.id not in stored:
                        _store(db, ex, run, tc, {"status": "NOT_EXECUTED", "message": "Execution cancelled"}, None)
            _finish(db, ex, run, "CANCELLED" if cancelled else None)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            ex = db.get(Execution, execution_id)
            run = db.get(QARun, ex.run_id)
            msg = str(e)
            ex.status, ex.error, ex.ended_at = "FAILED", msg[:4000], utcnow()
            set_state(db, run, "TRANSFORMATION_FAILED" if msg.startswith("TRANSFORMATION_FAILED") else "EXECUTION_FAILED", actor)
            record_error(db, run.id, "EXECUTION", msg, traceback.format_exc(), ex.id)
            stored = {r.test_case_id for r in db.scalars(select(TestResult).where(TestResult.execution_id == ex.id))}
            for tc in db.scalars(select(TestCase).where(TestCase.run_id == run.id, TestCase.track == ex.track)):
                if ex.selected_test_ids is not None and tc.id not in ex.selected_test_ids:
                    continue
                if tc.id not in stored:
                    db.add(TestResult(execution_id=ex.id, test_case_id=tc.id, status="NOT_EXECUTED", message="Not executed: " + msg[:300]))
            audit(db, actor, "EXECUTION_FAILED", run.id, "EXECUTION", ex.id, error=msg[:500])


def _store(db: Session, ex: Execution, run: QARun, tc: TestCase, out: dict, unit: dict | None) -> None:
    ev_id = None
    if out.get("ev_rows") or out.get("metrics"):
        path = None
        rows = out.get("ev_rows") or []
        if rows:
            d = run_dir(run.id, "evidence", ex.id)
            path = d / f"{tc.id}.csv"
            cols = out.get("ev_cols") or sorted({k for r in rows for k in r})
            with open(path, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
                w.writeheader()
                for r in mask_records(rows) if (ex.settings or {}).get("mask_sensitive_in_reports", True) else rows:
                    w.writerow(r)
        evd = Evidence(
            execution_id=ex.id,
            test_case_id=tc.id,
            kind=tc.validation.get("type", ""),
            path=str(path) if path else None,
            summary={
                "metrics": out.get("metrics", {}),
                "expected_dataset": unit.get("expected_id") if unit else None,
                "row_count": len(rows),
            },
            sample=mask_records(rows[:25]),
        )
        db.add(evd)
        db.flush()
        ev_id = evd.id
    if out.get("status") == "ERROR":
        record_error(db, run.id, "VALIDATION", f"{tc.id}: {out.get('message', '')}", out.get("trace", ""), ex.id)
    db.add(
        TestResult(
            execution_id=ex.id,
            test_case_id=tc.id,
            status=out["status"],
            expected=str(out.get("expected", ""))[:2000],
            actual=str(out.get("actual", ""))[:2000],
            message=str(out.get("message", ""))[:4000],
            metrics=out.get("metrics", {}),
            evidence_id=ev_id,
            duration_ms=out.get("duration_ms", 0),
            started_at=out.get("started_at"),
            ended_at=out.get("ended_at"),
        )
    )


def _finish(db: Session, ex: Execution, run: QARun, forced: str | None) -> None:
    results = list(db.scalars(select(TestResult).where(TestResult.execution_id == ex.id)))
    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    total = len(results)
    overall = (
        "FAIL"
        if counts.get("FAIL")
        else "ERROR"
        if counts.get("ERROR")
        else "BLOCKED"
        if counts.get("BLOCKED") and not counts.get("PASS")
        else "PASS_WITH_BLOCKED"
        if counts.get("BLOCKED")
        else "PASS"
    )
    ex.summary = {
        "total": total,
        **{k: counts.get(k, 0) for k in ("PASS", "FAIL", "BLOCKED", "ERROR", "SKIPPED", "NOT_EXECUTED")},
        "overall": overall,
    }
    ex.summary = {**ex.summary, "phase": "AI_FAILURE_ANALYSIS"}
    db.commit()  # deterministic results are final and persisted before any AI step
    try:
        analyze_failures(db, ex)
    except Exception as e:  # noqa: BLE001 - AI problems never affect deterministic results
        db.rollback()
        record_error(db, run.id, "FAILURE_ANALYSIS", str(e), traceback.format_exc(), ex.id)
    try:  # defects: drafted per distinct cause (never posted automatically); open ones verified against this run
        from .defects import draft_for_execution

        draft_for_execution(db, run, ex, ex.started_by)
        db.commit()
    except Exception as e:  # noqa: BLE001 - the results stand without the drafts
        db.rollback()
        record_error(db, run.id, "DEFECTS", str(e), traceback.format_exc(), ex.id)
    ex.summary = {k: v for k, v in ex.summary.items() if k != "phase"}
    if forced:
        ex.status = forced
    else:
        ex.status = "PARTIAL_SUCCESS" if counts.get("ERROR") or counts.get("NOT_EXECUTED") else "COMPLETED"
    ex.ended_at = utcnow()
    set_state(db, run, "VALIDATION_COMPLETED", ex.started_by)
    if ex.status == "PARTIAL_SUCCESS":
        set_state(db, run, "PARTIAL_SUCCESS", ex.started_by)
    audit(db, ex.started_by, "EXECUTION_FINISHED", run.id, "EXECUTION", ex.id, status=ex.status, summary=ex.summary)
    db.commit()


# ------------------------------------------------------------------ AI failure analysis (after deterministic execution)
def _investigator(db: Session, run: QARun, ex: Execution):
    """The inputs of the root-cause investigation for one execution (None when they are not available)."""
    from .root_cause import Investigator

    try:
        exp_id = (ex.expected_dataset_ids or {}).get("ACTUAL")
        expected = db.get(Dataset, exp_id) if exp_id else None
        target = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
        if not expected or not target:
            return None
        sql, cfg = None, None
        if (run.mode or "JIRA") == "STANDALONE":
            from . import standalone

            cfg = standalone.normalize(db, run, run.comparison) if run.comparison else None
            srcs = {a: Path(d.parquet_path) for a, d in standalone._files(db, run)[0].items()}
        else:
            from ..models import TransformationVersion

            v = db.get(TransformationVersion, ex.transformation_version_id) if ex.transformation_version_id else None
            if v and v.mode == "SQL":
                sql = v.code
            elif v and v.mode == "VISUAL" and v.visual_spec:
                from .transform.visual import compile_visual

                sql = compile_visual(v.visual_spec)
            srcs = {a: Path(d.parquet_path) for a, d in actual_inputs(db, run.id).items()}
        return Investigator(Path(expected.parquet_path), Path(target.parquet_path), srcs, sql, run.mode or "JIRA", cfg)
    except Exception:  # noqa: BLE001 - the investigation is an extra; the deterministic results stand without it
        return None


def analyze_failures(db: Session, ex: Execution) -> int:
    from . import pymodels
    from .settings_svc import get_ai_config

    allow_samples = get_ai_config(db)["allow_data_samples"]
    llm = get_llm(db)
    run = db.get(QARun, ex.run_id)
    n = 0
    for old in db.scalars(select(FailureAnalysis).where(FailureAnalysis.execution_id == ex.id)):
        db.delete(old)
    fails = list(db.scalars(select(TestResult).where(TestResult.execution_id == ex.id, TestResult.status == "FAIL")))
    inv = _investigator(db, run, ex) if fails else None
    for r in fails:
        tc = db.scalars(select(TestCase).where(TestCase.run_id == run.id, TestCase.id == r.test_case_id)).first()
        ev = db.get(Evidence, r.evidence_id) if r.evidence_id else None
        evidence = {
            "test_case": tc.id,
            "title": tc.title,
            "check_type": tc.validation.get("type"),
            "column": tc.validation.get("column"),
            "requirements": tc.requirement_ids,
            "acceptance_criteria": tc.ac_ids,
            "expected": r.expected,
            "actual": r.actual,
            "message": r.message,
            "metrics": r.metrics,
            "track": ex.track,
            "facts": [
                f"Deterministic check {tc.validation.get('type')} returned FAIL: {r.message}",
                f"Expected: {r.expected}; actual: {r.actual}",
            ],
        }
        samples = (ev.sample if ev else [])[:10]
        if tc.validation.get("type") == "COLUMN_MATCH" and samples:
            evidence["sample_differences"] = samples
            evidence["source_value_matches"] = _source_matches(db, run, tc, samples)
        elif samples:
            evidence["sample_records"] = samples
        # record values reach an AI provider only when an admin allowed it; the Python models run here and see them
        send_samples = not llm.remote or allow_samples
        payload = evidence if send_samples else {k: v for k, v in evidence.items() if k not in ("sample_differences", "sample_records")}
        before = len(getattr(llm, "fallbacks", []))
        out, ms, err = timed(llm.analyze_failure, payload)
        provider = "ai" if llm.remote and len(getattr(llm, "fallbacks", [])) == before else "python"
        if out and llm.remote:  # value patterns are found by the Python models, on this machine, with or without AI
            pats = [x for x in pymodels.value_patterns(evidence.get("sample_differences") or []) if x not in out.likely_explanations]
            out.likely_explanations = (pats + out.likely_explanations)[:10]
        db.add(
            LLMCall(
                run_id=run.id,
                purpose="FAILURE_ANALYSIS",
                provider=provider,
                sent_data_samples=bool(send_samples and llm.remote),
                ok=err is None,
                latency_ms=ms,
                error=err,
            )
        )
        data = (
            out.model_dump()
            if out
            else {
                "category": "UNAVAILABLE",
                "suspected_layer": "UNKNOWN",
                "confirmed_facts": evidence["facts"],
                "likely_explanations": [],
                "unverified_hypotheses": [],
                "recommended_checks": [],
                "error": err,
            }
        )
        if inv is not None:  # deterministic root cause: verified variations of the logic, and traced source rows
            from .root_cause import investigate

            try:
                rc = investigate(inv, tc.validation or {}, run.mode or "JIRA")
            except Exception as e:  # noqa: BLE001 - never lose the analysis because of the investigation
                rc = {"explanations": [], "summary": f"The investigation could not run: {str(e)[:200]}", "traced_records": []}
            if rc is not None:
                if (run.settings or {}).get("mask_sensitive_in_reports", True):  # client data: mask sensitive columns
                    from ..core.common import is_sensitive, mask_value

                    col = str((tc.validation or {}).get("column") or "")
                    for t in rc.get("traced_records") or []:
                        t["source_rows"] = {k: mask_records(v) for k, v in (t.get("source_rows") or {}).items()}
                        if col and is_sensitive(col):
                            t["expected"], t["actual"] = mask_value(t["expected"]), mask_value(t["actual"])
                data["root_cause"] = rc
        data["evidence_id"] = r.evidence_id
        data["deterministic_status"] = r.status  # AI cannot change this
        db.add(FailureAnalysis(execution_id=ex.id, test_result_id=r.id, test_case_id=tc.id, provider=provider, payload=data))
        n += 1
    if inv is not None:
        inv.close()
    set_state(db, run, "VALIDATION_COMPLETED", ex.started_by)
    set_state(db, run, "FAILURE_ANALYSIS_COMPLETED", ex.started_by)
    audit(
        db, ex.started_by, "FAILURE_ANALYSIS_COMPLETED", run.id, "EXECUTION", ex.id, analysed=n, provider="ai" if llm.remote else "python"
    )
    db.commit()
    return n


def _source_matches(db: Session, run: QARun, tc: TestCase, samples: list[dict]) -> list[str]:
    """Deterministic fact-finding for the AI: does |difference| equal a source value for the same key?"""
    import duckdb

    keys = tc.validation.get("keys") or []
    if len(keys) != 1:
        return []
    key = keys[0]
    hits = []
    for alias, d in actual_inputs(db, run.id).items():
        cols = {c["name"].upper(): c for c in d.columns}
        if key.upper() not in cols:
            continue
        numeric = [c["name"] for c in d.columns if any(t in c["type"].upper() for t in ("INT", "DOUBLE", "DECIMAL", "FLOAT"))]
        with duckdb.connect(":memory:") as con:
            con.execute(f"CREATE VIEW t AS SELECT * FROM read_parquet('{d.parquet_path}')")
            for srow in samples:
                diff = srow.get("difference")
                kv = srow.get(key)
                if not isinstance(diff, (int, float)) or diff == 0 or kv is None:
                    continue
                for c in numeric:
                    q = '"' + c + '"'
                    n = con.execute(
                        f'SELECT COUNT(*) FROM t WHERE "{cols[key.upper()]["name"]}" = ? AND ABS({q}) = ABS(?)', [kv, diff]
                    ).fetchone()[0]
                    if n:
                        hits.append(f"{key}={kv}: |difference| {abs(diff):g} equals {alias}.{c} in {n} source row(s)")
    return hits[:10]
