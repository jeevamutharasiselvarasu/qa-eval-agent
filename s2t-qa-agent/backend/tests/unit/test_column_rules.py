"""Unit tests: user-written column rules for standalone validation (SQL, visual steps, Python)."""

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.services import column_rules as cr

COLS = {
    "cust": {"ID": "VARCHAR", "NAME": "VARCHAR", "AMT": "DOUBLE", "SEG": "VARCHAR", "D": "VARCHAR"},
    "tx": {"ID": "VARCHAR", "DISC": "DOUBLE"},
}
ROW = "SELECT 'C1' AS ID, '  ann lee ' AS NAME, 1234.567 AS AMT, 'A' AS SEG, '05/01/2024' AS D"


def evaluate(sql):
    con = duckdb.connect()
    con.execute(f'CREATE VIEW "cust" AS {ROW}')
    con.execute("CREATE VIEW \"tx\" AS SELECT 'C1' AS ID, 34.567 AS DISC")
    return con.execute(f'SELECT {sql} FROM "cust", "tx"').fetchone()[0]


# ------------------------------------------------------------------ SQL
def test_sql_rule_is_qualified_and_reports_its_inputs():
    sql, used = cr.check_sql("upper(trim(name)) || '-' || cust.id", COLS)
    assert sorted(used) == ["cust.ID", "cust.NAME"] and evaluate(sql) == "ANN LEE-C1"
    sql, used = cr.check_sql("ROUND(AMT - tx.DISC, 0)", COLS)
    assert sorted(used) == ["cust.AMT", "tx.DISC"] and evaluate(sql) == 1200


@pytest.mark.parametrize(
    ("expr", "message"),
    [
        ("", "Enter the SQL"),
        ("SUM(AMT)", "Aggregates"),
        ("ROW_NUMBER() OVER ()", "Aggregates and window"),
        ("(SELECT 1)", "not a query"),
        ("ID", "several source files"),
        ("NOPE + 1", "not found"),
        ("other.NAME", "not one of the compared"),
        ("read_csv('/etc/passwd')", "not allowed"),
        ("1 + 1", "uses no source column"),
        ("UPPER(", "Not a valid SQL"),
    ],
)
def test_bad_sql_rules_are_refused(expr, message):
    with pytest.raises(cr.RuleError, match=message):
        cr.check_sql(expr, COLS)


def test_stacked_sources_resolve_to_the_base_alias():
    sql, used = cr.check_sql("UPPER(ID)", {"a": {"ID": "V"}, "b": {"ID": "V"}}, union_base="a")
    assert used == ["a.ID"] and '"a"."ID"' in sql


# ------------------------------------------------------------------ visual steps
@pytest.mark.parametrize(
    ("source", "steps", "result"),
    [
        ("cust.NAME", [{"op": "TRIM"}, {"op": "UPPER"}], "ANN LEE"),
        ("cust.NAME", [{"op": "TRIM"}, {"op": "SUBSTRING", "args": [1, 3]}, {"op": "SUFFIX", "args": ["!"]}], "ann!"),
        ("cust.NAME", [{"op": "TRIM"}, {"op": "REPLACE", "args": ["ann", "bob"]}, {"op": "PREFIX", "args": ["Mr "]}], "Mr bob lee"),
        ("cust.AMT", [{"op": "ROUND", "args": [1]}], 1234.6),
        ("cust.AMT", [{"op": "SUBTRACT_COLUMN", "args": ["tx.DISC"]}, {"op": "DIVIDE", "args": [100]}, {"op": "ROUND", "args": [0]}], 12),
        ("cust.SEG", [{"op": "MAP_VALUES", "args": ["A=Active, I=Inactive", "Unknown"]}], "Active"),
        ("cust.SEG", [{"op": "MAP_VALUES", "args": ["X=Other", ""]}], "A"),  # no match and no 'otherwise': keep the value
        ("cust.D", [{"op": "TO_DATE", "args": ["%d/%m/%Y"]}, {"op": "FORMAT_DATE", "args": ["%Y-%m-%d"]}], "2024-01-05"),
        ("cust.ID", [{"op": "CONCAT_COLUMN", "args": ["cust.SEG", "/"]}, {"op": "LOWER"}], "c1/a"),
        ("cust.ID", [{"op": "RIGHT", "args": [1]}, {"op": "PAD_LEFT", "args": [3, "0"]}], "001"),
        ("cust.AMT", [{"op": "CAST", "args": ["INTEGER"]}], 1235),
        ("cust.SEG", [{"op": "NULL_IF", "args": ["A"]}, {"op": "DEFAULT", "args": ["none"]}], "none"),
    ],
)
def test_visual_steps_compile_to_sql_that_computes_the_value(source, steps, result):
    sql, used = cr.compile_visual({"source": source, "steps": steps}, COLS)
    got = evaluate(sql)
    assert used[0] == source and (float(got) == pytest.approx(result) if isinstance(result, float) else got == result)


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ([{"op": "SHOUT"}], "unknown step"),
        ([{"op": "DIVIDE", "args": [0]}], "cannot divide by 0"),
        ([{"op": "ROUND", "args": ["two"]}], "must be a number"),
        ([{"op": "TO_DATE", "args": ["dd/mm"]}], "% codes"),
        ([{"op": "MAP_VALUES", "args": ["oops", ""]}], "value=result"),
        ([{"op": "CAST", "args": ["BLOB"]}], "choose one of"),
        ([{"op": "ADD_COLUMN", "args": ["cust.NOPE"]}], "not found"),
    ],
)
def test_bad_visual_steps_are_refused(steps, message):
    with pytest.raises(cr.RuleError, match=message):
        cr.compile_visual({"source": "cust.AMT", "steps": steps}, COLS)


# ------------------------------------------------------------------ Python
def test_python_rules_are_checked_by_the_sandbox_policy():
    cr.check_python("value.strip().upper() if value else None", "cust.NAME")
    cr.check_python("x = row['cust.AMT'] or 0\nreturn round(x / 1000, 1)", "cust.AMT")
    for bad, msg in [
        ("open('/etc/passwd').read()", "open"),
        ("value.__class__", "dunder"),
        ("import os\nreturn 1", "Import"),
        ("x = 1", "return"),
        ("", "Enter the Python"),
    ]:
        with pytest.raises(cr.RuleError, match=msg):
            cr.check_python(bad, "cust.NAME")


def test_python_rules_run_per_record_in_the_sandbox(tmp_path):
    stage = tmp_path / "s.parquet"
    pq.write_table(
        pa.Table.from_pylist(
            [
                {"K": "1", "qa_in_0": " ann ", "qa_in_1": 1500.0},
                {"K": "2", "qa_in_0": None, "qa_in_1": None},
            ]
        ),
        stage,
    )
    out = tmp_path / "o.parquet"
    inputs = {"qa_in_0": "cust.NAME", "qa_in_1": "cust.AMT"}
    rules = [
        {"target": "NAME_UP", "code": "value.strip().title() if value else 'n/a'", "input": "cust.NAME"},
        {"target": "AMT_K", "code": "return None if row['AMT'] is None else row['AMT'] / 1000", "input": "cust.AMT"},
    ]
    cr.run_python(stage, out, rules, inputs)
    t = pq.read_table(out).to_pylist()
    assert t == [{"K": "1", "NAME_UP": "Ann", "AMT_K": 1.5}, {"K": "2", "NAME_UP": "n/a", "AMT_K": None}]
    with pytest.raises(cr.RuleError, match="failed on record 2"):
        cr.run_python(stage, out, [{"target": "X", "code": "value.upper()", "input": "cust.NAME"}], inputs)
