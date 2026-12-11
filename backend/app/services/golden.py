"""Golden test pack: generated source tables with at least one record for every test case, plus the expected output.

The pack is the fixed input of the dev code check (devcheck.py). The expected output is produced from the
requirements side only: the reference SQL (Jira runs) or the saved configuration (standalone runs) is run on the
generated sources. The developer's code never influences it. Each planted record is tagged with the situation it
creates (boundary value, null, duplicate, unmatched record, record that fails the filter ...), and every
test case's situation is looked up in the pack so the coverage of the pack is known before anything is compared.

Files (run folder golden/<pack id>/):
  sources/<file>.csv        the generated source files (named like the uploaded ones)
  parquet/<alias>.parquet   the same, as read back through the upload parser
  expected.parquet / .csv   the expected output
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from pathlib import Path

import duckdb
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlglot import exp

from ..core.common import audit, run_dir, sha256_obj
from ..models import Dataset, GoldenPack, QARun, TestCase
from . import coverage as cov
from . import synthetic
from .approvals import approval_state, current_version
from .datasets import parse_file
from .synthetic import _csv_name, _q, _write_csv

MAX_EDITED_ROWS = 200_000
MAX_EDITED_BYTES = 50 * 1024 * 1024


class GoldenError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _lit(p) -> str:
    return "'" + str(p).replace("'", "''") + "'"


def _standalone(run: QARun) -> bool:
    return (run.mode or "JIRA") == "STANDALONE"


def active_tests(db: Session, run: QARun) -> list[TestCase]:
    return sorted(
        (t for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id)) if t.status != "REJECTED" and t.state != "EXCLUDED"),
        key=lambda t: t.id,
    )


def basis(db: Session, run: QARun) -> str:
    """What the pack is built from: the test pack's inputs (requirements, data, SQL / configuration) and its tests."""
    from . import standalone, testpack

    inputs = standalone.basis(db, run) if _standalone(run) else testpack.basis(db, run)
    tests = [[t.id, t.validation] for t in active_tests(db, run)]
    return sha256_obj({"inputs": inputs, "tests": tests})


def latest(db: Session, run: QARun) -> GoldenPack | None:
    return db.scalars(select(GoldenPack).where(GoldenPack.run_id == run.id).order_by(GoldenPack.version.desc())).first()


def pack_dir(pack: GoldenPack) -> Path:
    return run_dir(pack.run_id, "golden", pack.id)


def paths(pack: GoldenPack) -> dict:
    d = pack_dir(pack)
    return {
        "sources": {t["alias"]: d / "parquet" / f"{t['alias']}.parquet" for t in pack.summary.get("tables", [])},
        "expected": d / "expected.parquet",
        "expected_csv": d / "expected_csv.parquet",
        "files": {"src_" + t["alias"]: {**(t.get("parse_info") or {}), "file": t["file"]} for t in pack.summary.get("tables", [])},
    }


def blockers(db: Session, run: QARun) -> list[str]:
    from . import testpack

    out = []
    ps = testpack.status(db, run)
    if not ps.get("built"):
        out.append("Build the test pack first (Test cases step): the golden pack needs a record for each test case")
    elif ps.get("stale"):
        out.append("The test pack is out of date: rebuild it on the Test cases step first")
    if not _standalone(run) and not current_version(db, run.id):
        out.append("There is no reference SQL yet: complete the requirements first")
    srcs = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "SOURCE")).first()
    tgt = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
    if not srcs or not tgt:
        out.append("Upload the source and target files first: the pack copies their structure (not their records)")
    return out


def status(db: Session, run: QARun) -> dict:
    p = latest(db, run)
    b = blockers(db, run)
    out = {"built": p is not None, "blockers": b, "can_build": not b}
    if p:
        out.update(
            {
                "id": p.id,
                "version": p.version,
                "origin": p.origin,
                "created_by": p.created_by,
                "created_at": p.created_at,
                "stale": p.basis != basis(db, run),
                "sql_version": p.sql_version,
                **p.summary,
            }
        )
    return out


