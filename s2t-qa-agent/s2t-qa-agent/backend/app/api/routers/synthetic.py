"""Synthetic test data (Jira runs): source and target files that contain the negative and edge cases of the test pack."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from ...core.common import audit
from ...services import synthetic
from ..deps import DB, Analyst, jira_run

router = APIRouter()
WHAT = "Synthetic test data"


def _build(db, run_id: str, p) -> dict:
    run = jira_run(db, run_id, p, WHAT)
    try:
        out = synthetic.generate(db, run)
    except synthetic.SyntheticError as e:
        raise HTTPException(409, str(e)) from e
    s = out["summary"]
    audit(
        db, p.user, "SYNTHETIC_DATA_GENERATED", run_id, "RUN", run_id, version=s["version"], covered=s["covered"], of=s["edge_case_tests"]
    )
    db.commit()
    return out


@router.post("/runs/{run_id}/synthetic-data")
def synthetic_summary(run_id: str, db: DB, p: Analyst):
    return _build(db, run_id, p)["summary"]


@router.get("/runs/{run_id}/synthetic-data/download")
def synthetic_download(run_id: str, db: DB, p: Analyst):
    out = _build(db, run_id, p)
    return Response(
        out["zip"],
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{run_id}_synthetic_test_data.zip"'},
    )
