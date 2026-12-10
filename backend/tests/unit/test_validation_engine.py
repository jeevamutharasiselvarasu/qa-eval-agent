"""Deterministic validation engine checks on small hand-built tables."""

import datetime as dt

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.services.validation import CheckError, ValidationContext, evaluate_guards, run_check


def write(tmp_path, name, rows, schema=None):
    p = tmp_path / f"{name}.parquet"
    t = pa.Table.from_pylist(rows, schema=schema) if rows else schema.empty_table()
    pq.write_table(t, p)
    return p


@pytest.fixture
def mk(tmp_path):
    def _mk(expected, actual, sources=None, schema=None):
        e = write(tmp_path, "e", expected, schema)
        a = write(tmp_path, "a", actual, schema)
        srcs = {k: write(tmp_path, "s_" + k, v) for k, v in (sources or {}).items()}
        return ValidationContext(e, a, srcs)

    return _mk


E = [{"ID": "1", "AMT": 10.0, "NAME": "A"}, {"ID": "2", "AMT": 20.0, "NAME": "B"}, {"ID": "3", "AMT": None, "NAME": "C"}]


def test_schema_mismatch(mk):
    ctx = mk(E, [{"ID": "1", "AMT": "x", "EXTRA": 1}])
    r = run_check(ctx, {"type": "SCHEMA_MATCH"})
    assert (
        r.status == "FAIL"
        and r.metrics["missing"] == ["NAME"]
        and r.metrics["unexpected"] == ["EXTRA"]
        and r.metrics["type_mismatches"] == 1
    )


def test_count_mismatch_and_match(mk):
    assert run_check(mk(E, E[:2]), {"type": "ROW_COUNT"}).status == "FAIL"
    assert run_check(mk(E, E), {"type": "ROW_COUNT"}).status == "PASS"


def test_duplicate_and_null_keys(mk):
    ctx = mk(E, E + [{"ID": "1", "AMT": 1.0, "NAME": "Z"}, {"ID": None, "AMT": 1.0, "NAME": "Q"}])
    u = run_check(ctx, {"type": "KEY_UNIQUE", "columns": ["ID"]})
    assert u.status == "FAIL" and u.metrics["duplicate_keys"] == 1
    n = run_check(ctx, {"type": "NOT_NULL", "columns": ["id"]})  # case-insensitive column resolution
    assert n.status == "FAIL" and n.metrics["null_counts"]["ID"] == 1


def test_missing_and_extra_records(mk):
    ctx = mk(E, [E[0], E[1], {"ID": "9", "AMT": 1.0, "NAME": "N"}])
    m = run_check(ctx, {"type": "RECON_MISSING", "keys": ["ID"]})
    x = run_check(ctx, {"type": "RECON_EXTRA", "keys": ["ID"]})
    assert m.status == x.status == "FAIL"
    assert m.evidence_rows[0]["ID"] == "3" and x.evidence_rows[0]["ID"] == "9"


def test_column_mismatch_decimal_tolerance_and_null_safety(mk):
    act = [{"ID": "1", "AMT": 10.004, "NAME": "A"}, {"ID": "2", "AMT": 20.2, "NAME": "B"}, {"ID": "3", "AMT": None, "NAME": "C"}]
    r = run_check(mk(E, act), {"type": "COLUMN_MATCH", "column": "AMT", "keys": ["ID"], "tolerance": 0.005})
    assert r.status == "FAIL" and r.metrics["mismatches"] == 1 and r.evidence_rows[0]["ID"] == "2"
    assert abs(r.evidence_rows[0]["difference"] - 0.2) < 1e-9
    act2 = [dict(a) for a in act]
    act2[2]["AMT"] = 0.0  # NULL vs 0 is a mismatch (null-safe) even though 20.0 vs 20.2 is within tolerance
    r2 = run_check(mk(E, act2), {"type": "COLUMN_MATCH", "column": "AMT", "keys": ["ID"], "tolerance": 0.5})
    assert r2.metrics["mismatches"] == 1 and r2.evidence_rows[0]["ID"] == "3"


def test_case_and_whitespace_options(mk):
    act = [{"ID": "1", "AMT": 10.0, "NAME": " a "}, {"ID": "2", "AMT": 20.0, "NAME": "B"}, {"ID": "3", "AMT": None, "NAME": "C"}]
    strict = run_check(mk(E, act), {"type": "COLUMN_MATCH", "column": "NAME", "keys": ["ID"]})
    loose = run_check(mk(E, act), {"type": "COLUMN_MATCH", "column": "NAME", "keys": ["ID"], "trim": True, "case_insensitive": True})
    assert strict.status == "FAIL" and loose.status == "PASS"