# ------------------------------------------------------------------ building
def _expected(db: Session, run: QARun, parquet: dict[str, Path], out: Path) -> None:
    """Run the requirements side (reference SQL / standalone configuration) on the pack sources."""
    if _standalone(run):
        from . import standalone as sa

        try:
            cfg = sa.normalize(db, run, run.comparison)
        except sa.ConfigError as e:
            raise GoldenError(str(e)) from e
        with duckdb.connect(":memory:") as c:
            for a, p in parquet.items():
                c.execute(f"CREATE VIEW {_q('src_' + a)} AS SELECT * FROM read_parquet({_lit(p)})")
            c.execute(f"COPY ({sa.expected_sql(cfg)}) TO {_lit(out)} (FORMAT PARQUET)")
        return
    from .transform.contract import TransformationDefinition
    from .transform.engine import execute

    v = current_version(db, run.id)
    defn = TransformationDefinition(
        transformation_id=v.transformation_id,
        qa_run_id=run.id,
        mode=v.mode,
        inputs={a: p for a, p in parquet.items() if a in (v.input_aliases or list(parquet))},
        code=v.code,
        visual_spec=v.visual_spec,
        version=v.version,
        content_hash=v.content_hash,
        execution_configuration={"timeout_s": 120},
    )
    res = execute(defn, out)
    if res.status != "SUCCESS":
        raise GoldenError("The reference SQL could not run on the pack: " + "; ".join(e.message for e in res.errors)[:800])


def _materialize(db: Session, run: QARun, pack: GoldenPack, sources: dict[str, tuple[str, bytes, str]]) -> dict:
    """Write the source CSVs (alias -> (file name, bytes, delimiter)), read them back, produce the expected output.
    Returns the summary (without coverage)."""
    d = pack_dir(pack)
    (d / "sources").mkdir(exist_ok=True)
    (d / "parquet").mkdir(exist_ok=True)
    parquet: dict[str, Path] = {}
    tables = []
    for alias, (fname, data, delim) in sources.items():
        src = d / "sources" / fname
        src.write_bytes(data)
        parsed = parse_file(src, d / "parquet" / f"{alias}.parquet", {"delimiter": delim})
        parquet[alias] = parsed.parquet_path
        tables.append(
            {
                "alias": alias,
                "file": fname,
                "rows": parsed.row_count,
                "columns": parsed.columns,
                "parse_info": {
                    k: v for k, v in (parsed.info or {}).items() if k in ("delimiter", "header", "DateFormat", "TimestampFormat")
                },
            }
        )
    exp_path = d / "expected.parquet"
    _expected(db, run, parquet, exp_path)
    target = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
    with duckdb.connect(":memory:") as c:
        c.execute(f"CREATE VIEW o AS SELECT * FROM read_parquet({_lit(exp_path)})")
        cols = [{"name": r[0], "type": r[1]} for r in c.execute("DESCRIBE o").fetchall()]
        n = c.execute("SELECT COUNT(*) FROM o").fetchone()[0]
        c.execute(f"COPY (SELECT * FROM o ORDER BY ALL NULLS LAST) TO {_lit(d / 'expected.csv')} (HEADER, DELIMITER ',')")
    # the expected output as a CSV file reads back: a CSV cannot tell a blank from a null, so a CSV output is compared
    # with this copy (blank and null read the same way on both sides)
    parse_file(d / "expected.csv", d / "expected_csv.parquet", {"delimiter": ","})
    return {
        "mode": run.mode or "JIRA",
        "tables": tables,
        "expected": {"file": _csv_name(target) if target else "expected.csv", "rows": n, "columns": cols},
    }


def _coverage(db: Session, run: QARun, pack: GoldenPack) -> dict:
    """Which test cases find their situation in the pack (verification tests check structure: always covered)."""
    tcs = active_tests(db, run)
    p = paths(pack)
    scoped = {t.id: t.validation["scope"]["sql"] for t in tcs if cov.of(t) == cov.VALIDATION and (t.validation or {}).get("scope")}
    counts = cov.scope_counts(p["sources"], scoped) if scoped else {}
    rows = pack.summary.get("expected", {}).get("rows", 0)
    per, gaps = {}, []
    for t in tcs:
        scope = (t.validation or {}).get("scope")
        if cov.of(t) == cov.VERIFICATION:
            per[t.id] = {"records": None, "situation": "structure of the output", "covered": True}
            continue
        if scope:
            n = counts.get(t.id, 0)
            ok = isinstance(n, int) and n > 0
            per[t.id] = {
                "records": n if isinstance(n, int) else None,
                "situation": scope.get("desc", ""),
                "covered": ok,
                "why": "" if ok else (n if isinstance(n, str) else "no record in the pack has this situation"),
            }
        else:
            per[t.id] = {
                "records": rows,
                "situation": "whole output",
                "covered": rows > 0,
                "why": "" if rows else "the expected output is empty",
            }
        if not per[t.id]["covered"]:
            gaps.append({"test_case": t.id, "title": t.title, "situation": per[t.id]["situation"], "why": per[t.id]["why"]})
    covered = sum(1 for v in per.values() if v["covered"])
    return {"coverage": {"test_cases": len(per), "covered": covered, "not_covered": len(per) - covered}, "per_test": per, "gaps": gaps}


