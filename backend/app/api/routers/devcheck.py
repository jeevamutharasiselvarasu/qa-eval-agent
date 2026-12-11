"""Dev code check: golden test pack, the developer's output or code, the comparison rounds, triage and defects.
Also the linked code repositories on the Settings page."""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...config import get_settings
from ...core.common import audit, run_dir
from ...models import Dataset, DevCheck, DevCode
from ...services import dbconn, devcheck, devcode, devsandbox, golden, packsql, repos
from ...services.approvals import current_version
from ..deps import DB, Admin, Analyst, Approver, Viewer, get_run

router = APIRouter()
RECORD_TYPES = {"RECON_MISSING", "RECON_EXTRA", "ROW_COUNT", "KEY_UNIQUE", "KEY_COVERAGE", "DUPLICATE_ROWS", "FILE_CHECK"}


def _call(fn, *a, **k):
    try:
        return fn(*a, **k)
    except (golden.GoldenError, devcheck.DevCheckError, repos.RepoError, dbconn.DbError) as e:
        raise HTTPException(e.status, str(e)) from e
    except devcode.CodeError as e:
        raise HTTPException(e.status, str(e)) from e


def _rounds(db, run) -> list[dict]:
    return [
        {
            "id": c.id,
            "round": c.round,
            "status": c.status,
            "method": c.method,
            "pack_version": c.pack_version,
            "commit": ((c.code or {}).get("origin") or {}).get("commit"),
            "ref": ((c.code or {}).get("origin") or {}).get("ref"),
            "output": (c.output or {}).get("file"),
            "summary": c.summary,
            "error": c.error,
            "created_by": c.created_by,
            "created_at": c.created_at,
        }
        for c in devcheck.checks(db, run)
    ]


def _code_view(c: DevCode | None) -> dict | None:
    if c is None:
        return None
    return {k: getattr(c, k) for k in ("id", "origin", "files", "kind", "dialect", "analysis", "created_by", "created_at")}


@router.get("/runs/{run_id}/dev-check")
def overview(run_id: str, db: DB, p: Viewer):
    run = get_run(db, run_id, p)
    cs = devcheck.checks(db, run)
    code = db.scalars(select(DevCode).where(DevCode.run_id == run.id).order_by(DevCode.created_at.desc())).first()
    return {
        "pack": golden.status(db, run),
        "rounds": _rounds(db, run),
        "latest": devcheck.view(db, run, cs[0]) if cs else None,
        "code": _code_view(code),
        "triage_labels": devcheck.TRIAGE,
        "dialects": devcode.DIALECTS,
        "repos": [
            {"name": r["name"], "label": r["label"], "repo": f"{r['owner']}/{r['repo']}", "default_branch": r.get("default_branch")}
            for r in repos.list_connections(db)
        ],
        "sandboxes": [
            {"name": c["name"], "label": c["label"], "dialect": dbconn.TYPES.get(c["type"], {}).get("dialect")}
            for c in dbconn.list_connections(db)
            if c.get("dev_sandbox")
        ],
        "load_scripts": packsql.DIALECTS,
    }


# ------------------------------------------------------------------ golden pack
@router.post("/runs/{run_id}/dev-check/pack")
def build_pack(run_id: str, db: DB, p: Analyst):
    run = get_run(db, run_id, p)
    _call(golden.build, db, run, p.user)
    db.commit()
    return golden.status(db, run)


@router.post("/runs/{run_id}/dev-check/pack/strength")
def pack_strength(run_id: str, db: DB, p: Analyst):
    """Plant typical bugs in the reference and count how many the pack catches."""
    run = get_run(db, run_id, p)
    pack = golden.latest(db, run)
    if not pack:
        raise HTTPException(404, "Generate the golden pack first")
    out = _call(golden.strength, db, run, pack)
    audit(db, p.user, "GOLDEN_PACK_STRENGTH", run.id, "GOLDEN_PACK", pack.id, caught=out["caught"], bugs=out["bugs"])
    db.commit()
    return golden.status(db, run)


@router.post("/runs/{run_id}/dev-check/pack/strengthen")
def pack_strengthen(run_id: str, db: DB, p: Analyst):
    """A new pack version with records that catch the bugs the current one misses."""
    run = get_run(db, run_id, p)
    _call(golden.strengthen, db, run, p.user)
    db.commit()
    return golden.status(db, run)


