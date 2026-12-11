"""Integration: the dev code check (golden test pack, the developer's output or code, rounds, triage and defects)."""

import csv
import io
import os
import zipfile

import pytest
from conftest import SAMPLES, prepare_run

BUGGY = """-- customer_master load
SELECT c.CUSTOMER_ID, UPPER(c.CUSTOMER_NAME) AS CUSTOMER_NAME, c.SEGMENT,
       ISNULL(ROUND(SUM(t.AMOUNT - t.DISCOUNT), 2), 0) AS NET_AMOUNT,
       COUNT(t.TXN_ID) AS TXN_COUNT
INTO #cm
FROM stg.customers c WITH (NOLOCK)
LEFT JOIN stg.transactions t ON t.CUSTOMER_ID = c.CUSTOMER_ID AND t.STATUS = 'COMPLETED'
GROUP BY c.CUSTOMER_ID, c.CUSTOMER_NAME, c.SEGMENT;
GO
INSERT INTO dw.customer_master (CUSTOMER_ID, CUSTOMER_NAME, SEGMENT, NET_AMOUNT, TXN_COUNT)
SELECT CUSTOMER_ID, CUSTOMER_NAME, SEGMENT, NET_AMOUNT, TXN_COUNT FROM #cm;
"""
FIXED = BUGGY.replace("UPPER(c.CUSTOMER_NAME)", "UPPER(TRIM(c.CUSTOMER_NAME))")
PROC = """CREATE PROCEDURE dbo.load_customer_master
AS
BEGIN
    SET NOCOUNT ON;
    BEGIN TRANSACTION;
    TRUNCATE TABLE dw.customer_master;
    INSERT INTO dw.customer_master (CUSTOMER_ID, CUSTOMER_NAME, SEGMENT, NET_AMOUNT, TXN_COUNT)
    SELECT c.CUSTOMER_ID, UPPER(LTRIM(RTRIM(c.CUSTOMER_NAME))), c.SEGMENT,
           ISNULL(ROUND(SUM(t.AMOUNT - t.DISCOUNT), 2), 0), COUNT(t.TXN_ID)
    FROM [stg].[customers] c
    LEFT JOIN (SELECT * FROM stg.transactions WHERE STATUS = 'COMPLETED') t ON t.CUSTOMER_ID = c.CUSTOMER_ID
    GROUP BY c.CUSTOMER_ID, c.CUSTOMER_NAME, c.SEGMENT;
    COMMIT;
    PRINT 'done';
END
GO
"""
STG = """{{ config(materialized='view') }}
select customer_id, upper(trim(customer_name)) as customer_name, segment
from {{ source('crm', 'customers') }}
"""
TXN = """{{ config(materialized='incremental', unique_key='txn_id') }}
select * from {{ source('crm', 'transactions') }}
where status = 'COMPLETED'
{% if is_incremental() %}
  and txn_date > (select max(txn_date) from {{ this }})
{% endif %}
"""
MART = """{{ config(materialized='table') }}
-- customer master
select c.customer_id as CUSTOMER_ID,
       c.customer_name as CUSTOMER_NAME,
       c.segment as SEGMENT,
       coalesce(round(sum(t.amount - t.discount), 2), 0) as NET_AMOUNT,
       count(t.txn_id) as TXN_COUNT
from {{ ref('stg_customers') }} c
left join {{ ref('stg_transactions') }} t on t.customer_id = c.customer_id
group by 1, 2, 3
"""


def _pack(client):
    rid, v = prepare_run(client)
    r = client.post(f"/api/runs/{rid}/dev-check/pack")
    assert r.status_code == 200, r.text
    return rid, r.json()