def _new_pack(db: Session, run: QARun, actor: str, origin: str) -> GoldenPack:
    n = db.scalar(select(func.max(GoldenPack.version)).where(GoldenPack.run_id == run.id)) or 0
    v = None if _standalone(run) else current_version(db, run.id)
    pack = GoldenPack(
        run_id=run.id,
        version=n + 1,
        basis=basis(db, run),
        origin=origin,
        sql_version=v.version if v else None,
        sql_hash=v.content_hash if v else None,
        created_by=actor,
        summary={},
        records=[],
    )
    db.add(pack)
    db.flush()
    return pack


def _sql_approved(db: Session, run: QARun) -> bool | None:
    if _standalone(run):
        return None
    return approval_state(db, run.id).get("TRANSFORMATION", {}).get("status") == "APPROVED"


def build(db: Session, run: QARun, actor: str) -> GoldenPack:
    b = blockers(db, run)
    if b:
        raise GoldenError(b[0])
    try:
        g = synthetic.Builder(db, run)
        g.build()
    except synthetic.SyntheticError as e:
        raise GoldenError(str(e)) from e
    pack = _new_pack(db, run, actor, "GENERATED")
    sources = {}
    for a, t in g.tables.items():
        d = g.inputs[a]
        delim = (d.parse_info or {}).get("delimiter") or ","
        delim = delim if delim in (",", ";", "|", "\t") else ","
        sources[a] = (_csv_name(d), _write_csv(t.cols, t.rows, delim), delim)
    summary = _materialize(db, run, pack, sources)
    pack.records = g.records
    pack.summary = summary
    kinds = ("Boundary value", "Negative value", "Error condition", "Edge case")
    pack.summary = {
        **summary,
        "records": {k: sum(1 for r in g.records if r["kind"] == k) for k in kinds},
        "planted": len(g.records),
        "sql_approved": _sql_approved(db, run),
    }
    pack.summary = {**pack.summary, **_coverage(db, run, pack)}
    audit(
        db,
        actor,
        "GOLDEN_PACK_BUILT",
        run.id,
        "GOLDEN_PACK",
        pack.id,
        version=pack.version,
        covered=pack.summary["coverage"]["covered"],
        of=pack.summary["coverage"]["test_cases"],
    )
    return pack


def upload_edited(db: Session, run: QARun, data: bytes, actor: str) -> GoldenPack:
    """A person's edited copy of the pack (the downloaded zip with rows added or changed in sources/)."""
    base = latest(db, run)
    if not base:
        raise GoldenError("Generate the golden pack first, then download it, edit the source files and upload them")
    b = blockers(db, run)
    if b:
        raise GoldenError(b[0])
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise GoldenError("Upload the pack as a .zip file (the downloaded pack with edited files in sources/)", 400) from e
    by_name = {t["file"].lower(): t for t in base.summary.get("tables", [])}
    found: dict[str, tuple[str, bytes, str]] = {}
    total = 0
    for info in z.infolist():
        name = info.filename.replace("\\", "/")
        if info.is_dir() or not name.lower().startswith("sources/"):
            continue
        fname = name.split("/")[-1]
        t = by_name.get(fname.lower())
        if not t:
            raise GoldenError(f"{name} is not one of the pack's source files ({', '.join(x['file'] for x in by_name.values())})", 400)
        total += info.file_size
        if total > MAX_EDITED_BYTES:
            raise GoldenError("The edited pack is too large (more than 50 MB of source files)", 413)
        raw = z.read(info)
        delim = (t.get("parse_info") or {}).get("delimiter") or ","
        header = next(csv.reader(io.StringIO(raw.decode("utf-8-sig", errors="replace").split("\n", 1)[0]), delimiter=delim), [])
        want = [c["name"] for c in t["columns"]]
        if [h.strip() for h in header] != want:
            raise GoldenError(f"{fname}: keep the columns as they are ({', '.join(want)}); add or change rows only", 400)
        if raw.count(b"\n") > MAX_EDITED_ROWS:
            raise GoldenError(f"{fname} has more than {MAX_EDITED_ROWS:,} rows: a golden pack should stay small", 413)
        found[t["alias"]] = (t["file"], raw, delim)
    if not found:
        raise GoldenError("The zip has no source files: put the edited CSV files in a folder called sources/", 400)
    old = pack_dir(base) / "sources"
    for t in base.summary.get("tables", []):  # files that were not edited stay as they were
        if t["alias"] not in found:
            delim = (t.get("parse_info") or {}).get("delimiter") or ","
            found[t["alias"]] = (t["file"], (old / t["file"]).read_bytes(), delim)
    pack = _new_pack(db, run, actor, "EDITED")
    try:
        summary = _materialize(db, run, pack, found)
    except (duckdb.Error, ValueError) as e:
        raise GoldenError(f"The edited files could not be read: {str(e).splitlines()[0][:300]}", 400) from e
    pack.records = list(base.records or [])  # tags of the planted records that are still there
    pack.summary = {
        **summary,
        "records": base.summary.get("records", {}),
        "planted": base.summary.get("planted", 0),
        "edited_from": base.version,
        "sql_approved": _sql_approved(db, run),
    }
    pack.summary = {**pack.summary, **_coverage(db, run, pack)}
    audit(db, actor, "GOLDEN_PACK_EDITED", run.id, "GOLDEN_PACK", pack.id, version=pack.version, from_version=base.version)
    return pack


