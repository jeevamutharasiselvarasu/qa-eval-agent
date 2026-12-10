"""Data coverage and synthetic test data: which data-validation test cases the uploaded data covers, and source and
target files that recreate the ones it does not (boundary values, negative values, error conditions, edge cases)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from ...core.common import audit
from ...services import coverage as coverage_svc
from ...services import synthetic
from ..deps import DB, Analyst, Viewer, get_run

router = APIRouter()


@router.post("/runs/{run_id}/synthetic-data/new-run")
def synthetic_new_run(run_id: str, db: DB, p: Analyst):
    """A new run with the same setup on the synthetic source files; upload your pipeline's output as its target."""
    run = get_run(db, run_id, p)
    try:
        new = synthetic.new_run(db, run, p.user)
    except synthetic.SyntheticError as e:
        raise HTTPException(409, str(e)) from e
    except Exception as e:  # noqa: BLE001 - e.g. Jira not reachable for the copied ticket
        msg = getattr(e, "args", [str(e)])[0]
        raise HTTPException(getattr(e, "status", 409), f"The new run could not be created: {msg}") from e
    db.commit()
    return {"run_id": new.id, "name": new.name, "mode": new.mode}


@router.get("/runs/{run_id}/data-coverage")
def data_coverage(run_id: str, db: DB, p: Viewer):
    """Validation test cases covered / not covered by the uploaded data, and the overall coverage (no run needed)."""
    return coverage_svc.data_coverage(db, get_run(db, run_id, p))


def _build(db, run_id: str, p) -> dict:
    run = get_run(db, run_id, p)
    try:
        out = synthetic.generate(db, run)
    except synthetic.SyntheticError as e:
        raise HTTPException(409, str(e)) from e
    c = out["summary"]["coverage"]
    audit(
        db,
        p.user,
        "SYNTHETIC_DATA_GENERATED",
        run_id,
        "RUN",
        run_id,
        not_covered=c["not_covered_by_current_data"],
        recreated=c["recreated_by_synthetic_data"],
        still_not_covered=c["still_not_covered"],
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
