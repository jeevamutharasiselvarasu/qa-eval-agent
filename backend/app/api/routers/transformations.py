"""SQL / Python / visual transformation versions: generate, validate, preview, approve."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...models import (
    Dataset,
    TransformationExecution,
    TransformationVersion,
)
from ...services import approvals as approval_svc
from ...services import mapping as mapping_svc
from ...services import studio, target_spec, testpack
from ...services.transform.contract import TransformationDefinition
from ...services.transform.engine import validate_definition
from ...services.transform.visual import PandasUnsupported, VisualSpecError, compile_visual, compile_visual_to_pandas
from ..deps import DB, Analyst, Approver, DecisionBody, Viewer, jira_run, row, wf

router = APIRouter()


class GenBody(BaseModel):
    mode: Literal["SQL", "PYTHON", "VISUAL"]
    instruction: str = Field(default="", max_length=4000)


class SaveBody(BaseModel):
    mode: Literal["SQL", "PYTHON", "VISUAL"]
    code: str = Field(default="", max_length=200_000)
    visual_spec: dict | None = None
    comment: str = Field(default="", max_length=2000)


class CodeBody(BaseModel):
    mode: Literal["SQL", "PYTHON", "VISUAL"]
    code: str = Field(default="", max_length=200_000)
    visual_spec: dict | None = None
    error: str = Field(default="", max_length=8000)


def _target_warnings(db, run_id: str, schema: list[dict]) -> list[str]:
    """Compare the transformation's output columns with the uploaded target's columns (advice only)."""
    tgt = db.scalars(select(Dataset).where(Dataset.run_id == run_id, Dataset.role == "TARGET")).first()
    if not tgt or not schema:
        return []
    out = {c["name"].upper() for c in schema}
    have = {c["name"].upper(): c["name"] for c in tgt.columns}
    missing = [n for k, n in have.items() if k not in out]
    extra = [c["name"] for c in schema if c["name"].upper() not in have]
    w = []
    if missing:
        w.append(f"The output has no column for target column(s) {', '.join(missing)}; their tests will report ERROR.")
    if extra:
        w.append(f"The output has column(s) that are not in the target file: {', '.join(extra)}.")
    return w


def _with_target_warnings(db, run_id: str, result: dict) -> dict:
    schema = result.get("output_schema") or []
    return {**result, "warnings": [*(result.get("warnings") or []), *_target_warnings(db, run_id, schema)]}


def _tv(db, run_id, version_id) -> TransformationVersion:
    v = db.get(TransformationVersion, version_id)
    if not v or v.transformation.run_id != run_id:
        raise HTTPException(404, "Transformation version not found")
    return v


@router.get("/runs/{run_id}/transformations")
def transformations(run_id: str, db: DB, p: Viewer):
    jira_run(db, run_id, p, "The SQL / transformation studio")
    t = approval_svc.primary_transformation(db, run_id)
    st = approval_svc.approval_state(db, run_id)["TRANSFORMATION"]
    if not t:
        return {"transformation": None, "versions": [], "current": None, "approval": st, "executions": []}
    vers = [row(v) for v in t.versions]
    execs = [
        row(e)
        for e in db.scalars(
            select(TransformationExecution)
            .where(TransformationExecution.run_id == run_id)
            .order_by(TransformationExecution.created_at.desc())
            .limit(20)
        )
    ]
    cur = approval_svc.current_version(db, run_id)
    live = None
    if cur:  # the files may have changed since the version was saved: check it against them again (no execution)
        live = _with_target_warnings(db, run_id, validate_definition(studio.definition(cur, run_id, studio.actual_inputs(db, run_id))))
    return {
        "transformation": row(t),
        "versions": vers,
        "current": next((v for v in vers if v["version"] == t.current_version), None),
        "current_check": live,
        "approval": st,
        "executions": execs,
    }


@router.get("/runs/{run_id}/transformations/schema")
def transformation_schema(run_id: str, db: DB, p: Viewer):
    jira_run(db, run_id, p, "The SQL / transformation studio")
    tgt = db.scalars(select(Dataset).where(Dataset.run_id == run_id, Dataset.role == "TARGET")).first()
    try:  # the visual definition the requirements-based SQL is built from (starting point of the Visual builder)
        draft, _ = mapping_svc.draft_visual_spec(db, run_id)
        draft = draft if draft.get("columns") else None
    except Exception:  # noqa: BLE001
        draft = None
    return {
        "sources": {a: d.columns for a, d in studio.actual_inputs(db, run_id).items()},
        "target": tgt.columns if tgt else [],
        "python_contract": "def transform(sources: dict[str, pandas.DataFrame]) -> pandas.DataFrame",
        "visual_draft": draft,
    }


@router.post("/runs/{run_id}/transformations/generate")
def transformation_generate(run_id: str, body: GenBody, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "The SQL / transformation studio")
    if not (body.instruction.strip() and approval_svc.current_version(db, run_id)):
        spec = target_spec.build_spec(db, run)
        if not spec["ready"]:
            raise HTTPException(
                409,
                f"The requirements are not complete ({len(spec['open_items'])} open item(s)): "
                + "; ".join(f"{i['ref']}: {i['message']}" for i in spec["open_items"][:5])
                + ". Edit them on the Requirements tab first.",
            )
    v = wf(studio.ai_generate, db, run, body.mode, body.instruction, p.user)
    if not body.instruction.strip():
        v.requirements_basis = target_spec.requirements_basis(db, run_id)
    from ...core.common import set_state

    set_state(db, run, "TRANSFORMATION_DESIGNED", p.user)
    testpack.rebuild_if_built(db, run, p.user)
    return row(v)


@router.post("/runs/{run_id}/transformations")
def transformation_save(run_id: str, body: SaveBody, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "The SQL / transformation studio")
    v = wf(studio.save_version, db, run.id, body.mode, body.code, body.visual_spec, "USER_WRITTEN", p.user, body.comment)
    from ...core.common import set_state

    set_state(db, run, "TRANSFORMATION_DESIGNED", p.user)
    testpack.rebuild_if_built(db, run, p.user)
    return row(v)


@router.post("/runs/{run_id}/transformations/validate")
def transformation_validate_draft(run_id: str, body: CodeBody, db: DB, p: Viewer):
    jira_run(db, run_id, p, "The SQL / transformation studio")
    defn = TransformationDefinition(
        "draft",
        run_id,
        body.mode,
        {a: Path(d.parquet_path) for a, d in studio.actual_inputs(db, run_id).items()},
        code=body.code,
        visual_spec=body.visual_spec,
    )
    return _with_target_warnings(db, run_id, validate_definition(defn))


@router.post("/runs/{run_id}/transformations/compile-visual")
def compile_visual_ep(run_id: str, body: CodeBody, db: DB, p: Viewer):
    jira_run(db, run_id, p, "The SQL / transformation studio")
    available = {a: [c["name"] for c in d.columns] for a, d in studio.actual_inputs(db, run_id).items()}
    try:
        sql = compile_visual(body.visual_spec or {}, available)
    except (VisualSpecError, KeyError, TypeError) as e:
        raise HTTPException(400, f"Visual definition error: {e}") from e
    out = {"sql": sql, "python": None, "python_error": None}
    if body.mode == "PYTHON":  # the pandas draft of the same definition (the SQL is always returned)
        try:
            out["python"] = compile_visual_to_pandas(body.visual_spec or {}, available)
        except (PandasUnsupported, KeyError, StopIteration, TypeError) as e:
            out["python_error"] = f"This visual definition uses a step the Python converter does not support ({e})."
    return out


@router.post("/runs/{run_id}/transformations/{version_id}/validate")
def transformation_validate(run_id: str, version_id: str, db: DB, p: Viewer):
    jira_run(db, run_id, p, "The SQL / transformation studio")
    v = _tv(db, run_id, version_id)
    return _with_target_warnings(db, run_id, validate_definition(studio.definition(v, run_id, studio.actual_inputs(db, run_id))))


class PreviewBody(BaseModel):
    limit: int = Field(default=100, ge=1, le=5000)


@router.post("/runs/{run_id}/transformations/{version_id}/preview")
def transformation_preview(run_id: str, version_id: str, body: PreviewBody, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "The SQL / transformation studio")
    v = _tv(db, run_id, version_id)
    if not v.validation.get("valid"):
        raise HTTPException(400, "This version failed safety/syntax validation and cannot be executed")
    return _with_target_warnings(db, run_id, studio.preview(db, run, v, p.user, body.limit))


@router.post("/runs/{run_id}/transformations/{version_id}/approve")
def transformation_approve(run_id: str, version_id: str, body: DecisionBody, db: DB, p: Approver):
    jira_run(db, run_id, p, "The SQL / transformation studio")
    v = _tv(db, run_id, version_id)
    cur = approval_svc.current_version(db, run_id)
    if cur.id != v.id:
        raise HTTPException(409, "Only the current version can be approved; restore it first")
    if body.decision == "APPROVED":
        live = validate_definition(studio.definition(v, run_id, studio.actual_inputs(db, run_id)))
        if not v.validation.get("valid") or not live["valid"]:
            msg = (live["errors"] or v.validation.get("errors") or [{"message": "validation failed"}])[0]["message"]
            raise HTTPException(400, f"A version that fails validation against the current files cannot be approved: {msg}")
    a = wf(approval_svc.decide, db, run_id, "TRANSFORMATION", body.decision, p.user, body.reason)
    return row(a)


class RestoreBody(BaseModel):
    version: int


@router.post("/runs/{run_id}/transformations/restore")
def transformation_restore(run_id: str, body: RestoreBody, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "The SQL / transformation studio")
    v = wf(studio.restore_version, db, run_id, body.version, p.user)
    testpack.rebuild_if_built(db, run, p.user)
    return row(v)


@router.post("/runs/{run_id}/transformations/explain")
def transformation_explain(run_id: str, body: CodeBody, db: DB, p: Viewer):
    run = jira_run(db, run_id, p, "The SQL / transformation studio")
    code = body.code
    if body.mode == "VISUAL":
        code = wf(compile_visual, body.visual_spec or {})
    return {"explanation": wf(studio.ai_explain, db, run, "SQL" if body.mode == "VISUAL" else body.mode, code)}


@router.post("/runs/{run_id}/transformations/fix")
def transformation_fix(run_id: str, body: CodeBody, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "The SQL / transformation studio")
    return wf(studio.ai_fix, db, run, body.mode, body.code, body.error)
