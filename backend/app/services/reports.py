"""ReportService: Excel, HTML, JSON and Power BI-ready (CSV star schema) outputs plus traceability."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import audit, mask_records, record_error, run_dir, set_state
from ..models import (
    Approval,
    AuditLog,
    ColumnMapping,
    Dataset,
    Execution,
    FailureAnalysis,
    JiraIssue,
    QARun,
    Report,
    Requirement,
    RequirementGap,
    TestCase,
    TestResult,
    TransformationVersion,
)
from . import coverage as coverage_svc
from .approvals import approval_state
from .keys import describe, key_pairs
from .report_render import render_html, render_xlsx
from .validation import CheckError, compare_targets


def _iso(d):
    return d.isoformat() if d else None


def build_traceability(db: Session, run: QARun, execution_ids: list[str]) -> list[dict]:
    reqs = list(db.scalars(select(Requirement).where(Requirement.run_id == run.id).order_by(Requirement.id)))
    tcs = list(db.scalars(select(TestCase).where(TestCase.run_id == run.id)))
    maps = list(db.scalars(select(ColumnMapping).where(ColumnMapping.run_id == run.id)))
    results = {}
    for r in db.scalars(select(TestResult).where(TestResult.execution_id.in_(execution_ids))):
        results.setdefault(r.test_case_id, []).append(r)
    rows = []
    acs = [r for r in reqs if r.kind == "ACCEPTANCE_CRITERION"]
    for ac in acs:
        rel = [r for r in reqs if r.ac_id == ac.ac_id and r.kind != "ACCEPTANCE_CRITERION"]
        rids = {r.id for r in rel}
        mids = sorted({m.id for m in maps if rids & set(m.requirement_ids)})
        tc_ids = sorted({t.id for t in tcs if ac.ac_id in t.ac_ids or rids & set(t.requirement_ids)})
        res = [x for t in tc_ids for x in results.get(t, [])]
        statuses = sorted({x.status for x in res})
        eff = [s for s in statuses if s != "SKIPPED"]  # edge cases absent from the uploaded data do not lower coverage
        coverage = (
            "NOT_COVERED"
            if not tc_ids
            else (
                "FAIL"
                if "FAIL" in eff
                else "BLOCKED"
                if "BLOCKED" in eff and "PASS" not in eff
                else "PASS"
                if eff == ["PASS"]
                else "PARTIAL"
                if eff
                else "NOT_IN_DATA"
                if statuses
                else "NOT_EXECUTED"
            )
        )
        rows.append(
            {
                "jira_ticket": run.jira_key,
                "acceptance_criterion": ac.ac_id,
                "criterion_text": ac.description,
                "requirement_ids": sorted(rids),
                "mapping_ids": mids,
                "test_case_ids": tc_ids,
                "execution_ids": sorted({x.execution_id for x in res}),
                "result_statuses": statuses,
                "evidence_ids": sorted({x.evidence_id for x in res if x.evidence_id}),
                "coverage": coverage,
            }
        )
    return rows


def _business_key(db: Session, run: QARun) -> list[str]:
    if run.mode == "STANDALONE":
        return [k["target"] for k in (run.comparison or {}).get("keys") or []]
    reqs = [r for r in db.scalars(select(Requirement).where(Requirement.run_id == run.id)) if r.status == "ACCEPTED"]
    keyreq = [r for r in reqs if r.kind == "BUSINESS_KEY"] or [r for r in reqs if r.kind == "UNIQUE_KEY"]
    if keyreq:
        return list(keyreq[0].spec.get("columns", []))
    maps = db.scalars(select(ColumnMapping).where(ColumnMapping.run_id == run.id))
    return [m.target_column for m in maps if m.status == "ACCEPTED" and m.is_key and m.target_column]


def _compare(db: Session, run: QARun, expected: Dataset | None, target: Dataset | None) -> dict:
    """Column differences between the expected and the uploaded target: computed once from the two tables,
    not from the test results, so each record and column appears at most once."""
    if not expected or not target or not Path(expected.parquet_path).exists() or not Path(target.parquet_path).exists():
        return {"status": "NOT_RUN", "message": "The expected or the uploaded target is not available.", "columns": [], "differences": []}
    keys = _business_key(db, run)
    try:
        out = compare_targets(Path(expected.parquet_path), Path(target.parquet_path), keys)
    except CheckError as ex:
        return {"status": "ERROR", "message": str(ex), "columns": [], "differences": []}
    return {"status": "OK", "message": "", **out}


POSITIVE_CHECKS = {"SCHEMA_MATCH", "ROW_COUNT", "COLUMN_MATCH", "AGGREGATE_MATCH"}


def classify(tc: TestCase) -> str:
    """Positive (the data is as it should be) or Negative (none of the bad cases occur) for every test case."""
    if tc.test_type == "POSITIVE":
        return "Positive"
    if tc.test_type in ("NEGATIVE", "EDGE"):
        return "Negative"
    return "Positive" if (tc.validation or {}).get("type") in POSITIVE_CHECKS else "Negative"


AFFECTED = ("mismatches", "count", "violations", "duplicate_keys", "duplicate_rows", "missing", "additional", "differences", "out_of_order")


def _affected_records(metrics: dict) -> int | None:
    for k in AFFECTED:
        v = (metrics or {}).get(k)
        if isinstance(v, int):
            return v
    nulls = (metrics or {}).get("null_counts")
    return sum(nulls.values()) if isinstance(nulls, dict) else None


def _affected_columns(v: dict) -> list[str]:
    cols = [v["column"]] if v.get("column") else []
    cols += [c for c in v.get("columns") or [] if c != "?"]
    return cols or list(v.get("keys") or [])


def file_validation(datasets: list[Dataset]) -> list[dict]:
    out = []
    for d in sorted((x for x in datasets if x.role in ("SOURCE", "TARGET")), key=lambda x: (x.role != "TARGET", x.alias)):
        i = d.parse_info or {}
        issues = []
        if i.get("duplicate_columns"):
            issues.append("duplicate column names: " + ", ".join(i["duplicate_columns"]))
        if i.get("blank_columns"):
            issues.append("blank column names")
        if i.get("inconsistent_rows"):
            issues.append(f"{i['inconsistent_rows']} row(s) with a different field count")
        if i.get("header_auto"):
            issues.append("no header row (columns named COL_1, COL_2 ...)")
        elif i.get("header_detected") is False and not (i.get("options") or {}).get("header"):
            issues.append("first row looks like data")
        delim = i.get("delimiter")
        out.append(
            {
                "role": "Target" if d.role == "TARGET" else "Source",
                "alias": d.alias,
                "file": d.filename,
                "readable": "Yes",
                "format": (d.file_format or "").upper(),
                "delimiter": "TAB" if delim == "\t" else delim or "–",
                "header": "–" if not i else ("Yes" if i.get("header", True) else "No (names given)"),
                "size_bytes": d.size_bytes,
                "records": d.row_count,
                "columns": len(d.columns),
                "source": d.source_uri or "Uploaded file",
                "issues": "; ".join(issues) or "None",
                "status": "FAIL" if issues else "PASS",
            }
        )
    return out


def schema_comparison(db: Session, run: QARun, expected: Dataset | None, target: Dataset | None, sources: list[Dataset]) -> dict:
    """Source vs target columns. Standalone: through the saved column pairs. Jira: the SQL output vs the target file."""
    from .validation import _family

    src_cols = [f"{d.alias}.{c['name']}" for d in sources for c in d.columns]
    tgt_cols = [c["name"] for c in (target.columns if target else [])]
    rows = []
    if run.mode == "STANDALONE" and run.comparison:
        from .standalone import schema_analysis

        sa = schema_analysis(db, run)
        rows = [
            {
                "target": r["target"] or "",
                "target_type": r["target_type"] or "",
                "source": r["source"] or "",
                "source_type": r["source_type"] or "",
                "status": r["status"],
            }
            for r in sa["rows"]
        ]
    elif expected and target:
        et = {c["name"].upper(): c for c in expected.columns}
        tt = {c["name"].upper(): c for c in target.columns}
        for c in target.columns:
            e = et.get(c["name"].upper())
            st = "NO_SOURCE" if not e else "TYPE_DIFFERS" if _family(e["type"]) != _family(c["type"]) else "MATCHED"
            rows.append(
                {
                    "target": c["name"],
                    "target_type": c["type"],
                    "source": e["name"] if e else "",
                    "source_type": e["type"] if e else "",
                    "status": st,
                }
            )
        for c in expected.columns:
            if c["name"].upper() not in tt:
                rows.append({"target": "", "target_type": "", "source": c["name"], "source_type": c["type"], "status": "NO_TARGET"})
    label = {
        "MATCHED": "Matched",
        "RENAMED": "Matched (renamed)",
        "TYPE_DIFFERS": "Type differs",
        "NO_SOURCE": "Additional in target",
        "NO_TARGET": "Missing from target",
        "IGNORED": "Ignored",
    }
    for r in rows:
        r["result"] = label.get(r["status"], r["status"])
    return {
        "basis": "configured column pairs" if run.mode == "STANDALONE" else "columns the approved SQL produces",
        "source_columns": src_cols,
        "target_columns": tgt_cols,
        "rows": rows,
        "matched": sum(1 for r in rows if r["status"] in ("MATCHED", "RENAMED", "TYPE_DIFFERS")),
        "missing": [r["source"] for r in rows if r["status"] == "NO_TARGET"],
        "additional": [r["target"] for r in rows if r["status"] == "NO_SOURCE"],
        "type_differences": [r for r in rows if r["status"] == "TYPE_DIFFERS"],
    }


def verdict_caveats(db: Session, run: QARun, st: dict, tv, ran: set[str], in_pack: int) -> tuple[dict, bool]:
    """What limits the verdict, stated next to it: an unreviewed reference SQL and test cases the data did not cover."""
    notes, provisional = [], False
    if run.mode != "STANDALONE" and ran:
        if st.get("TRANSFORMATION", {}).get("status") != "APPROVED":
            provisional = True
            v = f" v{tv.version}" if tv else ""
            notes.append(
                f"Provisional: the reference SQL{v} is not approved. Every result compares the target with what this SQL "
                "builds, so an unreviewed SQL can make wrong data pass. Have an approver review it on the SQL step."
            )
        elif st.get("TEST_CASES", {}).get("status") != "APPROVED":
            notes.append("The test pack is not approved yet (optional sign-off).")
    nc = [i["test_case"] for i in coverage_svc.data_coverage(db, run)["not_covered"]] if ran else []
    if nc:
        notes.append(
            f"{len(nc)} of {in_pack} test case(s) were not run because the uploaded data has no record in their situation; "
            f"this result covers the {len(ran)} that ran. See the Not covered data tab for synthetic data that recreates them."
        )
    return {"notes": notes, "not_covered": {"count": len(nc), "test_cases": nc}}, provisional


def conclusion(summary: dict, results: list[dict]) -> dict:
    """Final status, decided only by the deterministic results."""
    overall, c = summary["overall"], summary["counts"]
    failed = [r for r in results if r["status"] == "FAIL"]
    critical = [r for r in failed if r.get("severity") == "CRITICAL"]
    if overall == "FAIL":
        text = f"Not passed. {len(failed)} test case(s) failed"
        text += f", including {len(critical)} critical validation(s): " + ", ".join(r["title"] for r in critical[:6]) if critical else ""
        text += ". The target does not meet the validated expectations; see the failure analysis."
        title = "Failed"
    elif overall == "ERROR":
        title, text = "Incomplete", f"No test failed, but {c.get('ERROR', 0)} could not run because of a technical error. Fix and re-run."
    elif overall == "PASS_WITH_BLOCKED":
        title = "Passed with open items"
        text = f"No test failed. {c.get('BLOCKED', 0)} test case(s) could not be evaluated (blocked); resolve them before sign-off."
    elif overall == "PASS":
        title = "Passed"
        text = f"All {c.get('PASS', 0)} evaluated test case(s) passed."
    else:
        title, text = "Not run", "No finished execution."
    if c.get("SKIPPED"):
        text += f" {c['SKIPPED']} test case(s) were not evaluable because the uploaded data has no matching records (no data was invented)."
    if summary.get("provisional") and overall.startswith("PASS"):
        title += " (provisional)"
    return {
        "status": overall,
        "title": title,
        "text": text,
        "critical_failures": [r["test_case_id"] for r in critical],
        "failed": [r["test_case_id"] for r in failed],
    }


class _TestCases(dict):
    """Test cases by id. A result of an earlier execution can name a test case that a later rebuild of the pack
    removed (for example after a data contract was uploaded): its result stays in the report under a placeholder."""

    def __missing__(self, tid: str):
        from types import SimpleNamespace

        return SimpleNamespace(
            id=tid,
            title=f"{tid} (no longer in the test pack)",
            category="",
            severity="",
            acceptance="",
            basis="",
            test_type="",
            ac_ids=[],
            requirement_ids=[],
            scenario="",
            expected_result="",
            validation={},
            state="READY",
            status="ACCEPTED",
            selected=False,
        )


def collect(db: Session, run: QARun, execution_ids: list[str] | None = None) -> dict:
    execs = list(db.scalars(select(Execution).where(Execution.run_id == run.id).order_by(Execution.created_at.desc())))
    if execution_ids:
        execs = [e for e in execs if e.id in execution_ids]
    else:
        latest = {}
        for e in execs:
            if e.track not in latest and e.status not in ("QUEUED", "RUNNING"):
                latest[e.track] = e
        execs = list(latest.values())
    ex_ids = [e.id for e in execs]
    tcs = _TestCases({t.id: t for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id))})
    results = list(db.scalars(select(TestResult).where(TestResult.execution_id.in_(ex_ids))))
    fa = list(db.scalars(select(FailureAnalysis).where(FailureAnalysis.execution_id.in_(ex_ids))))
    jira = db.scalars(select(JiraIssue).where(JiraIssue.run_id == run.id)).first()
    datasets = list(db.scalars(select(Dataset).where(Dataset.run_id == run.id)))
    maps = list(db.scalars(select(ColumnMapping).where(ColumnMapping.run_id == run.id).order_by(ColumnMapping.id)))
    versions = {v.id: v for v in db.scalars(select(TransformationVersion))}
    gaps = list(db.scalars(select(RequirementGap).where(RequirementGap.run_id == run.id)))

    def counts(track):
        c = {"total": 0, "PASS": 0, "FAIL": 0, "BLOCKED": 0, "ERROR": 0, "SKIPPED": 0, "NOT_EXECUTED": 0}
        for r in results:
            ex = next(e for e in execs if e.id == r.execution_id)
            if track and ex.track != track:
                continue
            c["total"] += 1
            c[r.status] = c.get(r.status, 0) + 1
        return c

    tot = counts(None)
    overall = (
        "NO_EXECUTION"
        if not results
        else ("FAIL" if tot["FAIL"] else "ERROR" if tot["ERROR"] else "PASS_WITH_BLOCKED" if tot["BLOCKED"] else "PASS")
    )
    recon = {}
    expected_ds = None
    comparison = {"status": "NOT_RUN", "message": "The expected target has not been built yet.", "columns": [], "differences": []}
    for e in execs:
        if e.track == "ACTUAL":
            m = {tcs[r.test_case_id].validation.get("type"): r.metrics for r in results if r.execution_id == e.id}
            exp_ds = datasets and next((d for d in datasets if d.id == (e.expected_dataset_ids or {}).get("ACTUAL")), None)
            tgt = next((d for d in datasets if d.role == "TARGET"), None)
            missing = (m.get("RECON_MISSING") or {}).get("count")
            extra = (m.get("RECON_EXTRA") or {}).get("count")
            comparison = _compare(db, run, exp_ds, tgt)
            expected_ds = exp_ds or None
            mism = comparison["total_differences"] if comparison.get("status") == "OK" else None
            recon = {
                "generated_expected_count": exp_ds.row_count if exp_ds else None,
                "uploaded_target_count": tgt.row_count if tgt else None,
                "missing_records": missing,
                "extra_records": extra,
                "mismatched_values": mism,
                "matching_records": (exp_ds.row_count - (missing or 0)) if exp_ds and missing is not None else None,
            }
    res_by_id = {r.id: r for r in results}
    st = approval_state(db, run.id)
    approvals = [
        {
            "artifact_type": a.artifact_type,
            "artifact_id": a.artifact_id,
            "version": a.artifact_version,
            "decision": a.decision,
            "reviewer": a.reviewer,
            "reason": a.reason,
            "at": _iso(a.created_at),
            "hash": a.content_hash,
        }
        for a in db.scalars(select(Approval).where(Approval.run_id == run.id).order_by(Approval.created_at))
    ]
    tv = versions.get(execs[0].transformation_version_id) if execs else None
    caveats, provisional = verdict_caveats(db, run, st, tv, {r.test_case_id for r in results}, len(tcs))
    data = {
        "report_schema_version": "2.0",
        "summary": {
            "qa_run_id": run.id,
            "run_name": run.name,
            "jira_ticket": run.jira_key or None,
            "jira_source": jira.source if jira else None,
            "validation_mode": run.mode or "JIRA",
            "generated_for_executions": ex_ids,
            "execution_date": _iso(min((e.started_at for e in execs if e.started_at), default=None)),
            "duration_seconds": round(sum((e.ended_at - e.started_at).total_seconds() for e in execs if e.started_at and e.ended_at), 1),
            "pass_percentage": round(100 * tot["PASS"] / (tot["PASS"] + tot["FAIL"] + tot["ERROR"]), 1)
            if (tot["PASS"] + tot["FAIL"] + tot["ERROR"])
            else None,
            "executions": [
                {
                    "execution_id": e.id,
                    "track": e.track,
                    "status": e.status,
                    "started_at": _iso(e.started_at),
                    "ended_at": _iso(e.ended_at),
                    "attempt": e.attempt,
                    "summary": e.summary,
                }
                for e in execs
            ],
            "source_datasets": [
                {"id": d.id, "alias": d.alias, "file": d.filename, "rows": d.row_count, "fingerprint": d.fingerprint}
                for d in datasets
                if d.role == "SOURCE"
            ],
            "target_dataset": [
                {"id": d.id, "file": d.filename, "rows": d.row_count, "fingerprint": d.fingerprint} for d in datasets if d.role == "TARGET"
            ],
            "selection": {
                "selected": len(results),
                "in_pack": len(tcs),
                "not_selected": sorted(set(tcs) - {r.test_case_id for r in results}),
            },
            "counts": tot,
            "overall": overall,
            "provisional": provisional,
            "caveats": caveats["notes"],
            "not_covered": caveats["not_covered"],
            "open_gaps": [{"id": g.id, "status": g.status, "description": g.description} for g in gaps if g.status in ("OPEN", "BLOCKED")],
        },
        "traceability": build_traceability(db, run, ex_ids),
        "mappings": [
            {
                "mapping_id": m.id,
                "source_columns": ", ".join(m.source_columns),
                "target_column": m.target_column,
                "type": m.mapping_type,
                "rule": m.expression,
                "provenance": m.provenance,
                "status": m.status,
                "requirements": ", ".join(m.requirement_ids),
            }
            for m in maps
        ],
        "transformation": None
        if not tv
        else {
            "version_id": tv.id,
            "version": tv.version,
            "mode": tv.mode,
            "origin": tv.origin,
            "content_hash": tv.content_hash,
            "code": tv.code,
            "approval": st["TRANSFORMATION"]["status"],
        },
        "reconciliation": recon,
        "test_results": [
            {
                "test_case_id": r.test_case_id,
                "execution_id": r.execution_id,
                "category": tcs[r.test_case_id].category,
                "scope": (tcs[r.test_case_id].validation.get("scope") or {}).get("desc", ""),
                "title": tcs[r.test_case_id].title,
                "scenario": tcs[r.test_case_id].scenario or "",
                "expected_result": tcs[r.test_case_id].expected_result or "",
                "test_category": tcs[r.test_case_id].category,
                "classification": classify(tcs[r.test_case_id]),
                "vv": coverage_svc.LABEL[coverage_svc.of(tcs[r.test_case_id])],
                "severity": tcs[r.test_case_id].severity,
                "acceptance": tcs[r.test_case_id].acceptance or "",
                "failure_reason": r.message if r.status in ("FAIL", "ERROR", "BLOCKED") else "",
                "basis": tcs[r.test_case_id].basis,
                "test_type": tcs[r.test_case_id].test_type,
                "status": r.status,
                "expected": r.expected,
                "actual": r.actual,
                "message": r.message,
                "acceptance_criteria": ", ".join(tcs[r.test_case_id].ac_ids),
                "requirements": ", ".join(tcs[r.test_case_id].requirement_ids),
                "evidence_id": r.evidence_id,
                "duration_ms": r.duration_ms,
            }
            for r in sorted(results, key=lambda x: x.test_case_id)
        ],
        "column_comparison": {k: v for k, v in comparison.items() if k != "differences"},
        "column_differences": mask_records(comparison.get("differences") or []),
        "failure_analysis": [_failure_row(f, tcs.get(f.test_case_id), res_by_id.get(f.test_result_id)) for f in fa],
        "audit": {
            "approvals": approvals,
            "dataset_fingerprints": {d.id: d.fingerprint for d in datasets if d.role in ("SOURCE", "TARGET", "ACTUAL_EXPECTED")},
            "transformation_versions": [
                {
                    "id": v.id,
                    "version": v.version,
                    "mode": v.mode,
                    "origin": v.origin,
                    "hash": v.content_hash,
                    "by": v.created_by,
                    "at": _iso(v.created_at),
                }
                for v in versions.values()
                if v.transformation.run_id == run.id
            ],
            "events": [
                {"at": _iso(a.ts), "actor": a.actor, "action": a.action, "entity": f"{a.entity_type}:{a.entity_id}"}
                for a in db.scalars(select(AuditLog).where(AuditLog.run_id == run.id).order_by(AuditLog.id))
            ][-300:],
        },
    }
    tgt = next((d for d in datasets if d.role == "TARGET"), None)
    srcs = [d for d in datasets if d.role == "SOURCE"]
    data["file_validation"] = file_validation(datasets)
    data["schema_comparison"] = schema_comparison(db, run, expected_ds, tgt, srcs)
    rec = comparison.get("records") or {}
    data["data_comparison"] = {
        "status": comparison.get("status"),
        "message": comparison.get("message", ""),
        "keys": comparison.get("keys") or [],
        "key_text": describe(key_pairs(db, run)) if (comparison.get("keys") or key_pairs(db, run)) else "",
        "expected_records": rec.get("expected"),
        "target_records": rec.get("target"),
        "matched_records": rec.get("matched_keys"),
        "unmatched_records": (rec.get("missing_in_target") or 0) + (rec.get("additional_in_target") or 0) if rec else None,
        "missing_target_records": rec.get("missing_in_target"),
        "additional_target_records": rec.get("additional_in_target"),
        "duplicate_keys_in_target": rec.get("duplicate_keys_in_target"),
        "duplicate_keys_in_expected": rec.get("duplicate_keys_in_expected"),
        "duplicate_rows_in_target": rec.get("duplicate_rows_in_target"),
        "column_level_mismatches": comparison.get("total_differences"),
        "record_level_mismatches": comparison.get("records_with_differences"),
    }
    data["conclusion"] = conclusion(data["summary"], data["test_results"])
    data["configuration"] = run.comparison if run.mode == "STANDALONE" else None
    data["coverage"] = coverage_svc.compute(db, run, ex_ids[0] if ex_ids else None)
    try:
        from . import devcheck

        data["dev_check"] = devcheck.summary(db, run)
    except Exception as e:  # noqa: BLE001 - the report stands without this part
        data["dev_check"] = None
        record_error(db, run.id, "REPORT", f"Dev code check summary failed: {e}")
    return data


def _failure_row(f: FailureAnalysis, tc: TestCase | None, r: TestResult | None) -> dict:
    """Failure analysis that keeps the deterministic facts apart from the AI's observations and recommendations."""
    p = dict(f.payload or {})
    v = (tc.validation if tc else {}) or {}
    return {
        "test_case_id": f.test_case_id,
        "execution_id": f.execution_id,
        "provider": f.provider,
        **p,
        "title": tc.title if tc else "",
        "failed_validation": f"{f.test_case_id}: {tc.title}" if tc else f.test_case_id,
        "severity": tc.severity if tc else "",
        "check": v.get("type", ""),
        "affected_columns": ", ".join(_affected_columns(v)),
        "affected_records": _affected_records(r.metrics if r else {}),
        "actual_result": r.message if r else "",
        "ai_observation": p.get("likely_explanations") or [],
        "ai_recommendation": p.get("recommended_checks") or [],
        "confirmed_root_cause": p.get("confirmed_root_cause") or _verified_cause(p.get("root_cause")),
    }


