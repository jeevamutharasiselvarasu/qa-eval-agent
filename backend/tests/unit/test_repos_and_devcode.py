"""Unit: linked repositories (GitHub, Bitbucket, Azure DevOps; read-only, token never shown) and reading dev code."""

import base64
import json

import httpx
import pytest

from app.services import devcode, repos

SHA = "a" * 40


def _client(cfg, handler, seen=None):
    def h(req: httpx.Request):
        if seen is not None:
            seen.append(req)
        assert req.method == "GET"  # the agent only reads
        return handler(req)

    return repos.Client(cfg, httpx.Client(transport=httpx.MockTransport(h)))


def test_github_resolve_list_read_and_write_access_warning():
    cfg = {
        "provider": "github",
        "base_url": "https://api.github.com",
        "owner": "LatentView-Analytics-Ltd",
        "repo": "etl",
        "token": "ghp_secret",
    }
    seen = []

    def h(req):
        p = req.url.path
        if p == "/repos/LatentView-Analytics-Ltd/etl":
            return httpx.Response(
                200, json={"full_name": "LatentView-Analytics-Ltd/etl", "default_branch": "main", "permissions": {"push": True}}
            )
        if p == "/repos/LatentView-Analytics-Ltd/etl/commits/feature%2Fcm" or p == "/repos/LatentView-Analytics-Ltd/etl/commits/feature/cm":
            return httpx.Response(200, json={"sha": SHA})
        if p == f"/repos/LatentView-Analytics-Ltd/etl/git/trees/{SHA}":
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {"path": "sql/load.sql", "type": "blob", "size": 10},
                        {"path": "sql", "type": "tree"},
                        {"path": "README.md", "type": "blob"},
                        {"path": "models/schema.yml", "type": "blob"},
                    ]
                },
            )
        if p == "/repos/LatentView-Analytics-Ltd/etl/contents/sql/load.sql":
            assert req.url.params["ref"] == SHA and req.headers["accept"] == "application/vnd.github.raw+json"
            return httpx.Response(200, content=b"SELECT 1")
        return httpx.Response(404)

    c = _client(cfg, h, seen)
    t = c.test()
    assert t["default_branch"] == "main" and t["warnings"] and "read-only" in t["warnings"][0]
    assert c.resolve("feature/cm") == SHA
    assert [f["path"] for f in c.list_files(SHA)] == ["models/schema.yml", "sql/load.sql"]
    assert [f["path"] for f in c.list_files(SHA, "sql")] == ["sql/load.sql"]
    sha, files = repos.fetch(c, "feature/cm", ["sql/load.sql"])
    assert sha == SHA and files[0].text == "SELECT 1"
    assert seen[0].headers["authorization"] == "Bearer ghp_secret"
    with pytest.raises(repos.RepoError, match="only .sql"):
        repos.fetch(c, "feature/cm", ["README.md"])
    with pytest.raises(devcode.CodeError):
        repos.fetch(c, "feature/cm", ["../etc/passwd.sql"])


def test_bitbucket_pages_and_azure_devops_refs():
    bb = {
        "provider": "bitbucket",
        "base_url": "https://api.bitbucket.org/2.0",
        "owner": "decisionpoint_in",
        "repo": "etl",
        "username": "me",
        "token": "app-pw",
    }

    def hb(req):
        p = req.url.path
        if p.endswith("/commit/main"):
            return httpx.Response(200, json={"hash": SHA})
        if p == f"/2.0/repositories/decisionpoint_in/etl/src/{SHA}/" and "page" not in req.url.params:
            return httpx.Response(
                200,
                json={
                    "values": [{"type": "commit_file", "path": "a.sql"}, {"type": "commit_directory", "path": "m"}],
                    "next": f"https://api.bitbucket.org/2.0/repositories/decisionpoint_in/etl/src/{SHA}/?page=2",
                },
            )
        if req.url.params.get("page") == "2":
            return httpx.Response(200, json={"values": [{"type": "commit_file", "path": "m/b.sql"}]})
        if p.endswith("/src/" + SHA + "/a.sql"):
            return httpx.Response(200, content=b"select 2")
        return httpx.Response(404)

    c = _client(bb, hb)
    assert c.resolve("main") == SHA
    assert [f["path"] for f in c.list_files(SHA)] == ["a.sql", "m/b.sql"]
    assert c.read(SHA, "a.sql") == b"select 2"
    assert c.auth == ("me", "app-pw")

    az = {"provider": "azure", "base_url": "https://dev.azure.com", "owner": "lv", "project": "Data Eng", "repo": "etl", "token": "pat123"}

    def ha(req):
        p = req.url.path
        assert req.headers["authorization"] == "Basic " + base64.b64encode(b":pat123").decode()
        if p.endswith("/refs"):
            f = req.url.params["filter"]
            return httpx.Response(200, json={"value": [{"name": "refs/heads/develop", "objectId": SHA}] if f == "heads/develop" else []})
        if p.endswith("/items") and req.url.params.get("recursionLevel") == "Full":
            return httpx.Response(200, json={"value": [{"path": "/", "isFolder": True}, {"path": "/sql/x.sql", "isFolder": False}]})
        if p.endswith("/items"):
            assert req.url.params["path"] == "/sql/x.sql" and req.url.params["$format"] == "octetStream"
            return httpx.Response(200, content=b"select 3")
        return httpx.Response(404)

    c = _client(az, ha)
    assert c.resolve("develop") == SHA
    with pytest.raises(repos.RepoError, match="no branch or tag"):
        c.resolve("nope")
    assert [f["path"] for f in c.list_files(SHA)] == ["sql/x.sql"]
    assert c.read(SHA, "sql/x.sql") == b"select 3"


