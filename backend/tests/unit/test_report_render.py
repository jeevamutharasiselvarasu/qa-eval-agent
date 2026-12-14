"""Unit tests: the client-facing report (HTML and Excel) built from collected report data."""

import copy

import pytest
from openpyxl import load_workbook

from app.services.report_render import ac_rows, config_rows, html_context, render_html, render_xlsx, sections, verdict

DATA = {
    "summary": {
        "qa_run_id": "RUN-1",
        "run_name": "Customer master",
        "validation_mode": "JIRA",
        "execution_date": "2026-12-01T10:00:00+00:00",
        "duration_seconds": 3.2,
        "pass_percentage": 50.0,
        "jira_ticket": "DATA-1",
        "jira_source": "MOCK",
        "generated_for_executions": ["EXE-1"],
        "executions": [{"execution_id": "EXE-1", "track": "ACTUAL", "status": "COMPLETED"}],
        "source_datasets": [{"alias": "customers", "rows": 3}],
        "target_dataset": [{"file": "target.csv", "rows": 3}],
        "selection": {"selected": 3, "in_pack": 4, "not_selected": ["TC-GEN-02"]},
        "counts": {"total": 3, "PASS": 1, "FAIL": 1, "BLOCKED": 0, "ERROR": 0, "SKIPPED": 1, "NOT_EXECUTED": 0},
        "overall": "FAIL",
        "open_gaps": [],
    },
    "traceability": [
        {
            "acceptance_criterion": "AC1",
            "criterion_text": "NAME is upper-case",
            "coverage": "FAIL",
            "test_case_ids": ["TC-AC1-01", "TC-AC1-02", "TC-GEN-01"],
        }
    ],
    "test_results": [
        {
            "test_case_id": "TC-AC1-01",
            "title": "NAME follows UPPER(NAME)",
            "status": "FAIL",
            "expected": "3 matching values",
            "actual": "1 mismatch",
            "message": "1 of 3 records differ",
            "acceptance_criteria": "AC1",
            "basis": "ACCEPTANCE_CRITERIA",
            "test_type": "POSITIVE",
            "scope": "",
        },
        {
            "test_case_id": "TC-AC1-02",
            "title": "NAME when NAME is null",
            "status": "SKIPPED",
            "expected": "",
            "actual": "",
            "message": "Not applicable",
            "acceptance_criteria": "AC1",
            "basis": "ACCEPTANCE_CRITERIA",
            "test_type": "NEGATIVE",
            "scope": "a null customers.NAME",
        },
        {
            "test_case_id": "TC-GEN-01",
            "title": "Schema matches",
            "status": "PASS",
            "expected": "",
            "actual": "",
            "message": "ok",
            "acceptance_criteria": "",
            "basis": "GENERAL",
            "test_type": "GENERAL",
            "scope": "",
        },
    ],
    "reconciliation": {"missing_records": 0, "extra_records": 1},
    "column_comparison": {
        "status": "OK",
        "keys": ["CUSTOMER_ID"],
        "columns": [{"column": "NAME", "compared": 3, "differences": 1}, {"column": "AMT", "compared": 3, "differences": 0}],
        "total_differences": 1,
        "truncated": False,
        "duplicate_keys_excluded": 0,
    },
    "column_differences": [{"business_key": "C1", "column": "NAME", "expected": "ANITA", "actual": "Anita", "difference": None}],
    "failure_analysis": [
        {
            "test_case_id": "TC-AC1-01",
            "category": "VALUE_MISMATCH",
            "suspected_layer": "TARGET_DATA",
            "confirmed_facts": ["1 value differs"],
            "likely_explanations": [],
            "recommended_checks": ["Check UPPER"],
            "provider": "mock",
        }
    ],
    "mappings": [
        {
            "target_column": "NAME",
            "source_columns": "customers.NAME",
            "rule": "UPPER(customers.NAME)",
            "type": "DERIVED",
            "provenance": "JIRA_EXPLICIT",
        },
        {"target_column": None, "rule": "LEFT JOIN"},
    ],
    "transformation": {
        "version": 2,
        "mode": "SQL",
        "origin": "AI_GENERATED",
        "approval": "APPROVED",
        "content_hash": "sha256:abc",
        "code": "SELECT UPPER(NAME) AS NAME FROM customers",
    },
    "audit": {
        "approvals": [{"artifact_type": "TRANSFORMATION", "version": "v2", "decision": "APPROVED", "reviewer": "dev", "at": "now"}],
        "events": [{"at": "now", "actor": "dev", "action": "RUN_CREATED", "entity": "QA_RUN:RUN-1"}],
    },
}


