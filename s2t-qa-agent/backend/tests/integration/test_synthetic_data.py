"""Integration: data coverage (covered / not covered by the uploaded data) and the synthetic test data that recreates
the data-validation test cases the uploaded data does not cover. Both modes."""

import csv
import io
import os
import zipfile

from conftest import SAMPLES, prepare_run, wait_exec

SA = SAMPLES / "standalone"
KINDS = {"Boundary value", "Negative value", "Error condition", "Edge case"}


def _zip(client, rid):
    r = client.get(f"/api/runs/{rid}/synthetic-data/download")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip", r.text
    return zipfile.ZipFile(io.BytesIO(r.content))


def _csv(z, name):
    return list(csv.DictReader(io.StringIO(z.read(name).decode())))


def _standalone(client, src=None, tgt=None, cfg_patch=None):
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "synthetic"}).json()["id"]
    for role, name, data in (("sources", "customers_source.csv", src), ("target", "customer_dim_target.csv", tgt)):
        r = client.post(f"/api/runs/{rid}/datasets/{role}", files={"file": (name, data or (SA / name).read_bytes())})
        assert r.status_code == 200, r.text
    client.post(f"/api/runs/{rid}/profile")
    cfg = cfg_patch or client.get(f"/api/runs/{rid}/standalone/config").json()["config"]
    cfg["ignore_target"] = ["LOAD_TS"]
    assert client.put(f"/api/runs/{rid}/standalone/config", json=cfg).status_code == 200
    return rid, cfg