def test_refused_token_is_never_echoed():
    cfg = {"provider": "github", "base_url": "https://api.github.com", "owner": "o", "repo": "r", "token": "ghp_TOPSECRET"}
    c = _client(cfg, lambda req: httpx.Response(401, json={"message": "Bad credentials ghp_TOPSECRET"}))
    with pytest.raises(repos.RepoError) as e:
        c.test()
    assert e.value.status == 403 and "TOPSECRET" not in str(e.value)


def test_repo_connections_api_hides_the_token(client):
    r = client.put(
        "/api/settings/repos/etl", json={"provider": "github", "owner": "LatentView-Analytics-Ltd", "repo": "etl", "token": "ghp_x"}
    )
    assert r.status_code == 200, r.text
    body = client.get("/api/settings/repos").json()
    assert body["connections"][0]["has_token"] is True and "token" not in body["connections"][0]
    assert "ghp_x" not in json.dumps(body)
    r = client.put("/api/settings/repos/etl2", json={"provider": "github", "owner": "o", "repo": "r", "base_url": "http://x"})
    assert r.status_code == 400 and "https" in r.json()["detail"]
    r = client.put("/api/settings/repos/etl3", json={"provider": "gitlab", "owner": "o", "repo": "r", "token": "t"})
    assert r.status_code == 400
    r = client.put("/api/settings/repos/etl4", json={"provider": "github", "owner": "o", "repo": "r"})
    assert r.status_code == 400 and "token" in r.json()["detail"]
    assert client.delete("/api/settings/repos/etl").status_code == 200
    assert client.get("/api/settings/repos").json()["connections"] == []


def test_line_numbers_survive_preprocessing_and_dbt_rendering():
    src = "CREATE PROC dbo.p AS\nBEGIN\nSET NOCOUNT ON;\nSELECT a\n  , TRIM(b) AS b\nFROM t;\nEND\nGO\n"
    out = devcode.preprocess_sql(src)
    assert out.count("\n") == src.count("\n") and out.split("\n")[4] == "  , TRIM(b) AS b"
    dbt = "{{ config(\n  materialized='table'\n) }}\nselect x\nfrom {{ ref('a') }}\n{% if is_incremental() %}\nwhere 1=0\n{% endif %}\n"
    sql, refs = devcode.render_dbt(dbt, "m.sql")
    assert refs == ["a"] and sql.count("\n") == dbt.count("\n") and sql.split("\n")[3] == "select x" and "1=0" not in sql
    with pytest.raises(devcode.CodeError, match="m.sql line 2"):
        devcode.render_dbt("select 1\n{{ dbt_utils.star(ref('a')) }}", "m.sql")


def test_dialect_and_kind_guesses_and_upload_limits():
    f = devcode.CodeFile
    assert devcode.guess_dialect([f("a.sql", "SELECT TOP 5 ISNULL(x,0) FROM [dbo].[t] WITH (NOLOCK)\nGO")]) == "tsql"
    assert devcode.guess_dialect([f("a.sql", "select iff(a>1,1,0) from t qualify row_number() over (order by a)=1")]) == "snowflake"
    assert devcode.guess_dialect([f("a.sql", "select `a` from `t` where ifnull(b, 0) > 1")]) == "mysql"
    assert devcode.guess_kind([f("m.sql", "select * from {{ ref('x') }}")]) == "DBT"
    with pytest.raises(devcode.CodeError, match="No .sql"):
        devcode.read_uploads([("notes.txt", b"hi")])
    with pytest.raises(devcode.CodeError, match="Invalid file name"):
        devcode.read_uploads([("../../x.sql", b"select 1")])


