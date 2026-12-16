"""Integration: constant values and the load date. A rule from the ticket ("COUNTRY is always 'IN'", "LOAD_DT is the
current date") becomes the column's rule; a constant is compared record by record like any other column, while the load
date is checked as the load date (never empty, not in the future, one per load), never compared with today's date."""

import json

from conftest import SAMPLES, complete_requirements, wait_exec

from app.services import jira as jira_mod
from app.services import runs as runs_mod

SRC = (SAMPLES / "customers.csv").read_text()


def _target(country="IN", load=("2026-11-30",)):
    rows = [r.split(",") for r in SRC.strip().splitlines()[1:]]
    out = "CUSTOMER_ID,CUSTOMER_NAME,COUNTRY,LOAD_DT\n"
    for i, r in enumerate(rows):
        out += f"{r[0]},{r[1].strip().upper()},{country if i else 'US'},{load[i % len(load)]}\n"
    return out


def _run(client, tmp_path, monkeypatch, target):
    fx = {
        "id": "1",
        "summary": "Load CUST",
        "issue_type": "Story",
        "status": "To Do",
        "labels": [],
        "components": [],
        "project": {},
        "custom_fields": {},
        "comments": [],
        "links": [],
        "attachments": [],
        "description": (
            "Load CUST from customers. CUSTOMER_ID is the business key. CUSTOMER_ID = customers.CUSTOMER_ID. "
            "CUSTOMER_NAME = UPPER(TRIM(customers.CUSTOMER_NAME)). "
            "COUNTRY is always 'IN'. LOAD_DT is the current date."
        ),
    }
    (tmp_path / "CONST-1.json").write_text(json.dumps(fx))
    monkeypatch.setattr(runs_mod, "get_connector", lambda: jira_mod.MockJiraConnector(tmp_path))
    rid = client.post("/api/runs", json={"jira_key": "CONST-1"}).json()["id"]
    assert client.post(f"/api/runs/{rid}/jira/retrieve").status_code == 200
    assert client.post(f"/api/runs/{rid}/datasets/sources", files={"file": ("customers.csv", SRC.encode())}).status_code == 200
    assert client.post(f"/api/runs/{rid}/datasets/target", files={"file": ("cust.csv", target.encode())}).status_code == 200
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    assert client.post(f"/api/runs/{rid}/mappings/generate").status_code == 200
    spec = complete_requirements(client, rid)
    assert spec["ready"], spec["open_items"]
    cols = {c["target"]: c for c in spec["columns"]}
    assert cols["COUNTRY"]["rule"] == "'IN'" and cols["LOAD_DT"]["rule"] == "CURRENT_DATE"
    v = (
        client.get(f"/api/runs/{rid}/transformations").json()["current"]
        or client.post(f"/api/runs/{rid}/transformations/generate", json={"mode": "SQL"}).json()
    )
    assert client.post(f"/api/runs/{rid}/transformations/{v['id']}/approve", json={"decision": "APPROVED"}).status_code == 200
    assert client.post(f"/api/runs/{rid}/test-cases/generate").status_code == 200
    r = client.post(f"/api/runs/{rid}/run-validation", json={})
    ex = wait_exec(client, r.json()[0]["id"])
    tcs = {t["id"]: t for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]}
    return {
        tcs[x["test_case_id"]]["validation"].get("column") or x["title"]: x
        for x in ex["results"]
        if tcs[x["test_case_id"]]["validation"].get("type") in ("COLUMN_MATCH", "RUNTIME_VALUE")
        and not tcs[x["test_case_id"]]["validation"].get("scope")
    }


def test_a_constant_is_compared_and_the_load_date_is_checked_as_the_load_date(client, tmp_path, monkeypatch):
    res = _run(client, tmp_path, monkeypatch, _target())
    # COUNTRY: one record has 'US' instead of the constant 'IN'
    assert res["COUNTRY"]["status"] == "FAIL" and res["COUNTRY"]["actual"] == "1 mismatch"
    # LOAD_DT: loaded on 30 Nov, tested today: not a difference
    assert res["LOAD_DT"]["status"] == "PASS", res["LOAD_DT"]
    assert "2026-11-30" in res["LOAD_DT"]["actual"] and "not compared with today" in res["LOAD_DT"]["message"]


def test_a_load_date_with_two_dates_or_a_future_date_fails(client, tmp_path, monkeypatch):
    res = _run(client, tmp_path, monkeypatch, _target(load=("2026-11-30", "2026-11-29", "2099-01-01")))
    assert res["LOAD_DT"]["status"] == "FAIL"
    assert "in the future" in res["LOAD_DT"]["actual"] and "different dates in one load" in res["LOAD_DT"]["actual"]


def test_constant_wording_in_a_ticket():
    from app.services.requirements import TextUnit, extract_rules

    def rule(t):
        return [(e.spec["target"], e.spec["expression"]) for e in extract_rules(TextUnit("d", t)) if e.kind == "DERIVED_COLUMN"]

    assert rule("COUNTRY is always 'IN'.") == [("COUNTRY", "'IN'")]
    assert rule("COUNTRY should be hardcoded as IN.") == [("COUNTRY", "'IN'")]
    assert rule("Set SOURCE_SYS to 'CRM'.") == [("SOURCE_SYS", "'CRM'")]
    assert rule("Hardcode BATCH_ID to 0.") == [("BATCH_ID", "0")]
    assert rule("LOAD_DT is the current date.") == [("LOAD_DT", "CURRENT_DATE")]
    assert rule("LOAD_TS = load timestamp.") == [("LOAD_TS", "CURRENT_TIMESTAMP")]
    assert rule("STATUS = 'COMPLETED'.") == []  # without "always" / "set to" ... it is not read as a constant
