"""Scheduled regression runs of a QA run."""

from __future__ import annotations

import threading

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...core.common import audit
from ...models import Dataset, Schedule
from ...services import scheduler
from ..deps import DB, Analyst, Viewer, get_run, row

router = APIRouter()


class ScheduleBody(BaseModel):
    enabled: bool = True
    frequency: str = Field(default="DAILY", max_length=8)
    time: str = Field(default="06:00", max_length=5)
    days: list[str] = Field(default_factory=list, max_length=7)
    every_hours: int = 1


def _view(db, run) -> dict:
    sch = db.scalars(select(Schedule).where(Schedule.run_id == run.id)).first()
    dss = list(db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role.in_(("SOURCE", "TARGET")))))
    return {
        "schedule": row(sch) if sch else None,
        "from_storage": [{"alias": d.alias, "role": d.role, "uri": d.source_uri} for d in dss if d.source_uri],
        "uploaded": [{"alias": d.alias, "role": d.role, "file": d.filename} for d in dss if not d.source_uri],
    }


@router.get("/runs/{run_id}/schedule")
def get_schedule(run_id: str, db: DB, p: Viewer):
    return _view(db, get_run(db, run_id, p))


@router.put("/runs/{run_id}/schedule")
def put_schedule(run_id: str, body: ScheduleBody, db: DB, p: Analyst):
    run = get_run(db, run_id, p)
    try:
        scheduler.save(db, run, body.model_dump(), p.user)
    except scheduler.ScheduleError as e:
        raise HTTPException(400, str(e)) from e
    db.commit()
    return _view(db, run)


@router.delete("/runs/{run_id}/schedule")
def delete_schedule(run_id: str, db: DB, p: Analyst):
    run = get_run(db, run_id, p)
    sch = db.scalars(select(Schedule).where(Schedule.run_id == run.id)).first()
    if sch:
        db.delete(sch)
        audit(db, p.user, "SCHEDULE_REMOVED", run.id, "QA_RUN", run.id)
        db.commit()
    return _view(db, run)


@router.post("/runs/{run_id}/schedule/run-now")
def schedule_run_now(run_id: str, db: DB, p: Analyst):
    """Run the scheduled job once now (in the background); the result is added to the schedule's history."""
    run = get_run(db, run_id, p)
    if not db.scalars(select(Schedule).where(Schedule.run_id == run.id)).first():
        raise HTTPException(409, "Save a schedule first")

    def job():
        scheduler._record(run.id, scheduler.run_now(run.id, p.user))

    threading.Thread(target=job, daemon=True, name=f"schedule-now-{run.id}").start()
    return {"started": True}
