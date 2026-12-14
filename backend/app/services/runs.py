"""Run-level workflow operations (used by the API and by tests)."""

from __future__ import annotations

import shutil
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import SAFE_ALIAS, audit, clear_exception, record_error, run_dir, safe_filename, set_state, to_alias
from ..models import Dataset, DatasetProfile, JiraIssue, QARun, Requirement, RequirementGap
from . import mapping as mapping_svc
from .datasets import DatasetError, parse_file, profile_parquet, schema_fingerprint, store_upload
from .jira import JiraError, get_connector
from .requirements import persist_analysis, profile_gaps

DEFAULT_SETTINGS = {
    "default_numeric_tolerance": 0.0,
    "string_compare": {"trim": False, "case_insensitive": False},
    "max_evidence_rows": 200,
    "mask_sensitive_in_reports": True,
    "blank_is_null": True,  # null checks count blank text ('' or spaces) as null ...
    "blank_allowed_columns": [],  # ... except in these columns, where a blank is a valid value
}


class WorkflowError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


MODES = ("JIRA", "STANDALONE")


def create_run(
    db: Session,
    jira_key: str | None,
    actor: str,
    project: str = "default",
    name: str = "",
    settings: dict | None = None,
    mode: str = "JIRA",
) -> QARun:
    mode = (mode or "JIRA").upper()
    if mode not in MODES:
        raise WorkflowError(f"Unknown validation mode '{mode}'; use JIRA or STANDALONE")
    if mode == "JIRA":
        from .jira import validate_key

        if not jira_key:
            raise WorkflowError("A Jira ticket key is required for Jira-driven validation")
        key = validate_key(jira_key)
        default_name = f"{key} S2T validation"
    else:
        if jira_key:
            raise WorkflowError("A standalone run has no Jira ticket; leave the Jira key empty")
        key = ""
        if not name.strip():
            raise WorkflowError("Give the standalone run a name")
        default_name = name
    run = QARun(
        mode=mode,
        jira_key=key,
        project=project,
        name=name or default_name,
        created_by=actor,
        settings={**DEFAULT_SETTINGS, **(settings or {})},
    )
    db.add(run)
    db.flush()
    audit(db, actor, "RUN_CREATED", run.id, "QA_RUN", run.id, mode=mode, jira_key=key or None, project=project)
    return run


def require_mode(run: QARun, mode: str, what: str = "This step") -> None:
    """Server-side guard: Jira-only work is refused on standalone runs and vice versa (not just hidden in the UI)."""
    have = run.mode or "JIRA"
    if have != mode:
        hint = (
            "Standalone runs validate the uploaded files without Jira, requirements or transformation logic."
            if have == "STANDALONE"
            else "Jira-driven runs are configured through their requirements."
        )
        raise WorkflowError(f"{what} is only available for {mode.lower()} runs; run {run.id} is a {have.lower()} run. {hint}", 409)


def retrieve_jira(db: Session, run: QARun, actor: str) -> JiraIssue:
    require_mode(run, "JIRA", "Jira retrieval")
    set_state(db, run, "JIRA_RETRIEVAL_IN_PROGRESS", actor)
    try:
        doc = get_connector().fetch(run.jira_key)
    except JiraError as e:
        set_state(db, run, "JIRA_RETRIEVAL_FAILED", actor)
        record_error(db, run.id, "JIRA", f"{e.code}: {e}")
        raise WorkflowError(
            f"Jira retrieval failed ({e.code}): {e}", 502 if e.code in ("TIMEOUT", "UPSTREAM", "RATE_LIMITED") else 400
        ) from e
    for old in db.scalars(select(JiraIssue).where(JiraIssue.run_id == run.id)):
        db.delete(old)
    issue = JiraIssue(run_id=run.id, issue_key=doc.key, source=doc.source, payload=doc.to_dict())
    db.add(issue)
    clear_exception(db, run, {"JIRA_RETRIEVAL_FAILED"})
    set_state(db, run, "JIRA_RETRIEVED", actor)
    res = persist_analysis(
        db, run.id, {**doc.to_dict(), "_attachment_mapping": (run.settings or {}).get("attachment_mapping") or {}}, actor
    )
    db.flush()
    from .target_spec import apply_overrides

    apply_overrides(db, run.id, actor)  # in-app requirement edits survive re-retrieval
    issue.warnings = res.warnings
    set_state(db, run, "REQUIREMENTS_ANALYZED", actor)
    db.flush()
    _gap_state(db, run, actor)
    audit(
        db,
        actor,
        "JIRA_RETRIEVED",
        run.id,
        "JIRA_ISSUE",
        doc.key,
        source=doc.source,
        comments=len(doc.comments),
        attachments=len(doc.attachments),
    )
    return issue


