"""Standalone validation (no Jira, one source and one target file): configuration, suggestions and schema analysis."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...services import standalone
from ..deps import DB, Analyst, Viewer, standalone_run

router = APIRouter()


class KeyPair(BaseModel):
    target: str = Field(max_length=200)
    source: str = Field(max_length=200)


class ColumnPair(BaseModel):
    target: str = Field(max_length=200)
    source: str = Field(default="", max_length=400)  # the source column, compared as it is
    # not supported without Jira; accepted only so that a request using them gets a clear explanation
    method: str = "DIRECT"
    expression: str = Field(default="", max_length=4000)
    python: str = Field(default="", max_length=8000)
    visual: dict[str, Any] | None = None
    compare: str = "AUTO"
    tolerance: float = Field(default=0.0, ge=0)
    trim: bool = False
    case_insensitive: bool = False


class Rule(BaseModel):
    id: str = Field(default="", max_length=16)
    kind: str = Field(max_length=32)
    column: str | None = Field(default=None, max_length=200)
    value: Any = None
    description: str = Field(default="", max_length=300)


class ConfigBody(BaseModel):
    sources: list[str] = Field(default_factory=list, max_length=50)
    combine: str = "SINGLE"  # not supported without Jira (one source only); explained on save
    keys: list[KeyPair] = Field(default_factory=list, max_length=10)
    lookup_keys: dict[str, list[str]] = Field(default_factory=dict)
    columns: list[ColumnPair] = Field(default_factory=list, max_length=2000)
    ignore_target: list[str] = Field(default_factory=list)
    ignore_source: list[str] = Field(default_factory=list)
    expected_types: dict[str, str] = Field(default_factory=dict)
    not_null: list[str] = Field(default_factory=list)
    checks: dict[str, bool] = Field(default_factory=dict)
    expected_delimiter: str = Field(default="", max_length=4)
    source_filter: str = Field(default="", max_length=2000)
    rules: list[Rule] = Field(default_factory=list, max_length=200)


def _call(fn, *a):
    try:
        return fn(*a)
    except standalone.ConfigError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/runs/{run_id}/standalone/config")
def config_get(run_id: str, db: DB, p: Viewer):
    """The saved configuration, or a suggestion (not used until saved) when nothing is saved yet."""
    run = standalone_run(db, run_id, p, "Validation configuration")
    if run.comparison:
        return {"saved": True, "config": run.comparison, "notes": [], **{"status": standalone.status(db, run)}}
    try:
        sug = standalone.suggest(db, run)
    except standalone.ConfigError as e:
        return {"saved": False, "config": None, "notes": [str(e)], "status": standalone.status(db, run)}
    notes = sug.pop("notes")
    return {"saved": False, "config": sug, "notes": notes, "status": standalone.status(db, run), "reuse": standalone.reusable(db, run)}


@router.get("/runs/{run_id}/standalone/suggestion")
def config_suggest(run_id: str, db: DB, p: Viewer):
    run = standalone_run(db, run_id, p, "Validation configuration")
    sug = _call(standalone.suggest, db, run)
    return {"config": sug, "notes": sug.pop("notes")}


@router.put("/runs/{run_id}/standalone/config")
def config_put(run_id: str, body: ConfigBody, db: DB, p: Analyst):
    """Save the configuration and build the test pack from it (no approval is needed for standalone runs)."""
    run = standalone_run(db, run_id, p, "Validation configuration")
    return _call(standalone.save, db, run, body.model_dump(), p.user)


@router.post("/runs/{run_id}/standalone/schema")
def schema_preview(run_id: str, db: DB, p: Viewer, body: ConfigBody | None = None):
    """Source vs target columns through a configuration (the saved one when no body is sent)."""
    run = standalone_run(db, run_id, p, "Schema analysis")
    cfg = body.model_dump() if body else None
    return standalone.schema_analysis(db, run, cfg)
