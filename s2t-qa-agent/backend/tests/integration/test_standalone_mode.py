"""Integration: standalone validation (no Jira), the separation of the two modes, and shared execution/reporting."""

import json
import threading
import time

import pytest
from conftest import SAMPLES, prepare_run, wait_exec

SA = SAMPLES / "standalone"


def _new(client, name="Customer dim check"):
    r = client.post("/api/runs", json={"mode": "STANDALONE", "name": name})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _upload(client, rid, role, name, content=None, **form):
    data = content if content is not None else (SA / name).read_bytes()
    r = client.post(f"/api/runs/{rid}/datasets/{role}", files={"file": (name, data)}, data=form)
    assert r.status_code == 200, r.text
    return r.json()


def _standalone_run(client, target="customer_dim_target.csv", target_bytes=None):
    rid = _new(client)
    _upload(client, rid, "sources", "customers_source.csv")
    _upload(client, rid, "target", target, target_bytes)
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    return rid


def _save(client, rid, cfg):
    r = client.put(f"/api/runs/{rid}/standalone/config", json=cfg)
    assert r.status_code == 200, r.text
    return r.json()


def _run(client, rid):
    r = client.post(f"/api/runs/{rid}/run-validation", json={})
    assert r.status_code == 200, r.text
    ex = wait_exec(client, r.json()[0]["id"])
    for _ in range(40):  # the report is generated right after the execution
        if client.get(f"/api/runs/{rid}/reports").json():
            break
        time.sleep(0.25)
    return ex


def _suggested(client, rid):
    g = client.get(f"/api/runs/{rid}/standalone/config").json()
    assert g["saved"] is False and g["config"]
    return g["config"], g["notes"]


@pytest.fixture
def no_jira(monkeypatch):
    """Fail the test if anything reaches Jira."""
    from app.services import jira, runs

    calls = []

    def boom(*a, **k):
        calls.append(a)
        raise AssertionError("Jira must not be called in standalone mode")

    monkeypatch.setattr(jira, "get_connector", boom)
    monkeypatch.setattr(runs, "get_connector", boom)
    return calls


# ------------------------------------------------------------------ creating runs
def test_run_creation_validates_the_mode(client):
    assert client.post("/api/runs", json={"mode": "STANDALONE", "name": "x", "jira_key": "DATA-1"}).status_code == 400
    assert client.post("/api/runs", json={"mode": "STANDALONE", "name": ""}).status_code == 400
    assert client.post("/api/runs", json={"mode": "JIRA"}).status_code == 400  # Jira-driven needs a ticket
    assert client.post("/api/runs", json={"mode": "OTHER", "name": "x"}).status_code == 422
    jira = client.post("/api/runs", json={"jira_key": "DATA-1234"}).json()  # existing clients: mode defaults to JIRA
    assert jira["mode"] == "JIRA"
    rid = _new(client)
    run = client.get(f"/api/runs/{rid}").json()
    assert run["mode"] == "STANDALONE" and run["jira_key"] == "" and run["standalone"]["configured"] is False
    assert [r["id"] for r in client.get("/api/runs?mode=STANDALONE").json()] == [rid]


def test_jira_only_steps_are_refused_on_a_standalone_run_by_the_backend(client):
    rid = _standalone_run(client)
    for method, path in [
        ("post", "jira/retrieve"),
        ("get", "jira"),
        ("get", "requirements"),
        ("get", "target-spec"),
        ("post", "target-spec/sync"),
        ("get", "transformations"),
        ("post", "transformations/generate"),
        ("post", "mappings/generate"),
    ]:
        kw = {"json": {"mode": "SQL"}} if method == "post" else {}
        r = getattr(client, method)(f"/api/runs/{rid}/{path}", **kw)
        assert r.status_code == 409 and "standalone run" in r.json()["detail"], (path, r.status_code)
    assert client.post(f"/api/runs/{rid}/test-pack/approve", json={"decision": "APPROVED"}).status_code == 409
    assert client.post(f"/api/runs/{rid}/approvals", json={"artifact_type": "TEST_CASES", "decision": "APPROVED"}).status_code == 409


