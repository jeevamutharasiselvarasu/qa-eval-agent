"""Integration: deterministic root-cause investigation of failed tests (variations of the logic, traced records)."""

import duckdb
from conftest import SAMPLES, core, prepare_run, wait_exec
from test_settings_testpack import _approve_and_run, _new_run


def _rc(done, title_start):
    r = next(x for x in done["results"] if core(x["title"]).startswith(title_start) and x["status"] == "FAIL")
    return r["analysis"]["root_cause"]


def test_a_buggy_pipeline_gets_its_defects_named(client, tmp_path):
    buggy = tmp_path / "buggy_target.csv"
    con = duckdb.connect()
    con.execute(f"""COPY (SELECT c.CUSTOMER_ID, UPPER(c.CUSTOMER_NAME) AS CUSTOMER_NAME, c.SEGMENT,
           COALESCE(ROUND(SUM(t.AMOUNT), 2), 0) AS NET_AMOUNT, COUNT(t.TXN_ID) AS TXN_COUNT
        FROM read_csv_auto('{SAMPLES / "customers.csv"}') c LEFT JOIN read_csv_auto('{SAMPLES / "transactions.csv"}') t
          ON c.CUSTOMER_ID = t.CUSTOMER_ID
        WHERE t.STATUS = 'COMPLETED'
        GROUP BY ALL ORDER BY 1) TO '{buggy}' (HEADER)""")
    rid, _ = _new_run(client, target=buggy)
    done = _approve_and_run(client, rid)[0]
    name = _rc(done, "CUSTOMER_NAME in the target equals")
    top = name["explanations"][0]
    assert top["change"] == "TRIM is not applied" and top["explains"] == top["of"] and top["confidence"] == "HIGH"
    assert name["traced_records"][0]["source_rows"]["customers"]  # traced back to the source row
    net = _rc(done, "NET_AMOUNT in the target equals")
    assert "DISCOUNT" in net["explanations"][0]["change"] and "left out" in net["explanations"][0]["change"]
    miss = _rc(done, "no expected record is missing")
    changes = " | ".join(e["change"] for e in miss["explanations"])
    assert all(e.get("exact") for e in miss["explanations"]) and ("INNER JOIN" in changes or "after the LEFT JOIN" in changes)
    assert miss["missing"] == 2 and {t["key"] for t in miss["traced_records"]} >= {"C109"}


def test_a_hand_edited_record_is_called_record_specific(client):
    rid, _ = prepare_run(client)
    d = wait_exec(client, client.post(f"/api/runs/{rid}/execute/actual", json={}).json()["id"])
    rc = _rc(d, "CUSTOMER_NAME in the target equals")
    assert not rc["explanations"] and rc["record_specific"]["of"] == 1 and rc["summary"].startswith("Record-specific")
    assert rc["traced_records"][0]["key"] == "C105"
    # sensitive source columns are masked in the traced rows
    assert "*" in rc["traced_records"][0]["source_rows"]["customers"][0]["EMAIL"]


def test_standalone_failures_are_explained_by_a_variation_of_the_source_column(client):
    rid = client.post("/api/runs", json={"mode": "STANDALONE", "name": "rc"}).json()["id"]
    src = (SAMPLES / "standalone" / "customers_source.csv").read_text()
    tgt_rows = src.splitlines()
    head = tgt_rows[0].split(",")
    i = head.index("LAST_NAME")
    body = []
    for line in tgt_rows[1:]:
        f = line.split(",")
        f[i] = f[i].upper()  # the pipeline upper-cases LAST_NAME
        body.append(",".join(f))
    tgt = "\n".join([tgt_rows[0], *body]) + "\n"
    client.post(f"/api/runs/{rid}/datasets/sources", files={"file": ("src.csv", src.encode())})
    client.post(f"/api/runs/{rid}/datasets/target", files={"file": ("tgt.csv", tgt.encode())})
    client.post(f"/api/runs/{rid}/profile")
    cfg = client.get(f"/api/runs/{rid}/standalone/config").json()["config"]
    client.put(f"/api/runs/{rid}/standalone/config", json=cfg)
    ex = wait_exec(client, client.post(f"/api/runs/{rid}/run-validation", json={}).json()[0]["id"])
    rc = _rc(ex, "LAST_NAME equals the source column")
    assert rc["explanations"][0]["change"] == "the target value is the source value in upper case", rc
