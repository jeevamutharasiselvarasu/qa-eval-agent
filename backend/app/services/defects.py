"""Defects: drafted from the failed tests of an execution, one per distinct cause; posted to Jira only after a person
confirms the exact text; verified (FIXED / still open / REOPENED) by later executions.

Failed tests that share a verified root cause (the same column and the same variation of the logic, or the same
missing / extra records) become one defect that lists all of them. Drafts are refreshed by each execution unless a
person edited them. Nothing is ever posted automatically (scheduled runs too: they only draft).
"""

from __future__ import annotations

import csv
import io

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import audit, mask_records
from ..models import Defect, Execution, FailureAnalysis, QARun, TestCase, TestResult, utcnow

OPEN = ("DRAFT", "POSTED", "REOPENED")
SEVERITY_ORDER = {"CRITICAL": 0, "MAJOR": 1, "MINOR": 2}


class DefectError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _cause(rc: dict | None) -> str:
    if not rc:
        return ""
    if rc.get("explanations"):
        return rc["explanations"][0]["change"]
    if rc.get("record_specific"):
        return "record-specific: " + rc["record_specific"]["change"]
    return ""


RECORD_TYPES = {"RECON_MISSING", "RECON_EXTRA", "ROW_COUNT", "KEY_COVERAGE", "KEY_SUBSET"}
DUPLICATE_TYPES = {"KEY_UNIQUE", "DUPLICATE_ROWS"}
SCHEMA_TYPES = {"SCHEMA_CHECK", "SCHEMA_EXPECTED", "FILE_CHECK", "UNMATCHED_DEFAULTS"}
VALUE_TYPES = {"COLUMN_MATCH", "VALUE_PROPERTY", "NOT_NULL", "COLUMN_TYPE"}
STAT_TYPES = {"NULL_COUNT", "AGGREGATE_MATCH"}


def _group_key(tc: TestCase, rc: dict | None) -> str:
    """The problem a failed test points at. Tests with the same verified cause share it; without a verified cause the
    failures of one column share it, and so do the record-level checks (missing, extra, row count, key coverage)."""
    v = tc.validation or {}
    kind, col = v.get("type"), str(v.get("column") or "").upper()
    cause = _cause(rc)
    if cause:
        return f"{col}|{cause}" if kind == "COLUMN_MATCH" and col else f"RECORDS|{cause}"
    if kind in RECORD_TYPES:
        return "RECORDS"
    if kind in DUPLICATE_TYPES:
        return "DUPLICATES"
    if kind in SCHEMA_TYPES or (kind == "COLUMN_TYPE" and not col):
        return "SCHEMA"
    if col and kind in VALUE_TYPES:
        return col
    if col and kind in STAT_TYPES:
        return f"STAT:{col}"
    return tc.id


def _merge_groups(groups: dict[str, list]) -> None:
    """Fold groups that describe the same problem into one, in place."""

    def move(key: str, home: str | None) -> None:
        if home and home != key:
            groups.setdefault(home, []).extend(groups.pop(key))

    def column_home(col: str) -> str | None:
        return next((k for k in groups if k.startswith(col + "|")), None) or (col if col in groups else None)

    # a column's failures without a verified cause join its verified cause, when there is one
    for key in [k for k in groups if "|" not in k and ":" not in k and k not in ("RECORDS", "DUPLICATES", "SCHEMA")]:
        move(key, next((k for k in groups if k.startswith(key + "|")), None))
    # record-level failures without a cause join the verified record cause
    if "RECORDS" in groups:
        move("RECORDS", next((k for k in groups if k.startswith("RECORDS|")), None))
    # a column's counts or statistics that differ follow from that column's values, else from missing / extra records
    for key in [k for k in groups if k.startswith("STAT:")]:
        col = key[5:]
        records = next((k for k in groups if k == "RECORDS" or k.startswith("RECORDS|")), None)
        move(key, column_home(col) or records or col)