def test_standalone_steps_are_refused_on_a_jira_run(client):
    rid = client.post("/api/runs", json={"jira_key": "DATA-1234"}).json()["id"]
    assert client.get(f"/api/runs/{rid}/standalone/config").status_code == 409
    assert client.put(f"/api/runs/{rid}/standalone/config", json={}).status_code == 409


# ------------------------------------------------------------------ the full standalone flow
def test_standalone_flow_finds_every_planted_defect_without_jira(client, no_jira):
    rid = _standalone_run(client)
    cfg, notes = _suggested(client, rid)
    # different names are still paired: CUST_ID <-> CUSTOMER_ID (key), JOINED_ON <-> JOIN_DATE
    assert cfg["keys"] == [{"target": "CUST_ID", "source": "CUSTOMER_ID"}]
    assert {p["target"]: p["source"] for p in cfg["columns"]}["JOINED_ON"] == "customers_source.JOIN_DATE"
    assert any("LOAD_TS" in n for n in notes)
    cfg["ignore_target"] = ["LOAD_TS"]
    cfg["not_null"] = ["EMAIL"]
    cfg["expected_types"] = {"CREDIT_LIMIT": "DECIMAL"}
    cfg["rules"] = [{"kind": "REGEX", "column": "EMAIL", "value": r"^[^@]+@[^@]+\.[a-z]+$", "description": "valid e-mail"}]
    saved = _save(client, rid, cfg)
    assert saved["built"] and not saved["stale"] and saved["approval_required"] is False and saved["can_run"]

    tcs = client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]
    assert {t["test_type"] for t in tcs} == {"POSITIVE", "NEGATIVE"}
    assert all(t["acceptance"] and t["steps"] and t["preconditions"] and t["expected_result"] for t in tcs)
    assert {t["category"] for t in tcs} >= {
        "File validation",
        "Schema validation",
        "Record comparison",
        "Column comparison",
        "Data quality",
        "User rules",
        "Statistical validation",
    }
    assert not any(t["requirement_ids"] or t["ac_ids"] for t in tcs)

    ex = _run(client, rid)
    assert ex["mode"] == "STANDALONE" and ex["transformation_version_id"] is None
    res = {r["test_case_id"]: r for r in ex["results"]}
    by_title = {t["title"]: res[t["id"]] for t in tcs}
    assert by_title["No source record is missing from the target"]["status"] == "FAIL"  # C009
    assert by_title["Target contains no additional records"]["status"] == "FAIL"  # C011
    assert by_title["Key is unique in the target"]["status"] == "FAIL"  # C011 twice
    assert by_title["CREDIT_LIMIT equals customers_source.CREDIT_LIMIT for every matched record"]["metrics"]["mismatches"] == 2
    assert by_title["FIRST_NAME equals customers_source.FIRST_NAME for every matched record"]["status"] == "FAIL"  # 'Anita '
    assert by_title["Every configured target column is present in the target file"]["status"] == "PASS"
    assert any(r["status"] == "SKIPPED" and "Not applicable" in r["message"] for r in ex["results"])  # not evaluable, nothing invented
    assert not no_jira

    data = json.loads(client.get(f"/api/reports/{client.get(f'/api/runs/{rid}/reports').json()[0]['id']}/download/json").content)
    s = data["summary"]
    assert s["validation_mode"] == "STANDALONE" and s["jira_ticket"] is None and s["overall"] == "FAIL" and s["pass_percentage"]
    d = data["data_comparison"]
    assert (d["missing_target_records"], d["additional_target_records"], d["duplicate_keys_in_target"]) == (1, 1, 1)
    assert d["column_level_mismatches"] == 4 and d["record_level_mismatches"] == 4  # C003, C005, C006, C008
    assert {f["role"] for f in data["file_validation"]} == {"Source", "Target"}
    assert data["schema_comparison"]["matched"] == 7 and data["configuration"]["keys"][0]["target"] == "CUST_ID"
    assert data["conclusion"]["title"] == "Failed" and data["conclusion"]["critical_failures"]
    assert all(r["acceptance"] and r["classification"] in ("Positive", "Negative") for r in data["test_results"])
    fa = data["failure_analysis"][0]
    assert {"failed_validation", "affected_columns", "affected_records", "ai_observation", "ai_recommendation"} <= set(fa)
    assert data["transformation"] is None and data["traceability"] == []
    for fmt in ("html", "xlsx", "powerbi"):
        assert client.get(f"/api/reports/{client.get(f'/api/runs/{rid}/reports').json()[0]['id']}/download/{fmt}").status_code == 200


