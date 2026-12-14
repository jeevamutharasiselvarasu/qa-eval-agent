"""Integration: standalone validation (no Jira), the separation of the two modes, and shared execution/reporting."""

import json
import threading
import time

import pytest
from conftest import SAMPLES, C, core, prepare_run, wait_exec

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
    nc = {i["test_case"] for i in client.get(f"/api/runs/{rid}/data-coverage").json()["not_covered"]}
    assert not (nc & set(res)) and set(res) == {t["id"] for t in tcs} - nc  # not-covered tests are not executed
    by_title = {core(t["title"]): res[t["id"]] for t in tcs if t["id"] in res}
    assert by_title[C("No source record is missing from the target")]["status"] == "FAIL"  # C009
    assert by_title[C("Target contains no additional records")]["status"] == "FAIL"  # C011
    assert by_title[C("Key CUST_ID is unique in the target (customer_dim_target)")]["status"] == "FAIL"  # C011 twice
    assert by_title[C("CREDIT_LIMIT equals the source column CREDIT_LIMIT for every matched record")]["metrics"]["mismatches"] == 2
    assert by_title[C("FIRST_NAME equals the source column FIRST_NAME for every matched record")]["status"] == "FAIL"  # 'Anita '
    assert by_title[C("Every configured target column is present in the target file")]["status"] == "PASS"
    assert nc and not any(r["status"] == "SKIPPED" and "Not applicable" in r["message"] for r in ex["results"])  # not covered: not run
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
    cfg["rules"] = [{"kind": "REGEX", "column": "EMAIL", "value": "(["}, {"kind": "RANGE", "column": "CREDIT_LIMIT", "value": [5, 1]}]
    r = client.put(f"/api/runs/{rid}/standalone/config", json=cfg)
    assert r.status_code == 400
    msg = r.json()["detail"]
    for part in ("'NOPE' not found", "paired more than once", "not a valid regular expression", "minimum is larger"):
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
    res = {core(tcs[r["test_case_id"]]["title"]): r for r in ex["results"]}
    # LAST_NAME, EMAIL, ... exist only in the source: not mapping them is allowed
    assert res[C("Every configured target column is present in the target file")]["status"] == "PASS"
    extra = res[C("Every target column has a source column")]
    assert extra["status"] == "FAIL" and "EXTRA" in extra["message"]
    assert res[C("Paired columns have compatible data types")]["status"] == "FAIL"  # CREDIT_LIMIT is text in the target
    assert res[C("Every CREDIT_LIMIT value is a valid decimal")]["status"] == "FAIL"  # 'lots'


def test_null_values_and_header_problems_in_the_target(client):
    target = b"CUSTOMER_ID,EMAIL,EMAIL\nC001,,x\nC002,b@x.com,y\n"
    rid = _standalone_run(client, "dup.csv", target)
    cfg, _ = _suggested(client, rid)
    cfg["not_null"] = ["EMAIL"]
    _save(client, rid, cfg)
    ex = _run(client, rid)
    tcs = {t["id"]: t for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]}
    res = {core(tcs[r["test_case_id"]]["title"]): r for r in ex["results"]}
    assert res[C("EMAIL is never empty in the target")]["status"] == "FAIL"
    header = res[C("Target header has no duplicate or blank column names")]
    assert header["status"] == "FAIL" and "EMAIL" in header["message"]


