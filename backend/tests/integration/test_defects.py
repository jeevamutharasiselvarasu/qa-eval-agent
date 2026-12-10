"""Integration: defects drafted per cause after each run, edited, exported, and posted to Jira only on confirmation."""

import duckdb
from conftest import SAMPLES
from test_settings_testpack import _approve_and_run, _new_run


def _buggy(client, tmp_path):
    buggy = tmp_path / "buggy_target.csv"
    con = duckdb.connect()
    con.execute(f"""COPY (SELECT c.CUSTOMER_ID, UPPER(c.CUSTOMER_NAME) AS CUSTOMER_NAME, c.SEGMENT,
           COALESCE(ROUND(SUM(t.AMOUNT - t.DISCOUNT), 2), 0) AS NET_AMOUNT, COUNT(t.TXN_ID) AS TXN_COUNT
        FROM read_csv_auto('{SAMPLES / "customers.csv"}') c LEFT JOIN read_csv_auto('{SAMPLES / "transactions.csv"}') t
          ON c.CUSTOMER_ID = t.CUSTOMER_ID AND t.STATUS = 'COMPLETED'
        GROUP BY ALL ORDER BY 1) TO '{buggy}' (HEADER)""")
    rid, _ = _new_run(client, target=buggy)
    return rid, _approve_and_run(client, rid)[0]


def test_defects_are_drafted_per_cause_and_posted_only_on_confirmation(client, tmp_path, monkeypatch):
    rid, done = _buggy(client, tmp_path)
    ds = client.get(f"/api/runs/{rid}/defects").json()
    trim = [d for d in ds if d["title"] == "CUSTOMER_NAME: TRIM is not applied"]
    assert len(trim) == 1 and trim[0]["status"] == "DRAFT"  # one defect for every test that fails for this cause
    failed_name = {r["test_case_id"] for r in done["results"] if r["status"] == "FAIL" and "CUSTOMER_NAME" in r["title"]}
    assert len(failed_name) > 1 and set(trim[0]["test_case_ids"]) >= failed_name
    d = trim[0]
    assert "Root cause (verified by the agent, not AI)" in d["description"] and "Steps to reproduce" in d["description"]
    # sample tickets: posting is refused with the reason, nothing changes
    r = client.post(f"/api/defects/{d['id']}/post", json={"confirm": True, "project": "DATA", "title": d["title"]})
    assert r.status_code == 409 and "not connected" in r.json()["detail"]
    assert client.post(f"/api/defects/{d['id']}/post", json={"confirm": False, "project": "DATA", "title": d["title"]}).status_code == 400
    # a connected Jira: the confirmed defect is created and linked to the ticket
    calls = []

    class FakeJira:
        def create_issue(self, project, summary, description, issue_type, relates_to):
            calls.append((project, summary, issue_type, relates_to))
            return {"key": "DATA-9001", "url": "https://example.atlassian.net/browse/DATA-9001"}

    from app.services import jira

    monkeypatch.setattr(jira, "get_connector", lambda: FakeJira())
    r = client.post(f"/api/defects/{d['id']}/post", json={"confirm": True, "project": "data", "title": "something else"})
    assert r.status_code == 409 and "changed" in r.json()["detail"] and not calls
    r = client.post(f"/api/defects/{d['id']}/post", json={"confirm": True, "project": "data", "title": d["title"]})
    assert r.status_code == 200 and r.json()["jira_key"] == "DATA-9001" and r.json()["status"] == "POSTED"
    assert calls == [("DATA", d["title"], "Bug", "DATA-1234")]
    assert client.patch(f"/api/defects/{d['id']}", json={"title": "x"}).status_code == 409  # edit it in Jira now
    csv_text = client.get(f"/api/runs/{rid}/defects/export.csv").content.decode("utf-8-sig")
    assert "DATA-9001" in csv_text and "TRIM is not applied" in csv_text
    assert len(ds) == 1  # this pipeline has one bug: one defect, however many tests it fails


def test_edited_drafts_survive_a_redraft_and_discarded_ones_are_not_exported(client, tmp_path):
    rid, _ = _buggy(client, tmp_path)
    d = client.get(f"/api/runs/{rid}/defects").json()[0]
    r = client.patch(f"/api/defects/{d['id']}", json={"title": "Names keep their spaces", "severity": "MINOR"})
    assert r.json()["edited"] is True
    client.post(f"/api/runs/{rid}/defects/draft")
    again = client.get(f"/api/runs/{rid}/defects").json()[0]
    assert again["title"] == "Names keep their spaces" and again["severity"] == "MINOR"  # a person's wording is kept
    assert client.patch(f"/api/defects/{d['id']}", json={"status": "FIXED"}).status_code == 400  # only a run verifies a fix
    client.patch(f"/api/defects/{d['id']}", json={"status": "DISCARDED"})
    assert "Names keep" not in client.get(f"/api/runs/{rid}/defects/export.csv").content.decode("utf-8-sig")
    r = client.post(f"/api/defects/{d['id']}/post", json={"confirm": True, "project": "DATA", "title": "Names keep their spaces"})
    assert r.status_code == 409 and "discarded" in r.json()["detail"]


def test_text_to_adf():
    from app.services.jira import text_to_adf

    doc = text_to_adf("Title line\n\n- one\n- two\nend")
    assert [c["type"] for c in doc["content"]] == ["paragraph", "bulletList", "paragraph"]
    assert len(doc["content"][1]["content"]) == 2