def reanalyze_requirements(db: Session, run: QARun, actor: str) -> JiraIssue:
    """Read the retrieved ticket again (e.g. after a mapping sheet's columns were confirmed); Jira is not called."""
    issue = db.scalars(select(JiraIssue).where(JiraIssue.run_id == run.id).order_by(JiraIssue.retrieved_at.desc())).first()
    if not issue:
        raise WorkflowError("Retrieve the Jira ticket first", 409)
    doc = {**issue.payload, "_attachment_mapping": (run.settings or {}).get("attachment_mapping") or {}}
    res = persist_analysis(db, run.id, doc, actor)
    db.flush()
    from .target_spec import apply_overrides

    apply_overrides(db, run.id, actor)
    issue.warnings = res.warnings
    db.flush()
    _gap_state(db, run, actor)
    return issue


def _gap_state(db: Session, run: QARun, actor: str) -> None:
    open_gaps = db.scalars(select(RequirementGap).where(RequirementGap.run_id == run.id, RequirementGap.status == "OPEN")).first()
    if open_gaps:
        set_state(db, run, "REQUIREMENT_GAP", actor)
    else:
        clear_exception(db, run, {"REQUIREMENT_GAP"})


def upload_dataset(
    db: Session,
    run: QARun,
    tmp_path: Path,
    original_name: str,
    role: str,
    actor: str,
    label: str = "",
    alias: str = "",
    options: dict | None = None,
    source_uri: str | None = None,
) -> Dataset:
    if role not in ("SOURCE", "TARGET"):
        raise WorkflowError("role must be SOURCE or TARGET")
    fname = safe_filename(original_name)
    alias = alias or to_alias(label or fname)
    if not SAFE_ALIAS.match(alias):
        raise WorkflowError("Alias must be a valid identifier (letters, digits, underscore)")
    existing = list(db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role.in_(["SOURCE", "TARGET"]))))
    one_source = run.mode == "STANDALONE"  # validation without Jira: one source file, so a new one replaces it
    if role == "SOURCE" and not one_source and any(d.alias == alias and d.role == "SOURCE" for d in existing):
        raise WorkflowError(f"A source with alias '{alias}' already exists in this run", 409)
    up = run_dir(run.id, "uploads", role.lower())
    staged = up / f".staging_{fname}"
    shutil.move(str(tmp_path), staged)
    try:
        original, fp, size = store_upload(staged, up, fname)
    except Exception:
        staged.unlink(missing_ok=True)
        raise
    if any(d.fingerprint == fp and d.role == role for d in existing):
        original.chmod(0o640)
        original.unlink()
        what = "target" if role == "TARGET" else "source"
        raise WorkflowError(f"This file has exactly the same content as a {what} file already in this run, so nothing was changed", 409)
    out = run_dir(run.id, "normalized") / f"{role.lower()}_{alias}_{fp[7:19]}.parquet"
    try:
        parsed = parse_file(original, out, options or {})
    except DatasetError as e:
        set_state(db, run, "DATASET_PARSE_FAILED", actor)
        record_error(db, run.id, "UPLOAD", f"{e.code}: {e}")
        original.chmod(0o640)
        original.unlink(missing_ok=True)
        raise WorkflowError(f"{e.code}: {e}", 422) from e
    try:  # profile now, while the file is fresh and before anything is written, so "Read and profile" later only checks
        prof_data = profile_parquet(out)
    except Exception:  # noqa: BLE001 - profiled again by profile_all
        prof_data = None
    if role == "TARGET":
        for d in existing:
            if d.role == "TARGET":  # exactly one target per run: replace
                db.delete(d)
                audit(db, actor, "TARGET_REPLACED", run.id, "DATASET", d.id)
    if role == "SOURCE" and one_source:
        for d in existing:
            if d.role == "SOURCE":
                db.delete(d)
                audit(db, actor, "SOURCE_REPLACED", run.id, "DATASET", d.id)
    out.chmod(0o440)
    ds = Dataset(
        run_id=run.id,
        role=role,
        track="ACTUAL",
        alias=alias if role == "SOURCE" else "target",
        label=label or fname,
        filename=fname,
        file_format=parsed.file_format,
        sheet_name=parsed.sheet_name,
        size_bytes=size,
        original_path=str(original),
        source_uri=source_uri,
        parquet_path=str(out),
        fingerprint=fp,
        schema_fingerprint=schema_fingerprint(parsed.columns),
        row_count=parsed.row_count,
        columns=parsed.columns,
        parse_info={**(parsed.info or {}), "options": {k: v for k, v in (options or {}).items() if not k.startswith("_")}},
    )
    db.add(ds)
    db.flush()
    if prof_data is not None:
        db.add(DatasetProfile(dataset_id=ds.id, profile=_profile_record(ds, prof_data)))
    clear_exception(db, run, {"DATASET_PARSE_FAILED"})
    roles = {d.role for d in db.scalars(select(Dataset).where(Dataset.run_id == run.id))}
    if {"SOURCE", "TARGET"} <= roles:
        set_state(db, run, "DATASETS_UPLOADED", actor)
    audit(
        db,
        actor,
        "DATASET_UPLOADED",
        run.id,
        "DATASET",
        ds.id,
        role=role,
        alias=ds.alias,
        fingerprint=fp,
        rows=parsed.row_count,
        format=parsed.file_format,
    )
    return ds


