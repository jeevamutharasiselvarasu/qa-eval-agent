"""Unit: the synthetic test-data helpers."""

from datetime import date

from app.services.synthetic import Col, _edges, _literals, _pass_value, _passes


def test_edge_values_per_column_kind():
    num = {d for _, d in _edges(Col("AMOUNT", "num", lo=1, hi=900))}
    assert {"null AMOUNT", "zero AMOUNT", "negative AMOUNT", "very large AMOUNT"} <= num
    text = dict((d, v) for v, d in _edges(Col("NAME", "str", kind="name")))
    assert text["blank NAME"] == "   " and text["NAME with an apostrophe"] == "O'Brien & Sons"
    assert [d for _, d in _edges(Col("ID", "str", kind="code"))] == ["null ID"]  # keys only get the null case
    dates = {v for v, _ in _edges(Col("D", "date", dlo=date(2026, 1, 1), dhi=date(2026, 1, 31)))}
    assert {"2024-02-29", "2025-12-31", "2026-02-01"} <= dates


def test_filter_pass_and_fail_values():
    f = {"column": "STATUS", "op": "=", "value": "COMPLETED"}
    p = Col("STATUS", "str", kind="category", categories=["COMPLETED", "CANCELLED"])
    assert _pass_value(f, p, True) == "COMPLETED" and _pass_value(f, p, False) == "CANCELLED"
    g = {"column": "QTY", "op": ">", "value": 0.0}
    q = Col("QTY", "num")
    assert _passes(g, _pass_value(g, q, True)) and not _passes(g, _pass_value(g, q, False))
    assert not _passes(g, None)


def test_literals_from_the_sql_become_boundary_values():
    prof = {"t": {"AMOUNT": Col("AMOUNT", "num"), "TIER": Col("TIER", "str", kind="category", categories=["A"])}}
    _literals("SELECT CASE WHEN AMOUNT >= 100 THEN 'H' END FROM t WHERE TIER IN ('A', 'GOLD')", prof)
    assert prof["t"]["AMOUNT"].literals == [99.0, 100.0, 101.0]
    assert "GOLD" in prof["t"]["TIER"].categories