README = """Golden test pack {version} of run {run} ({name})

What this is
  Small source tables generated by the S2T QA Agent with at least one record for every test case
  (boundary values, nulls, blanks, duplicates, unmatched records, records that fail the filter ...).

What to do
  1. Load the files in sources/ into your development environment, as the tables your pipeline reads.
  2. Run your pipeline / code on them, unchanged.
  3. Export the output table with its columns as they are (CSV, Excel or Parquet).
  4. Upload that file on the Dev code check tab of the run. The agent compares it with the expected output,
     test case by test case.

Files
  sources/        the input tables (CSV)
  load/           the same tables as SQL scripts (CREATE TABLE + INSERT) for SQL Server, Snowflake, PostgreSQL,
                  MySQL and Databricks: one run loads the pack into schema qa_pack, with blanks, nulls, dates and
                  accents exactly as the agent uses them. Point your pipeline's source tables at them.
{expected_line}  manifest.csv    the planted records and the situation each one creates
  coverage.csv    the test cases and how many records of the pack they look at
"""


def download(db: Session, run: QARun, pack: GoldenPack, with_expected: bool) -> bytes:
    d = pack_dir(pack)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for t in pack.summary.get("tables", []):
            z.write(d / "sources" / t["file"], f"sources/{t['file']}")
        if with_expected:
            z.write(d / "expected.csv", f"expected/{pack.summary.get('expected', {}).get('file', 'expected.csv')}")
        m = io.StringIO()
        w = csv.writer(m, lineterminator="\n")
        w.writerow(["file", "row", "key", "kind", "situation"])
        for r in pack.records or []:
            w.writerow([r.get("file"), r.get("row"), r.get("key"), r.get("kind"), r.get("case")])
        z.writestr("manifest.csv", m.getvalue())
        c = io.StringIO()
        w = csv.writer(c, lineterminator="\n")
        w.writerow(["test_case", "title", "situation", "records_in_pack", "covered"])
        tcs = {t.id: t for t in active_tests(db, run)}
        for tid, v in (pack.summary.get("per_test") or {}).items():
            w.writerow(
                [tid, tcs[tid].title if tid in tcs else "", v.get("situation"), v.get("records"), "yes" if v.get("covered") else "no"]
            )
        z.writestr("coverage.csv", c.getvalue())
        z.writestr(
            "README.txt",
            README.format(
                version=f"v{pack.version}",
                run=run.id,
                name=run.name,
                expected_line="  expected/       the expected output (keep it from the developer if the check must stay blind)\n"
                if with_expected
                else "",
            ),
        )
        z.writestr("pack.json", json.dumps({"run": run.id, "pack": pack.id, "version": pack.version}, indent=2))
        from . import packsql

        srcs = paths(pack)["sources"]
        head = f"Golden test pack v{pack.version} of run {run.id}: load it, run your pipeline on it, upload the output"
        for dialect, fname in packsql.FILES.items():
            z.writestr(f"load/{fname}", packsql.load_script(srcs, dialect, head))
    return buf.getvalue()


