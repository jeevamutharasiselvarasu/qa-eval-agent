"""Unit tests: the engine checks added for standalone validation (shared by both modes), file facts and test wording."""

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.services import testcase_text
from app.services.datasets import DatasetError, parse_file
from app.services.standalone import check_condition, expected_sql
from app.services.validation import CheckError, ValidationContext, run_check


def _pq(tmp_path, name, rows):
    p = tmp_path / f"{name}.parquet"
    pq.write_table(pa.Table.from_pylist(rows), p)
    return p


@pytest.fixture
def ctx(tmp_path):
    def make(actual, expected=None, sources=None, files=None):
        return ValidationContext(
            _pq(tmp_path, "e", expected or actual),
            _pq(tmp_path, "a", actual),
            {k: _pq(tmp_path, "s_" + k, v) for k, v in (sources or {}).items()},
            files=files,
        )

    return make


# ------------------------------------------------------------------ file checks
FILE_OK = {
    "format": "csv",
    "readable": True,
    "rows": 3,
    "columns": 2,
    "size_bytes": 40,
    "delimiter": ",",
    "header": True,
    "header_detected": True,
    "duplicate_columns": [],
    "blank_columns": [],
    "inconsistent_rows": 0,
}


@pytest.mark.parametrize(
    ("aspect", "info", "status", "text"),
    [
        ("readable", FILE_OK, "PASS", "read as CSV"),
        ("not_empty", {**FILE_OK, "rows": 0}, "FAIL", "no records"),
        ("header", {**FILE_OK, "duplicate_columns": ["ID"]}, "FAIL", "duplicate column name(s): ID"),
        ("header", {**FILE_OK, "blank_columns": [3]}, "FAIL", "blank column name(s)"),
        ("header", {**FILE_OK, "header_detected": False}, "FAIL", "looks like data"),
        ("header", {**FILE_OK, "header": False}, "PASS", "no header row"),
        ("delimiter", {**FILE_OK, "inconsistent_rows": 2}, "FAIL", "2 row(s) have a different number of fields"),
        ("delimiter", {**FILE_OK, "delimiter": None, "format": "parquet"}, "PASS", "has no delimiter"),
    ],
)
def test_file_checks(ctx, aspect, info, status, text):
    r = run_check(ctx([{"A": 1}], files={"actual": info}), {"type": "FILE_CHECK", "table": "actual", "aspect": aspect})
    assert r.status == status and text in r.message, r.message


def test_expected_delimiter_and_missing_file_facts(ctx):
    c = ctx([{"A": 1}], files={"actual": FILE_OK})
    r = run_check(c, {"type": "FILE_CHECK", "table": "actual", "aspect": "delimiter", "expected_delimiter": ";"})
    assert r.status == "FAIL" and "expected ';'" in r.message
    with pytest.raises(CheckError, match="No file information"):
        run_check(ctx([{"A": 1}]), {"type": "FILE_CHECK", "table": "actual", "aspect": "readable"})


# ------------------------------------------------------------------ schema checks through column pairs
SRC = [{"CUSTOMER_ID": "C1", "NAME": "A", "AMT": 1.5, "EMAIL": "x"}]


def schema(ctx, actual, aspect, **extra):
    pairs = [{"target": "CUST_ID", "source": "c.CUSTOMER_ID"}, {"target": "NAME", "source": "c.NAME"}, {"target": "AMT", "source": "c.AMT"}]
    spec = {"type": "SCHEMA_CHECK", "aspect": aspect, "pairs": pairs, "sources": ["c"], "ignore_source": ["c.EMAIL"], **extra}
    return run_check(ctx(actual, sources={"c": SRC}), spec)


def test_schema_aspects_pass_when_names_differ_but_are_paired(ctx):
    ok = [{"CUST_ID": "C1", "NAME": "A", "AMT": 1.5}]
    for aspect in ("missing", "extra", "count", "names", "order", "types"):
        assert schema(ctx, ok, aspect).status == "PASS", aspect


def test_schema_aspects_find_missing_additional_renamed_reordered_and_retyped_columns(ctx):
    bad = [{"NAME": "A", "cust_id": "C1", "AMT": "1.5", "LOAD_TS": 1}]  # AMT as text, case changed, order changed, extra column
    assert schema(ctx, bad, "extra").status == "FAIL" and "LOAD_TS" in schema(ctx, bad, "extra").message
    assert schema(ctx, bad, "count").status == "FAIL"
    names = schema(ctx, bad, "names")
    assert names.status == "FAIL" and "found as cust_id" in names.message
    assert schema(ctx, bad, "order").status == "FAIL"
    types = schema(ctx, bad, "types")
    assert types.status == "FAIL" and types.evidence_rows[0]["column"] == "AMT"
    missing = schema(ctx, [{"CUST_ID": "C1", "NAME": "A"}], "missing")  # the configured AMT column is not in the target
    assert missing.status == "FAIL" and missing.metrics["missing"] == 1
    assert schema(ctx, bad, "types", expected_types={"AMT": "TEXT"}).status == "PASS"  # the configured type wins


