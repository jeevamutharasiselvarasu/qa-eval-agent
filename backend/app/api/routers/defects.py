"""Defects drafted from failed tests: list, edit, discard, export, and post to Jira after explicit confirmation."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...models import Defect, Execution
from ...services import defects as svc
from ..deps import DB, Analyst, Approver, Viewer, get_run, row

router = APIRouter()


def _defect(db, defect_id: str, p) -> Defect:
    d = db.get(Defect, defect_id)
    if not d:
        raise HTTPException(404, "Defect not found")
    get_run(db, d.run_id, p)  # access check
    return d


def _call(fn, *a):
    try:
        return fn(*a)
    except svc.DefectError as e:
        raise HTTPException(e.status, str(e)) from e


@router.get("/runs/{run_id}/defects")
def list_defects(run_id: str, db: DB, p: Viewer):
    return [row(d) for d in svc.listing(db, get_run(db, run_id, p))]


@router.post("/runs/{run_id}/defects/draft")
def draft(run_id: str, db: DB, p: Analyst):
    """Draft defects again from the latest finished execution (they are also drafted after every execution)."""
    run = get_run(db, run_id, p)
    ex = db.scalars(
        select(Execution)
        .where(Execution.run_id == run.id, Execution.status.in_(("COMPLETED", "PARTIAL_SUCCESS", "FAILED")))
        .order_by(Execution.created_at.desc())
    ).first()
    if not ex:
        raise HTTPException(409, "Run the tests first")
    out = svc.draft_for_execution(db, run, ex, p.user)
    db.commit()
    return out


class EditBody(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=30000)
    severity: str | None = Field(default=None, pattern="^(CRITICAL|MAJOR|MINOR)$")
    status: str | None = None


@router.patch("/defects/{defect_id}")
def edit(defect_id: str, body: EditBody, db: DB, p: Analyst):
    d = _defect(db, defect_id, p)
    _call(svc.edit, db, d, body.model_dump(exclude_none=True), p.user)
    db.commit()
    return row(d)


class PostBody(BaseModel):
    confirm: bool
    project: str = Field(max_length=32)
    issue_type: str = Field(default="Bug", max_length=64)
    title: str = Field(max_length=300)  # the title the person saw and confirmed


@router.post("/defects/{defect_id}/post")
def post(defect_id: str, body: PostBody, db: DB, p: Approver):
    """Create the Jira issue. Requires confirm=true and the exact title that was shown to the person."""
    if not body.confirm:
        raise HTTPException(400, "Posting needs an explicit confirmation")
    d = _defect(db, defect_id, p)
    run = get_run(db, d.run_id, p)
    _call(svc.post, db, run, d, p.user, body.project, body.issue_type, body.title)
    db.commit()
    return row(d)


@router.get("/runs/{run_id}/defects/export.csv")
def export(run_id: str, db: DB, p: Viewer):
    run = get_run(db, run_id, p)
    return Response(
        svc.export_csv([d for d in svc.listing(db, run) if d.status != "DISCARDED"]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{run.id}_defects.csv"'},
    )