def _hist(d: Defect, actor: str, event: str, execution: str | None = None) -> None:
    d.history = [*(d.history or []), {"at": utcnow().isoformat(), "by": actor, "event": event, "execution": execution}]
    d.updated_at = utcnow()


def _text(run: QARun, ex: Execution, tests: list[tuple[TestCase, TestResult, dict | None]]) -> tuple[str, str, str, str]:
    """(title, description, severity, likely cause) of a defect from the failed tests that share a cause."""
    tc0, r0, rc0 = tests[0]
    v0 = tc0.validation or {}
    cause = _cause(rc0)
    kinds = {(t.validation or {}).get("type") for t, _, _ in tests}
    if v0.get("type") == "COLUMN_MATCH":
        subject = v0.get("column")
    elif cause and rc0 and rc0.get("missing") and not rc0.get("extra"):
        subject = "Missing records"
    elif cause and rc0 and rc0.get("extra") and not rc0.get("missing"):
        subject = "Unexpected records"
    elif cause or kinds & {"RECON_MISSING", "RECON_EXTRA", "KEY_COVERAGE", "ROW_COUNT"}:
        subject = "Records"
    else:
        subject = v0.get("column") or tc0.category
    if cause:
        title = f"{subject}: {cause}"
    elif len(tests) == 1:
        title = tc0.title
    else:
        title = _summary_title(tests, v0)
    sev = min((t.severity or "MAJOR" for t, _, _ in tests), key=lambda s: SEVERITY_ORDER.get(s, 9))
    where = f"Jira {run.jira_key}" if run.jira_key else "standalone validation"
    lines = [
        f"Found by the S2T QA Agent ({where}, run {run.id}, execution {ex.id}).",
        "",
        "Failed tests:",
        *[f"- {t.id} {t.title}: {r.message}" for t, r, _ in tests],
        "",
        f"Expected: {r0.expected or '-'}",
        f"Actual: {r0.actual or '-'}",
    ]
    if rc0:
        lines += ["", "Root cause (verified by the agent, not AI):", f"- {rc0.get('summary', '')}"]
        for e in rc0.get("explanations") or []:
            lines.append(
                f"- {e['change']}: reproduces {e['explains']} of {e['of']} wrong values/records"
                f" and agrees with {e['consistent']} of {e['of_other']} others"
            )
        for t in (rc0.get("traced_records") or [])[:3]:
            lines.append(f"- Record {t['key']}: expected {t['expected']}, uploaded {t['actual']}")
            for s, rows in (t.get("source_rows") or {}).items():
                lines.append(
                    f"  source {s}: " + " | ".join(", ".join(f"{k}={x}" for k, x in row.items()) for row in mask_records(rows)[:2])
                )
    lines += [
        "",
        "Steps to reproduce:",
        f"- Open run {run.id} in the S2T QA Agent and run the tests {', '.join(t.id for t, _, _ in tests)}",
        "- Compare the uploaded target with the expected data for the records above",
    ]
    return title[:300], "\n".join(lines), sev, cause


def _summary_title(tests: list, v0: dict) -> str:
    """Title of a defect whose failed tests share a column or a record-level problem but no verified cause."""
    kinds = {(t.validation or {}).get("type") for t, _, _ in tests}
    n = f"{len(tests)} failed tests"
    if kinds & RECORD_TYPES:
        names = (("RECON_MISSING", "records missing from the target"), ("RECON_EXTRA", "unexpected records in the target"))
        what = [w for k, w in names if k in kinds]
        text = " and ".join(what) or "record counts or keys differ from the source"
        return f"{text[0].upper()}{text[1:]} ({n})"
    if kinds <= DUPLICATE_TYPES:
        return f"Duplicate records or keys in the target ({n})"
    if kinds <= SCHEMA_TYPES | {"COLUMN_TYPE"}:
        return f"Target columns do not match the expected layout ({n})"
    col = next(((t.validation or {}).get("column") for t, _, _ in tests if (t.validation or {}).get("column")), None) or v0.get("column")
    return f"{col}: values differ from the expected values ({n})" if col else f"{tests[0][0].title} ({n})"