def _code(client, rid, sql, name="load.sql", **kw):
    r = client.post(f"/api/runs/{rid}/dev-check/code/paste", json={"sql": sql, "name": name, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def _run_code(client, rid, code, **over):
    a = code["analysis"]
    body = {"mapping": a["suggested_mapping"], "output": a["suggested_output"], **over}
    r = client.post(f"/api/runs/{rid}/dev-check/code/{code['id']}/run", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _res(check, tid):
    return next(x for x in check["results"] if x["test_case"] == tid)


def test_the_golden_pack_covers_every_test_and_the_expected_output_passes(client):
    rid, pack = _pack(client)
    assert pack["built"] and not pack["stale"] and pack["version"] == 1 and pack["origin"] == "GENERATED"
    cov = pack["coverage"]
    assert cov["test_cases"] > 40 and cov["covered"] == cov["test_cases"] and pack["gaps"] == []
    assert pack["planted"] > 30 and set(pack["records"]) == {"Boundary value", "Negative value", "Error condition", "Edge case"}
    assert [t["file"] for t in pack["tables"]] == ["customers.csv", "transactions.csv"]

    blind = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/dev-check/pack/download").content))
    assert not any(n.startswith("expected/") for n in blind.namelist())  # the developer's copy has no answers
    assert {"sources/customers.csv", "sources/transactions.csv", "manifest.csv", "coverage.csv", "README.txt"} <= set(blind.namelist())
    full = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/dev-check/pack/download?expected=true").content))
    expected = full.read("expected/customer_master_target.csv")

    # the expected output itself, uploaded as the developer's output: nothing fails
    r = client.post(f"/api/runs/{rid}/dev-check/output", files={"file": ("output.csv", expected)})
    assert r.status_code == 200, r.text
    chk = r.json()
    assert chk["round"] == 1 and chk["method"] == "OUTPUT" and chk["status"] == "COMPLETED"
    assert chk["summary"]["FAIL"] == 0 and chk["summary"]["ERROR"] == 0 and chk["summary"]["verdict"] == "PASS"
    assert chk["diff"]["missing"] == 0 and chk["diff"]["extra"] == 0 and chk["diff"]["columns"] == {}
    assert chk["output"]["blank_equals_null"] is True  # a CSV cannot tell a blank from a null
    # the pack has a duplicate customer the requirements do not say how to handle: the expected output fails too
    dup = [x for x in chk["results"] if x["type"] == "KEY_UNIQUE"]
    assert [x["status"] for x in dup if "more than once" in x["situation"] or not x["situation"].startswith("a ")][:2] == [
        "REFERENCE_FAILS",
        "REFERENCE_FAILS",
    ]

    p = client.get(f"/api/runs/{rid}/dev-check/pack/preview?table=customers").json()
    assert p["rows"] and p["columns"][0] == "CUSTOMER_ID"


def test_buggy_sql_server_code_fails_and_points_to_the_line(client):
    rid, _ = _pack(client)
    code = _code(client, rid, BUGGY, "load_customer_master.sql")
    a = code["analysis"]
    assert code["kind"] == "SQL" and code["dialect"] == "tsql" and a["errors"] == []
    assert a["external_tables"] == ["stg.customers", "stg.transactions"]
    assert a["suggested_mapping"] == {"stg.customers": "customers", "stg.transactions": "transactions"}
    assert a["suggested_output"] == "table:dw.customer_master"
    chk = _run_code(client, rid, code)
    assert chk["status"] == "COMPLETED" and chk["summary"]["verdict"] == "FAIL"
    failed = [x for x in chk["results"] if x["status"] == "FAIL"]
    assert failed and all(x["column"] == "CUSTOMER_NAME" for x in failed)
    loc = failed[0]["code"]["locations"][0]
    assert loc["file"] == "load_customer_master.sql" and loc["line"] == 2 and "UPPER(c.CUSTOMER_NAME)" in loc["text"]
    assert "TRIM" in failed[0]["code"]["reference"] and "TRIM" not in failed[0]["code"]["dev"]
    assert any("leading and trailing spaces" in t for t in failed[0]["planted"])
    assert chk["diff"]["columns"]["CUSTOMER_NAME"]["records"] >= 1
    # file checks do not apply to a table produced by the code
    assert all(x["status"] == "SKIPPED" for x in chk["results"] if x["type"] == "FILE_CHECK")
    src = client.get(f"/api/runs/{rid}/dev-check/code/{code['id']}/file", params={"path": "load_customer_master.sql"}).json()
    assert src["text"] == BUGGY


def test_triage_defects_and_a_retest_after_the_fix(client):
    rid, _ = _pack(client)
    chk = _run_code(client, rid, _code(client, rid, BUGGY))
    fail = next(x for x in chk["results"] if x["status"] == "FAIL")
    open_q = next(x for x in chk["results"] if x["status"] == "REFERENCE_FAILS")
    passed = next(x for x in chk["results"] if x["status"] == "PASS")

    r = client.post(f"/api/runs/{rid}/dev-check/defects")
    assert r.status_code == 409  # nothing decided yet: no defect is drafted on the agent's word alone
    assert client.put(f"/api/runs/{rid}/dev-check/triage/{passed['test_case']}", json={"decision": "DEV_DEFECT"}).status_code == 409
    assert client.put(f"/api/runs/{rid}/dev-check/triage/{fail['test_case']}", json={"decision": "NOPE"}).status_code == 400
    v = client.put(f"/api/runs/{rid}/dev-check/triage/{fail['test_case']}", json={"decision": "DEV_DEFECT", "note": "TRIM missing"}).json()
    assert _res(v, fail["test_case"])["triage"]["decision"] == "DEV_DEFECT"
    v = client.put(f"/api/runs/{rid}/dev-check/triage/{open_q['test_case']}", json={"decision": "REQUIREMENT_UNCLEAR"}).json()
    gap = _res(v, open_q["test_case"])["triage"]["gap_id"]
    assert gap and gap.startswith("GAP-DEV-")
    gaps = client.get(f"/api/runs/{rid}/target-spec").json()["questions"]
    assert any(g["id"] == gap and g["status"] == "OPEN" for g in gaps)  # an open question on the Requirements step

    out = client.post(f"/api/runs/{rid}/dev-check/defects").json()
    assert out == {"created": 1, "updated": 0}
    d = [x for x in client.get(f"/api/runs/{rid}/defects").json() if x["source"] == "DEV_CHECK"]
    assert len(d) == 1 and d[0]["status"] == "DRAFT" and "line 2" in d[0]["title"] and fail["test_case"] in d[0]["test_case_ids"]
    assert "UPPER(c.CUSTOMER_NAME)" in d[0]["description"] and "golden pack v1" in d[0]["description"]

    # the developer fixes the code: round 2 verifies the defect (the open question has made the pack stale: answer it first)
    assert (
        client.post(f"/api/runs/{rid}/target-spec/questions/{gap}", json={"status": "ACCEPTED_LIMITATION", "note": "ok"}).status_code == 200
    )
    st = client.get(f"/api/runs/{rid}/dev-check").json()["pack"]
    if st["stale"]:
        assert client.post(f"/api/runs/{rid}/test-cases/generate").status_code == 200
        assert client.post(f"/api/runs/{rid}/dev-check/pack").status_code == 200
    chk2 = _run_code(client, rid, _code(client, rid, FIXED))
    assert chk2["round"] == 2 and chk2["summary"]["FAIL"] == 0
    assert fail["test_case"] in chk2["compare"]["fixed"] and chk2["compare"]["new_failures"] == []
    d = [x for x in client.get(f"/api/runs/{rid}/defects").json() if x["source"] == "DEV_CHECK"]
    assert d[0]["status"] == "FIXED" and "Verified fixed in round 2" in d[0]["history"][-1]["event"]
    # the buggy code again: the defect reopens
    chk3 = _run_code(client, rid, _code(client, rid, BUGGY))
    assert fail["test_case"] in chk3["compare"]["new_failures"]
    d = [x for x in client.get(f"/api/runs/{rid}/defects").json() if x["source"] == "DEV_CHECK"]
    assert d[0]["status"] == "REOPENED"
    rounds = client.get(f"/api/runs/{rid}/dev-check").json()["rounds"]
    assert [x["round"] for x in rounds] == [3, 2, 1]


def test_a_procedure_and_a_dbt_project_run_on_the_pack(client):
    rid, _ = _pack(client)
    code = _code(client, rid, PROC, "usp_load_customer_master.sql")
    assert code["analysis"]["errors"] == []
    chk = _run_code(client, rid, code)
    assert chk["status"] == "COMPLETED" and chk["summary"]["FAIL"] == 0 and chk["summary"]["PASS"] > 30

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("proj/dbt_project.yml", "name: crm\n")
        z.writestr("proj/models/staging/stg_customers.sql", STG)
        z.writestr("proj/models/staging/stg_transactions.sql", TXN)
        z.writestr("proj/models/marts/customer_master.sql", MART)
        z.writestr("proj/macros/helpers.sql", "{% macro x() %}1{% endmacro %}")
        z.writestr("proj/README.md", "ignored")
    r = client.post(f"/api/runs/{rid}/dev-check/code/upload", files={"files": ("proj.zip", buf.getvalue())})
    assert r.status_code == 200, r.text
    code = r.json()
    a = code["analysis"]
    assert code["kind"] == "DBT" and a["errors"] == [] and a["models"] == ["customer_master", "stg_customers", "stg_transactions"]
    assert a["suggested_mapping"] == {"crm.customers": "customers", "crm.transactions": "transactions"}
    assert a["suggested_output"] == "model:customer_master"
    chk = _run_code(client, rid, code)
    assert chk["status"] == "COMPLETED" and chk["summary"]["FAIL"] == 0, [x for x in chk["results"] if x["status"] == "FAIL"]
    assert chk["code"]["log"][-1].startswith("proj/models/marts/customer_master.sql line 3: model")


def test_code_that_cannot_run_here_is_explained_with_its_line(client):
    rid, _ = _pack(client)
    code = _code(client, rid, "SELECT 1 AS a;\nDECLARE @d DATE = GETDATE();\nEXEC dbo.other;\n")
    errs = code["analysis"]["errors"]
    assert any("line 2" in e and "upload its output" in e for e in errs)
    r = client.post(f"/api/runs/{rid}/dev-check/code/{code['id']}/run", json={"mapping": {}, "output": "table:x"})
    assert r.status_code == 400
    # reading files from the server is refused (and the database runs with file access switched off)
    code = _code(client, rid, "SELECT * FROM read_csv('/etc/passwd') AS x", dialect="duckdb")
    chk = _run_code(client, rid, code, output=code["analysis"]["suggested_output"] or "select:load.sql:0")
    assert chk["status"] == "FAILED" and "not allowed" in chk["error"]
    # an unmapped table is named
    code = _code(client, rid, "SELECT * FROM crm.unknown_table", dialect="tsql")
    chk = _run_code(client, rid, code, mapping={})
    assert chk["status"] == "FAILED" and "crm.unknown_table" in chk["error"]
    # a dbt macro that cannot be expanded points to dbt compile
    code = _code(client, rid, "select {{ my_macro('x') }} as a from {{ ref('m') }}", "m2.sql", kind="DBT")
    assert any("dbt compile" in e for e in code["analysis"]["errors"])


def test_an_edited_pack_and_a_stale_pack(client):
    rid, pack = _pack(client)
    full = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/dev-check/pack/download?expected=true").content))
    text = full.read("sources/customers.csv").decode()
    rows = list(csv.reader(io.StringIO(text)))
    rows.append(["C9999", "Added By QA", rows[1][2], "qa@example.com"])
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("sources/customers.csv", out.getvalue())
    r = client.post(f"/api/runs/{rid}/dev-check/pack/upload", files={"file": ("pack.zip", buf.getvalue())})
    assert r.status_code == 200, r.text
    p2 = r.json()
    assert p2["version"] == 2 and p2["origin"] == "EDITED" and p2["edited_from"] == 1
    assert p2["tables"][0]["rows"] == pack["tables"][0]["rows"] + 1 and p2["expected"]["rows"] == pack["expected"]["rows"] + 1
    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("sources/customers.csv", "ID,NAME\n1,x\n")
    r = client.post(f"/api/runs/{rid}/dev-check/pack/upload", files={"file": ("pack.zip", bad.getvalue())})
    assert r.status_code == 400 and "keep the columns" in r.json()["detail"]

    # a new reference SQL makes the pack stale: no comparison until it is generated again
    v = client.get(f"/api/runs/{rid}/transformations").json()
    code = (v.get("current") or v["versions"][0])["code"]
    r = client.post(f"/api/runs/{rid}/transformations", json={"mode": "SQL", "code": code + "\n-- reviewed", "comment": "x"})
    assert r.status_code == 200, r.text
    assert client.get(f"/api/runs/{rid}/dev-check").json()["pack"]["stale"] is True
    r = client.post(f"/api/runs/{rid}/dev-check/output", files={"file": ("o.csv", b"CUSTOMER_ID\n1\n")})
    assert r.status_code == 409 and "out of date" in r.json()["detail"]


def test_output_with_missing_records_and_a_wrong_value(client):
    rid, _ = _pack(client)
    full = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/dev-check/pack/download?expected=true").content))
    rows = list(csv.DictReader(io.StringIO(full.read("expected/customer_master_target.csv").decode())))
    cols = list(rows[0])
    dropped = rows[0]["CUSTOMER_ID"]
    rows = rows[1:]
    rows[3]["SEGMENT"] = "WRONG"
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=[c.lower() for c in cols], lineterminator="\n")  # column case may differ
    w.writeheader()
    for r_ in rows:
        w.writerow({k.lower(): v for k, v in r_.items()})
    r = client.post(f"/api/runs/{rid}/dev-check/output", files={"file": ("dev_output.csv", out.getvalue().encode())})
    chk = r.json()
    assert chk["summary"]["verdict"] == "FAIL"
    assert chk["diff"]["missing"] == 1 and chk["diff"]["missing_samples"][0]["key"] == dropped
    assert chk["diff"]["columns"]["SEGMENT"]["records"] == 1
    assert any("CUSTOMER_ID → CUSTOMER_ID" not in x for x in chk["output"]["renamed"]) and chk["output"]["renamed"]


def test_report_has_the_dev_code_check(client):
    rid, _ = _pack(client)
    _run_code(client, rid, _code(client, rid, BUGGY))
    from app.db import session_scope
    from app.models import QARun
    from app.services import devcheck

    with session_scope() as db:
        s = devcheck.summary(db, db.get(QARun, rid))
    assert s["round"] == 1 and s["method"] == "CODE" and s["summary"]["verdict"] == "FAIL"
    assert s["triage"]["undecided"] >= 1 and s["failures"][0]["where"].startswith("load.sql:")
    assert s["reference_changed_after_code"] is False


def test_standalone_run_has_a_golden_pack_too(client):
    sa = SAMPLES / "standalone"
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "sa"}).json()["id"]
    for role, name in (("sources", "customers_source.csv"), ("target", "customer_dim_target.csv")):
        r = client.post(f"/api/runs/{rid}/datasets/{role}", files={"file": (name, (sa / name).read_bytes())})
        assert r.status_code == 200, r.text
    client.post(f"/api/runs/{rid}/profile")
    cfg = client.get(f"/api/runs/{rid}/standalone/config").json()["config"]
    assert client.put(f"/api/runs/{rid}/standalone/config", json=cfg).status_code == 200
    r = client.post(f"/api/runs/{rid}/dev-check/pack")
    assert r.status_code == 200, r.text
    pack = r.json()
    assert pack["mode"] == "STANDALONE" and pack["sql_version"] is None and pack["coverage"]["covered"] > 0
    full = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/dev-check/pack/download?expected=true").content))
    exp = next(n for n in full.namelist() if n.startswith("expected/"))
    chk = client.post(f"/api/runs/{rid}/dev-check/output", files={"file": ("out.csv", full.read(exp))}).json()
    assert chk["summary"]["FAIL"] == 0 and chk["summary"]["ERROR"] == 0