def preview(pack: GoldenPack, table: str, limit: int = 50) -> dict:
    from .datasets import preview_rows

    p = paths(pack)
    path = p["expected"] if table == "__expected__" else p["sources"].get(table)
    if path is None or not path.exists():
        raise GoldenError(f"The pack has no table '{table}'", 404)
    return preview_rows(path, limit=limit, mask=pack.origin != "GENERATED")  # generated records hold no real data


# ------------------------------------------------------------------ pack strength (mutation testing)
STRENGTH_MAX = 80


def reference_sql(db: Session, run: QARun) -> str | None:
    """The requirements side as one DuckDB query over the pack sources (aliases, or src_<alias> in standalone runs)."""
    if _standalone(run):
        from . import standalone as sa

        try:
            return sa.expected_sql(sa.normalize(db, run, run.comparison))
        except sa.ConfigError:
            return None
    v = current_version(db, run.id)
    if not v:
        return None
    if v.mode == "SQL":
        return v.code
    if v.mode == "VISUAL":
        from .transform.visual import compile_visual

        try:
            return compile_visual(v.visual_spec or {})
        except Exception:  # noqa: BLE001
            return None
    return None


def _engine(sources: dict[str, Path]) -> duckdb.DuckDBPyConnection:
    c = duckdb.connect(":memory:")
    c.execute("SET threads=2")
    for a, p in sources.items():
        c.execute(f"CREATE TABLE {_q(a)} AS SELECT * FROM read_parquet({_lit(p)})")
        c.execute(f"CREATE VIEW {_q('src_' + a)} AS SELECT * FROM {_q(a)}")
    c.execute("SET enable_external_access=false")
    c.execute("SET lock_configuration=true")
    return c


def mutants(sql: str, sources: dict[str, Path]) -> list[dict]:
    """Typical bugs planted in the reference: a function left out, another rounding, a sum taken as a count, an
    INNER instead of a LEFT JOIN, a filter dropped or moved ... (the root-cause investigator's variations)."""
    from .root_cause import Investigator

    inv = Investigator(None, None, {}, sql, "JIRA", None)
    try:
        if inv.tree is None:
            return []
        sel = inv.tree if isinstance(inv.tree, exp.Select) else inv.tree.find(exp.Select)
        cols = [p.alias_or_name for p in (sel.expressions if sel is not None else [])]
        out, seen = [], set()
        for col in [*cols, None]:
            for v in inv.sql_variants(col):
                if v["change"] == "COALESCE is not applied" and re.match(r"(?i)^COALESCE\(COUNT\(", v["before"] or ""):
                    continue  # COUNT is never empty: leaving the COALESCE out changes nothing
                if v["sql"] not in seen:
                    seen.add(v["sql"])
                    out.append({**v, "column": col})
        return out[:STRENGTH_MAX]
    finally:
        inv.close()


def _kills(c: duckdb.DuckDBPyConnection, ref: str, sql: str, keys: list[str] | None = None, limit: int = 0):
    """Does the variation give another output on these sources? None: it does not run. With keys: the output keys
    whose records differ (an empty list when none does)."""
    try:
        c.execute("DROP TABLE IF EXISTS __m")
        c.execute(f"CREATE TEMP TABLE __m AS {sql}")
    except duckdb.Error:
        return None
    both = f"(SELECT * FROM {ref} EXCEPT ALL SELECT * FROM __m) UNION ALL (SELECT * FROM __m EXCEPT ALL SELECT * FROM {ref})"
    try:
        if keys:
            cols = {r[0].upper(): r[0] for r in c.execute("DESCRIBE __m").fetchall()}
            ks = [cols.get(k.upper()) for k in keys]
            if all(ks):
                sel = ", ".join(f"CAST({_q(k)} AS VARCHAR)" for k in ks)
                q = f"SELECT DISTINCT {sel} FROM ({both}) WHERE {_q(ks[0])} IS NOT NULL ORDER BY 1"
                return [r[0] for r in c.execute(q + (f" LIMIT {int(limit)}" if limit else "")).fetchall()]
        return c.execute(f"SELECT COUNT(*) FROM ({both})").fetchone()[0] > 0
    except duckdb.Error:
        return [] if keys else True  # another shape of output: it always shows


