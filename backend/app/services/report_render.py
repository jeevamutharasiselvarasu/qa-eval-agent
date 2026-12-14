"""Presentation of a QA report: a client-ready HTML document (printable to PDF) and a formatted Excel workbook.

Both take the dictionary built by ``reports.collect`` and never change it, so the JSON export, the HTML and the
workbook always tell the same story.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

STATUSES = ("PASS", "FAIL", "BLOCKED", "ERROR", "SKIPPED", "NOT_EXECUTED")
STATUS_LABEL = {
    "PASS": "Passed",
    "FAIL": "Failed",
    "BLOCKED": "Blocked",
    "ERROR": "Error",
    "SKIPPED": "Not in data",
    "NOT_EXECUTED": "Not executed",
}
COLOR = {"PASS": "#137a3e", "FAIL": "#b42318", "BLOCKED": "#9a5b05", "ERROR": "#7a1fa2", "SKIPPED": "#7a8296", "NOT_EXECUTED": "#9aa1b2"}
BG = {"PASS": "#e6f5ec", "FAIL": "#fdecea", "BLOCKED": "#fff3dd", "ERROR": "#f4e8fa", "SKIPPED": "#eef0f4", "NOT_EXECUTED": "#eef0f4"}
VERDICT = {
    "PASS": ("Passed", "Every selected test passed.", "PASS"),
    "PASS_WITH_BLOCKED": ("Passed with open items", "No test failed, but some could not be evaluated.", "BLOCKED"),
    "FAIL": ("Failed", "At least one test case found a difference between the target and what it was validated against.", "FAIL"),
    "ERROR": ("Incomplete", "Some tests could not run because of a technical error.", "ERROR"),
    "NO_EXECUTION": ("Not run", "No finished execution was found.", "SKIPPED"),
}
BASIS = {"ACCEPTANCE_CRITERIA": "Acceptance criteria", "TRANSFORMATION_LOGIC": "Transformation logic", "GENERAL": "General checks"}


def _s(v) -> str:
    return "" if v is None else str(v)


def _pct(n: int, d: int) -> str:
    return f"{(100 * n / d):.0f}%" if d else "–"


def verdict(data: dict) -> tuple[str, str, str]:
    s = data["summary"]
    title, text, st = VERDICT.get(s["overall"], (s["overall"], "", "SKIPPED"))
    if s.get("provisional") and s["overall"].startswith("PASS"):
        title, st = title + " (provisional)", "BLOCKED"  # amber: not a confirmed pass
    return title, text, st


def ac_rows(data: dict) -> list[dict]:
    """Per acceptance criterion: text, counts per status and the coverage verdict, over the same tests as the traceability."""
    status_of = {r["test_case_id"]: r["status"] for r in data["test_results"]}
    out = []
    for t in data["traceability"]:
        c = Counter(status_of[i] for i in t["test_case_ids"] if i in status_of)
        out.append(
            {
                "ac": t["acceptance_criterion"],
                "text": t["criterion_text"],
                "coverage": t["coverage"],
                "tests": sum(c.values()),
                **{k: c.get(k, 0) for k in STATUSES},
            }
        )
    return out


# ------------------------------------------------------------------ HTML
TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
_env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html", "j2"]), trim_blocks=True, lstrip_blocks=True)
COVERAGE = {
    "PASS": ("PASS", "Passed"),
    "FAIL": ("FAIL", "Failed"),
    "BLOCKED": ("BLOCKED", "Blocked"),
    "PARTIAL": ("BLOCKED", "Partial"),
    "NOT_IN_DATA": ("SKIPPED", "Not in data"),
    "NOT_EXECUTED": ("NOT_EXECUTED", "Not run"),
    "NOT_COVERED": ("ERROR", "No tests"),
}
LOGO = (
    "<svg width='26' height='26' viewBox='0 0 32 32' aria-hidden='true'><rect width='32' height='32' rx='8' fill='#3f51d8'/>"
    "<path d='M8 10h16M8 16h7M8 22h5' stroke='#fff' stroke-opacity='.55' stroke-width='2' stroke-linecap='round'/>"
    "<path d='M17 20.5l3 3 5.5-6.5' fill='none' stroke='#fff' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'/>"
    "</svg>"
)
CORE = [
    ("summary", "Execution summary"),
    ("files", "File validation"),
    ("schema", "Schema comparison"),
    ("results", "Test case results"),
    ("data", "Data comparison"),
    ("analysis", "Failure analysis"),
    ("conclusion", "Final QA conclusion"),
]
APPENDIX = {
    "JIRA": [("logic", "Appendix: transformation"), ("audit", "Appendix: approvals")],
    "STANDALONE": [("config", "Appendix: validation configuration")],
}
SECTIONS = CORE + APPENDIX["JIRA"]
MODE_LABEL = {"JIRA": "Jira-driven validation", "STANDALONE": "Standalone validation"}


def sections(data: dict) -> list[tuple[str, str]]:
    core = list(CORE)
    if data.get("dev_check"):  # before the conclusion
        core.insert(len(core) - 1, ("devcheck", "Dev code check"))
    return core + APPENDIX.get(data["summary"].get("validation_mode") or "JIRA", APPENDIX["JIRA"])


def dev_check_rows(dv: dict | None) -> list[dict]:
    """The dev code check as setting / value rows (HTML and Excel)."""
    if not dv:
        return []
    s = dv.get("summary") or {}
    code = dv.get("code") or {}
    rows_ = dv.get("rows") or {}
    cov = dv.get("pack_coverage") or {}
    ref = dv.get("reference") or {}
    tri = dv.get("triage") or {}
    out_ = dv.get("output") or {}
    where = (
        f"{code.get('repo')} @ {(code.get('commit') or '')[:12]} ({code.get('ref') or ''})"
        if code.get("repo")
        else {"UPLOAD": "uploaded files", "PASTE": "pasted SQL"}.get(code.get("kind"), "")
    )
    out = [
        {
            "setting": "Round",
            "value": f"{dv.get('round')} of {dv.get('rounds')} · {(_s(dv.get('when')))[:16].replace('T', ' ')} by {dv.get('by')}",
        },
        {
            "setting": "How it was checked",
            "value": "The code was run here on the golden pack"
            if dv.get("method") == "CODE"
            else "The pipeline's output for the golden pack was uploaded",
        },
        {"setting": "Code", "value": where or "–"},
        {
            "setting": "Output",
            "value": f"{out_.get('file') or '–'} ({out_.get('rows') or rows_.get('dev_rows') or 0} rows)",
        },
        {
            "setting": "Golden pack",
            "value": f"v{dv.get('pack_version')} · {cov.get('covered', '–')} of {cov.get('test_cases', '–')} test cases covered",
        },
        {
            "setting": "Result",
            "value": f"{s.get('verdict', dv.get('status'))}: {s.get('PASS', 0)} pass · {s.get('FAIL', 0)} fail · "
            f"{s.get('ERROR', 0)} error · {s.get('REFERENCE_FAILS', 0)} fail on the expected output too · {s.get('BLOCKED', 0)} blocked",
        },
        {
            "setting": "Records",
            "value": f"{rows_.get('matched', '–')} matched · {rows_.get('missing', '–')} missing · {rows_.get('extra', '–')} extra"
            + (f" · values differ in {', '.join(dv.get('columns_differing') or [])}" if dv.get("columns_differing") else ""),
        },
        {
            "setting": "Decisions",
            "value": f"{tri.get('DEV_DEFECT', 0)} developer defect(s) · {tri.get('REFERENCE_ERROR', 0)} reference error(s) · "
            f"{tri.get('REQUIREMENT_UNCLEAR', 0)} unclear requirement(s) · {tri.get('undecided', 0)} not decided",
        },
        {
            "setting": "Reference",
            "value": (
                f"SQL v{ref.get('sql_version')} ({'approved' if ref.get('approved') else 'not approved'})"
                if ref.get("sql_version")
                else "Saved configuration"
            )
            + (
                " · changed after the dev code was first read: check it was a decided reference error"
                if dv.get("reference_changed_after_code")
                else ""
            ),
        },
    ]
    if dv.get("error"):
        out.append({"setting": "Error", "value": dv["error"]})
    return out


def config_rows(cfg: dict | None, key_text: str = "") -> list[dict]:
    """The saved standalone configuration as readable setting/value rows."""
    if not cfg:
        return []
    rows = [
        {"setting": "Source file", "value": ", ".join(cfg.get("sources") or [])},
        {
            "setting": "Key",
            "value": key_text or ", ".join(f"target {k['target']} ↔ source {k['source']}" for k in cfg.get("keys") or []) or "none",
        },
    ]
    for p in cfg.get("columns") or []:
        opts = [p.get("compare", "AUTO").lower()]
        if p.get("tolerance"):
            opts.append(f"±{p['tolerance']}")
        if p.get("trim"):
            opts.append("trimmed")
        if p.get("case_insensitive"):
            opts.append("ignoring case")
        rows.append({"setting": f"Column {p['target']}", "value": f"{p['source'].split('.', 1)[-1]} ({', '.join(opts)})"})
    if cfg.get("ignore_target") or cfg.get("ignore_source"):
        rows.append({"setting": "Ignored columns", "value": ", ".join((cfg.get("ignore_target") or []) + (cfg.get("ignore_source") or []))})
    if cfg.get("expected_types"):
        rows.append({"setting": "Expected data types", "value": ", ".join(f"{k}: {v.lower()}" for k, v in cfg["expected_types"].items())})
    if cfg.get("not_null"):
        rows.append({"setting": "Not-null columns", "value": ", ".join(cfg["not_null"])})
    on = [k.replace("_", " ") for k, v in (cfg.get("checks") or {}).items() if v]
    rows.append({"setting": "Checks switched on", "value": ", ".join(on) or "none"})
    for r in cfg.get("rules") or []:
        val = r.get("value")
        val = ", ".join(map(str, val)) if isinstance(val, list) else val
        rows.append(
            {
                "setting": f"Rule {r['id']}",
                "value": f"{r['kind'].lower()} {r.get('column') or ''} {val or ''}".strip()
                + (f" ({r['description']})" if r.get("description") else ""),
            }
        )
    return rows


def _bar(counts: dict) -> list[dict]:
    total = sum(counts.get(k, 0) for k in STATUSES) or 1
    x, out = 0.0, []
    for k in STATUSES:
        n = counts.get(k, 0)
        if n:
            w = 100 * n / total
            out.append({"x": f"{x:.3f}", "w": f"{w:.3f}", "color": COLOR[k], "label": STATUS_LABEL[k], "n": n})
            x += w
    return out


def comparison_text(data: dict) -> str:
    """One sentence describing how the column differences were found."""
    cmp_ = data.get("column_comparison") or {}
    if cmp_.get("status") != "OK":
        return cmp_.get("message") or "The column comparison was not run."
    cols = cmp_.get("columns") or []
    n = cmp_.get("total_differences", 0)
    keys = (data.get("data_comparison") or {}).get("key_text") or ", ".join(cmp_.get("keys") or [])
    compared = cols[0]["compared"] if cols else 0
    text = (
        f"The expected data was compared with the target file on {compared} record(s) matched by {keys}, "
        f"across {len(cols)} column(s). Each record and column is listed once: "
        f"{n} difference{'s' if n != 1 else ''} found."
    )
    if cmp_.get("truncated"):
        text += f" The first {len(data.get('column_differences') or [])} are shown."
    if cmp_.get("duplicate_keys_excluded"):
        text += f" {cmp_['duplicate_keys_excluded']} record(s) with a duplicate key could not be matched and are left out."
    return text


def comparison_columns(data: dict) -> list[dict]:
    return [{**c, "status": "FAIL" if c["differences"] else "PASS"} for c in (data.get("column_comparison") or {}).get("columns") or []]


def _p(v) -> str:
    return "–" if v is None else f"{v:g}%"


def coverage_rows(data: dict) -> list[dict]:
    """The coverage percentages as measure / value / detail rows (report and Excel)."""
    cov = data.get("coverage") or {}
    if not cov:
        return []
    rows = []
    ws = cov.get("weighted") or {}
    if ws:
        rows.append(
            {
                "measure": "Weighted quality score",
                "value": _p(ws.get("score")),
                "detail": ws.get("formula", "") + (f". {ws['note']}" if ws.get("note") else ""),
            }
        )
    req = cov.get("requirements")
    if req:
        ac, rq = req["acceptance_criteria"], req["requirements"]
        rows += [
            {
                "measure": "Acceptance criteria with a test case",
                "value": _p(ac["tested_pct"]),
                "detail": f"{ac['tested']} of {ac['total']}",
            },
            {
                "measure": "Acceptance criteria tested on the data",
                "value": _p(ac["executed_pct"]),
                "detail": f"{ac['executed']} of {ac['total']} have a pass/fail result ({ac['passed']} passed)",
            },
            {"measure": "Requirements with a test case", "value": _p(rq["tested_pct"]), "detail": f"{rq['tested']} of {rq['total']}"},
        ]
    ex = cov.get("execution") or {}
    nev = ex.get("not_evaluated") or {}
    rows.append(
        {
            "measure": "Execution coverage",
            "value": _p(ex.get("pct")),
            "detail": f"{ex.get('evaluated', 0)} of {ex.get('in_scope', ex.get('test_cases', 0))} test cases covered by the data "
            + f"have a pass/fail result; blocked {nev.get('blocked', 0)}, not run {nev.get('not_run', 0) + nev.get('not_executed', 0)}. "
            + f"{ex.get('not_covered', 0)} test cases not covered by the data are not counted",
        }
    )
    return rows


def vv_rows(data: dict) -> list[dict]:
    """Verification and validation side by side (report and Excel)."""
    out = []
    w = ((data.get("coverage") or {}).get("weighted") or {}).get("weights") or {}
    for cls in ("VALIDATION", "VERIFICATION"):
        c = ((data.get("coverage") or {}).get("classes") or {}).get(cls)
        if not c:
            continue
        r = c["results"]
        out.append(
            {
                "class": c["label"],
                "weight": f"{w[cls]}%" if cls in w else "–",
                "meaning": "Is the file built right? (file checks, row count, schema, column names, data types, nulls, keys, duplicates)"
                if cls == "VERIFICATION"
                else "Is the data right? (values, records, business rules, edge cases, statistics)",
                "test_cases": c["test_cases"],
                "PASS": r["PASS"],
                "FAIL": r["FAIL"],
                "not_covered": c.get("not_covered", r["SKIPPED"]),
                "not_evaluated": r["BLOCKED"] + r["ERROR"] + r["NOT_EXECUTED"] + r["NOT_RUN"],
                "pass_rate": _p(c["pass_rate"]),
                "executed": _p(c["executed_pct"]),
            }
        )
    return out


VV_ORDER = {"Validation": 0, "Verification": 1}


def html_context(data: dict, generated_at: datetime | None = None) -> dict:
    """Everything the template shows, derived from the collected report data."""
    s = data["summary"]
    c = s["counts"]
    title, explanation, vst = verdict(data)
    tr = data.get("transformation") or {}
    total = c.get("total", 0)
    mode = s.get("validation_mode") or "JIRA"
    secs = sections(data)
    status_of = {r["test_case_id"]: r["status"] for r in data["test_results"]}
    dur = s.get("duration_seconds")
    return {
        "data": data,
        "is_jira": mode == "JIRA",
        "mode_label": MODE_LABEL.get(mode, mode),
        "executed": (s.get("execution_date") or "–")[:16].replace("T", " "),
        "duration": "–" if dur is None else f"{dur:.1f} s",
        "basis_text": (
            "The target file was compared with the expected target that the approved SQL builds from the uploaded source files."
            if mode == "JIRA"
            else "The target file was compared directly with the uploaded source file, column by column as it is, through the saved "
            "validation configuration (no Jira ticket, requirements or transformation logic)."
        ),
        "not_evaluable": c.get("SKIPPED", 0) + c.get("BLOCKED", 0) + c.get("NOT_EXECUTED", 0),
        "sc": data.get("schema_comparison")
        or {"basis": "", "rows": [], "matched": 0, "missing": [], "additional": [], "type_differences": []},
        "failures_analysed": [{**f, "status": status_of.get(f["test_case_id"], "FAIL")} for f in data.get("failure_analysis") or []],
        "config_rows": config_rows(data.get("configuration"), (data.get("data_comparison") or {}).get("key_text", "")),
        "dc": data.get("data_comparison") or {"status": "NOT_RUN", "message": "Record comparison was not run."},
        "file_rows": data.get("file_validation") or [],
        "coverage_rows": coverage_rows(data),
        "vv_rows": vv_rows(data),
        "weighted": (data.get("coverage") or {}).get("weighted") or {},
        "not_covered_by_data": ((data.get("coverage") or {}).get("data") or {}).get("not_covered") or [],
        "concl": data.get("conclusion") or {"title": title, "text": explanation},
        "comparison_text": comparison_text(data),
        "comparison_columns": comparison_columns(data),
        "s": s,
        "c": c,
        "total": total,
        "tr": tr,
        "generated": (generated_at or datetime.now(UTC)).strftime("%d %b %Y, %H:%M UTC"),
        "verdict": {"title": title, "explanation": explanation, "status": vst},
        "pass_rate": _pct(c.get("PASS", 0), c.get("PASS", 0) + c.get("FAIL", 0) + c.get("ERROR", 0)),
        "kpis": [
            {"status": st, "value": c.get(st, 0) if st else total, "label": lbl}
            for st, lbl in [
                ("", "Tests run"),
                ("PASS", "Passed"),
                ("FAIL", "Failed"),
                ("BLOCKED", "Blocked"),
                ("ERROR", "Errors"),
                ("SKIPPED", "Not in data"),
            ]
        ],
        "bar": _bar(c),
        "selection": s.get("selection") or {"selected": total, "in_pack": total, "not_selected": []},
        "sources": ", ".join(f"{d['alias']} ({d['rows']} rows)" for d in s["source_datasets"]) or "–",
        "target": ", ".join(f"{d['file']} ({d['rows']} rows)" for d in s["target_dataset"]) or "–",
        "sql_version": f"v{tr.get('version')} · {_s(tr.get('approval')).lower()}" if tr else "–",
        "failures": [r for r in data["test_results"] if r["status"] in ("FAIL", "ERROR")],
        "blocked_count": sum(1 for r in data["test_results"] if r["status"] == "BLOCKED"),
        "ac_rows": ac_rows(data),
        "reconciliation": [
            {"measure": k.replace("_", " ").capitalize(), "value": v} for k, v in (data.get("reconciliation") or {}).items()
        ],
        "results": [
            {
                **r,
                "basis": BASIS.get(r.get("basis") or "", r.get("basis") or ""),
                "test_type": _s(r.get("test_type")).capitalize(),
                "scope": ("Only records with " + r["scope"]) if r.get("scope") else "Whole target",
                "classification": r.get("classification") or _s(r.get("test_type")).capitalize(),
            }
            for r in sorted(data["test_results"], key=lambda r: (VV_ORDER.get(r.get("vv"), 2), r["test_case_id"]))
        ],
        "column_rules": [m for m in data["mappings"] if m.get("target_column")],
        "sections": secs,
        "section_no": {k: ("ABCDEFGHIJ"[i] if not t.startswith("Appendix") else "") for i, (k, t) in enumerate(secs)},
        "dev_rows": dev_check_rows(data.get("dev_check")),
        "color": COLOR,
        "bg": BG,
        "status_label": STATUS_LABEL,
        "coverage": COVERAGE,
        "css": (TEMPLATES / "report.css").read_text(encoding="utf-8"),
        "logo": LOGO,
    }


def render_html(data: dict, generated_at: datetime | None = None) -> str:
    return _env.get_template("report.html.j2").render(**html_context(data, generated_at))


# ------------------------------------------------------------------ Excel
HEAD_FILL = PatternFill("solid", fgColor="1B2232")
HEAD_FONT = Font(bold=True, color="FFFFFF")
XFILL = {k: PatternFill("solid", fgColor=v.lstrip("#").upper()) for k, v in BG.items()}
XFONT = {k: Font(bold=True, color=v.lstrip("#").upper()) for k, v in COLOR.items()}
THIN = Border(bottom=Side(style="thin", color="E4E7EF"))
WRAP_COLS = {
    "title",
    "message",
    "text",
    "criterion_text",
    "description",
    "rule",
    "expected",
    "actual",
    "scope",
    "confirmed_facts",
    "likely_explanations",
    "recommended_checks",
    "unverified_hypotheses",
    "reason",
    "source_columns",
    "acceptance",
    "failure_reason",
    "failed_validation",
    "ai_observation",
    "ai_recommendation",
    "confirmed_root_cause",
    "issues",
    "value",
}


def _cell_value(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, default=str)
    return v


def _sheet(wb: Workbook, title: str, rows: list[dict], cols: list[tuple[str, str]] | None = None) -> None:
    ws = wb.create_sheet(title[:31])
    if cols is None:
        keys = list(rows[0].keys()) if rows else []
        cols = [(k, k.replace("_", " ").capitalize()) for k in keys]
    if not rows:
        ws.append(["No rows."])
        ws["A1"].font = Font(italic=True, color="7A8296")
        return
    ws.append([label for _, label in cols])
    for r in rows:
        ws.append([_cell_value(r.get(k)) for k, _ in cols])
    for cell in ws[1]:
        cell.fill, cell.font = HEAD_FILL, HEAD_FONT
        cell.alignment = Alignment(vertical="center")
    keys = [k for k, _ in cols]
    for row in ws.iter_rows(min_row=2):
        for k, cell in zip(keys, row, strict=True):
            cell.border = THIN
            cell.alignment = Alignment(vertical="top", wrap_text=k in WRAP_COLS)
            if k in ("status", "coverage") and cell.value in XFILL:
                cell.fill, cell.font = XFILL[cell.value], XFONT[cell.value]
    for i, k in enumerate(keys, 1):
        longest = max([len(_s(ws.cell(row=r, column=i).value)) for r in range(1, min(ws.max_row, 200) + 1)] or [10])
        ws.column_dimensions[get_column_letter(i)].width = min(60 if k in WRAP_COLS else 40, max(10, longest + 2))
    ws.freeze_panes = "A2"
    ref = f"A1:{get_column_letter(len(cols))}{ws.max_row}"
    name = "T_" + "".join(ch for ch in title if ch.isalnum())[:25] + str(len(wb.worksheets))
    tbl = Table(displayName=name, ref=ref)
    tbl.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=True)
    ws.add_table(tbl)


def render_xlsx(data: dict, path: Path, generated_at: datetime | None = None) -> None:
    s = data["summary"]
    c = s["counts"]
    title, explanation, vst = verdict(data)
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = "QA validation report"
    ws["A1"].font = Font(bold=True, size=18, color="1B2232")
    ws["A2"] = s["run_name"]
    ws["A2"].font = Font(size=12, color="4B5468")
    ws["A4"], ws["B4"] = "Result", title
    ws["B4"].fill, ws["B4"].font = XFILL[vst], Font(bold=True, size=13, color=COLOR[vst].lstrip("#").upper())
    ws["A5"], ws["B5"] = "", explanation
    dur = s.get("duration_seconds")
    meta = [
        ("Validation mode", MODE_LABEL.get(s.get("validation_mode") or "JIRA")),
        ("Jira ticket", s.get("jira_ticket") or "– (standalone)"),
        ("Run", s["qa_run_id"]),
        ("Executed", (s.get("execution_date") or "")[:16].replace("T", " ") + (f" ({dur:.1f} s)" if dur is not None else "")),
        ("Pass percentage", f"{s['pass_percentage']}% of evaluated test cases" if s.get("pass_percentage") is not None else "–"),
        ("Not covered by the data (not run)", (s.get("not_covered") or {}).get("count", 0)),
        ("Limits of this result", " ".join(s.get("caveats") or []) or "None"),
        ("Conclusion", (data.get("conclusion") or {}).get("text", "")),
        ("Generated", (generated_at or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M UTC")),
        ("Executions", ", ".join(s["generated_for_executions"])),
        (
            "Selected tests",
            f"{(s.get('selection') or {}).get('selected', c.get('total'))} of {(s.get('selection') or {}).get('in_pack', c.get('total'))}",
        ),
        (
            "Source file" if len(s["source_datasets"]) == 1 else "Source files",
            ", ".join(f"{d['alias']} ({d['rows']} rows)" for d in s["source_datasets"]),
        ),
        ("Target file", ", ".join(f"{d['file']} ({d['rows']} rows)" for d in s["target_dataset"])),
    ]
    for i, (k, v) in enumerate(meta, 7):
        ws.cell(row=i, column=1, value=k).font = Font(color="7A8296")
        ws.cell(row=i, column=2, value=v)
    r0 = 7 + len(meta) + 1
    ws.cell(row=r0, column=1, value="Test results").font = Font(bold=True, size=12)
    for j, k in enumerate(["total", *STATUSES], 0):
        label = "Tests run" if k == "total" else STATUS_LABEL[k]
        ws.cell(row=r0 + 1 + j, column=1, value=label)
        cell = ws.cell(row=r0 + 1 + j, column=2, value=c.get(k, 0))
        if k in XFONT:
            cell.font = XFONT[k]
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 22, 70
    for row in ws.iter_rows():
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=cell.column == 2)

    mode = s.get("validation_mode") or "JIRA"
    _sheet(
        wb,
        "File validation",
        data.get("file_validation") or [],
        [
            ("role", "Role"),
            ("file", "File"),
            ("format", "Format"),
            ("delimiter", "Delimiter"),
            ("header", "Header"),
            ("size_bytes", "Size (bytes)"),
            ("records", "Records"),
            ("columns", "Columns"),
            ("source", "Read from"),
            ("issues", "Issues"),
            ("status", "Result"),
        ],
    )
    _sheet(
        wb,
        "Schema comparison",
        (data.get("schema_comparison") or {}).get("rows") or [],
        [
            ("target", "Target column"),
            ("target_type", "Target type"),
            ("source", "Source column"),
            ("source_type", "Source type"),
            ("result", "Result"),
        ],
    )
    _sheet(
        wb,
        "Test results",
        [
            {
                **r,
                "classification": r.get("classification") or _s(r.get("test_type")).capitalize(),
                "scope": ("Only records with " + r["scope"]) if r.get("scope") else "Whole target",
            }
            for r in data["test_results"]
        ],
        [
            ("test_case_id", "Test case ID"),
            ("title", "Test case"),
            ("scenario", "Scenario"),
            ("vv", "Verification / Validation"),
            ("test_category", "Category"),
            ("classification", "Positive / Negative"),
            ("acceptance", "Acceptance criteria"),
            ("scope", "Records checked"),
            ("expected", "Expected result"),
            ("actual", "Actual result"),
            ("status", "Status"),
            ("failure_reason", "Failure reason"),
        ],
    )
    if data.get("coverage"):
        _sheet(
            wb,
            "Coverage",
            [x for x in coverage_rows(data) if x["measure"] == "Weighted quality score"]
            + [
                {
                    "measure": f"{r['class']} (weight {r['weight']})",
                    "value": r["pass_rate"] + " pass rate",
                    "detail": f"{r['test_cases']} test cases: {r['PASS']} passed, {r['FAIL']} failed, {r['not_evaluated']} not evaluated, "
                    f"{r['not_covered']} not covered by the data and not counted "
                    f"({r['executed']} of the covered ones executed). {r['meaning']}",
                }
                for r in vv_rows(data)
            ]
            + [x for x in coverage_rows(data) if x["measure"] != "Weighted quality score"],
            [("measure", "Measure"), ("value", "Value"), ("detail", "Detail")],
        )
    dc = data.get("data_comparison") or {}
    _sheet(
        wb,
        "Data comparison",
        [
            {"measure": k.replace("_", " ").capitalize(), "value": ", ".join(v) if isinstance(v, list) else v}
            for k, v in dc.items()
            if k not in ("status", "message")
        ],
        [("measure", "Measure"), ("value", "Value")],
    )
    _sheet(
        wb,
        "Column differences",
        data["column_differences"],
        [
            ("business_key", "Business key"),
            ("column", "Column"),
            ("expected", "Expected"),
            ("actual", "Target"),
            ("difference", "Difference"),
        ],
    )
    _sheet(
        wb,
        "Columns compared",
        comparison_columns(data),
        [("column", "Column"), ("compared", "Records compared"), ("differences", "Differences"), ("status", "Result")],
    )
    _sheet(
        wb,
        "Failure analysis",
        [
            {**f, "confirmed_root_cause": f.get("confirmed_root_cause") or "Not established by the evidence yet"}
            for f in data["failure_analysis"]
        ],
        [
            ("failed_validation", "Failed validation"),
            ("category", "Failure category"),
            ("severity", "Severity"),
            ("affected_columns", "Affected columns"),
            ("affected_records", "Affected records"),
            ("confirmed_facts", "Facts (deterministic)"),
            ("ai_observation", "AI observation (advisory)"),
            ("ai_recommendation", "Recommended action (advisory)"),
            ("confirmed_root_cause", "Confirmed root cause"),
            ("provider", "AI provider"),
        ],
    )
    if mode == "JIRA":
        _sheet(
            wb,
            "Acceptance criteria",
            ac_rows(data),
            [
                ("ac", "AC"),
                ("text", "Criterion"),
                ("tests", "Tests"),
                ("PASS", "Passed"),
                ("FAIL", "Failed"),
                ("BLOCKED", "Blocked"),
                ("SKIPPED", "Not in data"),
                ("coverage", "Result"),
            ],
        )
        _sheet(
            wb,
            "Column rules",
            [m for m in data["mappings"] if m.get("target_column")],
            [
                ("target_column", "Target column"),
                ("source_columns", "Source columns"),
                ("rule", "Rule"),
                ("type", "Type"),
                ("provenance", "From"),
            ],
        )
        _sheet(
            wb,
            "Approvals",
            data["audit"]["approvals"],
            [
                ("artifact_type", "Item"),
                ("version", "Version"),
                ("decision", "Decision"),
                ("reviewer", "Reviewer"),
                ("at", "When"),
                ("reason", "Reason"),
            ],
        )
    else:
        _sheet(
            wb,
            "Configuration",
            config_rows(data.get("configuration"), (data.get("data_comparison") or {}).get("key_text", "")),
            [("setting", "Setting"), ("value", "Value")],
        )
    if data.get("dev_check"):
        _sheet(wb, "Dev code check", dev_check_rows(data["dev_check"]), [("setting", "Item"), ("value", "Value")])
        _sheet(
            wb,
            "Dev code failures",
            data["dev_check"].get("failures") or [],
            [
                ("test_case", "Test case"),
                ("title", "Title"),
                ("expected", "Expected"),
                ("actual", "Developer output"),
                ("where", "Where in the code"),
                ("decision", "Decision"),
            ],
        )
    _sheet(wb, "Audit events", data["audit"]["events"])
    for sheet in wb.worksheets:  # printable: fit every sheet to the page width, header row repeated
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.page_setup.orientation = "portrait" if sheet.title == "Summary" else "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        if sheet.title != "Summary" and sheet.max_row > 1:
            sheet.print_title_rows = "1:1"
    wb.save(path)