def test_sql_server_behaviour_is_emulated(tmp_path):
    """Whole-number division, LEN without trailing spaces, + joining text, LIKE and = ignoring case."""
    import duckdb
    import pyarrow.parquet as pq

    src = tmp_path / "src.parquet"
    with duckdb.connect() as c:
        c.execute("CREATE TABLE s AS SELECT * FROM (VALUES (5, 'abc  ', 7.0), (-5, 'ABC', 2.0)) t(k, s, d)")
        c.execute(f"COPY s TO '{src}' (FORMAT PARQUET)")
    sql = (
        "SELECT k, k / 2 AS half, d / 2 AS dhalf, LEN(s) AS l, 'X' + s AS c,\n"
        "  CASE WHEN s = 'abc' THEN 1 ELSE 0 END AS eq, CASE WHEN s LIKE 'AB%' THEN 1 ELSE 0 END AS lk\nFROM dbo.src"
    )
    script = devcode.parse([devcode.CodeFile("q.sql", sql)], "SQL", "tsql")
    notes = {n["note"].split(":")[0] for n in devcode.dialect_notes(script)}
    assert any("divides whole numbers" in n for n in notes) and any("LEN ignores" in n for n in notes)
    out = tmp_path / "o.parquet"
    devcode.run(script, {"dbo.src": "src"}, "select:q.sql:0", {"src": src}, src, out)
    rows = {r["k"]: r for r in pq.read_table(out).to_pylist()}
    assert rows[5]["half"] == 2 and rows[-5]["half"] == -2 and rows[5]["dhalf"] == 3.5
    assert rows[5]["l"] == 3 and rows[5]["c"] == "Xabc  "
    assert rows[-5]["eq"] == 1 and rows[5]["lk"] == 1 and rows[-5]["lk"] == 1
    # a case-sensitive database: switched off
    devcode.run(script, {"dbo.src": "src"}, "select:q.sql:0", {"src": src}, src, out, case_insensitive=False)
    rows = {r["k"]: r for r in pq.read_table(out).to_pylist()}
    assert rows[-5]["eq"] == 0 and rows[-5]["lk"] == 1  # 'ABC' LIKE 'AB%' still matches
    # PostgreSQL divides whole numbers the same way; Snowflake does not
    pg = devcode.parse([devcode.CodeFile("q.sql", "SELECT k, k / 2 AS half FROM src")], "SQL", "postgres")
    devcode.run(pg, {"src": "src"}, "select:q.sql:0", {"src": src}, src, out)
    assert {r["k"]: r["half"] for r in pq.read_table(out).to_pylist()}[5] == 2
    sf = devcode.parse([devcode.CodeFile("q.sql", "SELECT k, k / 2 AS half FROM src")], "SQL", "snowflake")
    devcode.run(sf, {"src": "src"}, "select:q.sql:0", {"src": src}, src, out)
    assert {r["k"]: r["half"] for r in pq.read_table(out).to_pylist()}[5] == 2.5


def test_load_script_literals_per_dialect():
    from datetime import date

    from app.services import packsql

    assert packsql.literal("O'Brien", "tsql") == "N'O''Brien'"
    assert packsql.literal("a\\b", "mysql") == "'a\\\\b'"
    assert (
        packsql.literal(date(2024, 2, 29), "postgres") == "DATE '2024-02-29'"
        and packsql.literal(date(2024, 2, 29), "tsql") == "'2024-02-29'"
    )
    assert (
        packsql.literal(True, "tsql") == "1"
        and packsql.literal(None, "spark") == "NULL"
        and packsql.literal(float("nan"), "postgres") == "NULL"
    )
    assert packsql.ident("CUSTOMER_ID", "snowflake") == "CUSTOMER_ID" and packsql.ident("Order Date", "postgres") == '"Order Date"'
    assert packsql.col_type("VARCHAR", 3, "tsql") == "NVARCHAR(50)" and packsql.col_type("DOUBLE", 0, "postgres") == "DOUBLE PRECISION"