@router.get("/runs/{run_id}/dev-check/pack/download")
def download_pack(run_id: str, db: DB, p: Viewer, expected: bool = False):
    run = get_run(db, run_id, p)
    pack = golden.latest(db, run)
    if not pack:
        raise HTTPException(404, "Generate the golden pack first")
    data = golden.download(db, run, pack, expected)
    audit(db, p.user, "GOLDEN_PACK_DOWNLOADED", run.id, "GOLDEN_PACK", pack.id, with_expected=expected)
    db.commit()
    suffix = "full" if expected else "input"
    return Response(
        data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{run.id}_golden_pack_v{pack.version}_{suffix}.zip"'},
    )


@router.post("/runs/{run_id}/dev-check/pack/upload")
def upload_pack(run_id: str, db: DB, p: Analyst, file: UploadFile = File(...)):
    run = get_run(db, run_id, p)
    data = file.file.read(golden.MAX_EDITED_BYTES + 1)
    if len(data) > golden.MAX_EDITED_BYTES:
        raise HTTPException(413, "The edited pack is too large")
    _call(golden.upload_edited, db, run, data, p.user)
    db.commit()
    return golden.status(db, run)


@router.get("/runs/{run_id}/dev-check/pack/preview")
def preview_pack(run_id: str, db: DB, p: Viewer, table: str = Query(..., max_length=80), limit: int = Query(50, le=500)):
    run = get_run(db, run_id, p)
    pack = golden.latest(db, run)
    if not pack:
        raise HTTPException(404, "Generate the golden pack first")
    return _call(golden.preview, pack, table, limit)


# ------------------------------------------------------------------ the developer's output (any technology)
def _finish(db, run, chk) -> dict:
    db.commit()
    return devcheck.view(db, run, chk)


@router.post("/runs/{run_id}/dev-check/output")
def upload_output(
    run_id: str,
    db: DB,
    p: Analyst,
    file: UploadFile = File(...),
    delimiter: str = Form(""),
    sheet_name: str = Form(""),
    note: str = Form("", max_length=500),
):
    """The output of the developer's pipeline run on the golden pack (CSV, Excel, Parquet or JSON)."""
    from ...services.datasets import parse_file

    run = get_run(db, run_id, p)
    _call(devcheck.current_pack, db, run)
    s = get_settings()
    folder = run_dir(run.id, "devcheck", "uploads")
    name = Path(file.filename or "output.csv").name
    with tempfile.NamedTemporaryFile(delete=False, dir=folder, suffix=Path(name).suffix or ".csv") as tmp:
        size = 0
        while chunk := file.file.read(1 << 20):
            size += len(chunk)
            if size > s.max_upload_bytes:
                Path(tmp.name).unlink(missing_ok=True)
                raise HTTPException(413, "File exceeds the configured upload limit")
            tmp.write(chunk)
    src = Path(tmp.name)
    opts = {k: v for k, v in {"delimiter": "\t" if delimiter == "\\t" else delimiter, "sheet_name": sheet_name}.items() if v}
    try:
        parsed = parse_file(src, src.with_suffix(".parquet"), opts)
    except Exception as e:  # noqa: BLE001 - shown to the person
        raise HTTPException(400, f"The output could not be read: {str(e).splitlines()[0][:300]}") from e
    output = {"file": name, "from": "UPLOAD", "note": note, "parse_info": parsed.info or {}}
    chk = _call(devcheck.run_check, db, run, parsed.parquet_path, output, p.user, "OUTPUT")
    return _finish(db, run, chk)


class SqlOutput(BaseModel):
    connection: str = Field(max_length=48)
    table: str = Field(default="", max_length=400)
    query: str = Field(default="", max_length=20000)
    note: str = Field(default="", max_length=500)


@router.post("/runs/{run_id}/dev-check/output/sql")
def output_from_sql(run_id: str, body: SqlOutput, db: DB, p: Analyst):
    """The output table in the development database (read once, read-only)."""
    run = get_run(db, run_id, p)
    _call(devcheck.current_pack, db, run)
    path, name, facts = _call(dbconn.snapshot, db, body.model_dump(), run_dir(run.id, "devcheck", "uploads"))
    output = {"file": f"{body.connection}: {body.table or 'query'}", "from": "DATABASE", "note": body.note, "parse_info": {}}
    chk = _call(devcheck.run_check, db, run, path, output, p.user, "OUTPUT")
    return _finish(db, run, chk)