def _merge_old(db: Session, run: QARun, ex: Execution, groups: dict, by_key: dict, actor: str) -> int:
    """Drafts from earlier runs, drafted one per test before failures were grouped, that a group now covers are
    discarded as merged; nothing posted to Jira or edited by a person is touched."""
    n = 0
    for d in db.scalars(select(Defect).where(Defect.run_id == run.id, Defect.status == "DRAFT", Defect.edited.is_(False))):
        if (d.source or "EXECUTION") != "EXECUTION" or d.group_key in groups:
            continue
        mine = set(d.test_case_ids or [])
        home = next((k for k, tests in groups.items() if mine and mine <= {t.id for t, _, _ in tests}), None)
        if home and by_key.get(home) is not None and by_key[home].id != d.id:
            d.status = "DISCARDED"
            _hist(d, actor, f"Merged into {by_key[home].id} (same problem)", ex.id)
            n += 1
    return n


def draft_for_execution(db: Session, run: QARun, ex: Execution, actor: str) -> dict:
    """Draft (or refresh) a defect per distinct cause of the execution's failures; verify the open ones."""
    fails = list(db.scalars(select(TestResult).where(TestResult.execution_id == ex.id, TestResult.status == "FAIL")))
    statuses = {r.test_case_id: r.status for r in db.scalars(select(TestResult).where(TestResult.execution_id == ex.id))}
    rcs = {
        f.test_case_id: (f.payload or {}).get("root_cause")
        for f in db.scalars(select(FailureAnalysis).where(FailureAnalysis.execution_id == ex.id))
    }
    tcs = {t.id: t for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id))}
    groups: dict[str, list] = {}
    for r in sorted(fails, key=lambda x: x.test_case_id):
        tc = tcs.get(r.test_case_id)
        if tc:
            groups.setdefault(_group_key(tc, rcs.get(tc.id)), []).append((tc, r, rcs.get(tc.id)))
    _merge_groups(groups)
    existing = {  # defects of the dev code check are verified by its rounds, not by runs on the uploaded data
        d.group_key: d for d in db.scalars(select(Defect).where(Defect.run_id == run.id)) if (d.source or "EXECUTION") == "EXECUTION"
    }
    created = updated = 0
    by_key: dict = {}
    for key, tests in groups.items():
        title, desc, sev, cause = _text(run, ex, tests)
        d = existing.get(key)
        if d is None:  # a defect already in Jira (or edited by a person) for these tests is kept, under the new key
            ids = {t.id for t, _, _ in tests}
            d = next(
                (
                    x
                    for x in existing.values()
                    if x.status in ("POSTED", "REOPENED") or (x.edited and x.status == "DRAFT")
                    if set(x.test_case_ids or []) & ids and x.group_key not in groups
                ),
                None,
            )
            if d is not None:
                existing.pop(d.group_key, None)
                d.group_key = key
                existing[key] = d
        by_key[key] = d
        if d is None:
            d = Defect(run_id=run.id, group_key=key, execution_id=ex.id, created_by=actor, title=title, description=desc, severity=sev)
            d.test_case_ids, d.likely_cause, d.history = [t.id for t, _, _ in tests], cause, []
            _hist(d, actor, "Drafted", ex.id)
            db.add(d)
            by_key[key] = d
            created += 1
            continue
        d.test_case_ids = sorted({*(d.test_case_ids or []), *(t.id for t, _, _ in tests)})
        d.execution_id = ex.id
        if d.status == "DISCARDED":
            continue
        if d.status == "FIXED":
            d.status = "REOPENED"
            _hist(d, actor, "Fails again: reopened", ex.id)
        if not d.edited and d.status in ("DRAFT", "REOPENED"):
            d.title, d.description, d.severity, d.likely_cause = title, desc, sev, cause
        _hist(d, actor, "Still failing", ex.id)
        updated += 1
    fixed = verify(db, run, ex, statuses, existing, set(groups), actor)
    db.flush()
    merged = _merge_old(db, run, ex, groups, by_key, actor)
    db.flush()
    audit(db, actor, "DEFECTS_DRAFTED", run.id, "EXECUTION", ex.id, created=created, updated=updated, fixed=fixed, merged=merged)
    return {"created": created, "updated": updated, "fixed": fixed, "merged": merged}