def test_composite_keys_and_duplicate_exclusion(mk):
    e = [{"K1": "a", "K2": 1, "V": 1}, {"K1": "a", "K2": 2, "V": 2}]
    a = [{"K1": "a", "K2": 1, "V": 1}, {"K1": "a", "K2": 2, "V": 3}, {"K1": "a", "K2": 2, "V": 2}]
    r = run_check(mk(e, a), {"type": "COLUMN_MATCH", "column": "V", "keys": ["K1", "K2"]})
    assert r.metrics["compared"] == 1 and r.status == "PASS"  # duplicated actual key excluded, flagged by KEY_UNIQUE instead
    assert run_check(mk(e, a), {"type": "KEY_UNIQUE", "columns": ["K1", "K2"]}).status == "FAIL"


def test_date_precision(mk):
    s = pa.schema([("ID", pa.string()), ("TS", pa.timestamp("us"))])
    e = [{"ID": "1", "TS": dt.datetime(2026, 1, 1, 10, 0, 0)}]
    a = [{"ID": "1", "TS": dt.datetime(2026, 1, 1, 10, 0, 0, 500)}]
    assert run_check(mk(e, a, schema=s), {"type": "COLUMN_MATCH", "column": "TS", "keys": ["ID"]}).status == "FAIL"


def test_empty_source_and_target(mk):
    s = pa.schema([("ID", pa.string()), ("AMT", pa.float64())])
    ctx = mk([], [], schema=s)
    assert run_check(ctx, {"type": "ROW_COUNT"}).status == "PASS"
    assert run_check(ctx, {"type": "RECON_MISSING", "keys": ["ID"]}).status == "PASS"
    assert run_check(ctx, {"type": "COLUMN_MATCH", "column": "AMT", "keys": ["ID"]}).status == "PASS"


def test_no_key_is_technical_error_not_failure(mk):
    with pytest.raises(CheckError):
        run_check(mk(E, E), {"type": "RECON_MISSING", "keys": []})
    with pytest.raises(CheckError):
        run_check(mk(E, E), {"type": "BOGUS"})


def test_join_coverage_defaults_and_filter_boundary(mk):
    base = [{"CID": "c1"}, {"CID": "c2"}, {"CID": "c3"}]
    right = [{"CID": "c1", "ST": "OK"}, {"CID": "c2", "ST": "NO"}]
    tgt = [{"CID": "c1", "N": 1}, {"CID": "c2", "N": 5}]
    ctx = mk(tgt, tgt, {"base": base, "right": right})
    cov = run_check(ctx, {"type": "KEY_COVERAGE", "base": "base", "base_key": "CID", "key": "CID"})
    assert cov.status == "FAIL" and cov.evidence_rows == [{"CID": "c3"}]
    d = run_check(
        ctx,
        {
            "type": "UNMATCHED_DEFAULTS",
            "base": "base",
            "right": "right",
            "join_keys": ["CID"],
            "right_filter": {"column": "ST", "op": "=", "value": "OK"},
            "key": "CID",
            "defaults": {"N": 0},
        },
    )
    assert d.status == "FAIL" and d.metrics["unmatched_keys"] == 2 and d.metrics["violations"] == 1  # c2 filtered out but N=5


def test_aggregation_doubled_by_a_fan_out_join_is_a_column_mismatch(mk):
    e = [{"ID": "1", "TOTAL": 30.0}, {"ID": "2", "TOTAL": 5.0}]
    a = [{"ID": "1", "TOTAL": 60.0}, {"ID": "2", "TOTAL": 5.0}]  # doubled by a fan-out join
    r = run_check(mk(e, a), {"type": "COLUMN_MATCH", "column": "TOTAL", "keys": ["ID"]})
    assert r.status == "FAIL" and r.metrics["mismatches"] == 1


def test_runtime_guards(mk):
    ctx = mk([{"ID": "1", "N": -5.0}], [{"ID": "1", "N": -5.0}], {"tx": [{"ID": "1", "D": None}]})
    assert evaluate_guards(ctx, [{"gap_id": "G1", "when": "NULLS_IN_SOURCE", "columns": ["tx.D"]}], {"G1"})
    assert evaluate_guards(ctx, [{"gap_id": "G2", "when": "NEGATIVE_IN_EXPECTED", "column": "N"}], {"G2"})
    assert evaluate_guards(ctx, [{"gap_id": "G2", "when": "NEGATIVE_IN_EXPECTED", "column": "N"}], set()) is None


