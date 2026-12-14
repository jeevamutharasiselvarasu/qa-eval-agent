"""Integration: data coverage (covered / not covered by the uploaded data) and the synthetic test data that recreates
the data-validation test cases the uploaded data does not cover. Both modes."""

import csv
import io
import os
import zipfile

from conftest import SAMPLES, C, core, prepare_run, wait_exec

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
    assert d["validation_pct"] == round(100 * len(d["covered"]) / d["validation"], 1)
    # the same split is part of the coverage endpoint
    assert client.get(f"/api/runs/{rid}/coverage").json()["data"]["not_covered"] == d["not_covered"]


def test_jira_synthetic_data_recreates_every_not_covered_test(client):
    rid, _ = prepare_run(client)
    d = client.get(f"/api/runs/{rid}/data-coverage").json()
    s = client.post(f"/api/runs/{rid}/synthetic-data").json()
    c = s["coverage"]
    assert c["covered_by_current_data"] == len(d["covered"]) and c["not_covered_by_current_data"] == len(d["not_covered"])
    assert c["recreated_by_synthetic_data"] == len(d["not_covered"]) and c["still_not_covered"] == 0, s["still_not_covered"]
    assert not any("pct" in k for k in c)  # no overall coverage figure
    assert {r["test_case"] for r in s["recreated"]} == {i["test_case"] for i in d["not_covered"]}
    assert all(r["synthetic_records"] > 0 for r in s["recreated"])
    assert all(s["records"][k] > 0 for k in KINDS) and not s["type_changes"]
    z = _zip(client, rid)
    # only the synthetic source and target files
    assert set(z.namelist()) == {"sources/customers.csv", "sources/transactions.csv", "target/customer_master_target.csv"}
    # boundary values and negative values around the uploaded range
    up = [float(r["AMOUNT"]) for r in csv.DictReader(open(SAMPLES / "transactions.csv"))]
    syn = [float(r["AMOUNT"]) for r in _csv(z, "sources/transactions.csv") if r["AMOUNT"] not in ("", None)]
    assert min(syn) < min(up) and max(syn) > max(up) and any(a < 0 for a in syn) and min(up) in syn and max(up) in syn
    # error conditions: null / blank values in the sources
    assert any(not r["CUSTOMER_NAME"].strip() for r in _csv(z, "sources/customers.csv"))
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
    assert c["recreated_by_synthetic_data"] == len(d["not_covered"]) and c["still_not_covered"] == 0
    z = _zip(client, rid)
    assert set(z.namelist()) == {"sources/customers_source.csv", "target/customer_dim_target.csv"}
    src = z.read("sources/customers_source.csv")
    tgt = z.read("target/customer_dim_target.csv")
    assert next(csv.reader(io.StringIO(tgt.decode()))) == next(csv.reader(open(SA / "customer_dim_target.csv")))  # target columns
    assert all(s["records"][k] > 0 for k in KINDS)
    # a new standalone run on the synthetic files with the same configuration: nothing is "not in this data"
    rid2, _ = _standalone(client, src, tgt, {k: v for k, v in cfg.items() if k != "sources"})
    assert client.get(f"/api/runs/{rid2}/data-coverage").json()["not_covered"] == []
    ex = wait_exec(client, client.post(f"/api/runs/{rid2}/run-validation", json={}).json()[0]["id"])
    statuses = [r["status"] for r in ex["results"]]
    assert "SKIPPED" not in statuses and "ERROR" not in statuses
    by = {core(r["title"]): r["status"] for r in ex["results"]}
    assert all(v == "PASS" for t, v in by.items() if t.endswith("for every matched record"))  # target = source
    assert by[C("Key CUST_ID is unique in the target (customer_dim_target)")] == "FAIL"  # the planted duplicate key is found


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
    assert {n.split("/")[0] for n in _zip(client, rid).namelist()} == {"sources", "target"}


def test_standalone_without_a_configuration_is_refused(client):
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "x"}).json()["id"]
    r = client.post(f"/api/runs/{rid}/synthetic-data")
    assert r.status_code == 409 and "configuration" in r.json()["detail"]


def test_jira_new_run_on_the_synthetic_sources_then_your_pipeline_output(client):
    """New run: synthetic sources + the same requirements and SQL; the developer's output is uploaded as the target."""
    rid, v = prepare_run(client)
    r = client.post(f"/api/runs/{rid}/synthetic-data/new-run")
    assert r.status_code == 200, r.text
    new = r.json()["run_id"]
    run = client.get(f"/api/runs/{new}").json()
    assert run["jira_key"] == "DATA-1234" and run["name"].endswith("synthetic data") and run["settings"]["synthetic_of"] == rid
    ds = client.get(f"/api/runs/{new}/datasets").json()
    assert sorted(d["alias"] for d in ds) == ["customers", "transactions"]  # sources only: the target is yours
    reqs = lambda x: sorted((q["id"], q["status"]) for q in client.get(f"/api/runs/{x}/requirements").json()["requirements"])  # noqa: E731
    assert reqs(new) == reqs(rid)
    # the "pipeline output": here the synthetic target itself (a correct pipeline produces exactly that)
    z = _zip(client, rid)
    tgt = z.read("target/customer_master_target.csv")
    assert client.post(f"/api/runs/{new}/datasets/target", files={"file": ("pipeline_output.csv", tgt)}).status_code == 200
    assert client.post(f"/api/runs/{new}/profile").status_code == 200
    assert client.get(f"/api/runs/{new}/transformations").json()["current"]["code"] == v["code"]
    pack = client.get(f"/api/runs/{new}/test-pack").json()
    assert pack["built"] and not pack["stale"] and pack["can_run"], pack
    assert client.get(f"/api/runs/{new}/data-coverage").json()["not_covered"] == []
    assert client.get(f"/api/runs/{new}").json()["settings"]["synthetic_pending"] is False


def test_standalone_new_run_applies_the_configuration_when_the_target_arrives(client):
    rid, cfg = _standalone(client)
    new = client.post(f"/api/runs/{rid}/synthetic-data/new-run").json()["run_id"]
    assert client.get(f"/api/runs/{new}/standalone/config").json()["saved"] is False
    z = _zip(client, rid)
    tgt = z.read("target/customer_dim_target.csv")
    client.post(f"/api/runs/{new}/datasets/target", files={"file": ("pipeline_output.csv", tgt)})
    client.post(f"/api/runs/{new}/profile")
    g = client.get(f"/api/runs/{new}/standalone/config").json()
    assert g["saved"] and g["config"]["keys"] == cfg["keys"] and g["config"]["ignore_target"] == ["LOAD_TS"]
    ex = wait_exec(client, client.post(f"/api/runs/{new}/run-validation", json={}).json()[0]["id"])
    assert ex["status"] == "COMPLETED" and not any(r["status"] == "ERROR" for r in ex["results"])
