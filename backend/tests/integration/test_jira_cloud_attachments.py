"""Integration: a ticket read from Jira Cloud (simulated over HTTP like the real API): its attachments are downloaded
through Atlassian's media redirect, the Excel mapping is read and drives the rules, the same as with the sample tickets."""

import base64
import json

import httpx
import pytest
from conftest import ROOT, upload

from app.services import jira as jira_mod
from app.services import runs as runs_mod

FIX = json.loads((ROOT / "backend" / "fixtures" / "jira" / "DATA-4321.json").read_text())
SITE = "https://example.atlassian.net"


def fake_jira(redirect=True, seen=None):
    """Jira Cloud: the issue JSON, then each attachment as a 303 to a signed media link (as the real site does)."""
    blobs = {
        a["id"]: (base64.b64decode(a["content_b64"]) if a.get("content_b64") else (a.get("content") or "").encode())
        for a in FIX["attachments"]
    }
    seen = seen if seen is not None else []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.host, req.url.path, dict(req.url.params), req.headers.get("authorization")))
        path = req.url.path
        if req.url.host == "api.media.atlassian.com":
            return httpx.Response(200, content=blobs[path.split("/")[2]], headers={"content-type": "application/octet-stream"})
        if "/attachment/content/" in path:
            aid = path.rsplit("/", 1)[1]
            if redirect:  # the real site redirects even with redirect=false on some tenants
                return httpx.Response(303, headers={"location": f"https://api.media.atlassian.com/file/{aid}/binary?token=signed"})
            return httpx.Response(200, content=blobs[aid])
        if path.endswith("/comment"):
            return httpx.Response(200, json={"comments": []})
        return httpx.Response(
            200,
            json={
                "key": "DATA-4321",
                "id": FIX["id"],
                "names": {},
                "fields": {
                    "summary": FIX["summary"],
                    "description": jira_mod.text_to_adf(FIX["description"]),
                    "issuetype": {"name": FIX["issue_type"]},
                    "status": {"name": FIX["status"]},
                    "attachment": [
                        {"id": a["id"], "filename": a["filename"], "mimeType": a.get("mime", ""), "size": len(blobs[a["id"]])}
                        for a in FIX["attachments"]
                    ],
                },
            },
        )

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


@pytest.fixture
def cloud(monkeypatch):
    seen = []
    client, _ = fake_jira(seen=seen)
    conn = jira_mod.JiraCloudConnector(config={"base_url": SITE, "email": "qa@example.com", "api_token": "tok"}, client=client)
    conn.client.headers["Authorization"] = "Basic secret"
    monkeypatch.setattr(runs_mod, "get_connector", lambda: conn)
    return seen


def test_an_excel_mapping_attached_in_jira_cloud_is_downloaded_and_drives_the_mappings(client, cloud):
    rid = client.post("/api/runs", json={"jira_key": "DATA-4321"}).json()["id"]
    r = client.post(f"/api/runs/{rid}/jira/retrieve")
    assert r.status_code == 200, r.text
    # the download went through the media redirect, without our credentials on the media host
    media = [s for s in cloud if s[0] == "api.media.atlassian.com"]
    assert media and all(not s[3] for s in media)
    assert all(s[2].get("redirect") == "false" for s in cloud if "/attachment/content/" in s[1])
    assert all(s[3] == "Basic secret" for s in cloud if s[0] == "example.atlassian.net")
    for n in ("customers.csv", "transactions.csv"):
        assert upload(client, rid, n).status_code == 200
    assert upload(client, rid, "customer_master_target.csv", "target").status_code == 200
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    assert client.post(f"/api/runs/{rid}/mappings/generate").status_code == 200
    a = {x["filename"]: x for x in client.get(f"/api/runs/{rid}/attachments").json()["attachments"]}
    xl = a["CustomerMaster_S2T_Mapping_v1.2.xlsx"]
    assert xl["status"] == "READ" and xl["rules"] == 4, xl
    assert a["Business_Rules.docx"]["status"] == "READ" and a["Finance_Standard_FR7.pdf"]["status"] == "READ"
    cols = {c["target"]: c for c in client.get(f"/api/runs/{rid}/target-spec").json()["columns"]}
    assert cols["CUSTOMER_NAME"]["rule"] == "UPPER(TRIM(customers.CUSTOMER_NAME))"  # from the Excel mapping


def test_a_redirect_to_another_host_is_refused_and_the_ticket_is_still_read(client, monkeypatch):
    def handler(req):
        if "/attachment/content/" in req.url.path:
            return httpx.Response(303, headers={"location": "https://evil.example.com/steal"})
        if req.url.path.endswith("/comment"):
            return httpx.Response(200, json={"comments": []})
        return httpx.Response(
            200,
            json={
                "key": "DATA-1",
                "id": "1",
                "names": {},
                "fields": {"summary": "S", "attachment": [{"id": "9", "filename": "m.xlsx", "size": 10}]},
            },
        )

    conn = jira_mod.JiraCloudConnector(
        config={"base_url": SITE, "email": "qa@example.com", "api_token": "tok"},
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    d = conn.fetch("DATA-1")
    assert "unexpected address (evil.example.com)" in d.attachments[0]["skipped_reason"]