# ------------------------------------------------------------------ verification checks against the expected target
def test_schema_expected_aspects(mk):
    good = mk(E, E)
    for aspect in ("count", "missing", "extra", "names", "order", "types"):
        assert run_check(good, {"type": "SCHEMA_EXPECTED", "aspect": aspect}).status == "PASS", aspect
    bad = mk(E, [{"name": "A", "ID": "1", "AMT": "x", "EXTRA": 1}])
    r = {a: run_check(bad, {"type": "SCHEMA_EXPECTED", "aspect": a}) for a in ("count", "missing", "extra", "names", "order", "types")}
    assert r["count"].status == "FAIL" and r["count"].metrics == {"expected_columns": 3, "target_columns": 4}
    assert r["missing"].status == "PASS"  # NAME is there in another case
    assert r["extra"].status == "FAIL" and r["extra"].metrics["unexpected"] == 1
    assert r["names"].status == "FAIL" and r["names"].evidence_rows[0]["found"] == "name"
    assert r["order"].status == "FAIL" and r["order"].metrics["out_of_order"] >= 1
    assert r["types"].status == "FAIL" and r["types"].evidence_rows[0]["column"] == "AMT"
    gone = mk(E, [{"ID": "1", "AMT": 1.0}])
    assert run_check(gone, {"type": "SCHEMA_EXPECTED", "aspect": "missing"}).metrics["missing"] == 1
    assert run_check(gone, {"type": "SCHEMA_EXPECTED", "aspect": "count"}).status == "FAIL"


def test_column_type_finds_values_of_the_wrong_type(mk):
    ctx = mk(
        [{"ID": 1, "AMT": 1.5, "D": dt.date(2024, 1, 1)}],
        [{"ID": "1", "AMT": "abc", "D": "2024-02-30"}, {"ID": "2.5", "AMT": "3", "D": ""}],
    )
    ids, amt, d = (run_check(ctx, {"type": "COLUMN_TYPE", "column": c}) for c in ("ID", "AMT", "D"))
    assert ids.status == "FAIL" and ids.metrics["violations"] == 1 and "whole numbers" in ids.message  # 2.5
    assert amt.status == "FAIL" and amt.metrics["violations"] == 1  # abc
    assert d.status == "FAIL" and d.metrics["violations"] == 1  # 30 February; a blank is a null, not a type error
    assert run_check(mk(E, E), {"type": "COLUMN_TYPE", "column": "NAME"}).status == "PASS"
    with pytest.raises(CheckError):
        run_check(mk(E, E), {"type": "COLUMN_TYPE", "column": "NOPE"})


def test_null_count_compares_with_the_expected_nulls(mk):
    assert run_check(mk(E, E), {"type": "NULL_COUNT", "column": "AMT"}).status == "PASS"  # 1 expected, 1 found
    r = run_check(mk(E, [{**x, "AMT": 1.0} for x in E]), {"type": "NULL_COUNT", "column": "AMT"})
    assert r.status == "FAIL" and r.metrics == {"expected_nulls": 1, "actual_nulls": 0, "difference": -1}
    r = run_check(mk(E, [{**E[0], "NAME": " "}] + E[1:]), {"type": "NULL_COUNT", "column": "NAME"})
    assert r.status == "FAIL" and r.metrics["actual_nulls"] == 1 and "none are expected" in r.message and r.evidence_rows


def test_scope_with_a_composite_key(mk):
    from app.services.validation import key_expr

    e = [{"A": "1", "B": "x", "V": 1}, {"A": "1", "B": "y", "V": 2}, {"A": "2", "B": None, "V": 3}]
    a = [{"A": "1", "B": "x", "V": 1}, {"A": "1", "B": "y", "V": 9}, {"A": "2", "B": None, "V": 4}]
    ctx = mk(e, a, sources={"s": [{"A": "1", "B": "y", "Z": 0}, {"A": "2", "B": None, "Z": 0}, {"A": "1", "B": "x", "Z": 5}]})
    scope = {
        "sql": f"SELECT {key_expr(['A', 'B'], 'x')} FROM src_s x WHERE x.Z = 0",
        "desc": "Z zero",
        "restrict": {"actual": ["A", "B"], "expected": ["A", "B"]},
    }
    r = run_check(ctx, {"type": "COLUMN_MATCH", "column": "V", "keys": ["A", "B"], "scope": scope})
    assert (
        r.status == "FAIL" and r.metrics["scope_records"] == 2 and r.metrics["mismatches"] == 2
    )  # (1,y) and (2,null); (1,x) is out of scope
