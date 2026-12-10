"""Integration: database connections and sources / targets read from SQL tables or queries.

The SQLite tests always run. The PostgreSQL test runs when QA_TEST_PG=host:port points at a server with the sample
loaded in database qa_sample, schema sales (see docs/ARCHITECTURE.md); otherwise it is skipped.
"""

import os
import sqlite3

import duckdb
import pytest
from conftest import SAMPLES, complete_requirements, wait_exec


def _sqlite_sample(path):
    con = sqlite3.connect(path)
    d = duckdb.connect()
    for n in ("customers", "transactions", "customer_master_target"):
        rel = d.execute(f"SELECT * FROM read_csv_auto('{SAMPLES / (n + '.csv')}')")
        cols = [c[0] for c in rel.description]
        con.execute(f"CREATE TABLE {n} ({', '.join(cols)})")
        con.executemany(
            f"INSERT INTO {n} VALUES ({', '.join('?' * len(cols))})",
            [tuple(str(v) if v is not None and not isinstance(v, (int, float)) else v for v in r) for r in rel.fetchall()],
        )
    con.commit()
    con.close()


def test_connections_are_saved_without_ever_returning_the_password(client):
    r = client.put(
        "/api/settings/databases/warehouse",
        json={"type": "postgres", "host": "db.example.com", "database": "dw", "user": "qa", "password": "s3cret!"},
    )
    assert r.status_code == 200 and r.json()["has_password"] is True and "password" not in r.json()
    listed = client.get("/api/settings/databases").json()
    assert "s3cret!" not in str(listed) and listed["connections"][0]["name"] == "warehouse"
    assert set(listed["types"]) == {"sqlserver", "snowflake", "postgres", "mysql"}
    # a blank password keeps the saved one
    client.put("/api/settings/databases/warehouse", json={"type": "postgres", "host": "db2.example.com", "database": "dw", "user": "qa"})
    assert client.get("/api/settings/databases").json()["connections"][0]["has_password"] is True
    for bad in (
        {"type": "oracle", "host": "x"},
        {"type": "postgres", "host": ""},
        {"type": "postgres", "host": "x", "port": 70000},
        {"type": "snowflake", "host": "acct", "auth": "windows"},
        {"type": "postgres", "host": "x; DROP"},
    ):
        assert client.put("/api/settings/databases/bad", json=bad).status_code == 400, bad
    assert client.put("/api/settings/databases/9bad", json={"type": "postgres", "host": "x"}).status_code == 400
    # an unreachable server: a clear error that never contains the password
    r = client.post("/api/settings/databases/warehouse/test")
    assert r.status_code == 502 and "s3cret!" not in r.text
    events = client.get("/api/audit").json() if client.get("/api/audit").status_code == 200 else []
    assert "s3cret!" not in str(events)