def strength(db: Session, run: QARun, pack: GoldenPack) -> dict:
    """How many typical bugs the pack catches: each one is planted in the reference and run on the pack; a bug is
    caught when the output changes (the dev code check compares the whole output, so a change always shows)."""
    from ..models import utcnow

    sql = reference_sql(db, run)
    if not sql:
        raise GoldenError("There is no reference SQL / configuration to plant bugs in")
    srcs = paths(pack)["sources"]
    ms = mutants(sql, srcs)
    c = _engine(srcs)
    try:
        c.execute(f"CREATE TEMP TABLE __ref AS {sql}")
        caught, missed, broken = [], [], 0
        for m in ms:
            k = _kills(c, "__ref", m["sql"])
            if k is None:
                broken += 1
            elif k:
                caught.append(m)
            else:
                missed.append(m)
    finally:
        c.close()
    n = len(caught) + len(missed)
    out = {
        "bugs": n,
        "caught": len(caught),
        "score": round(100 * len(caught) / n) if n else None,
        "missed": [{k: m[k] for k in ("change", "before", "after", "column", "level")} for m in missed],
        "not_runnable": broken,
        "at": utcnow().isoformat(),
    }
    pack.summary = {**pack.summary, "strength": out}
    return out


def _code_values(path: Path, col: str) -> list:
    with duckdb.connect(":memory:") as c:
        return [
            r[0] for r in c.execute(f"SELECT DISTINCT {_q(col)} FROM read_parquet({_lit(path)}) WHERE {_q(col)} IS NOT NULL").fetchall()
        ]