def test_rendered_report_has_the_dev_code_check_section(client):
    from datetime import datetime

    from app.db import session_scope
    from app.models import QARun
    from app.services import report_render, reports

    rid, _ = _pack(client)
    _run_code(client, rid, _code(client, rid, BUGGY))
    with session_scope() as db:
        data = reports.collect(db, db.get(QARun, rid), [])
    assert data["dev_check"]["round"] == 1
    html = report_render.render_html(data, datetime(2026, 12, 11))
    assert 'id="devcheck"' in html and "Dev code check" in html and "load.sql:2" in html
    secs = [k for k, _ in report_render.sections(data)]
    assert secs.index("devcheck") == secs.index("conclusion") - 1


def test_pack_strength_and_strengthening(client):
    rid, _ = _pack(client)
    st = client.post(f"/api/runs/{rid}/dev-check/pack/strength").json()["strength"]
    assert st["bugs"] > 10 and 0 < st["caught"] <= st["bugs"] and st["score"] == round(100 * st["caught"] / st["bugs"])
    # COUNT is never empty: dropping the COALESCE around it is not counted as a bug
    assert not any(m["before"].upper().startswith("COALESCE(COUNT(") for m in st["missed"])
    r = client.post(f"/api/runs/{rid}/dev-check/pack/strengthen")
    if st["missed"]:
        assert r.status_code in (200, 409), r.text
        if r.status_code == 200:
            p2 = r.json()
            assert p2["version"] == 2 and p2["origin"] == "STRENGTHENED" and p2["added_for"]
            assert p2["strength"]["caught"] > st["caught"] and p2["coverage"]["covered"] == p2["coverage"]["test_cases"]
            # the strengthened pack still has unique generated keys and its expected output still passes
            full = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/dev-check/pack/download?expected=true").content))
            ids = [
                r_["CUSTOMER_ID"] for r_ in csv.DictReader(io.StringIO(full.read("sources/customers.csv").decode())) if r_["CUSTOMER_ID"]
            ]
            assert len(ids) - len(set(ids)) == 1  # only the planted duplicate customer
            chk = client.post(
                f"/api/runs/{rid}/dev-check/output", files={"file": ("o.csv", full.read("expected/customer_master_target.csv"))}
            ).json()
            assert chk["summary"]["FAIL"] == 0
        else:
            assert "make no difference" in r.json()["detail"]
    else:
        assert r.status_code == 409