def test_identical_files_pass(client):
    src = (SA / "customers_source.csv").read_bytes()
    rid = _standalone_run(client, "same.csv", src)
    cfg, _ = _suggested(client, rid)
    assert cfg["keys"] == [{"target": "CUSTOMER_ID", "source": "CUSTOMER_ID"}]
    _save(client, rid, cfg)
    ex = _run(client, rid)
    assert ex["summary"]["FAIL"] == 0 and ex["summary"]["ERROR"] == 0 and ex["summary"]["PASS"] > 20


def test_without_a_key_record_tests_are_blocked_not_guessed(client):
    rid = _standalone_run(client)
    cfg, _ = _suggested(client, rid)
    cfg["keys"] = []
    _save(client, rid, cfg)
    tcs = client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]
    blocked = [t for t in tcs if t["state"] == "BLOCKED"]
    assert blocked and all("No key is configured" in t["blocked_reason"] for t in blocked)
    assert not any(t["validation"]["type"] == "KEY_UNIQUE" and t["state"] == "READY" and t["validation"]["table"] == "actual" for t in tcs)
    ex = _run(client, rid)
    assert ex["summary"]["BLOCKED"] == len(blocked)


def test_invalid_configuration_is_rejected_with_every_problem(client):
    rid = _standalone_run(client)
    cfg, _ = _suggested(client, rid)
    cfg["keys"] = [{"target": "NOPE", "source": "CUSTOMER_ID"}]
    cfg["columns"].append({"target": "EMAIL", "source": "customers_source.EMAIL"})  # paired twice
    cfg["rules"] = [{"kind": "REGEX", "column": "EMAIL", "value": "(["}, {"kind": "CONDITION", "value": "read_csv('/etc/passwd') IS NULL"}]
    cfg["source_filter"] = "UNKNOWN_COL = 1"
    r = client.put(f"/api/runs/{rid}/standalone/config", json=cfg)
    assert r.status_code == 400
    msg = r.json()["detail"]
    for part in ("'NOPE' not found", "paired more than once", "not a valid regular expression", "not allowed", "Source filter"):
        assert part in msg, part
    assert client.post(f"/api/runs/{rid}/run-validation", json={}).status_code in (400, 409)  # nothing saved: cannot run


def test_missing_additional_columns_and_type_mismatch(client):
    target = b"CUSTOMER_ID,FIRST_NAME,CREDIT_LIMIT,EXTRA\nC001,Asha,lots,1\nC002,Ravi,25000,2\n"
    rid = _standalone_run(client, "narrow.csv", target)
    cfg, _ = _suggested(client, rid)
    cfg["expected_types"] = {"CREDIT_LIMIT": "DECIMAL"}
    _save(client, rid, cfg)
    ex = _run(client, rid)
    tcs = {t["id"]: t for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]}
    res = {tcs[r["test_case_id"]]["title"]: r for r in ex["results"]}
    # LAST_NAME, EMAIL, ... exist only in the source: not mapping them is allowed
    assert res["Every configured target column is present in the target file"]["status"] == "PASS"
    extra = res["Every target column has a source column or a rule"]
    assert extra["status"] == "FAIL" and "EXTRA" in extra["message"]
    assert res["Paired columns have compatible data types"]["status"] == "FAIL"  # CREDIT_LIMIT is text in the target
    assert res["Every CREDIT_LIMIT value is a valid decimal"]["status"] == "FAIL"  # 'lots'


