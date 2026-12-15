"""Integration: a 20-column Excel mapping sheet attached in Jira: every row with a rule becomes a column rule (constants,
the load date, decodes, if / else, concatenation, ages ...), the business key is read from 'Business key: X', and the
generated SQL runs on the uploaded source."""

import base64
import io
import json

import duckdb
from conftest import complete_requirements
from openpyxl import Workbook
from sqlalchemy import text

from app.db import get_engine
from app.services import jira as jira_mod
from app.services import runs as runs_mod

RULES = [
    ("CUSTOMER_ID", "CUSTOMER_ID", "Direct"),
    ("FIRST_NAME", "FIRST_NAME", "Trim and convert to upper case"),
    ("LAST_NAME", "LAST_NAME", "Trim"),
    ("FULL_NAME", "FIRST_NAME, LAST_NAME", "Concatenate first name and last name with a space"),
    ("EMAIL", "EMAIL", "Lower case"),
    ("PHONE", "PHONE", "Remove spaces"),
    ("CITY", "CITY", "Direct"),
    ("STATE", "STATE", "Upper case"),
    ("COUNTRY", "", "Hardcode 'IN'"),
    ("SEGMENT", "SEGMENT", "Direct"),
    ("CREDIT_LIMIT", "CREDIT_LIMIT", "Default 0 if null"),
    ("BALANCE", "BALANCE", "Round to 2 decimal places"),
    ("STATUS_CD", "STATUS", "Map A to ACTIVE, I to INACTIVE"),
    ("JOIN_DATE", "JOIN_DT", "Convert to date"),
    ("LOAD_DT", "", "Current date"),
    ("IS_VIP", "CREDIT_LIMIT", "Y if CREDIT_LIMIT > 50000 else N"),
    ("AGE", "DOB", "Years between DOB and today"),
    ("ZIP", "ZIP", "Direct"),
    ("SOURCE_SYS", "", "Hardcode 'CRM'"),
    ("UPDATED_BY", "", "System user"),
]
SRC = (
    "CUSTOMER_ID,FIRST_NAME,LAST_NAME,EMAIL,PHONE,CITY,STATE,SEGMENT,CREDIT_LIMIT,BALANCE,STATUS,JOIN_DT,DOB,ZIP\n"
    "C1, asha ,Rao ,A@X.COM,98 765,Pune,mh,R,60000,1.234,A,2024-01-01,1990-01-01,411001\n"
    "C2,ravi,Kumar,r@x.com,99 1,Delhi,dl,C,,2.5,I,2024-02-01,1985-05-05,110001\n"
)
TGT = ",".join(r[0] for r in RULES) + "\n" + ",".join(["C1"] + ["x"] * 19) + "\n"


def _xlsx() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "S2T Mapping"
    ws.append(["Source Table", "Source Column", "Target Table", "Target Column", "Transformation Logic"])
    for t, s, r in RULES:
        ws.append(["stg.customer", s, "dw.CUSTOMER_DIM", t, r])
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def test_every_rule_of_a_20_column_mapping_sheet_is_used(client, tmp_path, monkeypatch):
    fx = {
        "id": "1",
        "summary": "Load CUSTOMER_DIM",
        "issue_type": "Story",
        "status": "To Do",
        "labels": [],
        "components": [],
        "project": {},
        "custom_fields": {},
        "comments": [],
        "links": [],
        "description": "Load dw.CUSTOMER_DIM from stg.customer as per the attached mapping. Business key: CUSTOMER_ID.",
        "attachments": [{"id": "1", "filename": "mapping.xlsx", "mime": "x", "content_b64": base64.b64encode(_xlsx()).decode()}],
    }
    (tmp_path / "CUST-20.json").write_text(json.dumps(fx))
    monkeypatch.setattr(runs_mod, "get_connector", lambda: jira_mod.MockJiraConnector(tmp_path))
    rid = client.post("/api/runs", json={"jira_key": "CUST-20"}).json()["id"]
    assert client.post(f"/api/runs/{rid}/jira/retrieve").status_code == 200
    assert client.post(f"/api/runs/{rid}/datasets/sources", files={"file": ("customer.csv", SRC.encode())}).status_code == 200
    assert client.post(f"/api/runs/{rid}/datasets/target", files={"file": ("customer_dim.csv", TGT.encode())}).status_code == 200
    assert client.post(f"/api/runs/{rid}/profile").status_code == 200
    assert client.post(f"/api/runs/{rid}/mappings/generate").status_code == 200

    att = client.get(f"/api/runs/{rid}/attachments").json()["attachments"][0]
    assert att["rules"] == 19 and att["questions"] == 1  # only "System user" is not understood
    sheet = att["sheets"][0]
    assert len(sheet["grid"]) == 21  # every row is sent, not a preview
    st = {int(k): v for k, v in sheet["row_status"].items()}
    assert sum(v == "RULE" for v in st.values()) == 19 and st[21] == "QUESTION"  # sheet row 21: UPDATED_BY
    spec = client.get(f"/api/runs/{rid}/target-spec").json()
    cols = {c["target"]: c for c in spec["columns"]}
    assert len(cols) == 20 and spec["table"]["key"] == ["CUSTOMER_ID"]
    assert [c for c, v in cols.items() if v["state"] != "CLEAR"] == ["UPDATED_BY"]
    assert cols["COUNTRY"]["rule"] == "'IN'" and cols["LOAD_DT"]["rule"] == "CURRENT_DATE"

    q = next(x for x in spec["questions"] if "UPDATED_BY" in x["description"])
    r = client.put(
        f"/api/runs/{rid}/target-spec/columns/UPDATED_BY", json={"expression": "'sys'", "resolve": {q["id"]: {"status": "CLARIFIED"}}}
    )
    assert r.status_code == 200, r.text
    assert complete_requirements(client, rid)["ready"]
    code = client.get(f"/api/runs/{rid}/transformations").json()["current"]["code"]
    con = duckdb.connect()
    with get_engine().connect() as c:
        path = c.execute(text("SELECT parquet_path FROM qa_datasets WHERE run_id = :r AND role = 'SOURCE'"), {"r": rid}).scalar()
    con.execute(f"CREATE VIEW customer AS SELECT * FROM read_parquet('{path}')")
    rows = {r[0]: r for r in con.execute(code).fetchall()}
    names = [d[0] for d in con.description]
    c1, c2 = dict(zip(names, rows["C1"], strict=True)), dict(zip(names, rows["C2"], strict=True))
    assert c1["FULL_NAME"] == " asha  Rao " and c1["PHONE"] == "98765" and c1["COUNTRY"] == "IN"
    assert c1["STATUS_CD"] == "ACTIVE" and c2["STATUS_CD"] == "INACTIVE"
    assert c1["IS_VIP"] == "Y" and c2["IS_VIP"] == "N" and c2["CREDIT_LIMIT"] == 0
    assert c1["SOURCE_SYS"] == "CRM" and c1["AGE"] >= 30