def test_unused_source_columns_are_allowed(ctx):
    pairs = [{"target": "CUST_ID", "source": "c.CUSTOMER_ID"}]
    spec = {"type": "SCHEMA_CHECK", "pairs": pairs, "sources": ["c"]}
    for aspect in ("missing", "count", "extra"):
        assert run_check(ctx([{"CUST_ID": "C1"}], sources={"c": SRC}), {**spec, "aspect": aspect}).status == "PASS", aspect


# ------------------------------------------------------------------ comparisons, statistics, rules
def test_column_match_compare_modes(ctx):
    exp = [{"K": 1, "V": "10.50", "D": "2024-01-05"}]
    act = [{"K": 1, "V": 10.5, "D": "2024-01-05 00:00:00"}]
    base = {"type": "COLUMN_MATCH", "keys": ["K"]}
    assert run_check(ctx(act, exp), {**base, "column": "V", "compare": "TEXT"}).status == "FAIL"
    assert run_check(ctx(act, exp), {**base, "column": "V", "compare": "NUMBER"}).status == "PASS"
    assert run_check(ctx(act, exp), {**base, "column": "D", "compare": "DATE"}).status == "PASS"
    # non-numbers compared as numbers fall back to text, and different text is still a difference
    r = run_check(ctx([{"K": 1, "V": "abc"}], [{"K": 1, "V": "xyz"}]), {**base, "column": "V", "compare": "NUMBER"})
    assert r.status == "FAIL"
    # text that is not a date is not treated as equal just because both fail to parse
    r = run_check(ctx([{"K": 1, "V": "n/a"}], [{"K": 1, "V": "tbd"}]), {**base, "column": "V", "compare": "DATE"})
    assert r.status == "FAIL"


def test_statistics_compare_counts_and_numbers(ctx):
    exp = [{"A": 1.0}, {"A": 2.0}, {"A": None}]
    assert run_check(ctx(exp, exp), {"type": "AGGREGATE_MATCH", "column": "A", "numeric": True}).status == "PASS"
    r = run_check(ctx([{"A": 1.0}, {"A": 5.0}, {"A": None}], exp), {"type": "AGGREGATE_MATCH", "column": "A", "numeric": True})
    assert r.status == "FAIL" and {x["measure"] for x in r.evidence_rows} == {"sum", "maximum"}


@pytest.mark.parametrize(
    ("prop", "arg", "values", "violations"),
    [
        ("CASTABLE", "INTEGER", ["1", "2", "2.5", "x", None], 2),
        ("CASTABLE", "DECIMAL", ["1.5", "abc", ""], 1),
        ("CASTABLE", "DATE", ["2024-01-05", "05/01/2024x"], 1),
        ("REGEX", r"^[A-Z]{2}\d+$", ["AB1", "ab1", None], 1),
        ("RANGE", [0, 10], ["5", "-1", "11", "x"], 3),
        ("RANGE", [None, 10], ["-100", "11"], 1),
        ("DATE_FORMAT", "%Y-%m-%d", ["2024-01-05", "05/01/2024"], 1),
        ("NOT_BLANK", None, ["a", " ", None], 2),
    ],
)
def test_user_rule_properties(ctx, prop, arg, values, violations):
    r = run_check(
        ctx([{"V": v} for v in values]), {"type": "VALUE_PROPERTY", "table": "actual", "column": "V", "property": prop, "arg": arg}
    )
    assert r.metrics["violations"] == violations, r.message
    assert r.status == ("PASS" if violations == 0 else "FAIL")


def test_row_rule(ctx):
    rows = [{"A": 5, "S": "X"}, {"A": -1, "S": "Y"}, {"A": None, "S": "X"}]
    r = run_check(ctx(rows), {"type": "ROW_RULE", "table": "actual", "condition": "A >= 0 AND S = 'X'"})
    assert r.status == "FAIL" and r.metrics["violations"] == 2  # a null result counts as a violation


@pytest.mark.parametrize(
    ("cond", "message"),
    [
        ("A >= 0", None),
        ("UPPER(S) IN ('X', 'Y') AND LENGTH(S) < 5", None),
        ("NOPE > 1", "unknown column"),
        ("A > (SELECT 1)", "not a query"),
        ("read_csv('/etc/passwd') IS NOT NULL", "not allowed"),
        ("A >", "not a valid SQL condition"),
    ],
)
def test_user_conditions_are_validated_before_they_run(cond, message):
    err = check_condition(cond, {"A": "BIGINT", "S": "VARCHAR"}, "actual")
    assert (err is None) if message is None else (err and message in err), err