def test_one_source_file_only_a_new_one_replaces_it_and_semicolon_delimiter(client):
    rows = (SA / "customers_source.csv").read_text().splitlines()
    head, body = rows[0], rows[1:]
    rid = _new(client)
    _upload(client, rid, "sources", "part1.csv", ("\n".join([head, *body[:5]]) + "\n").encode())
    tgt = "\n".join(r.replace(",", ";") for r in rows) + "\n"
    t = _upload(client, rid, "target", "all.csv", tgt.encode())
    assert t["parse_info"]["delimiter"] == ";"
    client.post(f"/api/runs/{rid}/profile")
    cfg, _ = _suggested(client, rid)
    assert cfg["sources"] == ["part1"] and "combine" not in cfg and "lookup_keys" not in cfg
    cfg["expected_delimiter"] = ";"
    _save(client, rid, cfg)
    # a second source file replaces the first one; the saved pairs still fit, so the pack is rebuilt
    _upload(client, rid, "sources", "full.csv", ("\n".join(rows) + "\n").encode())
    ds = [d for d in client.get(f"/api/runs/{rid}/datasets").json() if d["role"] == "SOURCE"]
    assert [d["alias"] for d in ds] == ["full"]
    st = client.get(f"/api/runs/{rid}/test-pack").json()
    assert st["built"] and not st["stale"] and st["can_run"], st["blockers"]
    ex = _run(client, rid)
    assert ex["summary"]["FAIL"] == 0, [r for r in ex["results"] if r["status"] == "FAIL"]
    saved = client.get(f"/api/runs/{rid}/standalone/config").json()["config"]
    assert saved["sources"] == ["full"] and all(p["source"].startswith("full.") for p in saved["columns"])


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


# ------------------------------------------------------------------ no transformations without Jira
@pytest.mark.parametrize(
    "change",
    [
        {"columns": [{"target": "EMAIL", "method": "SQL", "expression": "UPPER(EMAIL)"}]},
        {"columns": [{"target": "EMAIL", "method": "PYTHON", "source": "customers_source.EMAIL", "python": "value.upper()"}]},
        {
            "columns": [
                {"target": "SEGMENT", "method": "VISUAL", "visual": {"source": "customers_source.SEGMENT", "steps": [{"op": "TRIM"}]}}
            ]
        },
        {"rules": [{"kind": "CONDITION", "value": "CREDIT_LIMIT >= 0"}]},
        {"source_filter": "SEGMENT = 'SME'"},
        {"combine": "LOOKUP"},
    ],
)
def test_rules_calculations_filters_and_several_sources_are_refused(client, change):
    rid = _standalone_run(client)
    cfg, _ = _suggested(client, rid)
    cfg.update(change)
    r = client.put(f"/api/runs/{rid}/standalone/config", json=cfg)
    assert r.status_code == 400 and ("as it is" in r.json()["detail"] or "one source file" in r.json()["detail"]), r.json()["detail"]
    assert client.post(f"/api/runs/{rid}/standalone/preview-column", json={}).status_code == 404  # no rule preview any more


def test_expected_data_is_the_source_as_it_is(client):
    rid = _standalone_run(client)
    cfg, _ = _suggested(client, rid)
    saved = _save(client, rid, cfg)["config"]
    assert all(set(p) == {"target", "source", "compare", "tolerance", "trim", "case_insensitive"} for p in saved["columns"])
    schema = client.post(f"/api/runs/{rid}/standalone/schema").json()
    assert "COMPUTED" not in schema["summary"] and {r["status"] for r in schema["rows"]} <= {
        "MATCHED",
        "RENAMED",
        "TYPE_DIFFERS",
        "NO_SOURCE",
    }


def test_uploading_the_same_source_again_changes_nothing_and_says_so(client):
    rid = _standalone_run(client)
    r = client.post(f"/api/runs/{rid}/datasets/sources", files={"file": ("again.csv", (SA / "customers_source.csv").read_bytes())})
    assert r.status_code == 409 and "same content as a source file already in this run" in r.json()["detail"]
    assert [d["filename"] for d in client.get(f"/api/runs/{rid}/datasets").json() if d["role"] == "SOURCE"] == ["customers_source.csv"]


