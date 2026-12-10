"""Integration: re-test after a fix (new target): fixed / still failing / new failures, and defects verified."""

import duckdb
from conftest import SAMPLES, wait_exec
from test_settings_testpack import _approve_and_run, _new_run


def _target(tmp_path, name, trim=True, discount=True):
    p = tmp_path / name
    n = "UPPER(TRIM(c.CUSTOMER_NAME))" if trim else "UPPER(c.CUSTOMER_NAME)"
    a = "t.AMOUNT - t.DISCOUNT" if discount else "t.AMOUNT"
    duckdb.connect().execute(f"""COPY (SELECT c.CUSTOMER_ID, {n} AS CUSTOMER_NAME, c.SEGMENT,
           COALESCE(ROUND(SUM({a}), 2), 0) AS NET_AMOUNT, COUNT(t.TXN_ID) AS TXN_COUNT
        FROM read_csv_auto('{SAMPLES / "customers.csv"}') c LEFT JOIN read_csv_auto('{SAMPLES / "transactions.csv"}') t
          ON c.CUSTOMER_ID = t.CUSTOMER_ID AND t.STATUS = 'COMPLETED'
        GROUP BY ALL ORDER BY 1) TO '{p}' (HEADER)""")
    return p


def test_retest_after_a_fix_reports_fixed_still_failing_and_new(client, tmp_path):
    rid, _ = _new_run(client, target=_target(tmp_path, "v1.csv", trim=False))
    first = _approve_and_run(client, rid)[0]
    trim_def = next(d for d in client.get(f"/api/runs/{rid}/defects").json() if "TRIM" in d["title"])
    # the developer fixes TRIM but breaks the discount; the new target is uploaded and only the failed tests re-run
    with open(_target(tmp_path, "v2.csv", trim=True, discount=False), "rb") as f:
        assert client.post(f"/api/runs/{rid}/datasets/target", files={"file": ("v2.csv", f)}).status_code == 200
    client.post(f"/api/runs/{rid}/profile")
    r = client.post(f"/api/runs/{rid}/retest")
    assert r.status_code == 200, r.text
    rt = r.json()
    failed_before = {x["test_case_id"] for x in first["results"] if x["status"] == "FAIL"}
    assert set(rt["failed"]) == failed_before and set(rt["selected"]) >= failed_before and rt["previous"] == first["id"]
    second = wait_exec(client, rt["executions"][0], 240)
    ran = {x["test_case_id"] for x in second["results"]}
    nc = {i["test_case"] for i in client.get(f"/api/runs/{rid}/data-coverage").json()["not_covered"]}
    assert ran <= set(rt["selected"]) and set(rt["selected"]) - ran <= nc  # selected minus the not-covered ones
    cmp = client.get(f"/api/runs/{rid}/executions/compare").json()
    assert (
        cmp["head"] == second["id"]
        and cmp["base"] == first["id"]
        and "customer_master_target:TARGET" in "".join(cmp["inputs_changed"])
        or cmp["inputs_changed"]
    )
    fixed = {x["test_case"] for x in cmp["fixed"]}
    assert set(trim_def["test_case_ids"]) <= fixed
    d = next(x for x in client.get(f"/api/runs/{rid}/defects").json() if x["id"] == trim_def["id"])
    assert d["status"] == "FIXED" and "Verified fixed" in d["history"][-1]["event"]
    # the next full run finds the new break (NET_AMOUNT: discount ignored) as a new failure and a new defect
    tcs = [t["id"] for t in client.get(f"/api/runs/{rid}/test-cases").json()["test_cases"]]
    client.put(f"/api/runs/{rid}/test-cases/selection", json={"only": tcs})
    third = wait_exec(client, client.post(f"/api/runs/{rid}/run-validation", json={"force": True}).json()[0]["id"], 240)
    cmp = client.get(f"/api/runs/{rid}/executions/compare").json()
    assert cmp["head"] == third["id"] and any("NET_AMOUNT" in x["title"] for x in cmp["new_failures"] + cmp["newly_run"])
    assert any("DISCOUNT" in x["title"] for x in client.get(f"/api/runs/{rid}/defects").json())


def test_retest_needs_a_failed_run(client):
    rid, _ = _new_run(client)
    assert client.post(f"/api/runs/{rid}/retest").status_code == 400
    assert client.get(f"/api/runs/{rid}/executions/compare").json() == {"head": None, "base": None}