def test_null_values_and_header_problems_in_the_target(client):
    target = b"CUSTOMER_ID,EMAIL,EMAIL\nC001,,x\nC002,b@x.com,y\n"
    rid = _standalone_run(client, "dup.csv", target)
    cfg, _ = _suggested(client, rid)
    cfg["not_null"] = ["EMAIL"]
    _save(client, rid, cfg)
    ex = _run(client, rid)
    tcs = {t["id"]: t for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]}
    res = {tcs[r["test_case_id"]]["title"]: r for r in ex["results"]}
    assert res["EMAIL is never empty in the target"]["status"] == "FAIL"
    header = res["Target header has no duplicate or blank column names"]
    assert header["status"] == "FAIL" and "EMAIL" in header["message"]


def test_multiple_source_files_stacked_and_semicolon_delimiter(client):
    rows = (SA / "customers_source.csv").read_text().splitlines()
    head, body = rows[0], rows[1:]
    rid = _new(client)
    _upload(client, rid, "sources", "part1.csv", ("\n".join([head, *body[:5]]) + "\n").encode())
    _upload(client, rid, "sources", "part2.csv", ("\n".join([head, *body[5:]]) + "\n").encode())
    tgt = "\n".join(r.replace(",", ";") for r in rows) + "\n"
    t = _upload(client, rid, "target", "all.csv", tgt.encode())
    assert t["parse_info"]["delimiter"] == ";"
    client.post(f"/api/runs/{rid}/profile")
    cfg, notes = _suggested(client, rid)
    assert cfg["combine"] == "UNION" and set(cfg["sources"]) == {"part1", "part2"}
    cfg["expected_delimiter"] = ";"
    _save(client, rid, cfg)
    ex = _run(client, rid)
    assert ex["summary"]["FAIL"] == 0, [r for r in ex["results"] if r["status"] == "FAIL"]


def test_replacing_the_target_rebuilds_the_pack_from_the_saved_configuration(client):
    rid = _standalone_run(client)
    cfg, _ = _suggested(client, rid)
    _save(client, rid, cfg)
    before = client.get(f"/api/runs/{rid}/test-pack").json()
    _upload(
        client,
        rid,
        "target",
        "customer_dim_target.csv",
        (SA / "customer_dim_target.csv").read_bytes() + b"C012,X,Y,x@y.com,SME,1,2024-01-01,2026-11-30 02:00:00\n",
    )
    after = client.get(f"/api/runs/{rid}/test-pack").json()
    assert before["built"] and after["built"] and not after["stale"] and after["can_run"]


# ------------------------------------------------------------------ shared engine: concurrency and failures
def test_concurrent_executions_of_two_runs(client):
    a, b = _standalone_run(client), _standalone_run(client)
    for rid in (a, b):
        cfg, _ = _suggested(client, rid)
        _save(client, rid, cfg)
    out = {}

    def go(rid):
        out[rid] = client.post(f"/api/runs/{rid}/run-validation", json={}).json()[0]["id"]

    threads = [threading.Thread(target=go, args=(r,)) for r in (a, b)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    done = [wait_exec(client, out[r]) for r in (a, b)]
    assert [d["status"] for d in done] == ["COMPLETED", "COMPLETED"]
    assert done[0]["summary"] == done[1]["summary"]


def test_a_second_execution_of_the_same_run_is_prevented_while_one_runs(client, monkeypatch):
    from app.services import execution

    rid = _standalone_run(client)
    cfg, _ = _suggested(client, rid)
    _save(client, rid, cfg)
    monkeypatch.setattr(execution, "launch", lambda eid: None)  # keep the first one QUEUED
    assert client.post(f"/api/runs/{rid}/execute/actual", json={}).status_code == 200
    r = client.post(f"/api/runs/{rid}/execute/actual", json={})
    assert r.status_code == 409 and "duplicate execution prevented" in r.json()["detail"]


def test_database_failure_returns_a_clear_503(client):
    from sqlalchemy.exc import OperationalError

    from app.db import get_db
    from app.main import create_app

    class Broken:
        def __getattr__(self, name):
            def fail(*a, **k):
                raise OperationalError("SELECT", {}, Exception("database is locked"))

            return fail

    app = client.app
    app.dependency_overrides[get_db] = lambda: Broken()
    try:
        r = client.get("/api/runs")
        assert r.status_code == 503 and "database is not available" in r.json()["detail"]
    finally:
        app.dependency_overrides.clear()
    del create_app


# ------------------------------------------------------------------ Jira mode keeps working and gains acceptance criteria
def test_jira_mode_still_runs_and_every_test_has_acceptance_criteria(client):
    rid, _ = prepare_run(client)
    run = client.get(f"/api/runs/{rid}").json()
    assert run["mode"] == "JIRA" and "standalone" not in run
    tcs = client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]
    assert all(t["acceptance"] for t in tcs) and any(t["ac_ids"] for t in tcs)
    assert client.post(f"/api/runs/{rid}/test-pack/approve", json={"decision": "APPROVED"}).status_code == 200
    ex = wait_exec(client, client.post(f"/api/runs/{rid}/run-validation", json={}).json()[0]["id"])
    assert ex["mode"] == "JIRA" and ex["summary"]["FAIL"] > 0


