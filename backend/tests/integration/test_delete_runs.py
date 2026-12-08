"""Integration: deleting runs from the run history."""

from conftest import SAMPLES, prepare_run, wait_exec


def _count_rows(run_id):
    from sqlalchemy import text

    from app.db import get_engine
    from app.models import Base

    with get_engine().connect() as c:
        return {
            t.name: c.execute(text(f"SELECT COUNT(*) FROM {t.name} WHERE run_id = :r"), {"r": run_id}).scalar()
            for t in Base.metadata.sorted_tables
            if "run_id" in t.c and t.name != "qa_audit_log"
        }


def test_delete_a_complete_jira_run_and_everything_in_it(client):
    from app.config import get_settings

    keep, _ = prepare_run(client)
    rid, _ = prepare_run(client)
    client.post(f"/api/runs/{rid}/approvals", json={"artifact_type": "TEST_CASES", "decision": "APPROVED"})
    ex = wait_exec(client, client.post(f"/api/runs/{rid}/execute/actual", json={}).json()["id"])
    client.post(f"/api/runs/{rid}/reports", json={})
    client.post(f"/api/runs/{rid}/synthetic-data")
    folder = get_settings().storage_dir / "runs" / rid
    assert folder.is_dir() and any(folder.rglob("*.parquet"))
    before_keep = _count_rows(keep)

    r = client.delete(f"/api/runs/{rid}")
    assert r.status_code == 200, r.text
    assert r.json()["rows"]["qa_runs"] == 1 and r.json()["rows"]["qa_test_cases"] > 10
    assert client.get(f"/api/runs/{rid}").status_code == 404
    assert rid not in [x["id"] for x in client.get("/api/runs").json()]
    assert client.get(f"/api/executions/{ex['id']}").status_code == 404
    assert not any(_count_rows(rid).values()) and not folder.exists()
    assert _count_rows(keep) == before_keep  # other runs are untouched
    assert client.get(f"/api/runs/{keep}/transformations").status_code == 200
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from app.db import get_engine
    from app.models import AuditLog

    with Session(get_engine()) as s:
        last = s.scalars(select(AuditLog).where(AuditLog.run_id == rid, AuditLog.action == "RUN_DELETED")).one()
        assert last.details["jira_key"] == "DATA-1234" and last.details["rows"]["qa_runs"] == 1
    assert client.delete(f"/api/runs/{rid}").status_code == 404


def test_delete_a_standalone_run(client):
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "to delete"}).json()["id"]
    for role, name in (("sources", "customers_source.csv"), ("target", "customer_dim_target.csv")):
        client.post(f"/api/runs/{rid}/datasets/{role}", files={"file": (name, (SAMPLES / "standalone" / name).read_bytes())})
    client.post(f"/api/runs/{rid}/profile")
    cfg = client.get(f"/api/runs/{rid}/standalone/config").json()["config"]
    client.put(f"/api/runs/{rid}/standalone/config", json=cfg)
    assert client.delete(f"/api/runs/{rid}").status_code == 200
    assert client.get(f"/api/runs/{rid}").status_code == 404


def test_only_the_creator_or_an_admin_can_delete_and_never_while_running(client, monkeypatch):
    from app import config
    from app.services import runs as run_svc

    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "x"}).json()["id"]  # created by dev.user
    monkeypatch.setenv("QA_AUTH_TOKENS", "tA:alice:analyst:*,tV:vic:viewer:*,tZ:zed:admin:*,tD:dev.user:analyst:*")
    config.reset_settings()
    assert client.delete(f"/api/runs/{rid}", headers={"Authorization": "Bearer tV"}).status_code == 403  # viewer
    r = client.delete(f"/api/runs/{rid}", headers={"Authorization": "Bearer tA"})
    assert r.status_code == 403 and "dev.user" in r.json()["detail"]
    # an execution in progress blocks the deletion
    from sqlalchemy.orm import Session

    from app.db import get_engine
    from app.models import Execution

    with Session(get_engine()) as s:
        s.add(
            Execution(id="EXE-0000000001", run_id=rid, track="ACTUAL", status="RUNNING", mode="STANDALONE", idempotency_key="test-running")
        )
        s.commit()
    r = client.delete(f"/api/runs/{rid}", headers={"Authorization": "Bearer tD"})
    assert r.status_code == 409 and "in progress" in r.json()["detail"]
    with Session(get_engine()) as s:
        s.get(Execution, "EXE-0000000001").status = "CANCELLED"
        s.commit()
    assert client.delete(f"/api/runs/{rid}", headers={"Authorization": "Bearer tZ"}).status_code == 200  # admin
    assert run_svc.ACTIVE_EXECUTION == ("QUEUED", "RUNNING")