# ------------------------------------------------------------------ the developer's code (SQL / dbt, run here)
def _sources_info(db, run, pack) -> dict:
    ds = {d.alias: d for d in db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "SOURCE"))}
    out = {}
    for t in pack.summary.get("tables", []):
        d = ds.get(t["alias"])
        names = [t["alias"], Path(t["file"]).stem]
        if d is not None:
            names += [d.label or "", Path(d.filename or "").stem]
        out[t["alias"]] = {"names": [n for n in names if n], "columns": [c["name"] for c in t.get("columns", [])]}
    return out


def _target_names(db, run) -> list[str]:
    t = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
    return [n for n in ([t.alias, t.label, Path(t.filename or "").stem] if t else []) if n] + ["target", "output"]


def _new_code(db, run, p, files: list[devcode.CodeFile], origin: dict, kind: str = "", dialect: str = "") -> dict:
    pack = _call(devcheck.current_pack, db, run)
    kind = kind or devcode.guess_kind(files)
    dialect = dialect or devcode.guess_dialect(files)
    code = DevCode(
        run_id=run.id,
        origin=origin,
        files=[{"path": f.path, "sha256": f.sha256, "lines": f.text.count("\n") + 1} for f in files],
        kind=kind,
        dialect=dialect,
        created_by=p.user,
        analysis={},
    )
    db.add(code)
    db.flush()
    devcode.save_files(run_dir(run.id, "devcode", code.id), files)
    script = _call(devcode.parse, files, kind, dialect)
    code.analysis = devcode.analysis(script, _sources_info(db, run, pack), _target_names(db, run))
    audit(db, p.user, "DEV_CODE_READ", run.id, "DEV_CODE", code.id, origin=origin, files=len(files), kind=kind, dialect=dialect)
    db.commit()
    return _code_view(code)


@router.post("/runs/{run_id}/dev-check/code/upload")
def code_upload(run_id: str, db: DB, p: Analyst, files: list[UploadFile] = File(...), kind: str = Form(""), dialect: str = Form("")):
    run = get_run(db, run_id, p)
    items = []
    for f in files[:50]:
        raw = f.file.read(devcode.MAX_TOTAL_BYTES + 1)
        if len(raw) > devcode.MAX_TOTAL_BYTES:
            raise HTTPException(413, f"{f.filename} is larger than 20 MB")
        items.append((f.filename or "code.sql", raw))
    code_files = _call(devcode.read_uploads, items)
    return _new_code(db, run, p, code_files, {"kind": "UPLOAD", "names": [f.filename for f in files[:50]]}, kind, dialect)


class PasteBody(BaseModel):
    sql: str = Field(min_length=1, max_length=2_000_000)
    name: str = Field(default="pasted.sql", max_length=120)
    kind: str = Field(default="", max_length=8)
    dialect: str = Field(default="", max_length=16)


@router.post("/runs/{run_id}/dev-check/code/paste")
def code_paste(run_id: str, body: PasteBody, db: DB, p: Analyst):
    run = get_run(db, run_id, p)
    name = body.name if body.name.lower().endswith(".sql") else body.name + ".sql"
    files = _call(devcode.read_uploads, [(name, body.sql.encode())])
    return _new_code(db, run, p, files, {"kind": "PASTE"}, body.kind, body.dialect)


class RepoBody(BaseModel):
    connection: str = Field(max_length=48)
    ref: str = Field(default="", max_length=200)
    paths: list[str] = Field(min_length=1, max_length=300)
    kind: str = Field(default="", max_length=8)
    dialect: str = Field(default="", max_length=16)


@router.post("/runs/{run_id}/dev-check/code/repo")
def code_repo(run_id: str, body: RepoBody, db: DB, p: Analyst):
    run = get_run(db, run_id, p)
    c = _call(repos.client, db, body.connection)
    sha, files = _call(repos.fetch, c, body.ref, body.paths)
    cfg = c.cfg
    origin = {
        "kind": "REPO",
        "connection": body.connection,
        "provider": cfg["provider"],
        "repo": f"{cfg['owner']}/{cfg['repo']}" if cfg["provider"] != "azure" else f"{cfg['owner']}/{cfg['project']}/{cfg['repo']}",
        "ref": body.ref or cfg.get("default_branch") or "",
        "commit": sha,
    }
    return _new_code(db, run, p, files, origin, body.kind, body.dialect)