@pytest.mark.parametrize(("code", "status"), [("NOT_FOUND", 400), ("UNAUTHORIZED", 400), ("UPSTREAM", 502), ("TIMEOUT", 502)])
def test_jira_failures_are_reported_per_kind(client, monkeypatch, code, status):
    from app.services import runs
    from app.services.jira import JiraError

    class Failing:
        def fetch(self, key):
            raise JiraError(code, f"simulated {code}")

    monkeypatch.setattr(runs, "get_connector", lambda: Failing())
    rid = client.post("/api/runs", json={"jira_key": "DATA-1234"}).json()["id"]
    r = client.post(f"/api/runs/{rid}/jira/retrieve")
    assert r.status_code == status and code in r.json()["detail"]
    assert client.get(f"/api/runs/{rid}").json()["exception_state"] == "JIRA_RETRIEVAL_FAILED"


def test_invalid_jira_ticket_id_is_rejected(client):
    for key in ("not a key", "DROP TABLE", "A-"):
        assert client.post("/api/runs", json={"jira_key": key}).status_code == 400


# ------------------------------------------------------------------ column rules: SQL, visual builder, Python
def _derived_target():
    src = {r.split(",")[0]: r.split(",") for r in (SA / "customers_source.csv").read_text().splitlines()[1:]}
    rows = ["CUST_ID,FULL_NAME,SEGMENT_CODE,CREDIT_K"]
    for cid, f in src.items():
        if cid == "C004":
            continue  # missing record
        full = f"{f[1]} {f[2]}".upper() if cid != "C002" else "RAVI K."  # one wrong value for the SQL rule
        code = {"RETAIL": "R", "CORPORATE": "C", "SME": "S"}.get(f[4], "?")
        k = "" if not f[5] else str(round(float(f[5]) / 1000, 1))
        rows.append(f"{cid},{full},{code},{k}")
    return ("\n".join(rows) + "\n").encode()


RULES = [
    {"target": "FULL_NAME", "method": "SQL", "expression": "UPPER(FIRST_NAME || ' ' || LAST_NAME)", "compare": "TEXT"},
    {
        "target": "SEGMENT_CODE",
        "method": "VISUAL",
        "compare": "TEXT",
        "visual": {"source": "customers_source.SEGMENT", "steps": [{"op": "MAP_VALUES", "args": ["RETAIL=R, CORPORATE=C, SME=S", "?"]}]},
    },
    {
        "target": "CREDIT_K",
        "method": "PYTHON",
        "source": "customers_source.CREDIT_LIMIT",
        "compare": "NUMBER",
        "python": "None if value is None else round(value / 1000, 1)",
    },
]


