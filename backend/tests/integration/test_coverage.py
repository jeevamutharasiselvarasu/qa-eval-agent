"""Verification / validation classes and coverage percentages."""

import io
import json

import pytest
from conftest import SAMPLES, prepare_run, wait_exec

from app.services.coverage import VALIDATION, VERIFICATION, vv_class


@pytest.mark.parametrize(
    ("spec", "cls"),
    [
        ({"type": "FILE_CHECK", "aspect": "header"}, VERIFICATION),
        ({"type": "SCHEMA_CHECK", "aspect": "missing"}, VERIFICATION),
        ({"type": "ROW_COUNT"}, VERIFICATION),
        ({"type": "KEY_UNIQUE", "columns": ["ID"]}, VERIFICATION),
        ({"type": "NOT_NULL", "columns": ["ID"]}, VERIFICATION),
        ({"type": "DUPLICATE_ROWS"}, VERIFICATION),
        ({"type": "VALUE_PROPERTY", "property": "CASTABLE", "arg": "DECIMAL"}, VERIFICATION),
        ({"type": "COLUMN_MATCH", "column": "A"}, VALIDATION),
        ({"type": "RECON_MISSING"}, VALIDATION),
        ({"type": "RECON_EXTRA"}, VALIDATION),
        ({"type": "AGGREGATE_MATCH", "column": "A"}, VALIDATION),
        ({"type": "VALUE_PROPERTY", "property": "REGEX", "arg": "^x"}, VALIDATION),
        ({"type": "VALUE_PROPERTY", "property": "UPPER"}, VALIDATION),
        ({"type": "ROW_RULE", "condition": "A > 0"}, VALIDATION),
        ({"type": "KEY_UNIQUE", "columns": ["ID"], "scope": {"sql": "x", "desc": "dup"}}, VALIDATION),  # edge case
        ({}, VALIDATION),
    ],
)
def test_classes(spec, cls):
    assert vv_class(spec) == cls