@pytest.mark.parametrize(
    ("overall", "title"),
    [
        ("PASS", "Passed"),
        ("FAIL", "Failed"),
        ("PASS_WITH_BLOCKED", "Passed with open items"),
        ("ERROR", "Incomplete"),
        ("NO_EXECUTION", "Not run"),
    ],
)
def test_verdict_titles(overall, title):
    d = copy.deepcopy(DATA)
    d["summary"]["overall"] = overall
    assert verdict(d)[0] == title


def test_acceptance_criterion_counts_use_the_same_tests_as_its_verdict():
    (row,) = ac_rows(DATA)
    assert row["tests"] == 3 and row["FAIL"] == 1 and row["PASS"] == 1 and row["SKIPPED"] == 1 and row["coverage"] == "FAIL"


def test_html_context_numbers():
    c = html_context(DATA)
    assert c["pass_rate"] == "50%"  # skipped tests are not part of the pass rate
    assert [k["value"] for k in c["kpis"]] == [3, 1, 1, 0, 0, 1]
    assert sum(float(seg["w"]) for seg in c["bar"]) == pytest.approx(100, abs=0.01)  # widths are rounded to 3 decimals
    assert [r["scope"] for r in c["results"]] == ["Whole target", "Only records with a null customers.NAME", "Whole target"]
    assert [m["target_column"] for m in c["column_rules"]] == ["NAME"]


def test_html_report_contains_the_story_and_escapes_untrusted_text():
    d = copy.deepcopy(DATA)
    d["summary"]["run_name"] = "<script>alert(1)</script>"
    d["test_results"][0]["message"] = "<img src=x onerror=alert(1)>"
    out = render_html(d)
    assert "<script>alert(1)</script>" not in out and "&lt;script&gt;" in out
    assert "<img src=x" not in out
    for text in (
        "QA validation report",
        "Failed",
        "TC-AC1-01",
        "Not in data",
        "Print / save as PDF",
        "SELECT UPPER(NAME)",
        "3 of 4 test cases",
    ):
        assert text in out, text
    assert out.count("<h2 id=") == 9  # sections A-G plus the Jira appendix (transformation, approvals)
    for title in (
        "Execution summary",
        "File validation",
        "Schema comparison",
        "Test case results",
        "Data comparison",
        "Failure analysis",
        "Final QA conclusion",
    ):
        assert title in out, title


def test_html_report_without_failures_or_transformation():
    d = copy.deepcopy(DATA)
    d["test_results"] = [r for r in d["test_results"] if r["status"] != "FAIL"]
    d["failure_analysis"], d["transformation"], d["column_differences"] = [], None, []
    out = render_html(d)
    assert "No failures to analyse." in out and "No column differences." in out


def test_excel_workbook_has_a_summary_and_formatted_tables(tmp_path):
    path = tmp_path / "r.xlsx"
    render_xlsx(DATA, path)
    wb = load_workbook(path)
    assert wb.sheetnames == [
        "Summary",
        "File validation",
        "Schema comparison",
        "Test results",
        "Data comparison",
        "Column differences",
        "Columns compared",
        "Failure analysis",
        "Acceptance criteria",
        "Column rules",
        "Approvals",
        "Audit events",
    ]
    s = wb["Summary"]
    assert s["A1"].value == "QA validation report" and s["B4"].value == "Failed"
    assert s["B7"].value == "Jira-driven validation"
    tr = wb["Test results"]
    assert [c.value for c in tr[1]][:5] == ["Test case ID", "Test case", "Scenario", "Verification / Validation", "Category"]
    assert tr["F2"].value == "Positive" and tr["H3"].value == "Only records with a null customers.NAME"
    assert tr.freeze_panes == "A2" and tr.tables and tr.page_setup.orientation == "landscape"
    status_col = [c.value for c in tr[1]].index("Status") + 1
    assert tr.cell(row=2, column=status_col).fill.fgColor.rgb.endswith("FDECEA")  # failed result highlighted


def test_excel_empty_sheet_says_so(tmp_path):
    d = copy.deepcopy(DATA)
    d["column_differences"] = []
    path = tmp_path / "r.xlsx"
    render_xlsx(d, path)
    assert load_workbook(path)["Column differences"]["A1"].value == "No rows."


def test_column_differences_come_from_the_table_comparison_not_the_tests(tmp_path):
    out = render_html(DATA)
    assert "compared with the target file on 3 record(s) matched by CUSTOMER_ID, across 2 column(s)" in out
    assert "1 difference found" in out
    path = tmp_path / "r.xlsx"
    render_xlsx(DATA, path)
    wb = load_workbook(path)
    assert [c.value for c in wb["Column differences"][1]][:2] == ["Business key", "Column"]
    assert [[c.value for c in r] for r in wb["Columns compared"].iter_rows(min_row=2)] == [["NAME", 3, 1, "FAIL"], ["AMT", 3, 0, "PASS"]]


