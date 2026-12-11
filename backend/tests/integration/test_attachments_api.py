"""Integration: the Requirements step's attachments: what was read, confirming a mapping sheet, the SQL hint."""

from conftest import complete_requirements, upload


def _run(client):
    rid = client.post("/api/runs", json={"jira_key": "DATA-4321"}).json()["id"]
    assert client.post(f"/api/runs/{rid}/jira/retrieve").status_code == 200
    for n in ("customers.csv", "transactions.csv"):
        assert upload(client, rid, n).status_code == 200
    assert upload(client, rid, "customer_master_target.csv", "target").status_code == 200
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    assert client.post(f"/api/runs/{rid}/mappings/generate").status_code == 200
    return rid


def test_attachments_drive_the_rules_and_the_sql(client):
    rid = _run(client)
    a = {x["filename"]: x for x in client.get(f"/api/runs/{rid}/attachments").json()["attachments"]}
    xl = a["CustomerMaster_S2T_Mapping_v1.2.xlsx"]
    sheet = xl["sheets"][0]
    assert xl["status"] == "READ" and xl["rules"] == 4 and xl["questions"] == 1
    assert sheet["use"] and sheet["header_row"] == 2 and sheet["target_table"] == "dw.CUSTOMER_MASTER"
    assert sheet["roles"]["rule"] == "Transformation Logic" and sheet["target_tables"] == ["dw.CUSTOMER_MASTER", "dw.CUSTOMER_ADDRESS"]
    assert xl["sheets"][1]["name"] == "Change log" and not xl["sheets"][1]["use"]
    assert (
        a["Business_Rules.docx"]["rules"] == 2
    )  # key and filter; the join and defaults repeat the ticket and a["Finance_Standard_FR7.pdf"]["pages"] == 2
    assert a["screenshot.png"]["status"] == "SKIPPED" and a["dev_load_draft.sql"]["kind"] == "SQL"
    sql = client.get(f"/api/runs/{rid}/attachments/30104/sql").json()
    assert sql["text"].startswith("-- developer draft")
    assert client.get(f"/api/runs/{rid}/attachments/30101/sql").status_code == 400

    spec = client.get(f"/api/runs/{rid}/target-spec").json()
    cols = {c["target"]: c for c in spec["columns"]}
    assert cols["CUSTOMER_NAME"]["rule"] == "UPPER(TRIM(customers.CUSTOMER_NAME))" and cols["TXN_COUNT"]["state"] == "MISSING"
    q = next(x for x in spec["questions"] if "TXN_COUNT" in x["description"])
    r = client.put(
        f"/api/runs/{rid}/target-spec/columns/TXN_COUNT",
        json={"expression": "COUNT(transactions.TXN_ID)", "resolve": {q["id"]: {"status": "CLARIFIED"}}},
    )
    assert r.status_code == 200, r.text
    spec = complete_requirements(client, rid)
    assert spec["ready"]
    code = client.get(f"/api/runs/{rid}/transformations").json()["current"]["code"]
    assert code.count("\nLEFT JOIN") == 1 and "UPPER(TRIM(" in code


def test_confirming_the_columns_of_a_mapping_sheet(client):
    rid = _run(client)
    sheet = client.get(f"/api/runs/{rid}/attachments").json()["attachments"][0]["sheets"][0]
    url = f"/api/runs/{rid}/attachments/30101/mapping"
    assert client.put(url, json={"sheet": "S2T Mapping", "header_row": 2, "roles": {"bogus": "x"}}).status_code == 400
    assert client.put(url, json={"sheet": "S2T Mapping", "header_row": 2, "roles": {"rule": "Transformation Logic"}}).status_code == 400
    assert client.put(url, json={"sheet": "Nope", "header_row": 2, "roles": sheet["roles"]}).status_code == 404
    r = client.put(url, json={"sheet": "S2T Mapping", "header_row": 2, "roles": {**sheet["roles"], "rule": "Not a header"}})
    assert r.status_code == 400 and "Not in the header row" in r.json()["detail"]
    # the rows of the other target table
    r = client.put(url, json={"sheet": "S2T Mapping", "header_row": 2, "roles": sheet["roles"], "target_table": "dw.CUSTOMER_ADDRESS"})
    assert r.status_code == 200, r.text
    s2 = r.json()["attachments"][0]["sheets"][0]
    assert s2["confirmed"] and s2["target_table"] == "dw.CUSTOMER_ADDRESS"
    reqs = client.get(f"/api/runs/{rid}/requirements").json()["requirements"]
    targets = {x["spec"].get("target") for x in reqs if x["kind"] == "MAPPING_SPEC"}
    assert targets == {"CITY", "POSTCODE"}
    # not used at all
    r = client.put(url, json={"sheet": "S2T Mapping", "use": False})
    assert r.status_code == 200 and not r.json()["attachments"][0]["sheets"][0]["use"]
    reqs = client.get(f"/api/runs/{rid}/requirements").json()["requirements"]
    assert not [x for x in reqs if x["kind"] == "MAPPING_SPEC"]
    audit = client.get(f"/api/runs/{rid}/audit").json()
    assert any(e.get("action") == "ATTACHMENT_MAPPING_CONFIRMED" for e in (audit if isinstance(audit, list) else audit.get("events", [])))
