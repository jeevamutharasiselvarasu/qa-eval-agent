"""Integration: the Jira-mode transformation studio (SQL, Python, Visual) end to end."""

import json

import pytest
from conftest import prepare_run, upload


def _val(client, rid, mode, code="", spec=None):
    return client.post(f"/api/runs/{rid}/transformations/validate", json={"mode": mode, "code": code, "visual_spec": spec}).json()


@pytest.fixture
def rid(client):
    rid, _ = prepare_run(client, approve=False)
    return rid


def test_three_modes_generate_valid_versions_with_the_same_output(client, rid):
    outs = {}
    for mode in ("SQL", "PYTHON", "VISUAL"):
        v = client.post(f"/api/runs/{rid}/transformations/generate", json={"mode": mode}).json()
        assert v["mode"] == mode and v["validation"]["valid"], v["validation"]
        p = client.post(f"/api/runs/{rid}/transformations/{v['id']}/preview", json={"limit": 5000}).json()
        assert p["status"] == "SUCCESS"
        outs[mode] = sorted(json.dumps(r, sort_keys=True, default=str) for r in p["preview"]["rows"])
    assert outs["SQL"] == outs["PYTHON"] == outs["VISUAL"]


def test_validate_binds_the_query_without_running_it(client, rid):
    v = _val(client, rid, "SQL", "SELECT\n  CUSTOMR_ID\nFROM customers")
    assert not v["valid"] and v["errors"][0]["kind"] == "BINDING" and v["errors"][0]["line"] == 2
    assert not _val(client, rid, "SQL", "SELECT 'x' + 1 AS A FROM customers")["valid"]  # type error
    dup = _val(client, rid, "SQL", "SELECT c.CUSTOMER_ID, c.CUSTOMER_ID FROM customers c")
    assert not dup["valid"] and "duplicate" in dup["errors"][0]["message"]
    ok = _val(client, rid, "SQL", "SELECT CUSTOMER_ID FROM customers")
    assert ok["valid"] and ok["output_schema"] == [{"name": "CUSTOMER_ID", "type": "VARCHAR"}]
    assert any("no column for target column(s)" in w and "NET_AMOUNT" in w for w in ok["warnings"])
    extra = _val(client, rid, "SQL", "SELECT CUSTOMER_ID, 1 AS SURPRISE FROM customers")
    assert any("not in the target file: SURPRISE" in w for w in extra["warnings"])
    # a version that does not bind is saved as invalid: it can be neither previewed nor approved
    bad = client.post(f"/api/runs/{rid}/transformations", json={"mode": "SQL", "code": "SELECT NOPE FROM customers"}).json()
    assert not bad["validation"]["valid"]
    assert client.post(f"/api/runs/{rid}/transformations/{bad['id']}/preview", json={"limit": 5}).status_code == 400
    assert client.post(f"/api/runs/{rid}/transformations/{bad['id']}/approve", json={"decision": "APPROVED"}).status_code == 400


@pytest.mark.parametrize(
    "sql",
    [
        "COPY customers TO '/tmp/x.csv'",
        "SELECT * FROM read_csv('/etc/passwd')",
        "ATTACH '/tmp/x.db'",
        "SELECT 1; SELECT 2",
        "SELECT getenv('HOME')",
        "PRAGMA database_list",
        "INSTALL httpfs",
        "SELECT * FROM glob('/*')",
        "SELECT * FROM duckdb_settings()",
        "SELECT * FROM 'customers.csv'",
    ],
)
def test_unsafe_sql_is_refused(client, rid, sql):
    assert not _val(client, rid, "SQL", sql)["valid"]


def _run_python(client, rid, code):
    v = client.post(f"/api/runs/{rid}/transformations", json={"mode": "PYTHON", "code": code}).json()
    assert v["validation"]["valid"], v["validation"]
    return client.post(f"/api/runs/{rid}/transformations/{v['id']}/preview", json={"limit": 20}).json()


@pytest.mark.parametrize(
    ("code", "needle"),
    [
        ("def transform(sources):\n    return 42", "DataFrame"),
        ("def transform(sources):\n    raise ValueError('boom')", "boom"),
        ("import pandas as pd\ndef transform(sources):\n    return pd.DataFrame()", "no columns"),
    ],
)
def test_python_failures_are_clear(client, rid, code, needle, monkeypatch):
    out = _run_python(client, rid, code)
    assert out["status"] == "FAILED" and needle.lower() in json.dumps(out["errors"]).lower()


def test_python_logs_are_captured(client, rid):
    out = _run_python(client, rid, "def transform(sources):\n    print('hello log')\n    return sources['customers']")
    assert out["status"] == "SUCCESS" and any("hello log" in line for line in out["logs"])


def test_visual_names_with_spaces_and_unknown_datasets(client, rid):
    spec = {"sources": [{"alias": "customers", "as": "c"}], "columns": [{"target": "Customer Name", "expr": {"col": "c.CUSTOMER_NAME"}}]}
    v = _val(client, rid, "VISUAL", spec=spec)
    assert v["valid"] and '"Customer Name"' in v["compiled_sql"]
    saved = client.post(f"/api/runs/{rid}/transformations", json={"mode": "VISUAL", "visual_spec": spec}).json()
    p = client.post(f"/api/runs/{rid}/transformations/{saved['id']}/preview", json={"limit": 3}).json()
    assert p["status"] == "SUCCESS" and p["output_schema"][0]["name"] == "Customer Name"
    assert client.post(f"/api/runs/{rid}/transformations/explain", json={"mode": "VISUAL", "visual_spec": spec}).status_code == 200
    r = client.post(
        f"/api/runs/{rid}/transformations/compile-visual",
        json={"mode": "VISUAL", "visual_spec": {"sources": [{"alias": "nope"}], "columns": [{"target": "A", "expr": {"col": "nope.X"}}]}},
    )
    assert r.status_code == 400 and "Unknown dataset" in r.json()["detail"]


