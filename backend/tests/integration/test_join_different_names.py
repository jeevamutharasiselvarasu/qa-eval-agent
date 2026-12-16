"""Integration: two sources whose join columns have different names (customers.CUSTOMER_ID = transactions.CUSTOMER_REF).
The join from Jira names a column the second table does not have; the analyst picks the column of each table, and the
SQL, the test cases and the results are the same as when both tables use the same name."""

from conftest import SAMPLES, complete_requirements, upload, wait_exec


def _run(client, renamed: bool):
    rid = client.post("/api/runs", json={"jira_key": "DATA-1234"}).json()["id"]
    assert client.post(f"/api/runs/{rid}/jira/retrieve").status_code == 200
    for r in client.get(f"/api/runs/{rid}/requirements").json()["requirements"]:
        if r["provenance"] in ("AI_INFERRED", "MODEL_INFERRED"):
            client.patch(f"/api/runs/{rid}/requirements/{r['id']}", json={"status": "REJECTED"})
    assert upload(client, rid, "customers.csv").status_code == 200
    tx = (SAMPLES / "transactions.csv").read_text()
    if renamed:
        tx = tx.replace("TXN_ID,CUSTOMER_ID,", "TXN_ID,CUSTOMER_REF,", 1)
    r = client.post(f"/api/runs/{rid}/datasets/sources", files={"file": ("transactions.csv", tx.encode())})
    assert r.status_code == 200, r.text
    assert upload(client, rid, "customer_master_target.csv", "target").status_code == 200
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    assert client.post(f"/api/runs/{rid}/mappings/generate").status_code == 200
    return rid


def _results(client, rid):
    spec = complete_requirements(client, rid)
    assert spec["ready"], spec["open_items"]
    v = client.get(f"/api/runs/{rid}/transformations").json()["current"]
    assert client.post(f"/api/runs/{rid}/transformations/{v['id']}/approve", json={"decision": "APPROVED"}).status_code == 200
    assert client.post(f"/api/runs/{rid}/test-cases/generate").status_code == 200
    r = client.post(f"/api/runs/{rid}/run-validation", json={})
    assert r.status_code == 200, r.text
    ex = wait_exec(client, r.json()[0]["id"])
    for x in ex["results"]:
        if x["status"] == "ERROR":
            print("\nERR", x["title"][:60], "|", x["message"][:300])
    return v["code"], {x["title"]: x["status"] for x in ex["results"]}


def test_a_join_on_columns_with_different_names(client):
    rid = _run(client, renamed=True)
    spec = client.get(f"/api/runs/{rid}/target-spec").json()
    bad = [i for i in spec["open_items"] if i["ref"].startswith("LEFT JOIN")]
    assert bad and "transactions.CUSTOMER_ID" in bad[0]["message"]  # the Jira join names a column transactions does not have
    assert spec["table"]["join_specs"][0]["pairs"] == [{"left": "CUSTOMER_ID", "right": "CUSTOMER_ID"}]

    # a column that is not in the table is refused, with which table it is missing from
    body = {"joins": [{"type": "LEFT", "left": "customers", "right": "transactions", "pairs": [{"left": "CUSTOMER_ID", "right": "NOPE"}]}]}
    r = client.put(f"/api/runs/{rid}/target-spec/table-rules", json=body)
    assert r.status_code == 400 and "NOPE is not a column of transactions" in r.text
    body["joins"][0]["pairs"] = [{"left": "CUSTOMER_ID", "right": "CUSTOMER_REF"}]
    r = client.put(f"/api/runs/{rid}/target-spec/table-rules", json=body)
    assert r.status_code == 200, r.text
    spec = r.json()["spec"]
    assert spec["table"]["joins"][0]["expression"] == "LEFT JOIN transactions ON customers.CUSTOMER_ID = transactions.CUSTOMER_REF"
    assert spec["table"]["join_specs"][0]["pairs"] == [{"left": "CUSTOMER_ID", "right": "CUSTOMER_REF"}]

    code, res = _results(client, rid)
    assert '"transactions"."CUSTOMER_REF"' in code and code.count("\nLEFT JOIN") == 1
    # the synthetic data and the golden pack also join on the two different names
    s = client.post(f"/api/runs/{rid}/synthetic-data").json()
    assert s["coverage"]["still_not_covered"] == 0, s.get("still_not_covered")
    p = client.post(f"/api/runs/{rid}/dev-check/pack")
    assert p.status_code == 200, p.text
    pack = p.json()
    assert pack["coverage"]["not_covered"] == 0, pack["coverage"]
    _, same = _results(client, _run(client, renamed=False))
    # the same tests and the same results as with one column name on both sides
    norm = lambda d: {t.replace("CUSTOMER_REF", "CUSTOMER_ID"): s for t, s in d.items()}  # noqa: E731
    assert norm(res) == norm(same)


def test_a_join_with_different_names_written_in_jira_is_read():
    from app.services.requirements import TextUnit, extract_rules

    r = [
        e
        for e in extract_rules(TextUnit("d", "LEFT JOIN customers to transactions on customers.CUST_ID = transactions.CUSTOMER_REF."))
        if e.kind == "JOIN"
    ]
    assert r[0].spec["pairs"] == [{"left": "CUST_ID", "right": "CUSTOMER_REF"}]
    assert r[0].description == "LEFT JOIN customers to transactions on customers.CUST_ID = transactions.CUSTOMER_REF"
