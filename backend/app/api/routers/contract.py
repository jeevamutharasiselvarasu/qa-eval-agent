"""Target data contract: upload, view and remove the agreed target structure (schema sheet or CREATE TABLE)."""

from __future__ import annotations

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select

from ...core.common import audit
from ...models import Dataset
from ...services import contract as contract_svc
from ..deps import DB, Analyst, Viewer, get_run

router = APIRouter()
MAX_BYTES = 2_000_000


def _view(db, run) -> dict:
    c = run.target_contract
    if not c:
        return {"contract": None}
    tgt = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
    have = {x["name"].upper(): x for x in (tgt.columns if tgt else [])}
    cols = [
        {
            **col,
            "declared_as": contract_svc.describe(col),
            "in_target": col["name"].upper() in have if tgt else None,
            "target_type": have.get(col["name"].upper(), {}).get("type"),
        }
        for col in c["columns"]
    ]
    return {"contract": {**c, "columns": cols}, "target_file": tgt.filename if tgt else None}


def _rebuild(db, run, actor: str) -> None:
    """Keep a built test pack in step with the contract (the verification tests come from it)."""
    if run.test_pack_basis is None:
        return
    if run.mode == "STANDALONE":
        from ...services import standalone

        standalone.after_data_change(db, run, actor)
        return
    from ...core.common import record_error
    from ...services import testpack

    try:
        testpack.build(db, run, actor)
    except Exception as e:  # noqa: BLE001 - leave the pack marked stale; the UI offers a rebuild
        record_error(db, run.id, "TEST_PACK", f"Automatic test-pack rebuild failed: {e}")


@router.get("/runs/{run_id}/contract")
def get_contract(run_id: str, db: DB, p: Viewer):
    return _view(db, get_run(db, run_id, p))


@router.post("/runs/{run_id}/contract")
async def upload_contract(run_id: str, db: DB, p: Analyst, file: UploadFile = File(...)):
    run = get_run(db, run_id, p)
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "The contract file is larger than 2 MB")
    try:
        c = contract_svc.parse(file.filename or "contract", data)
    except contract_svc.ContractError as e:
        raise HTTPException(422, str(e)) from e
    run.target_contract = c
    audit(db, p.user, "TARGET_CONTRACT_SET", run.id, "QA_RUN", run.id, file=c["file"], columns=len(c["columns"]))
    _rebuild(db, run, p.user)
    db.commit()
    return _view(db, run)


@router.delete("/runs/{run_id}/contract")
def delete_contract(run_id: str, db: DB, p: Analyst):
    run = get_run(db, run_id, p)
    if run.target_contract:
        audit(db, p.user, "TARGET_CONTRACT_REMOVED", run.id, "QA_RUN", run.id, file=run.target_contract.get("file"))
        run.target_contract = None
        _rebuild(db, run, p.user)
        db.commit()
    return {"contract": None}


@router.get("/contract-template")
def template(p: Viewer):
    return Response(
        contract_svc.TEMPLATE,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="target_data_contract_template.csv"'},
    )
