"""Integration: the optional target data contract (schema sheet or CREATE TABLE) drives the verification tests."""

import io

import pytest
from conftest import SAMPLES, prepare_run, wait_exec

from app.services import contract
from app.services.coverage import VERIFICATION

C = SAMPLES / "contracts"


def _upload(client, rid, path, name=None):
    return client.post(f"/api/runs/{rid}/contract", files={"file": (name or path.name, path.read_bytes())})


def _standalone(client):
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "contract"}).json()["id"]
    for role, name in (("sources", "customers_source.csv"), ("target", "customer_dim_target.csv")):
        client.post(f"/api/runs/{rid}/datasets/{role}", files={"file": (name, (SAMPLES / "standalone" / name).read_bytes())})
    client.post(f"/api/runs/{rid}/profile")
    cfg = client.get(f"/api/runs/{rid}/standalone/config").json()["config"]
    cfg["ignore_target"] = ["LOAD_TS"]
    client.put(f"/api/runs/{rid}/standalone/config", json=cfg)
    return rid


def test_jira_contract_replaces_the_inferred_schema_checks(client):
    rid, _ = prepare_run(client)
    before = {t["id"] for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]}
    r = _upload(client, rid, C / "customer_master_contract.csv")
    assert r.status_code == 200, r.text
    c = r.json()["contract"]
    assert [x["name"] for x in c["columns"]] == ["CUSTOMER_ID", "CUSTOMER_NAME", "SEGMENT", "NET_AMOUNT", "TXN_COUNT"]
    assert all(x["in_target"] for x in c["columns"]) and c["columns"][3]["declared_as"] == "DECIMAL(12,2)"
    assert not client.get(f"/api/runs/{rid}/test-pack").json()["stale"]  # rebuilt automatically
    tcs = client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]
    con = [t for t in tcs if t["validation"].get("contract")]
    assert con and all(t["vv"] == VERIFICATION for t in con)
    types = {t["validation"]["type"] for t in tcs}
    assert "CONTRACT_SCHEMA" in types and "SCHEMA_EXPECTED" not in types
    assert not any(t["validation"]["type"] == "COLUMN_TYPE" and t["validation"]["column"] in ("NET_AMOUNT", "TXN_COUNT") for t in tcs)
    assert not any(t["validation"]["type"] == "NULL_COUNT" for t in tcs)  # every column is NOT NULL in the contract
    props = {(t["validation"].get("column"), t["validation"].get("property")) for t in con}
    assert {
        ("CUSTOMER_ID", "MAX_LENGTH"),
        ("NET_AMOUNT", "MAX_DECIMALS"),
        ("NET_AMOUNT", "MAX_DIGITS"),
        ("SEGMENT", "ALLOWED_VALUES"),
    } <= props
    sig = [
        (t["validation"]["type"], str(t["validation"].get("columns") or t["validation"].get("column")))
        for t in tcs
        if not t["validation"].get("scope")
    ]
    assert sig.count(("KEY_UNIQUE", "['CUSTOMER_ID']")) == 1  # the acceptance criterion's key test, not a second one
    d = wait_exec(client, client.post(f"/api/runs/{rid}/execute/actual", json={}).json()["id"])
    res = {r["test_case_id"]: r for r in d["results"]}
    assert all(res[t["id"]]["status"] == "PASS" for t in con), [
        (t["title"], res[t["id"]]["message"]) for t in con if res[t["id"]]["status"] != "PASS"
    ]
    # removing the contract restores the inferred checks
    client.delete(f"/api/runs/{rid}/contract")
    assert {t["id"] for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]} == before


def test_contract_finds_structure_defects_in_the_target(client, tmp_path):
    rid, _ = prepare_run(client)
    tight = (
        (C / "customer_master_contract.csv")
        .read_text()
        .replace("VARCHAR(100)", "VARCHAR(12)")
        .replace("RETAIL|CORPORATE|SME", "RETAIL|SME")
    )
    tight = tight.replace("DECIMAL(12,2)", "DECIMAL(5,2)") + "REGION,VARCHAR(10),Y,N,,\n"
    p = tmp_path / "tight.csv"
    p.write_text(tight)
    assert _upload(client, rid, p).status_code == 200
    d = wait_exec(client, client.post(f"/api/runs/{rid}/execute/actual", json={}).json()["id"])
    tcs = {t["id"]: t for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]}
    failed = {
        tcs[r["test_case_id"]]["title"]: r["message"]
        for r in d["results"]
        if r["status"] == "FAIL" and tcs[r["test_case_id"]]["validation"].get("contract")
    }
    assert any("CUSTOMER_NAME is at most 12" in t for t in failed)  # VIKRAM SINGH, JOSEPH THOMAS ...
    assert any("SEGMENT only contains" in t for t in failed)  # CORPORATE
    assert any("NET_AMOUNT fits DECIMAL(5,2)" in t for t in failed)  # 1150.0 has 4 digits, 3 allowed
    assert any("Every contract column is present" in t for t in failed) and any("6 columns" in t for t in failed)