def strengthen(db: Session, run: QARun, actor: str) -> GoldenPack:
    """A new pack version with records that catch the bugs the current pack misses. Candidate records come from
    other generations of the pack (other random values, values with more decimals); a record is added only when it
    changes the result of a missed bug. Its keys are renumbered so they do not clash with the pack's."""
    import tempfile

    from .reports import _business_key

    base = latest(db, run)
    if not base:
        raise GoldenError("Generate the golden pack first")
    b = blockers(db, run)
    if b:
        raise GoldenError(b[0])
    if base.basis != basis(db, run):
        raise GoldenError("The golden pack is out of date: generate it again first")
    sql = reference_sql(db, run)
    if not sql:
        raise GoldenError("There is no reference SQL / configuration to plant bugs in")
    srcs = paths(base)["sources"]
    todo = [m for m in mutants(sql, srcs)]
    c = _engine(srcs)
    try:
        c.execute(f"CREATE TEMP TABLE __ref AS {sql}")
        todo = [m for m in todo if _kills(c, "__ref", m["sql"]) is False]
    finally:
        c.close()
    if not todo:
        raise GoldenError("The pack already catches every typical bug the check plants: nothing to add")
    keys = _business_key(db, run)
    tables = {t["alias"]: t for t in base.summary.get("tables", [])}
    old_rows = {
        a: list(csv.DictReader(io.StringIO((pack_dir(base) / "sources" / t["file"]).read_text(encoding="utf-8"))))
        for a, t in tables.items()
    }
    added: dict[str, list[dict]] = {a: [] for a in tables}
    records: list[dict] = []
    nxt: dict[tuple, int] = {}
    fixed: list[str] = []
    for seed in range(1, 9):
        if not todo:
            break
        g = synthetic.Builder(db, run)
        g.gen = synthetic._Gen(f"{run.id}:strength:{seed}")
        if seed % 2 == 0:  # values with more decimals than the uploaded sample
            for cols in g.prof.values():
                for p in cols.values():
                    if p.fam == "num":
                        p.decimals = min(6, p.decimals + 2)
        g.build()
        if seed % 3 == 0:  # the same row twice in the other sources (a load that ran twice, a duplicated event)
            for a, t in g.tables.items():
                if a != g.base and t.rows:
                    t.rows += [dict(r) for r in t.rows[: max(1, len(t.rows) // 10)]]
        with tempfile.TemporaryDirectory() as tmp:
            alt: dict[str, Path] = {}
            for a, t in g.tables.items():
                if a not in tables:
                    continue
                delim = (tables[a].get("parse_info") or {}).get("delimiter") or ","
                f = Path(tmp) / f"{a}.csv"
                f.write_bytes(_write_csv(t.cols, t.rows, delim))
                alt[a] = parse_file(f, Path(tmp) / f"{a}.parquet", {"delimiter": delim}).parquet_path
            c = _engine(alt)
            try:
                c.execute(f"CREATE TEMP TABLE __ref AS {sql}")
                for m in list(todo):
                    diff = _kills(c, "__ref", m["sql"], keys, limit=2)
                    if not isinstance(diff, list) or not diff or not g.bk:
                        continue
                    took = False
                    for kv in diff:
                        group = _record_group(g, kv)
                        if not group:
                            continue
                        _renumber(g, group, srcs, tables, nxt, old_rows)
                        for a, rows in group.items():
                            added[a].extend(rows)
                        bk = group[g.base][0].get(g.bk)
                        records.append(
                            {
                                "file": tables[g.base]["file"].rsplit(".", 1)[0],
                                "row": len(old_rows[g.base]) + len(added[g.base]),
                                "key": bk,
                                "kind": "Edge case",
                                "case": f"added so the pack catches: {m['change']}",
                            }
                        )
                        took = True
                    if took:
                        fixed.append(m["change"])
                        todo.remove(m)
            finally:
                c.close()
    if not any(added.values()):
        raise GoldenError(
            "No generated record changes the result of the missed bugs: they probably make no difference for data like this"
            " (for example rounding when the values have no more decimals). Add a record by hand (Upload edited pack) if you"
            " expect such data."
        )
    sources = {}
    for a, t in tables.items():
        delim = (t.get("parse_info") or {}).get("delimiter") or ","
        cols = [x["name"] for x in t["columns"]]
        rows = old_rows[a] + [{k: _plain(r.get(k)) for k in cols} for r in added[a]]
        sources[a] = (t["file"], _write_csv(cols, rows, delim), delim)
    pack = _new_pack(db, run, actor, "STRENGTHENED")
    summary = _materialize(db, run, pack, sources)
    pack.records = [*(base.records or []), *records]
    pack.summary = {
        **summary,
        "records": base.summary.get("records", {}),
        "planted": base.summary.get("planted", 0) + len(records),
        "strengthened_from": base.version,
        "added_for": fixed,
        "sql_approved": _sql_approved(db, run),
    }
    pack.summary = {**pack.summary, **_coverage(db, run, pack)}
    strength(db, run, pack)
    audit(db, actor, "GOLDEN_PACK_STRENGTHENED", run.id, "GOLDEN_PACK", pack.id, version=pack.version, added=len(records), bugs=fixed)
    return pack


def _plain(v):
    return "" if v is None else v


def _record_group(g, key) -> dict[str, list[dict]]:
    """The base record with this key and the rows of the other sources that belong to it."""
    base_rows = [r for r in g.tables[g.base].rows if str(r.get(g.bk)) == str(key)]
    if not base_rows:
        return {}
    out = {g.base: [dict(r) for r in base_rows]}
    for a, t in g.tables.items():
        if a == g.base:
            continue
        links = g._links(a)
        if not links:
            continue
        rows = [dict(r) for r in t.rows if any(r.get(c) is not None and any(r.get(c) == br.get(b) for br in base_rows) for c, b in links)]
        if rows:
            out[a] = rows
    return out


def _renumber(g, group: dict[str, list[dict]], srcs: dict[str, Path], tables: dict, nxt: dict, old_rows: dict) -> None:
    """New values for the generated codes (keys, ids) of the added rows, consistently across the linked tables."""
    import re

    canon: dict[tuple, tuple] = {}
    for a in group:
        for c, b in g._links(a) if a != g.base else []:
            canon[(a, c)] = (g.base, b)
    mapping: dict[tuple, dict] = {}
    for a, rows in group.items():
        for col, p in g.prof[a].items():
            if p.kind != "code":
                continue
            ck = canon.get((a, col), (a, col))
            m = mapping.setdefault(ck, {})
            for r in rows:
                v = r.get(col)
                if v in (None, ""):
                    continue
                if v not in m:
                    ba, bc = ck
                    if (ba, bc) not in nxt:
                        vals = [str(x) for x in _code_values(srcs[ba], bc)] + [str(x.get(bc)) for x in old_rows.get(ba, [])]
                        nums = [int(d.group()) for x in vals if (d := re.search(r"\d+$", x))]
                        nxt[(ba, bc)] = max(nums + [0]) + 1
                    n = nxt[(ba, bc)]
                    nxt[(ba, bc)] = n + 1
                    bp = g.prof[ba][bc]
                    m[v] = f"{bp.prefix}{n:0{bp.width}d}" if bp.fam == "str" else n
                r[col] = m[v]
