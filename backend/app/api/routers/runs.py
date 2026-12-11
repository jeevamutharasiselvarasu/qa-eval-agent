"""QA runs."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ...core.common import audit
from ...models import (
    AuditLog,
    ColumnMapping,
    Dataset,
    Defect,
    DevCheck,
    Execution,
    GoldenPack,
    QARun,
    Report,
    Requirement,
    RequirementGap,
    TestCase,
)
from ...services import approvals as approval_svc
from ...services import runs as run_svc
from ...services import target_spec
from ..deps import DB, Analyst, Viewer, get_run, row, wf

router = APIRouter()


class RunCreate(BaseModel):
    mode: Literal["JIRA", "STANDALONE"] = "JIRA"
    jira_key: str | None = Field(default=None, max_length=40)
    name: str = Field(default="", max_length=200)
    project: str = Field(default="default", max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    settings: dict[str, Any] = Field(default_factory=dict)


@router.post("/runs")
def create_run(body: RunCreate, db: DB, p: Analyst):
    if not p.can_access(body.project):
        raise HTTPException(403, "No access to project")
    run = wf(run_svc.create_run, db, (body.jira_key or "").strip() or None, p.user, body.project, body.name, body.settings, body.mode)
    return row(run)


@router.get("/runs")
def list_runs(db: DB, p: Viewer, q: str = "", status: str = "", mode: str = ""):
    stmt = select(QARun).order_by(QARun.created_at.desc())
    out = []
    for r in db.scalars(stmt):
        if not p.can_access(r.project):
            continue
        if q and q.lower() not in ((r.jira_key or "") + " " + r.name + " " + r.id).lower():
            continue
        if mode and (r.mode or "JIRA") != mode.upper():
            continue
        if status and r.status != status and r.exception_state != status:
            continue
        ex = db.scalars(select(Execution).where(Execution.run_id == r.id).order_by(Execution.created_at.desc())).all()
        out.append(
            row(
                r,
                {
                    "executions": [
                        {"id": e.id, "track": e.track, "status": e.status, "summary": e.summary, "ended_at": e.ended_at} for e in ex[:4]
                    ]
                },
            )
        )
    return out


@router.delete("/runs/{run_id}")
def delete_run(run_id: str, db: DB, p: Analyst):
    """Delete a run and everything in it. Allowed for the person who created it and for admins."""
    run = get_run(db, run_id, p)
    if run.created_by != p.user and not p.has("admin"):
        raise HTTPException(403, f"Only {run.created_by} (who created this run) or an admin can delete it")
    return wf(run_svc.delete_run, db, run, p.user)


@router.get("/runs/{run_id}")
def get_run_detail(run_id: str, db: DB, p: Viewer):
    run = get_run(db, run_id, p)
    c = lambda m, *w: db.scalar(select(func.count()).select_from(m).where(*w))  # noqa: E731
    if run.mode == "STANDALONE":
        from ...services import standalone

        spec = {"ready": False, "open_items": [], "columns": []}
        extra = {"standalone": standalone.status(db, run)}
    else:
        spec = target_spec.build_spec(db, run)
        extra = {}
    return row(
        run,
        {
            **extra,
            "requirements_ready": spec["ready"],
            "approvals": approval_svc.approval_state(db, run.id),
            "counts": {
                "requirements": c(Requirement, Requirement.run_id == run.id),
                "open_gaps": c(RequirementGap, RequirementGap.run_id == run.id, RequirementGap.status == "OPEN"),
                "open_items": len(spec["open_items"]),
                "target_columns": len(spec["columns"]),
                "sources": c(Dataset, Dataset.run_id == run.id, Dataset.role == "SOURCE"),
                "targets": c(Dataset, Dataset.run_id == run.id, Dataset.role == "TARGET"),
                "mappings": c(ColumnMapping, ColumnMapping.run_id == run.id),
                "test_cases": c(TestCase, TestCase.run_id == run.id),
                "executions": c(Execution, Execution.run_id == run.id),
                "reports": c(Report, Report.run_id == run.id),
                "defects_open": c(Defect, Defect.run_id == run.id, Defect.status.in_(("DRAFT", "POSTED", "REOPENED"))),
                "defects_posted": c(Defect, Defect.run_id == run.id, Defect.jira_key.is_not(None)),
                "audit_events": c(AuditLog, AuditLog.run_id == run.id),
            },
            # what the run's navigation shows next to each step and tool
            "last_execution": (
                lambda e: e and {"id": e.id, "status": e.status, **{k: (e.summary or {}).get(k, 0) for k in ("PASS", "FAIL", "ERROR")}}
            )(db.scalars(select(Execution).where(Execution.run_id == run.id).order_by(Execution.created_at.desc())).first()),
            "dev_check": (
                lambda d: (
                    d
                    and {
                        "round": d.round,
                        "pack_version": d.pack_version,
                        "status": d.status,
                        "failed": (d.summary or {}).get("FAIL", 0) + (d.summary or {}).get("ERROR", 0),
                    }
                )
            )(db.scalars(select(DevCheck).where(DevCheck.run_id == run.id).order_by(DevCheck.round.desc())).first()),
            "golden_pack": (lambda g: g and {"version": g.version, "origin": g.origin})(
                db.scalars(select(GoldenPack).where(GoldenPack.run_id == run.id).order_by(GoldenPack.version.desc())).first()
            ),
            "transformation_version": (lambda v: v and {"id": v.id, "version": v.version, "mode": v.mode, "origin": v.origin})(
                approval_svc.current_version(db, run.id)
            ),
        },
    )


class SettingsBody(BaseModel):
    settings: dict[str, Any]


@router.put("/runs/{run_id}/settings")
def update_settings(run_id: str, body: SettingsBody, db: DB, p: Analyst):
    run = get_run(db, run_id, p)
    allowed = set(run_svc.DEFAULT_SETTINGS)
    bad = set(body.settings) - allowed
    if bad:
        raise HTTPException(400, f"Unknown settings: {', '.join(sorted(bad))}")
    if "blank_is_null" in body.settings and not isinstance(body.settings["blank_is_null"], bool):
        raise HTTPException(400, "blank_is_null must be true or false")
    if "blank_allowed_columns" in body.settings and not (
        isinstance(body.settings["blank_allowed_columns"], list) and all(isinstance(c, str) for c in body.settings["blank_allowed_columns"])
    ):
        raise HTTPException(400, "blank_allowed_columns must be a list of column names")
    run.settings = {**(run.settings or {}), **body.settings}
    audit(db, p.user, "SETTINGS_UPDATED", run.id, "QA_RUN", run.id, settings=body.settings)
    if {"blank_is_null", "blank_allowed_columns"} & set(body.settings):  # the null checks are generated from them
        from .contract import _rebuild

        _rebuild(db, run, p.user)
    return run.settings
