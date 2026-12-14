"""The business key in words, with the table on each side, for both modes.

A key column is always shown as a pair: the target column (in the target file) and the source column it comes from
(in its source file). Standalone runs take the pair from the saved configuration; Jira-driven runs take the target
columns from the accepted business-key requirement and the source column from that column's accepted mapping."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import ColumnMapping, Dataset, QARun, Requirement


def table_name(d: Dataset | None) -> str:
    """How a file is named as a table: a source by its alias (as in the SQL), the target by its file name."""
    if d is None:
        return "?"
    return Path(d.filename).stem if d.role == "TARGET" else d.alias


def _files(db: Session, run_id: str) -> tuple[list[Dataset], Dataset | None]:
    ds = list(db.scalars(select(Dataset).where(Dataset.run_id == run_id, Dataset.role.in_(["SOURCE", "TARGET"]))))
    return [d for d in ds if d.role == "SOURCE"], next((d for d in ds if d.role == "TARGET"), None)


def key_pairs(db: Session, run: QARun, keys: list | None = None) -> list[dict]:
    """[{target, target_table, source, source_table}] for the run's key (or the given standalone keys)."""
    sources, target = _files(db, run.id)
    ttable = table_name(target)
    if run.mode == "STANDALONE":
        src = sources[0] if sources else None
        ks = keys if keys is not None else (run.comparison or {}).get("keys") or []
        return [{"target": k["target"], "target_table": ttable, "source": k["source"], "source_table": table_name(src)} for k in ks]
    reqs = [r for r in db.scalars(select(Requirement).where(Requirement.run_id == run.id)) if r.status == "ACCEPTED"]
    key_req = next((r for r in reqs if r.kind == "BUSINESS_KEY"), None) or next((r for r in reqs if r.kind == "UNIQUE_KEY"), None)
    cols = list(keys if keys is not None else (key_req.spec.get("columns", []) if key_req else []))
    maps = {
        (m.target_column or "").upper(): m
        for m in db.scalars(select(ColumnMapping).where(ColumnMapping.run_id == run.id, ColumnMapping.status == "ACCEPTED"))
        if m.target_column
    }
    out = []
    for c in cols:
        m = maps.get(str(c).upper())
        src = (m.source_columns or [None])[0] if m else None
        st, sc = src.split(".", 1) if src and "." in src else (None, src)
        out.append({"target": c, "target_table": ttable, "source": sc, "source_table": st})
    return out


def describe(pairs: list[dict]) -> str:
    """'target customer_dim_target.CUST_ID ↔ source customers_source.CUSTOMER_ID' (+ for a composite key)."""
    return " + ".join(
        f"target {p['target_table']}.{p['target']} ↔ "
        + (
            f"source {p['source_table']}.{p['source']}"
            if p.get("source") and p.get("source_table")
            else f"source {p['source']}"
            if p.get("source")
            else "no source column"
        )
        for p in pairs
    )