# ------------------------------------------------------------------ the expected data (no transformation)
def test_expected_sql_only_selects_and_renames(tmp_path):
    import duckdb

    con = duckdb.connect()
    con.execute("CREATE VIEW src_a AS SELECT * FROM (VALUES ('C1', 'Ann', 'X'), ('C2', 'Bob', 'Y')) t(ID, NAME, ST)")
    con.execute("CREATE VIEW src_b AS SELECT * FROM (VALUES ('C3', 'Cy', 'X')) t(ID, NAME, ST)")
    con.execute("CREATE VIEW src_l AS SELECT * FROM (VALUES ('C1', 5), ('C2', 7), ('C2', 8)) t(CID, SCORE)")
    single = {
        "sources": ["a"],
        "combine": "SINGLE",
        "keys": [{"target": "KEY", "source": "ID"}],
        "columns": [{"target": "FULL_NAME", "source": "a.NAME"}],
        "source_filter": "ST = 'X'",
    }
    assert con.execute(expected_sql(single)).fetchall() == [("C1", "Ann")]
    union = {**single, "sources": ["a", "b"], "combine": "UNION", "source_filter": ""}
    assert sorted(con.execute(expected_sql(union)).fetchall()) == [("C1", "Ann"), ("C2", "Bob"), ("C3", "Cy")]
    lookup = {
        **single,
        "sources": ["a", "l"],
        "combine": "LOOKUP",
        "source_filter": "",
        "lookup_keys": {"l": ["CID"]},
        "columns": [{"target": "FULL_NAME", "source": "a.NAME"}, {"target": "SCORE", "source": "l.SCORE"}],
    }
    rows = sorted(con.execute(expected_sql(lookup)).fetchall())
    assert rows == [("C1", "Ann", 5), ("C2", "Bob", None)]  # C2 has two lookup rows: not matched one-to-one
    sql = expected_sql(lookup).upper()
    assert all(w not in sql for w in ("SUM(", "CASE", "COALESCE", "GROUP BY KEY"))


# ------------------------------------------------------------------ files: delimiter, header, names
def test_parse_info_records_delimiter_header_and_duplicate_columns(tmp_path):
    f = tmp_path / "t.csv"
    f.write_text("ID;NAME;ID\n1;a;2\n3;b;4\n")
    p = parse_file(f, tmp_path / "o.parquet")
    assert p.info["delimiter"] == ";" and p.info["header"] is True and p.info["duplicate_columns"] == ["ID"]
    assert p.info["rows"] == 2 and p.info["format"] == "csv" and p.info["inconsistent_rows"] == 0


def test_file_without_header_and_given_column_names(tmp_path):
    f = tmp_path / "t.csv"
    f.write_text("1|a\n2|b\n")
    p = parse_file(f, tmp_path / "o.parquet", {"header": "no", "column_names": "ID, NAME"})
    assert [c["name"] for c in p.columns] == ["ID", "NAME"] and p.row_count == 2 and p.info["header"] is False
    with pytest.raises(DatasetError, match="duplicates"):
        parse_file(f, tmp_path / "o2.parquet", {"header": "no", "column_names": "ID, id"})


@pytest.mark.parametrize(("name", "content", "code"), [("e.csv", b"", "EMPTY_FILE"), ("x.pdf", b"%PDF", "UNSUPPORTED_FORMAT")])
def test_empty_and_unsupported_files(tmp_path, name, content, code):
    f = tmp_path / name
    f.write_bytes(content)
    with pytest.raises(DatasetError) as e:
        parse_file(f, tmp_path / "o.parquet")
    assert e.value.code == code


# ------------------------------------------------------------------ wording
@pytest.mark.parametrize(
    ("spec", "text"),
    [
        ({"type": "COLUMN_MATCH", "column": "AMT", "keys": ["ID"], "tolerance": 0.01, "compare": "NUMBER"}, "0 records matched on ID"),
        ({"type": "RECON_MISSING", "keys": ["ID"]}, "0 expected records"),
        ({"type": "KEY_UNIQUE", "table": "actual", "columns": ["ID"]}, "0 values of ID occur more than once"),
        ({"type": "SCHEMA_CHECK", "aspect": "order"}, "0 target columns are in a different position"),
        ({"type": "FILE_CHECK", "aspect": "header", "table": "actual"}, "The target file has a header row"),
        ({"type": "ROW_RULE", "condition": "A > 0"}, "fail the condition: A > 0"),
    ],
)
def test_every_check_gets_a_measurable_acceptance_criterion(spec, text):
    a = testcase_text.acceptance(spec)
    assert text in a and not a[0].islower() and a.endswith(".")


def test_steps_name_the_mode():
    v = {"type": "COLUMN_MATCH", "column": "A", "keys": ["K"], "scope": {"desc": "a null X", "sql": "", "restrict": {}}}
    assert "column rules (SQL, Python or visual)" in testcase_text.steps(v, "STANDALONE")[0]
    assert "approved SQL" in testcase_text.steps(v, "JIRA")[0]
    assert any("a null X" in s for s in testcase_text.steps(v, "JIRA"))