def _profile_record(d: Dataset, p: dict) -> dict:
    return {**p, "file_name": d.filename, "format": d.file_format, "size_bytes": d.size_bytes, "sheet_name": d.sheet_name}


def profile_all(db: Session, run: QARun, actor: str) -> list[DatasetProfile]:
    dss = list(db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role.in_(["SOURCE", "TARGET"]))))
    if not any(d.role == "SOURCE" for d in dss) or not any(d.role == "TARGET" for d in dss):
        raise WorkflowError("Upload at least one source dataset and exactly one target dataset first")
    out = []
    profiles = {}
    try:
        for d in dss:
            # a stored file never changes, so a profile made at upload is reused; only a missing one is computed
            have = db.scalars(
                select(DatasetProfile).where(DatasetProfile.dataset_id == d.id).order_by(DatasetProfile.created_at.desc())
            ).first()
            if have and have.profile.get("columns") is not None:
                prof, p = have, {k: v for k, v in have.profile.items() if k not in ("file_name", "format", "size_bytes", "sheet_name")}
            else:
                for old in db.scalars(select(DatasetProfile).where(DatasetProfile.dataset_id == d.id)):
                    db.delete(old)
                p = profile_parquet(Path(d.parquet_path))
                prof = DatasetProfile(dataset_id=d.id, profile=_profile_record(d, p))
                db.add(prof)
            out.append(prof)
            if d.role == "SOURCE" and d.feeds_target:
                profiles[d.alias] = p
    except Exception as e:  # noqa: BLE001
        set_state(db, run, "PROFILE_FAILED", actor)
        record_error(db, run.id, "PROFILE", str(e))
        raise WorkflowError(f"Profiling failed: {e}", 500) from e
    clear_exception(db, run, {"PROFILE_FAILED"})
    set_state(db, run, "DATASETS_UPLOADED", actor)  # files uploaded at the same time may each have missed the other
    created = profile_gaps(db, run.id, profiles, {})
    set_state(db, run, "DATASETS_PROFILED", actor)
    _gap_state(db, run, actor)
    audit(db, actor, "DATASETS_PROFILED", run.id, "QA_RUN", run.id, datasets=len(out), new_gaps=created)
    return out