def test_read_options_can_be_changed_on_an_uploaded_file(client):
    """Data files tab: read the stored file again with another delimiter / header / column names."""
    rid = _new(client)
    _upload(client, rid, "sources", "customers_source.csv")
    body = b"\n".join((SA / "customers_source.csv").read_bytes().splitlines()[1:]).replace(b",", b"|") + b"\n"  # no header, pipes
    t = _upload(client, rid, "target", "no_header.txt", body)
    assert len(t["columns"]) != 7 or t["columns"][0]["name"] != "CUSTOMER_ID"  # read wrongly at first
    names = "CUSTOMER_ID,FIRST_NAME,LAST_NAME,EMAIL,SEGMENT,CREDIT_LIMIT,JOIN_DATE"
    r = client.post(f"/api/runs/{rid}/datasets/{t['id']}/read-options", json={"delimiter": "|", "header": "no", "column_names": names})
    assert r.status_code == 200, r.text
    new = r.json()["dataset"]
    assert [c["name"] for c in new["columns"]] == names.split(",") and new["row_count"] == 10
    assert new["parse_info"]["options"] == {"delimiter": "|", "header": "no", "column_names": names}
    targets = [d for d in client.get(f"/api/runs/{rid}/datasets").json() if d["role"] == "TARGET"]
    assert [d["id"] for d in targets] == [new["id"]]
    again = client.post(
        f"/api/runs/{rid}/datasets/{new['id']}/read-options", json={"delimiter": "|", "header": "no", "column_names": names}
    )
    assert again.json()["unchanged"] is True
    # the configuration built on the corrected file runs and finds no difference
    client.post(f"/api/runs/{rid}/profile")
    cfg, _ = _suggested(client, rid)
    _save(client, rid, cfg)
    ex = _run(client, rid)
    assert ex["summary"]["FAIL"] == 0, [r["message"] for r in ex["results"] if r["status"] == "FAIL"]
    # options the file cannot be read with: refused and the current version is kept
    bad = client.post(f"/api/runs/{rid}/datasets/{new['id']}/read-options", json={"delimiter": "|", "header": "no", "column_names": "A,B"})
    assert bad.status_code in (400, 422) and "previous version is kept" in bad.json()["detail"]
    assert [d["id"] for d in client.get(f"/api/runs/{rid}/datasets").json() if d["role"] == "TARGET"] == [new["id"]]
    assert client.post(f"/api/runs/{rid}/datasets/DS-NOPE/read-options", json={}).status_code == 404
    assert client.post(f"/api/runs/{rid}/datasets/{new['id']}/read-options", json={"header": "maybe"}).status_code == 400


def test_composite_key_gets_its_edge_case_tests(client):
    """A key of several columns: the edge-case tests name records by all of them, and find a defect on exactly those."""
    rid = _standalone_run(client)
    cfg, _ = _suggested(client, rid)
    email = next(p for p in cfg["columns"] if p["target"] == "EMAIL")
    cfg["keys"] = cfg["keys"] + [{"target": "EMAIL", "source": email["source"].split(".", 1)[1]}]
    cfg["columns"] = [p for p in cfg["columns"] if p["target"] != "EMAIL"]
    cfg["ignore_target"] = ["LOAD_TS"]
    _save(client, rid, cfg)
    tcs = client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]
    edge = [t for t in tcs if t["validation"].get("scope")]
    assert edge and all(t["validation"]["scope"]["restrict"]["actual"] == ["CUST_ID", "EMAIL"] for t in edge)
    ex = _run(client, rid)
    res = {r["test_case_id"]: r for r in ex["results"]}
    by = {core(t["title"]): res[t["id"]] for t in edge if t["id"] in res}
    r = by[C("CREDIT_LIMIT is carried over correctly for records with an empty (null) CREDIT_LIMIT")]
    assert r["status"] == "FAIL" and "Checked on the 1 record(s)" in r["message"]  # the target fills the empty limit
    assert by[C("SEGMENT is carried over correctly for records with an empty (null) SEGMENT")]["status"] == "PASS"
    assert all(x["status"] != "ERROR" for x in ex["results"]), [x["message"] for x in ex["results"] if x["status"] == "ERROR"]