def test_standalone_contract_from_a_create_table_script(client):
    rid = _standalone(client)
    r = _upload(client, rid, C / "customer_dim_contract.sql")
    assert r.status_code == 200, r.text
    c = r.json()["contract"]
    assert c["table"] == "CUSTOMER_DIM" and len(c["columns"]) == 8 and c["columns"][0]["primary_key"]
    tcs = client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]
    con = [t for t in tcs if t["validation"].get("contract")]
    assert con and {t["category"] for t in con} >= {"Schema validation", "Data type", "Length and precision", "Null check"}
    assert not any(t["validation"]["type"] == "COLUMN_TYPE" and t["validation"]["column"] == "CREDIT_LIMIT" for t in tcs)
    ex = wait_exec(client, client.post(f"/api/runs/{rid}/run-validation", json={}).json()[0]["id"])
    res = {r["test_case_id"]: r for r in ex["results"]}
    by = {t["title"]: res[t["id"]] for t in con if t["id"] in res}
    assert by["CREDIT_LIMIT is never null (NOT NULL in the data contract)"]["status"] == "PASS"
    assert by["Every contract column is present in the target file"]["status"] == "PASS"
    assert by["FIRST_NAME is at most 50 characters long"]["status"] == "PASS"
    assert by["CREDIT_LIMIT fits DECIMAL(9,2) (at most 7 digit(s) before the decimal point)"]["status"] == "PASS"
    # the primary key is already tested by the configured key (C011 twice): no second test
    assert not any(t["validation"]["type"] == "KEY_UNIQUE" for t in con)
    assert res[next(t["id"] for t in tcs if t["title"] == "Key is unique in the target")]["status"] == "FAIL"


def test_bad_contract_files_are_refused_with_the_reason(client):
    rid = _standalone(client)
    for name, body, needle in (
        ("c.csv", b"col,kind\nA,INT\n", "column-name column and a data-type column"),
        ("c.csv", b"column,data_type\nA,FOO(3)\n", "unknown data type 'FOO(3)'"),
        ("c.csv", b"column,data_type\nA,INT\na,TEXT\n", "listed twice"),
        ("c.sql", b"SELECT 1", "No CREATE TABLE"),
        ("c.pdf", b"%PDF", "CSV or Excel"),
    ):
        r = client.post(f"/api/runs/{rid}/contract", files={"file": (name, body)})
        assert r.status_code == 422 and needle in r.json()["detail"], (name, r.text)
    assert client.get(f"/api/runs/{rid}/contract").json()["contract"] is None
    assert client.get("/api/contract-template").text.startswith("column,data_type")


def test_excel_contract_and_type_spellings():
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["Field Name", "Type", "Length", "Mandatory", "PK"])
    ws.append(["ID", "number(10)", None, "Y", "Y"])
    ws.append(["NAME", "nvarchar", 40, "Y", None])
    ws.append(["AMT", "numeric(8,3)", None, None, None])
    ws.append(["TS", "datetime2", None, None, None])
    ws.append(["OK", "bit", None, None, None])
    buf = io.BytesIO()
    wb.save(buf)
    cols = {c["name"]: c for c in contract.parse("c.xlsx", buf.getvalue())["columns"]}
    assert cols["ID"]["type"] == "INTEGER" and cols["ID"]["primary_key"] and not cols["ID"]["nullable"]
    assert cols["NAME"] == {**cols["NAME"], "type": "TEXT", "length": 40, "nullable": False}
    assert (cols["AMT"]["type"], cols["AMT"]["precision"], cols["AMT"]["scale"]) == ("DECIMAL", 8, 3)
    assert cols["TS"]["type"] == "TIMESTAMP" and cols["OK"]["type"] == "BOOLEAN" and cols["OK"]["nullable"]


@pytest.mark.parametrize(
    ("raw", "want"),
    [("VARCHAR(MAX)", {"type": "TEXT"}), ("FLOAT", {"type": "DECIMAL"}), ("Decimal(10,0)", {"type": "INTEGER", "precision": 10})],
)
def test_type_parsing(raw, want):
    got = contract.parse_type(raw)
    assert want.items() <= got.items() and "length" not in got
