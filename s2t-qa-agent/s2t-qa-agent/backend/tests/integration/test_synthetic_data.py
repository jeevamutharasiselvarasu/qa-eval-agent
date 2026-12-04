"""Integration: synthetic test data for Jira runs."""

import csv
import io
import os
import zipfile

from conftest import prepare_run


def test_synthetic_data_covers_edge_cases_and_runs_through_the_sql(client):
    rid, _ = prepare_run(client)
    s = client.post(f"/api/runs/{rid}/synthetic-data").json()
    if os.getenv("SYN_DUMP"):
        import json

        print(json.dumps({k: v for k, v in s.items() if k != "coverage"}, indent=1))
    assert s["approved"] and s["edge_records"] > 20
    assert s["covered"] == s["edge_case_tests"], s["uncovered"]
    assert not s["type_changes"] and not s["target"]["missing_columns"]
    r = client.get(f"/api/runs/{rid}/synthetic-data/download")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = set(z.namelist())
    assert {"sources/customers.csv", "sources/transactions.csv", "target/customer_master_target.csv", "coverage.csv", "README.txt"} <= names
    if os.getenv("SYN_DUMP"):
        z.extractall(os.getenv("SYN_DUMP"))
    head = next(csv.reader(io.StringIO(z.read("sources/customers.csv").decode())))
    assert head == ["CUSTOMER_ID", "CUSTOMER_NAME", "SEGMENT", "EMAIL"]
    # no uploaded customer record is copied
    real = {row[0] for row in csv.reader(open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "sample_data", "customers.csv")))}
    syn = {row[0] for row in csv.reader(io.StringIO(z.read("sources/customers.csv").decode()))}
    assert not (real - {"CUSTOMER_ID"}) & syn


def test_synthetic_files_run_through_a_new_run(client, tmp_path, monkeypatch):
    import conftest
    from conftest import wait_exec

    rid, _ = prepare_run(client)
    z = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/synthetic-data/download").content))
    for n in z.namelist():
        if n.startswith(("sources/", "target/")):
            (tmp_path / n.split("/", 1)[1]).write_bytes(z.read(n))
    monkeypatch.setattr(conftest, "SAMPLES", tmp_path)
    rid2, _ = prepare_run(client)
    assert client.post(f"/api/runs/{rid2}/approvals", json={"artifact_type": "TEST_CASES", "decision": "APPROVED"}).status_code == 200
    ex = client.post(f"/api/runs/{rid2}/execute/actual", json={}).json()
    d = wait_exec(client, ex["id"])
    assert d["status"] == "COMPLETED"
    rows = d["results"]
    if os.getenv("SYN_DUMP"):
        for r in rows:
            print(
                r.get("status"),
                r.get("test_case_id"),
                (r.get("title") or "")[:90],
                "|",
                r.get("blocked_reason"),
                str((r.get("evidence") or {}).get("summary") or "")[:150],
            )
    statuses = [r["status"] for r in rows]
    assert "SKIPPED" not in statuses and "ERROR" not in statuses  # every edge case exists in the synthetic data
    # the only failures are the planted duplicate / null source keys, which the sample SQL does not handle
    fails = [r for r in rows if r["status"] == "FAIL"]
    assert fails and all(r["evidence"]["kind"] in ("KEY_UNIQUE", "NOT_NULL") for r in fails)


def _sales_run(client):
    from conftest import SAMPLES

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


def test_synthetic_data_for_json_xlsx_sources_and_each_mode(client):
    rid = _sales_run(client)
    assert client.post(f"/api/runs/{rid}/synthetic-data").status_code == 409  # no SQL yet
    for mode in ("PYTHON", "VISUAL", "SQL"):
        client.post(f"/api/runs/{rid}/transformations/generate", json={"mode": mode})
        client.post(f"/api/runs/{rid}/test-cases/generate")
        s = client.post(f"/api/runs/{rid}/synthetic-data").json()
        assert s["mode"] == mode and not s["approved"], s
        assert s["covered"] == s["edge_case_tests"], (mode, s["uncovered"])
        assert set(s["sources"]) == {"order_lines.csv", "products.csv"} and s["target"]["rows"] > 0, s
        assert not s["type_changes"], s["type_changes"]
    z = zipfile.ZipFile(io.BytesIO(client.get(f"/api/runs/{rid}/synthetic-data/download").content))
    assert "NOT approved" in z.read("README.txt").decode()
    if os.getenv("SYN_DUMP"):
        z.extractall(os.getenv("SYN_DUMP") + "/sales")


def test_synthetic_data_is_jira_only(client):
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "x"}).json()["id"]
    assert client.post(f"/api/runs/{rid}/synthetic-data").status_code == 409