def verify(db: Session, run: QARun, ex: Execution, statuses: dict, existing: dict, failing_groups: set, actor: str) -> int:
    """An open defect whose tests all ran in this execution and passed is FIXED (verified by this execution)."""
    n = 0
    for key, d in existing.items():
        if d.status not in OPEN or key in failing_groups:
            continue
        ran = [statuses.get(t) for t in d.test_case_ids or []]
        if ran and all(s == "PASS" for s in ran):
            d.status = "FIXED"
            d.execution_id = ex.id
            _hist(d, actor, f"Verified fixed: all {len(ran)} test(s) pass", ex.id)
            n += 1
    return n


def listing(db: Session, run: QARun) -> list[Defect]:
    rank = {"REOPENED": 0, "DRAFT": 1, "POSTED": 2, "FIXED": 3, "DISCARDED": 4}
    return sorted(
        db.scalars(select(Defect).where(Defect.run_id == run.id)),
        key=lambda d: (rank.get(d.status, 9), SEVERITY_ORDER.get(d.severity, 9), d.created_at),
    )


def edit(db: Session, d: Defect, fields: dict, actor: str) -> Defect:
    if d.status == "POSTED" and {"title", "description"} & set(fields):
        raise DefectError(f"{d.id} is already in Jira as {d.jira_key}: edit it there", 409)
    for k in ("title", "description", "severity"):
        if k in fields and fields[k] is not None:
            setattr(d, k, fields[k])
            d.edited = True
    if fields.get("status"):
        if fields["status"] not in ("DRAFT", "DISCARDED"):
            raise DefectError("A defect can only be set back to DRAFT or DISCARDED here")
        if d.status == "POSTED":
            raise DefectError(f"{d.id} is in Jira as {d.jira_key}: close it there", 409)
        d.status = fields["status"]
    _hist(d, actor, "Edited" if not fields.get("status") else f"Set to {fields['status']}")
    audit(db, actor, "DEFECT_EDITED", d.run_id, "DEFECT", d.id, fields=sorted(fields))
    return d


def post(db: Session, run: QARun, d: Defect, actor: str, project: str, issue_type: str, confirmed_title: str) -> Defect:
    """Create the Jira issue. The caller confirms the exact title it showed; a changed defect is refused."""
    from .jira import JiraError, get_connector

    if d.status not in ("DRAFT", "REOPENED"):
        raise DefectError(f"{d.id} is {d.status.lower()}; only a draft or a reopened defect can be posted", 409)
    if confirmed_title != d.title:
        raise DefectError("The defect changed after it was shown: review it again before posting", 409)
    if not project:
        raise DefectError("Give the Jira project key to create the defect in")
    try:
        res = get_connector().create_issue(project.strip().upper(), d.title, d.description, issue_type or "Bug", run.jira_key or None)
    except JiraError as e:
        raise DefectError(f"Jira: {e}", 409 if e.code == "NOT_CONNECTED" else 502) from e
    d.status, d.jira_key, d.jira_url = "POSTED", res["key"], res["url"]
    _hist(d, actor, f"Posted to Jira as {res['key']}")
    audit(db, actor, "DEFECT_POSTED", run.id, "DEFECT", d.id, jira_key=res["key"], project=project)
    return d


def export_csv(defects: list[Defect]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Defect", "Status", "Severity", "Title", "Likely cause", "Tests", "Jira", "Description"])
    for d in defects:
        w.writerow([d.id, d.status, d.severity, d.title, d.likely_cause, " ".join(d.test_case_ids or []), d.jira_key or "", d.description])
    return buf.getvalue().encode("utf-8-sig")