def test_jira_run_coverage_before_and_after_execution(client):
    rid, _ = prepare_run(client)
    tcs = client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]
    assert {t["vv"] for t in tcs} == {VERIFICATION, VALIDATION}
    before = client.get(f"/api/runs/{rid}/coverage").json()
    assert before["execution_id"] is None and before["execution"]["pct"] is None and before["edge_cases"]["pct"] is None
    ac = before["requirements"]["acceptance_criteria"]
    assert ac["total"] == 7 and ac["tested"] == 7 and ac["tested_pct"] == 100.0 and ac["executed_pct"] is None
    v, d = before["classes"][VERIFICATION], before["classes"][VALIDATION]
    assert v["test_cases"] + d["test_cases"] == len([t for t in tcs if t["status"] != "REJECTED"])

    client.post(f"/api/runs/{rid}/approvals", json={"artifact_type": "TEST_CASES", "decision": "APPROVED"})
    ex = wait_exec(client, client.post(f"/api/runs/{rid}/execute/actual", json={}).json()["id"])
    assert all(r["vv"] in (VERIFICATION, VALIDATION) for r in ex["results"])
    cov = client.get(f"/api/runs/{rid}/coverage").json()
    assert cov["execution_id"] == ex["id"]
    evaluated = sum(1 for r in ex["results"] if r["status"] in ("PASS", "FAIL"))
    total = cov["execution"]["test_cases"]
    skipped = {r["test_case_id"] for r in ex["results"] if r["status"] == "SKIPPED"}
    not_cov = {i["test_case"] for i in cov["data"]["not_covered"]} | skipped
    # test cases not covered by the data are left out of the percentage
    assert not skipped and not_cov and not (not_cov & {r["test_case_id"] for r in ex["results"]})  # not executed at all
    assert cov["execution"]["not_covered"] == len(not_cov) and cov["execution"]["in_scope"] == total - len(not_cov)
    assert cov["execution"]["evaluated"] == evaluated and cov["execution"]["pct"] == round(100 * evaluated / (total - len(not_cov)), 1)
    for k in (VALIDATION, VERIFICATION):
        c = cov["classes"][k]
        assert c["executed_pct"] == round(100 * c["evaluated"] / (c["test_cases"] - c["not_covered"]), 1)
    assert cov["classes"][VERIFICATION]["not_covered"] == 0
    edge = cov["edge_cases"]
    assert edge["edge_case_tests"] == edge["in_data"] + edge["not_in_data"] + edge["blocked"] + edge["not_run"]
    assert edge["not_in_data"] == len(edge["missing"]) and 0 < edge["pct"] < 100  # the sample data lacks some edge cases
    for cls in (VERIFICATION, VALIDATION):
        c = cov["classes"][cls]
        assert c["evaluated"] == c["results"]["PASS"] + c["results"]["FAIL"]
    assert cov["classes"][VALIDATION]["results"]["FAIL"] > 0  # the planted value errors are data errors
    assert cov["requirements"]["acceptance_criteria"]["executed_pct"] == 100.0

    # the report carries the split and the coverage in every format
    client.post(f"/api/runs/{rid}/reports", json={})
    rep = client.get(f"/api/runs/{rid}/reports").json()[0]["id"]
    data = json.loads(client.get(f"/api/reports/{rep}/download/json").content)
    assert data["coverage"]["execution"]["pct"] == cov["execution"]["pct"]
    assert {r["vv"] for r in data["test_results"]} == {"Verification", "Validation"}
    html = client.get(f"/api/reports/{rep}/download/html").text
    assert "Validation and verification" in html and "Test coverage" in html and "Edge-case coverage" not in html
    assert "Overall coverage" not in html and "Test cases not covered by the current data" in html
    assert "Weighted quality score" in html and html.index(">Validation<") < html.index(">Verification<")
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(client.get(f"/api/reports/{rep}/download/xlsx").content))
    assert "Coverage" in wb.sheetnames
    cells = [c.value for row in wb["Coverage"].iter_rows() for c in row]
    assert "Execution coverage" in cells and "Validation (weight 70%)" in cells and "Weighted quality score" in cells
    hdr = [c.value for c in next(wb["Test results"].iter_rows())]
    assert "Verification / Validation" in hdr


def test_standalone_run_has_no_requirement_coverage(client):
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "cov"}).json()["id"]
    for role, name in (("sources", "customers_source.csv"), ("target", "customer_dim_target.csv")):
        client.post(f"/api/runs/{rid}/datasets/{role}", files={"file": (name, (SAMPLES / "standalone" / name).read_bytes())})
    client.post(f"/api/runs/{rid}/profile")
    client.put(f"/api/runs/{rid}/standalone/config", json=client.get(f"/api/runs/{rid}/standalone/config").json()["config"])
    cov = client.get(f"/api/runs/{rid}/coverage").json()
    assert cov["mode"] == "STANDALONE" and cov["requirements"] is None
    assert cov["classes"][VERIFICATION]["test_cases"] > 5 and cov["classes"][VALIDATION]["test_cases"] > 5


def test_weighted_score_math():
    from app.services.coverage import weighted_score

    cls = {VALIDATION: {"pass_rate": 60.0}, VERIFICATION: {"pass_rate": 100.0}}
    w = weighted_score(cls, {VALIDATION: 70, VERIFICATION: 30})
    assert w["score"] == 72.0 and w["contributions"] == {VALIDATION: 42.0, VERIFICATION: 30.0} and w["note"] is None
    assert w["formula"].startswith("70% × validation pass rate")
    only = weighted_score({VALIDATION: {"pass_rate": 50.0}, VERIFICATION: {"pass_rate": None}}, {VALIDATION: 70, VERIFICATION: 30})
    assert only["score"] == 50.0 and "verification" in only["note"]
    assert (
        weighted_score({VALIDATION: {"pass_rate": None}, VERIFICATION: {"pass_rate": None}}, {VALIDATION: 70, VERIFICATION: 30})["score"]
        is None
    )