def _code(db, run, code_id: str) -> DevCode:
    c = db.get(DevCode, code_id)
    if not c or c.run_id != run.id:
        raise HTTPException(404, "Code not found")
    return c


class AnalyzeBody(BaseModel):
    kind: str = Field(max_length=8)
    dialect: str = Field(max_length=16)


@router.post("/runs/{run_id}/dev-check/code/{code_id}/analyze")
def code_analyze(run_id: str, code_id: str, body: AnalyzeBody, db: DB, p: Analyst):
    """Read the code again as another kind (SQL / dbt) or dialect."""
    run = get_run(db, run_id, p)
    code = _code(db, run, code_id)
    pack = _call(devcheck.current_pack, db, run)
    files = devcode.load_files(run_dir(run.id, "devcode", code.id), code.files)
    script = _call(devcode.parse, files, body.kind, body.dialect)
    code.kind, code.dialect = body.kind, body.dialect
    code.analysis = devcode.analysis(script, _sources_info(db, run, pack), _target_names(db, run))
    db.commit()
    return _code_view(code)


@router.get("/runs/{run_id}/dev-check/code/{code_id}/file")
def code_file(run_id: str, code_id: str, db: DB, p: Viewer, path: str = Query(..., max_length=300)):
    run = get_run(db, run_id, p)
    code = _code(db, run, code_id)
    if path not in {f["path"] for f in code.files}:
        raise HTTPException(404, "File not found")
    return {"path": path, "text": run_dir(run.id, "devcode", code.id).joinpath(*path.split("/")).read_text(encoding="utf-8")}


class RunCodeBody(BaseModel):
    mapping: dict[str, str] = Field(default_factory=dict)
    output: str = Field(max_length=400)
    engine: str = Field(default="local", pattern="^(local|database)$")  # here (in memory) or a development database
    connection: str = Field(default="", max_length=48)  # the sandbox connection, for engine=database
    case_insensitive: bool | None = None  # text compared ignoring case (default: as the dialect's databases do)


def _reference_sql(db, run) -> str | None:
    if (run.mode or "JIRA") == "STANDALONE":
        return None
    v = current_version(db, run.id)
    if not v:
        return None
    if v.mode == "SQL":
        return v.code
    if v.mode == "VISUAL":
        try:
            from ...services.transform.visual import compile_visual

            return compile_visual(v.visual_spec or {})
        except Exception:  # noqa: BLE001
            return None
    return None


@router.post("/runs/{run_id}/dev-check/code/{code_id}/run")
def code_run(run_id: str, code_id: str, body: RunCodeBody, db: DB, p: Analyst):
    """Run the code on the golden pack and compare its output: here, in memory (default), or in a temporary schema of a
    development database an admin marked as a sandbox (the database's own behaviour, exactly)."""
    run = get_run(db, run_id, p)
    code = _code(db, run, code_id)
    pack = _call(devcheck.current_pack, db, run)
    files = devcode.load_files(run_dir(run.id, "devcode", code.id), code.files)
    script = _call(devcode.parse, files, code.kind, code.dialect)
    if script.errors:
        raise HTTPException(400, script.errors[0])
    paths = golden.paths(pack)
    meta = {
        "origin": code.origin,
        "kind": code.kind,
        "dialect": code.dialect,
        "mapping": body.mapping,
        "output": body.output,
        "files": code.files,
        "engine": body.engine,
        "connection": body.connection if body.engine == "database" else None,
        "case_insensitive": body.case_insensitive,
    }
    out = run_dir(run.id, "devcode", code.id) / f"output_{pack.version}.parquet"
    cfg = None
    if body.engine == "database":
        cfg = _call(dbconn.get_connection, db, body.connection)
        if not cfg.get("dev_sandbox"):
            raise HTTPException(403, f"'{body.connection}' is not marked as a development sandbox (Settings → Database connections)")
        audit(db, p.user, "DEV_CODE_RUN_ON_DATABASE", run.id, "DEV_CODE", code.id, connection=body.connection)
        db.commit()
    try:
        if cfg is not None:
            res = devsandbox.run(cfg, script, body.mapping, body.output, paths["sources"], paths["expected"], out)
        else:
            res = devcode.run(
                script, body.mapping, body.output, paths["sources"], paths["expected"], out, case_insensitive=body.case_insensitive
            )
    except (devcode.CodeError, dbconn.DbError) as e:
        chk = _call(devcheck.failed_check, db, run, p.user, "CODE", str(e), code, meta)
        return _finish(db, run, chk)
    meta["log"] = res.log[-200:]
    meta["dialect_notes"] = [] if cfg is not None else devcode.dialect_notes(script)
    ref_sql = _reference_sql(db, run)

    def locator(col, v):
        column = col if (v or {}).get("type") not in RECORD_TYPES else None
        return devcode.locate(script, body.output, column, v or {}, ref_sql)

    output = {
        "file": f"output of {body.output.split(':', 1)[-1]}",
        "from": "CODE",
        "rows": res.rows,
        "seconds": res.seconds,
        "parse_info": {},
    }
    chk = _call(devcheck.run_check, db, run, out, output, p.user, "CODE", code, meta, locator)
    return _finish(db, run, chk)