def test_load_scripts_in_the_pack_load_the_same_rows(client):
    import duckdb

    rid, pack = _pack(client)
    z = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/dev-check/pack/download").content))
    names = set(z.namelist())
    assert {"load/sqlserver.sql", "load/snowflake.sql", "load/postgres.sql", "load/mysql.sql", "load/databricks.sql"} <= names
    ts = z.read("load/sqlserver.sql").decode()
    assert "NVARCHAR(" in ts and "N'" in ts and "\nGO\n" in ts and "IF SCHEMA_ID('qa_pack') IS NULL" in ts
    assert "[qa_pack].[customers]" in ts
    # the PostgreSQL script runs (DuckDB reads PostgreSQL syntax) and loads exactly the pack's rows, blanks included
    pg = z.read("load/postgres.sql").decode()
    c = duckdb.connect()
    for stmt in pg.split(";\n"):
        if stmt.strip() and not stmt.strip().startswith("--") or "CREATE" in stmt or "INSERT" in stmt:
            body = "\n".join(x for x in stmt.splitlines() if not x.startswith("--")).strip()
            if body:
                c.execute(body)
    for t in pack["tables"]:
        assert c.execute(f"SELECT COUNT(*) FROM qa_pack.{t['alias']}").fetchone()[0] == t["rows"]
    src = list(csv.DictReader(io.StringIO(z.read("sources/customers.csv").decode())))
    blanks = sum(1 for r in src if r["CUSTOMER_NAME"].strip() == "" and r["CUSTOMER_NAME"] != "")
    assert (
        c.execute("SELECT COUNT(*) FROM qa_pack.customers WHERE customer_name <> '' AND TRIM(customer_name) = ''").fetchone()[0] == blanks
    )