def test_data_coverage_splits_validation_tests_without_a_run(client):
    rid, _ = prepare_run(client)
    d = client.get(f"/api/runs/{rid}/data-coverage").json()
    tcs = [t for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"] if t["status"] != "REJECTED"]
    val = [t for t in tcs if t["vv"] == "VALIDATION"]
    assert d["validation"] == len(val) and len(d["covered"]) + len(d["not_covered"]) == len(val)
    assert d["test_cases"] == len(tcs) and d["verification"] == len(tcs) - len(val)
    assert d["covered"] and d["not_covered"]  # the sample data lacks some situations
    assert all(i["records"] > 0 for i in d["covered"]) and all(not i["records"] for i in d["not_covered"])
    assert d["overall_pct"] == round(100 * (d["verification"] + len(d["covered"])) / d["test_cases"], 1)
    assert d["validation_pct"] == round(100 * len(d["covered"]) / d["validation"], 1)
    # the same figures are part of the coverage endpoint and the report
    assert client.get(f"/api/runs/{rid}/coverage").json()["data"]["overall_pct"] == d["overall_pct"]


def test_jira_synthetic_data_recreates_every_not_covered_test(client):
    rid, _ = prepare_run(client)
    d = client.get(f"/api/runs/{rid}/data-coverage").json()
    s = client.post(f"/api/runs/{rid}/synthetic-data").json()
    c = s["coverage"]
    assert c["covered_by_current_data"] == len(d["covered"]) and c["not_covered_by_current_data"] == len(d["not_covered"])
    assert c["recreated_by_synthetic_data"] == len(d["not_covered"]) and c["still_not_covered"] == 0, s["still_not_covered"]
    assert c["overall_current_pct"] == d["overall_pct"] < 100 and c["overall_with_synthetic_pct"] == 100.0
    assert {r["test_case"] for r in s["recreated"]} == {i["test_case"] for i in d["not_covered"]}
    assert all(r["synthetic_records"] > 0 for r in s["recreated"])
    assert all(s["records"][k] > 0 for k in KINDS) and not s["type_changes"]
    z = _zip(client, rid)
    names = set(z.namelist())
    assert {
        "sources/customers.csv",
        "sources/transactions.csv",
        "target/customer_master_target.csv",
        "synthetic_records.csv",
        "test_case_coverage.csv",
        "error_conditions.csv",
        "README.txt",
    } <= names
    assert any(n.startswith("error_conditions/") and n.endswith("_invalid_values.csv") for n in names)
    recs = _csv(z, "synthetic_records.csv")
    assert {r["kind"] for r in recs} == KINDS
    cases = " | ".join(r["case"] for r in recs)
    for needle in (
        "just below the uploaded range",
        "just above the uploaded range",
        "lowest uploaded value",
        "negative AMOUNT",
        "null",
        "duplicate base key",
        "no matching transactions row",
    ):
        assert needle in cases, needle
    cov = _csv(z, "test_case_coverage.csv")
    groups = {r["group"] for r in cov}
    assert groups == {"Covered by the current data", "Not covered by the current data: recreated by the synthetic data"}
    assert "100.0% with the synthetic data" in z.read("README.txt").decode()
    # no uploaded customer record is copied
    real = {row[0] for row in csv.reader(open(SAMPLES / "customers.csv"))} - {"CUSTOMER_ID"}
    assert not real & {r["CUSTOMER_ID"] for r in _csv(z, "sources/customers.csv")}
    if os.getenv("SYN_DUMP"):
        z.extractall(os.getenv("SYN_DUMP"))


def test_jira_synthetic_files_run_through_a_new_run(client, tmp_path, monkeypatch):
    import conftest

    rid, _ = prepare_run(client)
    z = _zip(client, rid)
    for n in z.namelist():
        if n.startswith(("sources/", "target/")):
            (tmp_path / n.split("/", 1)[1]).write_bytes(z.read(n))
    monkeypatch.setattr(conftest, "SAMPLES", tmp_path)
    rid2, _ = prepare_run(client)
    assert client.get(f"/api/runs/{rid2}/data-coverage").json()["not_covered"] == []  # every situation is in the data
    client.post(f"/api/runs/{rid2}/approvals", json={"artifact_type": "TEST_CASES", "decision": "APPROVED"})
    d = wait_exec(client, client.post(f"/api/runs/{rid2}/execute/actual", json={}).json()["id"])
    assert d["status"] == "COMPLETED"
    statuses = [r["status"] for r in d["results"]]
    assert "SKIPPED" not in statuses and "ERROR" not in statuses
    fails = [r for r in d["results"] if r["status"] == "FAIL"]  # only the planted duplicate / null source keys
    assert fails and all(r["evidence"]["kind"] in ("KEY_UNIQUE", "NOT_NULL") for r in fails)


def test_standalone_synthetic_data_recreates_the_missing_situations_and_runs(client):
    rid, cfg = _standalone(client)
    d = client.get(f"/api/runs/{rid}/data-coverage").json()
    assert d["not_covered"], "the standalone sample lacks some edge cases"
    s = client.post(f"/api/runs/{rid}/synthetic-data").json()
    c = s["coverage"]
    assert s["mode"] == "STANDALONE" and s["version"] is None
    assert c["recreated_by_synthetic_data"] == len(d["not_covered"]) and c["overall_with_synthetic_pct"] == 100.0
    z = _zip(client, rid)
    src = z.read("sources/customers_source.csv")
    tgt = z.read("target/customer_dim_target.csv")
    assert next(csv.reader(io.StringIO(tgt.decode()))) == next(csv.reader(open(SA / "customer_dim_target.csv")))  # target columns
    assert {r["kind"] for r in _csv(z, "synthetic_records.csv")} == KINDS
    # a new standalone run on the synthetic files with the same configuration: nothing is "not in this data"
    rid2, _ = _standalone(client, src, tgt, {k: v for k, v in cfg.items() if k != "sources"})
    assert client.get(f"/api/runs/{rid2}/data-coverage").json()["not_covered"] == []
    ex = wait_exec(client, client.post(f"/api/runs/{rid2}/run-validation", json={}).json()[0]["id"])
    statuses = [r["status"] for r in ex["results"]]
    assert "SKIPPED" not in statuses and "ERROR" not in statuses
    by = {r["title"]: r["status"] for r in ex["results"]}
    assert all(v == "PASS" for t, v in by.items() if t.endswith("for every matched record"))  # target = source
    assert by["Key is unique in the target"] == "FAIL"  # the planted duplicate key is found


def test_error_condition_files_trigger_the_file_and_type_checks(client):
    rid, cfg = _standalone(client)
    z = _zip(client, rid)
    rows = _csv(z, "error_conditions.csv")
    assert {r["error"] for r in rows} >= {
        "text in a number column",
        "impossible date (30 February)",
        "one field missing",
        "one field too many",
    }
    ragged = z.read("error_conditions/customers_source_wrong_field_count.csv")
    r = client.post(f"/api/runs/{rid}/datasets/target", files={"file": ("bad.csv", ragged)})
    if r.status_code == 200:  # read, but the parse facts record the bad rows, so the file checks fail
        info = r.json()["parse_info"]
        assert info["inconsistent_rows"] == 2
        from app.services.validation import ValidationContext, run_check

        ctx = ValidationContext(None, None, {}, files={"actual": info})
        res = run_check(ctx, {"type": "FILE_CHECK", "table": "actual", "aspect": "delimiter"})
        assert res.status == "FAIL" and "2 row(s) have a different number of fields" in res.message
    else:
        assert r.status_code == 422
    rid2, _ = _standalone(client, cfg_patch=None)
    cfg2 = client.get(f"/api/runs/{rid2}/standalone/config").json()["config"]
    cfg2["expected_types"] = {"CREDIT_LIMIT": "DECIMAL", "JOINED_ON": "DATE"}
    bad = z.read("error_conditions/customers_source_invalid_values.csv")
    head = bad.decode().splitlines()[0].replace("CUSTOMER_ID", "CUST_ID").replace("JOIN_DATE", "JOINED_ON")
    body = head + "," + "LOAD_TS\n" + "\n".join(line + "," for line in bad.decode().splitlines()[1:]) + "\n"
    assert client.post(f"/api/runs/{rid2}/datasets/target", files={"file": ("bad.csv", body.encode())}).status_code == 200
    client.post(f"/api/runs/{rid2}/profile")
    assert client.put(f"/api/runs/{rid2}/standalone/config", json=cfg2).status_code == 200
    ex = wait_exec(client, client.post(f"/api/runs/{rid2}/run-validation", json={}).json()[0]["id"])
    res = {x["title"]: x["status"] for x in ex["results"]}
    assert res["Every CREDIT_LIMIT value is a valid decimal"] == "FAIL" and res["Every JOINED_ON value is a valid date"] == "FAIL"


def _sales_run(client):
    rid = client.post("/api/runs", json={"jira_key": "SALES-77"}).json()["id"]
    client.post(f"/api/runs/{rid}/jira/retrieve")
    for name, role, alias in [
        ("order_lines.json", "sources", "order_lines"),
        ("products.xlsx", "sources", "products"),
        ("daily_sales.csv", "target", ""),
    ]:
        with open(SAMPLES / "sales" / name, "rb") as f:
            client.post(f"/api/runs/{rid}/datasets/{role}", files={"file": (name, f)}, data={"alias": alias} if alias else {})
    client.post(f"/api/runs/{rid}/profile")
    client.post(f"/api/runs/{rid}/mappings/generate")
    for r in client.get(f"/api/runs/{rid}/requirements").json()["requirements"]:
        if r["provenance"] == "AI_INFERRED":
            client.patch(f"/api/runs/{rid}/requirements/{r['id']}", json={"status": "REJECTED"})
    return rid


def test_synthetic_data_for_json_xlsx_sources_and_each_sql_mode(client):
    rid = _sales_run(client)
    assert client.post(f"/api/runs/{rid}/synthetic-data").status_code == 409  # no SQL yet
    for mode in ("PYTHON", "VISUAL", "SQL"):
        client.post(f"/api/runs/{rid}/transformations/generate", json={"mode": mode})
        client.post(f"/api/runs/{rid}/test-cases/generate")
        s = client.post(f"/api/runs/{rid}/synthetic-data").json()
        assert s["sql_mode"] == mode and not s["approved"], s
        assert s["coverage"]["still_not_covered"] == 0, (mode, s["still_not_covered"])
        assert set(s["sources"]) == {"order_lines.csv", "products.csv"} and s["target"]["rows"] > 0, s
        assert not s["type_changes"], s["type_changes"]
    assert "NOT approved" in _zip(client, rid).read("README.txt").decode()


def test_standalone_without_a_configuration_is_refused(client):
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "x"}).json()["id"]
    r = client.post(f"/api/runs/{rid}/synthetic-data")
    assert r.status_code == 409 and "configuration" in r.json()["detail"]