def test_python_draft_of_a_visual_definition_handles_unusual_names():
    from app.services.transform.visual import compile_visual_to_pandas

    spec = {
        "sources": [{"alias": "customers", "as": "c"}],
        "columns": [{"target": 'Name "quoted"', "expr": {"fn": "UPPER", "args": [{"col": "c.CUSTOMER_NAME"}]}}],
    }
    code = compile_visual_to_pandas(spec, {"customers": ["CUSTOMER_ID", "CUSTOMER_NAME"]})
    compile(code, "<draft>", "exec")  # valid Python even with quotes in the target name
    assert "'Name \"quoted\"'" in code


def test_versions_restore_approval_and_invalidation(client, rid):
    tr = client.get(f"/api/runs/{rid}/transformations").json()
    first = tr["versions"][0]
    v2 = client.post(f"/api/runs/{rid}/transformations", json={"mode": "SQL", "code": "SELECT * FROM customers"}).json()
    assert client.post(f"/api/runs/{rid}/transformations/{first['id']}/approve", json={"decision": "APPROVED"}).status_code == 409
    assert (
        client.post(f"/api/runs/{rid}/transformations/{v2['id']}/approve", json={"decision": "REJECTED", "reason": ""}).status_code == 400
    )
    restored = client.post(f"/api/runs/{rid}/transformations/restore", json={"version": first["version"]}).json()
    assert restored["version"] == v2["version"] + 1 and restored["comment"] == f"Restored from v{first['version']}"
    assert client.post(f"/api/runs/{rid}/transformations/restore", json={"version": 999}).status_code == 400
    assert client.post(f"/api/runs/{rid}/transformations/{restored['id']}/approve", json={"decision": "APPROVED"}).status_code == 200
    same = client.post(
        f"/api/runs/{rid}/transformations",
        json={"mode": restored["mode"], "code": restored["code"], "visual_spec": restored["visual_spec"]},
    ).json()
    assert same["id"] == restored["id"]  # identical content: no new version, approval kept
    assert client.get(f"/api/runs/{rid}/approvals").json()["state"]["TRANSFORMATION"]["status"] == "APPROVED"
    client.post(f"/api/runs/{rid}/transformations", json={"mode": "SQL", "code": restored["code"] + "\n-- edited"})
    assert client.get(f"/api/runs/{rid}/approvals").json()["state"]["TRANSFORMATION"]["status"] in ("STALE", "PENDING")


def test_current_version_is_rechecked_against_replaced_files(client, rid):
    v = client.post(
        f"/api/runs/{rid}/transformations", json={"mode": "SQL", "code": "SELECT CUSTOMER_ID, CUSTOMER_NAME FROM customers"}
    ).json()
    assert v["validation"]["valid"]
    ds = next(d for d in client.get(f"/api/runs/{rid}/datasets").json() if d["alias"] == "customers")
    assert client.delete(f"/api/runs/{rid}/datasets/{ds['id']}").status_code == 200
    r = client.post(
        f"/api/runs/{rid}/datasets/sources",
        files={"file": ("customers.csv", b"CUSTOMER_ID,SEGMENT\nC101,RETAIL\n")},
        data={"alias": "customers"},
    )
    assert r.status_code == 200, r.text
    tr = client.get(f"/api/runs/{rid}/transformations").json()
    if tr["current"]["id"] == v["id"]:  # (hand-written SQL is kept when the files change)
        assert tr["current_check"]["valid"] is False and "CUSTOMER_NAME" in tr["current_check"]["errors"][0]["message"]
        r = client.post(f"/api/runs/{rid}/transformations/{v['id']}/approve", json={"decision": "APPROVED"})
        assert r.status_code == 400 and "current files" in r.json()["detail"]


def test_generate_needs_complete_requirements(client):
    rid = client.post("/api/runs", json={"jira_key": "DATA-1234"}).json()["id"]
    client.post(f"/api/runs/{rid}/jira/retrieve")
    upload(client, rid, "customers.csv")
    r = client.post(f"/api/runs/{rid}/transformations/generate", json={"mode": "SQL"})
    assert r.status_code == 409 and "requirements are not complete" in r.json()["detail"]


def test_visual_definition_converts_to_sql_and_python(client, rid):
    spec = {
        "sources": [{"alias": "customers", "as": "c"}],
        "columns": [{"target": "NAME", "expr": {"fn": "UPPER", "args": [{"col": "c.CUSTOMER_NAME"}]}}],
    }
    sql = client.post(f"/api/runs/{rid}/transformations/compile-visual", json={"mode": "SQL", "visual_spec": spec}).json()
    assert "UPPER" in sql["sql"] and sql["python"] is None
    py = client.post(f"/api/runs/{rid}/transformations/compile-visual", json={"mode": "PYTHON", "visual_spec": spec}).json()
    assert "def transform" in py["python"] and not py["python_error"]
    outs = {}
    for mode, code in (("SQL", sql["sql"]), ("PYTHON", py["python"]), ("VISUAL", None)):
        v = client.post(
            f"/api/runs/{rid}/transformations", json={"mode": mode, "code": code or "", "visual_spec": spec if mode == "VISUAL" else None}
        ).json()
        assert v["validation"]["valid"], (mode, v["validation"])
        p = client.post(f"/api/runs/{rid}/transformations/{v['id']}/preview", json={"limit": 100}).json()
        outs[mode] = sorted(r["NAME"] or "" for r in p["preview"]["rows"])
    assert outs["SQL"] == outs["PYTHON"] == outs["VISUAL"]
