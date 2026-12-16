"""Jira retrieval, requirements, open questions and the target specification."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...core.common import audit
from ...models import (
    ColumnMapping,
    JiraIssue,
    LLMCall,
    Requirement,
    RequirementGap,
)
from ...services import runs as run_svc
from ...services import target_spec
from ..deps import DB, Analyst, Viewer, after_change, jira_run, row, wf

router = APIRouter()


@router.post("/runs/{run_id}/jira/retrieve")
def jira_retrieve(run_id: str, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "Jira requirements")
    try:
        issue = run_svc.retrieve_jira(db, run, p.user)
    except run_svc.WorkflowError as e:
        db.commit()  # persist failure state + error detail
        raise HTTPException(e.status, str(e)) from e
    if db.scalars(select(ColumnMapping).where(ColumnMapping.run_id == run_id)).first():  # existing run: re-derive
        after_change(db, run, p.user)
    return row(issue)


@router.get("/runs/{run_id}/jira")
def jira_get(run_id: str, db: DB, p: Viewer):
    jira_run(db, run_id, p, "Jira requirements")
    i = db.scalars(select(JiraIssue).where(JiraIssue.run_id == run_id)).first()
    return row(i) if i else None


@router.get("/runs/{run_id}/requirements")
def requirements(run_id: str, db: DB, p: Viewer):
    jira_run(db, run_id, p, "Jira requirements")
    i = db.scalars(select(JiraIssue).where(JiraIssue.run_id == run_id)).first()
    return {
        "requirements": [row(r) for r in db.scalars(select(Requirement).where(Requirement.run_id == run_id).order_by(Requirement.id))],
        "gaps": [row(g) for g in db.scalars(select(RequirementGap).where(RequirementGap.run_id == run_id).order_by(RequirementGap.id))],
        "warnings": i.warnings if i else [],
        "llm_calls": [row(c) for c in db.scalars(select(LLMCall).where(LLMCall.run_id == run_id))],
    }


class ReqPatch(BaseModel):
    status: Literal["ACCEPTED", "REJECTED", "PROPOSED"] | None = None
    description: str | None = Field(default=None, max_length=2000)
    spec: dict | None = None


@router.patch("/runs/{run_id}/requirements/{req_id}")
def patch_requirement(run_id: str, req_id: str, body: ReqPatch, db: DB, p: Analyst):
    jira_run(db, run_id, p, "Jira requirements")
    r = db.get(Requirement, {"id": req_id, "run_id": run_id})
    if not r:
        raise HTTPException(404, "Requirement not found")
    changed = {}
    if body.status:
        changed["status"] = (r.status, body.status)
        r.status = body.status
    if body.description is not None and body.description != r.description:
        changed["description"] = (r.description, body.description)
        r.description, r.provenance = body.description, "USER_CONFIRMED"
    if body.spec is not None and body.spec != r.spec:
        changed["spec"] = (r.spec, body.spec)
        r.spec, r.provenance = body.spec, "USER_CONFIRMED"
    if body.status == "ACCEPTED" and r.provenance in ("AI_INFERRED", "MODEL_INFERRED"):
        r.provenance = "USER_CONFIRMED"
    r.version += 1
    audit(db, p.user, "REQUIREMENT_UPDATED", run_id, "REQUIREMENT", req_id, changes=changed)
    return row(r)


class Clarification(BaseModel):
    gap_id: str
    clarification: str = Field(default="", max_length=4000)
    status: Literal["OPEN", "CLARIFIED", "ACCEPTED_LIMITATION", "BLOCKED"]


@router.post("/runs/{run_id}/requirements/clarifications")
def clarify(run_id: str, body: Clarification, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "Jira requirements")
    g = db.get(RequirementGap, {"id": body.gap_id, "run_id": run_id})
    if not g:
        raise HTTPException(404, "Gap not found")
    if body.status in ("CLARIFIED", "ACCEPTED_LIMITATION") and not body.clarification.strip():
        raise HTTPException(400, "A clarification or limitation note is required")
    g.clarification, g.status, g.updated_by = body.clarification, body.status, p.user
    audit(db, p.user, "GAP_UPDATED", run_id, "REQUIREMENT_GAP", g.id, status=body.status, clarification=body.clarification)
    db.flush()
    run_svc._gap_state(db, run, p.user)
    if db.scalars(select(ColumnMapping).where(ColumnMapping.run_id == run_id)).first():
        after_change(db, run, p.user)
    return row(g)


@router.get("/runs/{run_id}/target-spec")
def target_spec_get(run_id: str, db: DB, p: Viewer):
    return target_spec.build_spec(db, jira_run(db, run_id, p, "Jira requirements"))


class GapResolution(BaseModel):
    status: Literal["OPEN", "CLARIFIED", "ACCEPTED_LIMITATION"] = "CLARIFIED"
    note: str = Field(default="", max_length=4000)


class ColumnRuleBody(BaseModel):
    expression: str = Field(max_length=4000)
    note: str = Field(default="", max_length=2000)
    resolve: dict[str, GapResolution] = Field(default_factory=dict)


@router.put("/runs/{run_id}/target-spec/columns/{target}")
def target_spec_column(run_id: str, target: str, body: ColumnRuleBody, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "Jira requirements")
    sync = wf(
        target_spec.edit_column, db, run, target, body.expression, p.user, {k: v.model_dump() for k, v in body.resolve.items()}, body.note
    )
    return {"sync": sync, "spec": target_spec.build_spec(db, run)}


class JoinPair(BaseModel):
    left: str  # a column of the left table
    right: str  # the matching column of the right table


class JoinRule(BaseModel):
    type: str
    left: str
    right: str
    keys: list[str] = Field(default_factory=list)  # the same column name in both tables
    pairs: list[JoinPair] = Field(default_factory=list)  # left / right columns when the names differ


class FilterRule(BaseModel):
    dataset: str
    column: str
    op: str = "="
    value: str


class TableRulesBody(BaseModel):
    key: list[str] | None = None
    joins: list[JoinRule] | None = None
    filters: list[FilterRule] | None = None
    defaults: dict[str, str | int | float | None] | None = None
    resolve: dict[str, GapResolution] = Field(default_factory=dict)


@router.put("/runs/{run_id}/target-spec/table-rules")
def target_spec_table(run_id: str, body: TableRulesBody, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "Jira requirements")
    data = body.model_dump()
    data["resolve"] = {k: v.model_dump() for k, v in body.resolve.items()}
    sync = wf(target_spec.edit_table, db, run, data, p.user)
    return {"sync": sync, "spec": target_spec.build_spec(db, run)}


class AnswerBody(BaseModel):
    status: Literal["OPEN", "CLARIFIED", "ACCEPTED_LIMITATION"]
    note: str = Field(default="", max_length=4000)


@router.post("/runs/{run_id}/target-spec/questions/{gap_id}")
def target_spec_answer(run_id: str, gap_id: str, body: AnswerBody, db: DB, p: Analyst):
    run = jira_run(db, run_id, p, "Jira requirements")
    sync = wf(target_spec.answer_question, db, run, gap_id, body.status, body.note, p.user)
    return {"sync": sync, "spec": target_spec.build_spec(db, run)}


class SyncBody(BaseModel):
    force: bool = False


@router.post("/runs/{run_id}/target-spec/sync")
def target_spec_sync(run_id: str, db: DB, p: Analyst, body: SyncBody = SyncBody()):
    """Generate the SQL from the requirements if they are complete (force=True regenerates a hand-edited version)."""
    run = jira_run(db, run_id, p, "Jira requirements")
    target_spec.refresh(db, run, p.user)
    sync = wf(target_spec.sync_sql, db, run, p.user, body.force)
    return {"sync": sync, "spec": target_spec.build_spec(db, run)}


# ------------------------------------------------------------------ attachments of the ticket
@router.get("/runs/{run_id}/attachments")
def attachments(run_id: str, db: DB, p: Viewer):
    """What was read from each attachment: mapping sheets (with the columns used), rules found, skipped files."""
    from ...services import attachments as att_svc

    run = jira_run(db, run_id, p, "Jira attachments")
    return {"attachments": att_svc.overview(db, run), "roles": att_svc.ROLE_LABEL}


class SheetChoice(BaseModel):
    sheet: str = Field(max_length=200)
    use: bool = True
    header_row: int | None = Field(default=None, ge=0, le=5000)
    roles: dict[str, str] = Field(default_factory=dict)
    target_table: str | None = Field(default=None, max_length=200)


@router.put("/runs/{run_id}/attachments/{att_id}/mapping")
def confirm_mapping(run_id: str, att_id: str, body: SheetChoice, db: DB, p: Analyst):
    """Confirm or correct how a mapping sheet is read; the requirements are read again from the ticket."""
    from ...services import attachments as att_svc

    run = jira_run(db, run_id, p, "Jira attachments")
    bad = set(body.roles) - set(att_svc.ROLES)
    if bad:
        raise HTTPException(400, f"Unknown column role(s): {', '.join(sorted(bad))}")
    if body.use and ("target_column" not in body.roles or not ({"source_column", "rule"} & set(body.roles))):
        raise HTTPException(400, "Choose at least the target column, and the source column or the rule column")
    items = {a["id"]: a for a in att_svc.overview(db, run)}
    a = items.get(att_id)
    sh = next((s for s in (a or {}).get("sheets") or [] if s["name"] == body.sheet), None)
    if not sh:
        raise HTTPException(404, "Attachment sheet not found")
    choice = body.model_dump()
    if body.use:
        if body.header_row is None or body.header_row >= len(sh["grid"]):
            raise HTTPException(400, "Choose the header row (one of the first 40 rows)")
        header = sh["grid"][body.header_row]
        missing = [c for c in body.roles.values() if c not in header]
        if missing:
            raise HTTPException(400, f"Not in the header row: {', '.join(missing)}")
    settings = dict(run.settings or {})
    m = dict(settings.get("attachment_mapping") or {})
    m[f"{att_id}::{body.sheet}"] = choice
    settings["attachment_mapping"] = m
    run.settings = settings
    wf(run_svc.reanalyze_requirements, db, run, p.user)
    audit(db, p.user, "ATTACHMENT_MAPPING_CONFIRMED", run.id, "JIRA_ATTACHMENT", att_id, sheet=body.sheet, use=body.use, roles=body.roles)
    after_change(db, run, p.user)
    db.commit()
    return {"attachments": att_svc.overview(db, run), "roles": att_svc.ROLE_LABEL}


@router.get("/runs/{run_id}/attachments/{att_id}/sql")
def attachment_sql(run_id: str, att_id: str, db: DB, p: Viewer):
    """A SQL file attached to the ticket: shown as a hint only (the reference SQL is built from the requirements)."""
    from ...services import attachments as att_svc

    run = jira_run(db, run_id, p, "Jira attachments")
    return wf(att_svc.sql_text, db, run, att_id)