def _verified_cause(rc: dict | None) -> str:
    """The root cause the investigation verified (a variation that reproduces the target), as one sentence."""
    if not rc or not (rc.get("explanations") or rc.get("record_specific")):
        return ""
    if rc.get("explanations"):
        e = rc["explanations"][0]
        return (
            f"{e['change']} (verified: reproduces {e['explains']} of {e['of']} and agrees with {e['consistent']} of {e['of_other']} others)"
        )
    return rc.get("summary", "")


def _coverage_columns(cov: dict) -> dict:
    req = cov.get("requirements") or {}
    return {
        "execution_coverage_pct": (cov.get("execution") or {}).get("pct"),
        "edge_case_coverage_pct": (cov.get("edge_cases") or {}).get("pct"),
        "ac_tested_pct": (req.get("acceptance_criteria") or {}).get("tested_pct"),
        "ac_executed_pct": (req.get("acceptance_criteria") or {}).get("executed_pct"),
        "requirement_tested_pct": (req.get("requirements") or {}).get("tested_pct"),
        "verification_pass_rate": ((cov.get("classes") or {}).get("VERIFICATION") or {}).get("pass_rate"),
        "validation_pass_rate": ((cov.get("classes") or {}).get("VALIDATION") or {}).get("pass_rate"),
        "weighted_quality_score": (cov.get("weighted") or {}).get("score"),
        "validation_weight_pct": ((cov.get("weighted") or {}).get("weights") or {}).get("VALIDATION"),
    }