def test_standalone_defects_are_one_per_problem_not_one_per_test(client):
    rid = _standalone_run(client)
    cfg, _ = _suggested(client, rid)
    cfg["ignore_target"] = ["LOAD_TS"]
    _save(client, rid, cfg)
    ex = _run(client, rid)
    failed = {r["test_case_id"] for r in ex["results"] if r["status"] == "FAIL"}
    client.post(f"/api/runs/{rid}/defects/draft")
    ds = [d for d in client.get(f"/api/runs/{rid}/defects").json() if d["status"] != "DISCARDED"]
    assert len(ds) < len(failed)  # failures that point at one problem share a defect
    titles = [d["title"].lower() for d in ds]
    assert len(titles) == len(set(titles))
    for col in ("FIRST_NAME", "CREDIT_LIMIT"):  # a column's failures, values and statistics, are one defect
        assert sum(d["title"].upper().startswith(col) for d in ds) == 1, titles
    records = [d for d in ds if "missing from the target" in d["title"]]
    assert len(records) == 1 and "unexpected records" in records[0]["title"]
    assert sorted(t for d in ds for t in d["test_case_ids"]) == sorted(failed)  # every failed test is in exactly one


def test_a_source_without_a_header_row_is_detected_and_paired_with_the_target_by_its_data(client):
    """The first row of a headerless source is a record: it is kept, the columns are named COL_1 ... and each target column
    is paired with the source column holding the same data, as it would be with the real names."""
    lines = (SA / "customers_source.csv").read_text().splitlines()
    rid = _new(client, "Headerless source")
    d = _upload(client, rid, "sources", "customers_noheader.csv", ("\n".join(lines[1:]) + "\n").encode())
    assert [c["name"] for c in d["columns"]] == [f"COL_{i}" for i in range(1, 8)]
    assert d["row_count"] == len(lines) - 1 and d["parse_info"]["header_auto"] is True
    _upload(client, rid, "target", "customer_dim_target.csv")
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    cfg, notes = _suggested(client, rid)
    pairs = {c["target"]: c["source"].split(".", 1)[1] for c in cfg["columns"]}
    real = lines[0].split(",")
    want = {
        "FIRST_NAME": "FIRST_NAME",
        "LAST_NAME": "LAST_NAME",
        "EMAIL": "EMAIL",
        "SEGMENT": "SEGMENT",
        "CREDIT_LIMIT": "CREDIT_LIMIT",
        "JOINED_ON": "JOIN_DATE",
    }
    for t, s in want.items():
        assert pairs.get(t) == f"COL_{real.index(s) + 1}", (t, pairs)
    assert cfg["keys"] == [{"target": "CUST_ID", "source": "COL_1"}]
    assert any("no header row" in n for n in notes)

    # names for the columns, from the target, which can be applied by reading the file again
    sug = client.get(f"/api/runs/{rid}/datasets/{d['id']}/name-suggestions").json()
    by = {x["column"]: x["suggested"] for x in sug["columns"]}
    assert by["COL_1"] == "CUST_ID" and by["COL_7"] == "JOINED_ON" and by["COL_4"] == "EMAIL"
    r = client.post(f"/api/runs/{rid}/datasets/{d['id']}/read-options", json={"header": "no", "column_names": sug["names"]})
    assert r.status_code == 200, r.text
    assert [c["name"] for c in r.json()["dataset"]["columns"]][:2] == ["CUST_ID", "FIRST_NAME"] and r.json()["dataset"]["row_count"] == 10

    # the run works end to end; the source has no header row, which is fine for a source
    _save(client, rid, _suggested(client, rid)[0])
    ex = _run(client, rid)
    assert ex["summary"]["PASS"] > 0