def test_differences_no_test_looks_at_still_fail(client):
    """A column the output has but no test case checks: the whole-output comparison still reports it."""
    from app.db import session_scope
    from app.models import QARun, TestCase

    rid, _ = _pack(client)
    with session_scope() as db:  # drop the SEGMENT tests, as if the requirements had none
        for t in db.query(TestCase).filter(TestCase.run_id == rid):
            if (t.validation or {}).get("column") == "SEGMENT":
                t.state = "EXCLUDED"
        run = db.get(QARun, rid)
        from app.services import golden

        p = golden.latest(db, run)
        p.basis = golden.basis(db, run)
    full = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/dev-check/pack/download?expected=true").content))
    rows = list(csv.DictReader(io.StringIO(full.read("expected/customer_master_target.csv").decode())))
    rows[5]["SEGMENT"] = "WRONG"
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    chk = client.post(f"/api/runs/{rid}/dev-check/output", files={"file": ("o.csv", out.getvalue().encode())}).json()
    extra = _res(chk, "OUT-SEGMENT")
    assert extra["status"] == "FAIL" and "no test case covers it" in extra["message"] and chk["summary"]["verdict"] == "FAIL"
    v = client.put(f"/api/runs/{rid}/dev-check/triage/OUT-SEGMENT", json={"decision": "DEV_DEFECT"}).json()
    assert _res(v, "OUT-SEGMENT")["triage"]["decision"] == "DEV_DEFECT"