def _powerbi(data: dict, path: Path) -> None:
    """Star-schema CSVs: fact_test_result, dim_test_case, dim_requirement_trace, fact_column_difference, dim_run."""
    s = data["summary"]
    tables = {
        "dim_run.csv": [
            {
                "qa_run_id": s["qa_run_id"],
                "jira_ticket": s["jira_ticket"],
                "overall": s["overall"],
                **{f"n_{k}": v for k, v in s["counts"].items()},
                **_coverage_columns(data.get("coverage") or {}),
            }
        ],
        "fact_test_result.csv": [
            {"qa_run_id": s["qa_run_id"], **{k: r[k] for k in ("test_case_id", "execution_id", "category", "vv", "status", "duration_ms")}}
            for r in data["test_results"]
        ],
        "dim_test_case.csv": [
            {
                "test_case_id": r["test_case_id"],
                "title": r["title"],
                "category": r["category"],
                "verification_or_validation": r["vv"],
                "acceptance_criteria": r["acceptance_criteria"],
                "requirements": r["requirements"],
            }
            for r in data["test_results"]
        ],
        "dim_requirement_trace.csv": [
            {
                **r,
                **{
                    k: "|".join(r[k])
                    for k in ("requirement_ids", "mapping_ids", "test_case_ids", "execution_ids", "result_statuses", "evidence_ids")
                },
            }
            for r in data["traceability"]
        ],
        "fact_column_difference.csv": [{"qa_run_id": s["qa_run_id"], **r} for r in data["column_differences"]],
        "fact_execution.csv": [
            {
                "qa_run_id": s["qa_run_id"],
                "execution_id": e["execution_id"],
                "track": e["track"],
                "status": e["status"],
                "started_at": e["started_at"],
                "ended_at": e["ended_at"],
                **(e["summary"] or {}),
            }
            for e in s["executions"]
        ],
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, rows in tables.items():
            buf = io.StringIO()
            cols = sorted({k for r in rows for k in r}) if rows else ["empty"]
            w = csv.DictWriter(buf, fieldnames=cols)
            w.writeheader()
            for r in rows:
                w.writerow(r)
            z.writestr(name, buf.getvalue())
        z.writestr(
            "README.txt",
            "Power BI-ready tables. Relationships: fact_test_result.test_case_id -> dim_test_case.test_case_id; "
            "fact_*.qa_run_id -> dim_run.qa_run_id. Import with Get Data > Folder or Text/CSV.\n",
        )


def generate(db: Session, run: QARun, actor: str, execution_ids: list[str] | None = None) -> Report:
    data = collect(db, run, execution_ids)
    if not data["summary"]["executions"]:
        raise ValueError("No finished execution to report on")
    rpt = Report(
        run_id=run.id, execution_ids=data["summary"]["generated_for_executions"], overall=data["summary"]["overall"], created_by=actor
    )
    db.add(rpt)
    db.flush()
    d = run_dir(run.id, "reports", rpt.id)
    files = {}
    try:
        (d / "report.json").write_text(json.dumps(data, indent=2, default=str))
        files["json"] = str(d / "report.json")
        (d / "report.html").write_text(render_html(data), encoding="utf-8")
        files["html"] = str(d / "report.html")
        render_xlsx(data, d / "report.xlsx")
        files["xlsx"] = str(d / "report.xlsx")
        _powerbi(data, d / "powerbi_tables.zip")
        files["powerbi"] = str(d / "powerbi_tables.zip")
    except Exception as e:  # noqa: BLE001 - report failure is recorded, results are untouched
        rpt.files = files
        rpt.overall = "REPORT_ERROR"
        audit(db, actor, "REPORT_FAILED", run.id, "REPORT", rpt.id, error=str(e)[:500])
        raise
    rpt.files = files
    set_state(db, run, "REPORT_GENERATED", actor)
    audit(db, actor, "REPORT_GENERATED", run.id, "REPORT", rpt.id, executions=rpt.execution_ids, overall=rpt.overall)
    return rpt