def test_a_target_without_a_header_row_fails_the_file_check(client):
    lines = (SA / "customer_dim_target.csv").read_text().splitlines()
    rid = _new(client, "Headerless target")
    _upload(client, rid, "sources", "customers_source.csv")
    t = _upload(client, rid, "target", "target_noheader.csv", ("\n".join(lines[1:]) + "\n").encode())
    assert t["parse_info"]["header_auto"] is True and t["columns"][0]["name"] == "COL_1"
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    cfg, _ = _suggested(client, rid)
    assert {c["source"].split(".")[1] for c in cfg["columns"]} >= {"FIRST_NAME", "EMAIL"}  # paired by data the other way round too
    _save(client, rid, cfg)
    ex = _run(client, rid)
    head = [r for r in ex["results"] if "no header row" in (r.get("message") or r.get("actual") or "")]
    assert head and head[0]["status"] == "FAIL", [
        (r["status"], r.get("actual")) for r in ex["results"] if "header" in (r.get("title") or "").lower()
    ]


def test_a_file_with_a_header_row_is_still_read_with_it():
    from app.services.datasets import first_row_is_data

    assert not first_row_is_data([["CUSTOMER_ID", "Name", "Amount"], ["C1", "A", "1"], ["C2", "B", "2"]])
    assert first_row_is_data([["C1", "Asha", "10.5"], ["C2", "Ravi", "3"], ["C3", "Meera", "7"]])
    assert first_row_is_data([["C101", "Asha Rao", "RETAIL", "asha@example.com"], ["C102", "Ravi", "CORPORATE", "r@example.com"]])
    assert not first_row_is_data([["only one row"]])


def test_files_are_profiled_at_upload_and_the_profile_is_reused(client):
    rid = _new(client, "Profile at upload")
    _upload(client, rid, "sources", "customers_source.csv")
    _upload(client, rid, "target", "customer_dim_target.csv")
    before = client.get(f"/api/runs/{rid}/profiles").json()
    assert all(x["profile"] and x["profile"]["columns"] for x in before)  # ready before "Read and profile"
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    after = client.get(f"/api/runs/{rid}/profiles").json()
    assert [x["profile"] for x in after] == [x["profile"] for x in before]
    from sqlalchemy import text

    from app.db import get_engine

    with get_engine().connect() as con:  # one profile per file: nothing was computed again
        ids = [x["dataset"]["id"] for x in after]
        n = con.execute(text("SELECT COUNT(*) FROM qa_dataset_profiles WHERE dataset_id IN (:a, :b)"), {"a": ids[0], "b": ids[1]}).scalar()
    assert n == 2
    assert client.get(f"/api/runs/{rid}").json()["status"] == "DATASETS_PROFILED"


def _two_status_files(n=40, key=True):
    import random

    rnd = random.Random(7)
    rows = [(f"K{i:03d}", rnd.choice("ABC"), rnd.choice("ABC")) for i in range(n)]
    tgt = "ID,STATUS_X,STATUS_Y\n" + "".join(f"{k if key else 'K'},{a},{b}\n" for k, a, b in rows)
    src = "".join(f"{k if key else 'K'},{b},{a}\n" for k, a, b in rows)  # no header row; the two status columns swapped
    return src.encode(), tgt.encode()


def test_columns_with_the_same_values_are_told_apart_record_by_record_through_the_key(client):
    src, tgt = _two_status_files()
    rid = _new(client, "Two status columns")
    _upload(client, rid, "sources", "s.csv", src)
    _upload(client, rid, "target", "t.csv", tgt)
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    cfg, _ = _suggested(client, rid)
    pairs = {c["target"]: (c["source"].split(".")[1], c["confidence"]) for c in cfg["columns"]}
    assert pairs == {"STATUS_X": ("COL_3", "HIGH"), "STATUS_Y": ("COL_2", "HIGH")}, pairs