def test_comparison_not_run_is_explained():
    d = copy.deepcopy(DATA)
    d["column_comparison"] = {"status": "ERROR", "message": "No business key, so records cannot be matched"}
    d["column_differences"] = []
    out = render_html(d)
    assert "No business key, so records cannot be matched" in out and "Column-level mismatches</h3>" not in out


STANDALONE = {
    **copy.deepcopy(DATA),
    "traceability": [],
    "mappings": [],
    "transformation": None,
    "configuration": {
        "sources": ["customers"],
        "combine": "SINGLE",
        "keys": [{"target": "CUST_ID", "source": "CUSTOMER_ID"}],
        "columns": [{"target": "NAME", "source": "customers.NAME", "compare": "TEXT", "tolerance": 0, "trim": True}],
        "ignore_target": ["LOAD_TS"],
        "checks": {"record_count": True, "statistics": False},
        "rules": [{"id": "R1", "kind": "REGEX", "column": "EMAIL", "value": "^.+@.+$", "description": "e-mail"}],
    },
    "file_validation": [
        {
            "role": "Target",
            "file": "t.csv",
            "format": "CSV",
            "delimiter": ";",
            "header": "Yes",
            "size_bytes": 10,
            "records": 3,
            "columns": 2,
            "issues": "duplicate column names: A",
            "status": "FAIL",
        }
    ],
    "schema_comparison": {
        "basis": "configured column pairs",
        "rows": [
            {
                "target": "CUST_ID",
                "target_type": "VARCHAR",
                "source": "customers.CUSTOMER_ID",
                "source_type": "VARCHAR",
                "result": "Matched (renamed)",
                "status": "RENAMED",
            }
        ],
        "matched": 1,
        "missing": ["customers.EMAIL"],
        "additional": [],
        "type_differences": [],
    },
    "data_comparison": {
        "status": "OK",
        "keys": ["CUST_ID"],
        "expected_records": 3,
        "target_records": 4,
        "matched_records": 3,
        "unmatched_records": 1,
        "missing_target_records": 0,
        "additional_target_records": 1,
        "duplicate_keys_in_target": 0,
        "duplicate_rows_in_target": 0,
        "column_level_mismatches": 1,
        "record_level_mismatches": 1,
    },
    "conclusion": {"status": "FAIL", "title": "Failed", "text": "Not passed. 1 test case(s) failed."},
}
STANDALONE["summary"] = {**DATA["summary"], "validation_mode": "STANDALONE", "jira_ticket": None}


def test_standalone_report_has_no_jira_parts_and_shows_its_configuration(tmp_path):
    out = render_html(STANDALONE)
    assert "Standalone validation" in out and "Jira acceptance criteria" not in out and "SQL version" not in out
    assert "Appendix: validation configuration" in out and "target CUST_ID ↔ source CUSTOMER_ID" in out
    assert "duplicate column names: A" in out and "Additional target records" in out and "Not passed." in out
    assert [k for k, _ in sections(STANDALONE)][-1] == "config"
    path = tmp_path / "s.xlsx"
    render_xlsx(STANDALONE, path)
    wb = load_workbook(path)
    assert "Configuration" in wb.sheetnames and "Approvals" not in wb.sheetnames and "Acceptance criteria" not in wb.sheetnames
    assert wb["Summary"]["B8"].value == "– (standalone)"


def test_failure_analysis_keeps_facts_apart_from_ai_advice():
    d = copy.deepcopy(DATA)
    d["failure_analysis"][0].update(
        {
            "title": "NAME follows UPPER(NAME)",
            "affected_columns": "NAME",
            "affected_records": 1,
            "ai_observation": ["Maybe lower()"],
            "ai_recommendation": ["Check UPPER"],
            "confirmed_root_cause": "",
            "actual_result": "1 of 3 records differ",
        }
    )
    out = render_html(d)
    for text in ("AI observation", "Recommendation", "Maybe lower()", "Not established by the evidence yet", "1 value differs"):
        assert text in out, text


def test_config_rows_are_readable():
    rows = {r["setting"]: r["value"] for r in config_rows(STANDALONE["configuration"])}
    assert (
        rows["Key"] == "target CUST_ID ↔ source CUSTOMER_ID"
        and rows["Column NAME"] == "NAME (text, trimmed)"
        and rows["Source file"] == "customers"
    )
    assert rows["Rule R1"].startswith("regex EMAIL") and config_rows(None) == []