def test_column_rules_in_sql_visual_and_python(client, no_jira):
    rid = _standalone_run(client, "derived.csv", _derived_target())
    cfg, _ = _suggested(client, rid)
    cfg["columns"] = RULES
    for col in RULES:  # try each rule before saving: expected next to target value
        r = client.post(f"/api/runs/{rid}/standalone/preview-column", json={"config": cfg, "column": col})
        assert r.status_code == 200, r.text
        rows = r.json()["rows"]
        assert rows and all("expected" in x and "target" in x for x in rows)
    prev = client.post(f"/api/runs/{rid}/standalone/preview-column", json={"config": cfg, "column": RULES[1]}).json()
    assert prev["rule"]["expression"].startswith("CASE") and {x["expected"] for x in prev["rows"]} <= {"R", "C", "S", "?"}
    saved = _save(client, rid, cfg)
    stored = {c["target"]: c for c in saved["config"]["columns"]}
    assert stored["FULL_NAME"]["uses"] == ["customers_source.FIRST_NAME", "customers_source.LAST_NAME"] or set(
        stored["FULL_NAME"]["uses"]
    ) == {"customers_source.FIRST_NAME", "customers_source.LAST_NAME"}
    assert stored["SEGMENT_CODE"]["method"] == "VISUAL" and "CASE" in stored["SEGMENT_CODE"]["expression"]
    schema = client.post(f"/api/runs/{rid}/standalone/schema").json()
    assert schema["summary"]["COMPUTED"] == 3

    ex = _run(client, rid)
    tcs = {t["id"]: t for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]}
    res = {tcs[r["test_case_id"]]["title"]: r for r in ex["results"]}
    title = next(t for t in res if t.startswith("FULL_NAME equals"))
    assert res[title]["status"] == "FAIL" and res[title]["metrics"]["mismatches"] == 1  # C002 'RAVI K.'
    assert res[next(t for t in res if t.startswith("SEGMENT_CODE equals"))]["status"] == "PASS"
    assert res[next(t for t in res if t.startswith("CREDIT_K equals the Python rule"))]["status"] == "PASS"
    assert res["Target has exactly the configured columns"]["status"] == "PASS"  # unused source columns do not count
    assert res["No source record is missing from the target"]["status"] == "FAIL"  # C004
    report = client.get(f"/api/reports/{client.get(f'/api/runs/{rid}/reports').json()[0]['id']}/download/html").text
    assert "python rule on customers_source.CREDIT_LIMIT" in report and "visual rule" in report and not no_jira


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ({"method": "SQL", "expression": "SUM(CREDIT_LIMIT)"}, "Aggregates"),
        ({"method": "SQL", "expression": "NOPE || 'x'"}, "not found"),
        ({"method": "VISUAL", "visual": {"source": "customers_source.SEGMENT", "steps": [{"op": "DIVIDE", "args": [0]}]}}, "divide by 0"),
        ({"method": "PYTHON", "source": "customers_source.EMAIL", "python": "open('/etc/passwd').read()"}, "not allowed"),
        ({"method": "MAGIC"}, "rule type must be one of"),
    ],
)
def test_bad_column_rules_are_refused_on_save_and_preview(client, rule, message):
    rid = _standalone_run(client, "derived.csv", _derived_target())
    cfg, _ = _suggested(client, rid)
    cfg["columns"] = [{"target": "FULL_NAME", "compare": "AUTO", **rule}]
    r = client.put(f"/api/runs/{rid}/standalone/config", json=cfg)
    assert r.status_code == 400 and message in r.json()["detail"], r.json()["detail"]
    r = client.post(f"/api/runs/{rid}/standalone/preview-column", json={"config": cfg, "column": cfg["columns"][0]})
    assert r.status_code == 400 and message in r.json()["detail"]


def test_a_python_rule_that_fails_at_run_time_stops_the_execution_with_a_clear_message(client):
    rid = _standalone_run(client, "derived.csv", _derived_target())
    cfg, _ = _suggested(client, rid)
    cfg["columns"] = [{"target": "CREDIT_K", "method": "PYTHON", "source": "customers_source.CREDIT_LIMIT", "python": "value / 1000"}]
    _save(client, rid, cfg)  # valid code; C003 has no credit limit, so value is None at run time
    ex = wait_exec(client, client.post(f"/api/runs/{rid}/run-validation", json={}).json()[0]["id"])
    assert ex["status"] == "FAILED" and "Python rule for CREDIT_K failed on record 3" in ex["error"]
    assert all(r["status"] == "NOT_EXECUTED" for r in ex["results"])  # never reported as FAIL