def generate_mappings(db: Session, run: QARun, actor: str):
    if not db.scalars(select(Requirement).where(Requirement.run_id == run.id)).first():
        raise WorkflowError("Retrieve Jira requirements first")
    if not db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "SOURCE")).first():
        raise WorkflowError("Upload source datasets first")
    from .target_spec import apply_overrides

    apply_overrides(db, run.id, actor)
    maps = mapping_svc.propose(db, run.id, actor)
    set_state(db, run, "MAPPING_GENERATED", actor)
    if any(m.status == "PROPOSED" and m.mapping_type != "UNMAPPED_SOURCE" for m in maps):
        set_state(db, run, "MAPPING_REVIEW_REQUIRED", actor)
    return maps


# ------------------------------------------------------------------ deleting a run
ACTIVE_EXECUTION = ("QUEUED", "RUNNING")


def delete_run(db: Session, run: QARun, actor: str) -> dict:
    """Delete a run with everything that belongs to it: datasets, requirements, SQL versions, test cases,
    executions, results, reports and the stored files. The audit log keeps its entries plus a RUN_DELETED entry,
    so the deletion itself stays traceable. A run with a queued or running execution cannot be deleted."""
    from sqlalchemy import delete as sa_delete

    from ..config import get_settings
    from ..models import AuditLog, Base, Execution

    if db.scalars(select(Execution).where(Execution.run_id == run.id, Execution.status.in_(ACTIVE_EXECUTION))).first():
        raise WorkflowError("This run has an execution in progress. Wait for it to finish (or cancel it) before deleting the run.", 409)
    summary = {"name": run.name, "mode": run.mode, "jira_key": run.jira_key or None, "status": run.status, "created_by": run.created_by}
    rid = run.id
    db.expunge(run)
    counts: dict[str, int] = {}
    tables = {t.name: t for t in Base.metadata.sorted_tables}
    for t in reversed(Base.metadata.sorted_tables):  # dependent rows first
        if t.name == AuditLog.__tablename__:
            continue
        if "run_id" in t.c:
            n = db.execute(sa_delete(t).where(t.c.run_id == rid)).rowcount
        else:  # rows that belong to the run through a parent row (results of an execution, profiles of a dataset, ...)
            n = 0
            for fk in t.foreign_keys:
                parent = tables.get(fk.column.table.name)
                if parent is not None and "run_id" in parent.c:
                    sub = select(fk.column).where(parent.c.run_id == rid)
                    n += db.execute(sa_delete(t).where(fk.parent.in_(sub))).rowcount
        if t.name == "qa_runs":
            n = db.execute(sa_delete(t).where(t.c.id == rid)).rowcount
        if n:
            counts[t.name] = n
    db.add(
        AuditLog(run_id=rid, actor=actor, action="RUN_DELETED", entity_type="QA_RUN", entity_id=rid, details={**summary, "rows": counts})
    )
    db.flush()
    root = get_settings().storage_dir / "runs" / rid

    def _writable(func, path, _exc):  # stored originals are read-only (on Windows they cannot be removed otherwise)
        import os
        import stat

        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)

    if root.is_dir():
        try:
            shutil.rmtree(root, onexc=_writable)
        except TypeError:  # Python < 3.12
            shutil.rmtree(root, onerror=_writable)
    return {"deleted": rid, "rows": counts}