# ------------------------------------------------------------------ rounds, triage, defects
@router.get("/runs/{run_id}/dev-check/rounds/{check_id}")
def get_round(run_id: str, check_id: str, db: DB, p: Viewer):
    run = get_run(db, run_id, p)
    c = db.get(DevCheck, check_id)
    if not c or c.run_id != run.id:
        raise HTTPException(404, "Round not found")
    return devcheck.view(db, run, c)


class TriageBody(BaseModel):
    decision: str = Field(max_length=24)
    note: str = Field(default="", max_length=4000)


@router.put("/runs/{run_id}/dev-check/triage/{test_case_id}")
def triage(run_id: str, test_case_id: str, body: TriageBody, db: DB, p: Approver):
    """A QA lead's decision on a failure: developer defect, reference error or unclear requirement."""
    run = get_run(db, run_id, p)
    _call(devcheck.decide, db, run, test_case_id, body.decision, body.note, p.user)
    db.commit()
    latest = devcheck.checks(db, run)
    return devcheck.view(db, run, latest[0])


@router.post("/runs/{run_id}/dev-check/defects")
def draft_defects(run_id: str, db: DB, p: Analyst):
    run = get_run(db, run_id, p)
    out = _call(devcheck.draft_defects, db, run, p.user)
    db.commit()
    return out


# ------------------------------------------------------------------ Settings: linked repositories
class RepoConnBody(BaseModel):
    provider: str = Field(max_length=16)
    base_url: str = Field(default="", max_length=300)
    owner: str = Field(default="", max_length=100)
    project: str = Field(default="", max_length=100)
    repo: str = Field(default="", max_length=100)
    default_branch: str = Field(default="", max_length=200)
    username: str = Field(default="", max_length=200)
    token: str = Field(default="", max_length=2000)  # write-only: never returned


@router.get("/settings/repos")
def list_repos(db: DB, p: Analyst):
    return {"connections": repos.list_connections(db), "providers": {k: v["label"] for k, v in repos.PROVIDERS.items()}}


@router.put("/settings/repos/{name}")
def save_repo(name: str, body: RepoConnBody, db: DB, p: Admin):
    out = _call(repos.save_connection, db, name, body.model_dump(), p.user)
    db.commit()
    return out


@router.delete("/settings/repos/{name}")
def delete_repo(name: str, db: DB, p: Admin):
    _call(repos.delete_connection, db, name, p.user)
    db.commit()
    return {"deleted": name}


@router.post("/settings/repos/{name}/test")
def test_repo(name: str, db: DB, p: Analyst):
    return _call(lambda: repos.client(db, name).test())


@router.get("/settings/repos/{name}/files")
def repo_files(name: str, db: DB, p: Analyst, ref: str = Query("", max_length=200), under: str = Query("", max_length=300)):
    def go():
        c = repos.client(db, name)
        sha = c.resolve(ref)
        return {"commit": sha, "ref": ref or c.cfg.get("default_branch") or "", "files": c.list_files(sha, under)}

    return _call(go)