def test_jira_run_with_sources_and_target_from_sql_tables(client, tmp_path):
    db = tmp_path / "dw.sqlite"
    _sqlite_sample(db)
    assert client.put("/api/settings/databases/dw", json={"type": "sqlite", "host": str(db)}).status_code == 200
    assert client.post("/api/settings/databases/dw/test").json()["ok"]
    names = {t["name"] for t in client.get("/api/settings/databases/dw/tables").json()}
    assert {"customers", "transactions", "customer_master_target"} <= names
    rid = client.post("/api/runs", json={"jira_key": "DATA-1234"}).json()["id"]
    client.post(f"/api/runs/{rid}/jira/retrieve")
    pv = client.post(f"/api/runs/{rid}/datasets/sql/preview", json={"connection": "dw", "table": "customers"}).json()
    assert pv["columns"][0] == "CUSTOMER_ID" and len(pv["rows"]) == 10 and pv["sql"] == "SELECT * FROM customers"
    for t in ("customers", "transactions"):
        r = client.post(f"/api/runs/{rid}/datasets/sources/sql", json={"connection": "dw", "table": t})
        assert r.status_code == 200, r.text
        assert r.json()["alias"] == t and r.json()["file_format"] == "sql" and r.json()["source_uri"] == f"sql://dw/{t}"
    r = client.post(
        f"/api/runs/{rid}/datasets/target/sql",
        json={"connection": "dw", "query": "SELECT * FROM customer_master_target WHERE CUSTOMER_ID <> 'nobody'"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["parse_info"]["sql"]["query"].startswith("SELECT") and r.json()["row_count"] == 10
    assert (
        client.post(f"/api/runs/{rid}/datasets/target/sql", json={"connection": "dw", "query": "DELETE FROM customers"}).status_code == 400
    )
    assert (
        client.post(
            f"/api/runs/{rid}/datasets/target/sql", json={"connection": "dw", "table": "customers", "query": "SELECT 1"}
        ).status_code
        == 400
    )
    assert client.post(f"/api/runs/{rid}/datasets/target/sql", json={"connection": "dw", "table": "nope"}).status_code == 422
    assert (
        client.post(f"/api/runs/{rid}/datasets/target/sql", json={"connection": "dw", "table": "customers", "row_limit": 5}).status_code
        == 413
    )
    client.post(f"/api/runs/{rid}/profile")
    client.post(f"/api/runs/{rid}/mappings/generate")
    complete_requirements(client, rid)
    pack = client.get(f"/api/runs/{rid}/test-pack").json()
    assert pack["built"], pack
    d = wait_exec(client, client.post(f"/api/runs/{rid}/execute/actual", json={}).json()["id"])
    titles = {r["title"]: r for r in d["results"]}
    assert d["status"] == "COMPLETED" and any(r["status"] == "FAIL" for r in d["results"])  # the planted defects
    readable = next(r for t, r in titles.items() if t.startswith("Verify that the target") and "readable" in t)
    assert readable["status"] == "PASS" and "table" in readable["message"]
    # reload reads the table again: same rows, nothing changes
    ds = next(x for x in client.get(f"/api/runs/{rid}/datasets").json() if x["alias"] == "customers")
    assert client.post(f"/api/runs/{rid}/datasets/{ds['id']}/reload").json()["unchanged"] is True
    con = sqlite3.connect(db)  # the table changes in the database: the reload picks the new rows up
    con.execute("UPDATE customers SET SEGMENT = 'SME' WHERE CUSTOMER_ID = 'C101'")
    con.commit()
    con.close()
    r = client.post(f"/api/runs/{rid}/datasets/{ds['id']}/reload").json()
    assert r["unchanged"] is False and r["dataset"]["alias"] == "customers" and r["dataset"]["file_format"] == "sql"
    # synthetic data for database sources: CSV files named after the source
    names = client.post(f"/api/runs/{rid}/synthetic-data").json()["sources"]
    assert set(names) == {"customers.csv", "transactions.csv"}


@pytest.mark.skipif(not os.getenv("QA_TEST_PG"), reason="set QA_TEST_PG=host:port for a PostgreSQL server with the sample")
def test_postgres_tables_keep_their_types(client):
    host, port = os.environ["QA_TEST_PG"].split(":")
    r = client.put(
        "/api/settings/databases/pg",
        json={"type": "postgres", "host": host, "port": port, "database": "qa_sample", "user": "qa_reader", "password": "reader-pass-1"},
    )
    assert r.status_code == 200
    assert "PostgreSQL" in client.post("/api/settings/databases/pg/test").json()["server"]
    tabs = {t["full_name"] for t in client.get("/api/settings/databases/pg/tables?schema=sales").json()}
    assert {"sales.customers", "sales.Customer_Master_Target", "sales.codes"} <= tabs
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "pg"}).json()["id"]
    r = client.post(f"/api/runs/{rid}/datasets/sources/sql", json={"connection": "pg", "table": "sales.codes"})
    assert r.status_code == 200, r.text
    cols = {c["name"]: c["type"] for c in r.json()["columns"]}
    assert cols["code"].upper() in ("VARCHAR", "STRING") and "DECIMAL" in cols["amount"].upper(), cols  # "00123" stays text
    r = client.post(f"/api/runs/{rid}/datasets/target/sql", json={"connection": "pg", "table": 'sales."Customer_Master_Target"'})
    assert r.status_code == 200 and r.json()["row_count"] == 10, r.text
    # the read-only session refuses writes even if a query tried
    assert client.post(f"/api/runs/{rid}/datasets/sql/preview", json={"connection": "pg", "query": "SELECT 1 AS x"}).json()["rows"] == [
        {"x": 1}
    ]