def test_validation_weighs_more_and_weights_do_not_touch_approvals(client):
    rid, _ = prepare_run(client)
    client.post(f"/api/runs/{rid}/approvals", json={"artifact_type": "TEST_CASES", "decision": "APPROVED"})
    wait_exec(client, client.post(f"/api/runs/{rid}/execute/actual", json={}).json()["id"])
    cov = client.get(f"/api/runs/{rid}/coverage").json()
    assert list(cov["classes"]) == [VALIDATION, VERIFICATION]  # validation first
    w = cov["weighted"]
    assert w["weights"] == {VALIDATION: 70, VERIFICATION: 30}
    val, ver = cov["classes"][VALIDATION]["pass_rate"], cov["classes"][VERIFICATION]["pass_rate"]
    assert w["score"] == round((70 * val + 30 * ver) / 100, 1)
    before = client.get(f"/api/runs/{rid}/test-pack").json()

    r = client.put(f"/api/runs/{rid}/vv-weights", json={"validation": 80})
    assert r.status_code == 200 and r.json()["weighted"]["weights"] == {VALIDATION: 80, VERIFICATION: 20}
    assert r.json()["weighted"]["score"] == round((80 * val + 20 * ver) / 100, 1)
    assert client.put(f"/api/runs/{rid}/vv-weights", json={"validation": 40}).status_code == 422  # never below verification
    assert client.put(f"/api/runs/{rid}/vv-weights", json={"validation": 101}).status_code == 422
    after = client.get(f"/api/runs/{rid}/test-pack").json()
    assert after["pack_approved"] == before["pack_approved"] and not after["stale"]  # reporting only
    client.post(f"/api/runs/{rid}/reports", json={})
    rep = client.get(f"/api/runs/{rid}/reports").json()[0]["id"]
    data = json.loads(client.get(f"/api/reports/{rep}/download/json").content)
    assert data["coverage"]["weighted"]["weights"][VALIDATION] == 80


def test_verdict_states_an_unreviewed_sql_and_the_tests_not_run(client):
    for approve in (False, True):
        rid, _ = prepare_run(client, approve=approve)
        wait_exec(client, client.post(f"/api/runs/{rid}/execute/actual", json={}).json()["id"])
        s = client.get(f"/api/runs/{rid}/report-data").json()["summary"]
        nc = client.get(f"/api/runs/{rid}/data-coverage").json()["not_covered"]
        assert s["not_covered"]["count"] == len(nc) > 0 and set(s["not_covered"]["test_cases"]) == {i["test_case"] for i in nc}
        assert any(f"{len(nc)} of " in n and "were not run" in n for n in s["caveats"])
        assert s["provisional"] is (not approve) and any(n.startswith("Provisional") for n in s["caveats"]) is (not approve)
        client.post(f"/api/runs/{rid}/reports", json={})
        rep = client.get(f"/api/runs/{rid}/reports").json()[0]["id"]
        html = client.get(f"/api/reports/{rep}/download/html").text
        assert "were not run because the uploaded data has no record" in html
        assert ("Provisional: the reference SQL" in html) is (not approve)


def test_a_provisional_pass_is_not_shown_as_a_confirmed_pass():
    from app.services.report_render import verdict
    from app.services.reports import conclusion

    s = {"overall": "PASS", "counts": {"PASS": 3}, "provisional": True, "caveats": ["Provisional: x"]}
    assert verdict({"summary": s}) == ("Passed (provisional)", "Every selected test passed.", "BLOCKED")
    assert conclusion(s, [])["title"] == "Passed (provisional)"
    s["provisional"] = False
    assert verdict({"summary": s})[2] == "PASS" and conclusion(s, [])["title"] == "Passed"