@pytest.mark.skipif(not os.getenv("QA_TEST_PG"), reason="set QA_TEST_PG=host:port for a PostgreSQL server with a sandbox login")
def test_code_runs_in_a_sandbox_schema_of_a_development_database(client):
    """The developer's PostgreSQL code runs on the database itself, in a schema that is dropped afterwards."""
    import psycopg

    host, port = os.environ["QA_TEST_PG"].split(":")
    rid, _ = _pack(client)
    body = {"type": "postgres", "host": host, "port": port, "database": "qa_sample", "user": "qa_sandbox", "password": "sandbox-pass-1"}
    assert client.put("/api/settings/databases/dev_pg", json=body).status_code == 200
    code = _code(client, rid, PG_CODE, dialect="postgres")
    a = code["analysis"]
    run = {"mapping": a["suggested_mapping"], "output": a["suggested_output"], "engine": "database", "connection": "dev_pg"}
    r = client.post(f"/api/runs/{rid}/dev-check/code/{code['id']}/run", json=run)
    assert r.status_code == 403  # not marked as a sandbox
    assert client.put("/api/settings/databases/dev_pg", json={**body, "dev_sandbox": True}).status_code == 200
    chk = client.post(f"/api/runs/{rid}/dev-check/code/{code['id']}/run", json=run).json()
    assert chk["status"] == "COMPLETED", chk.get("error")
    assert chk["code"]["engine"] == "database" and chk["code"]["log"][-1].endswith("dropped")
    failed = [x for x in chk["results"] if x["status"] == "FAIL"]
    assert failed and all(x["column"] == "CUSTOMER_NAME" for x in failed)
    assert failed[0]["code"]["locations"][0]["line"] == 2  # through INSERT ... SELECT * FROM cm into the CREATE of cm
    local = _run_code(client, rid, code)
    assert {x["test_case"] for x in local["results"] if x["status"] == "FAIL"} == {x["test_case"] for x in failed}
    with psycopg.connect(host=host, port=port, dbname="qa_sample", user="qa_sandbox", password="sandbox-pass-1") as c:
        assert c.execute("SELECT COUNT(*) FROM pg_namespace WHERE nspname LIKE 'qa_pack_%'").fetchone()[0] == 0
    # code that reaches outside the sandbox is refused before anything runs
    bad = _code(client, rid, "SELECT pg_read_file('/etc/passwd') AS x FROM stg.customers", "bad.sql", dialect="postgres")
    chk = client.post(
        f"/api/runs/{rid}/dev-check/code/{bad['id']}/run",
        json={
            "mapping": {"stg.customers": "customers"},
            "output": bad["analysis"]["suggested_output"],
            "engine": "database",
            "connection": "dev_pg",
        },
    ).json()
    assert chk["status"] == "FAILED" and "not allowed" in chk["error"]


PG_CODE = """CREATE TEMP TABLE cm AS
SELECT c.customer_id, upper(c.customer_name) AS customer_name, c.segment,
       coalesce(round(sum(t.amount - t.discount)::numeric, 2), 0) AS net_amount,
       count(t.txn_id) AS txn_count
FROM stg.customers c
LEFT JOIN stg.transactions t ON t.customer_id = c.customer_id AND t.status = 'COMPLETED'
GROUP BY c.customer_id, c.customer_name, c.segment;
INSERT INTO dw.customer_master (customer_id, customer_name, segment, net_amount, txn_count)
SELECT * FROM cm;
"""