def test_without_a_key_an_equally_good_other_column_is_flagged_for_a_check(client):
    src, tgt = _two_status_files(key=False)
    rid = _new(client, "Two status columns, no key")
    _upload(client, rid, "sources", "s.csv", src)
    _upload(client, rid, "target", "t.csv", tgt)
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    cfg, notes = _suggested(client, rid)
    low = [c for c in cfg["columns"] if c["target"].startswith("STATUS")]
    assert low and all(c["confidence"] == "LOW" and c.get("alternatives") for c in low), low
    assert any("need a check" in n for n in notes)


def test_a_saved_configuration_is_offered_for_files_with_the_same_layout(client):
    rid1 = _standalone_run(client)
    cfg, _ = _suggested(client, rid1)
    cfg["ignore_target"] = ["LOAD_TS"]
    cfg["not_null"] = ["EMAIL"]
    _save(client, rid1, cfg)
    rid2 = _new(client, "Next load")
    _upload(
        client,
        rid2,
        "sources",
        "customers_source.csv",
        (SA / "customers_source.csv").read_bytes() + b"C099,New,Person,np@example.com,RETAIL,1.00,2024-09-09\n",
    )
    _upload(client, rid2, "target", "customer_dim_target.csv")
    g = client.get(f"/api/runs/{rid2}/standalone/config").json()
    assert g["reuse"]["run_id"] == rid1 and g["reuse"]["config"]["not_null"] == ["EMAIL"]
    assert g["reuse"]["config"]["ignore_target"] == ["LOAD_TS"]
    # another layout: nothing to reuse
    rid3 = _new(client, "Other layout")
    _upload(client, rid3, "sources", "customers_source.csv")
    _upload(client, rid3, "target", "t.csv", b"A,B\n1,2\n")
    assert client.get(f"/api/runs/{rid3}/standalone/config").json().get("reuse") is None


def test_the_same_file_as_source_and_target_with_another_key_column_saves(client):
    """Changing the key to a column that is also in the column pairs used to fail with 'paired more than once'."""
    rid = _new(client, "Same file both sides")
    _upload(client, rid, "sources", "customers_source.csv")
    _upload(client, rid, "target", "customers_source.csv")
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    cfg, _ = _suggested(client, rid)
    assert cfg["keys"] == [{"target": "CUSTOMER_ID", "source": "CUSTOMER_ID"}]
    cfg["keys"] = [{"target": "EMAIL", "source": "EMAIL"}]  # EMAIL stays in the column pairs too
    saved = _save(client, rid, cfg)["config"]
    assert saved["keys"] == [{"target": "EMAIL", "source": "EMAIL"}]
    assert "EMAIL" not in [c["target"] for c in saved["columns"]]
    # a key whose pair points at another source column is still refused, with a clear message
    bad = {**cfg, "columns": [*cfg["columns"], {"target": "EMAIL", "source": "customers_source.SEGMENT"}]}
    r = client.put(f"/api/runs/{rid}/standalone/config", json=bad)
    assert r.status_code == 400 and "EMAIL is a key column paired with EMAIL" in r.text, r.text
    # the old key column gets its pair back (the Configure page does this when the key changes); then all tests pass
    cfg["columns"] = [*cfg["columns"], {"target": "CUSTOMER_ID", "source": "customers_source.CUSTOMER_ID"}]
    _save(client, rid, cfg)
    ex = _run(client, rid)
    assert ex["summary"]["FAIL"] == 0, [(r["title"], r["actual"]) for r in ex["results"] if r["status"] == "FAIL"]


def test_the_suggested_key_and_the_key_tests_name_the_target_and_source_tables(client):
    rid = _standalone_run(client)
    cfg, notes = _suggested(client, rid)
    assert any("target customer_dim_target.CUST_ID ↔ source customers_source.CUSTOMER_ID" in n for n in notes), notes
    _save(client, rid, cfg)
    titles = [t["title"] for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]]
    assert any("CUST_ID is unique in the target (customer_dim_target)" in t for t in titles)
    assert any("CUSTOMER_ID is unique in the source (customers_source)" in t for t in titles)
