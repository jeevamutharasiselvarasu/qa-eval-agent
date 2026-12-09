"""Test-case wording shared by both modes: steps and a measurable acceptance criterion for every deterministic check.

The wording is derived from the check specification only, so it states exactly what the engine measures and never
adds a business rule of its own.
"""

from __future__ import annotations

TABLE = {"actual": "the target file", "expected": "the expected data"}
PROPERTY = {
    "UPPER": "upper-case",
    "LOWER": "lower-case",
    "TRIMMED": "free of leading and trailing spaces",
    "NOT_NULL": "non-null",
    "NON_NEGATIVE": "0 or more",
    "NON_NEGATIVE_INTEGER": "whole numbers of 0 or more",
    "NOT_BLANK": "non-null and not blank",
}


def _table(t: str | None) -> str:
    t = t or "actual"
    return TABLE.get(t) or (f"source file {t[4:]}" if t.startswith("src_") else t)


def _keys(v: dict) -> str:
    return " + ".join(v.get("keys") or []) or "the key"


def _prop(v: dict) -> str:
    p, a = v.get("property"), v.get("arg")
    if p == "ALLOWED_VALUES":
        return "one of " + ", ".join(map(str, a or [])) + (" (or empty)" if v.get("allow_null") else "")
    if p == "MAX_DECIMALS":
        return f"rounded to at most {a} decimal place(s)"
    if p == "MAX_LENGTH":
        return f"at most {a} characters long"
    if p == "CASTABLE":
        return f"valid {str(a).lower()} values"
    if p == "MAX_DIGITS":
        return f"within the declared precision (at most {a} digit(s) before the decimal point)"
    if p == "REGEX":
        return f"matching the pattern {a}"
    if p == "DATE_FORMAT":
        return f"dates written as {a}"
    if p == "RANGE":
        lo, hi = (list(a or []) + [None, None])[:2]
        return "numbers" + (f" from {lo}" if lo is not None else "") + (f" up to {hi}" if hi is not None else "")
    return PROPERTY.get(p, str(p).lower())


def acceptance(v: dict) -> str:
    """One measurable sentence: what must be counted and what the count must be."""
    text = _acceptance(v)
    return text[:1].upper() + text[1:]


def _acceptance(v: dict) -> str:
    t = v.get("type")
    scope = v.get("scope")
    where = f" among the records with {scope['desc']}" if scope else ""
    if t == "COLUMN_MATCH":
        how = []
        if v.get("tolerance"):
            how.append(f"within ±{v['tolerance']}")
        if v.get("trim"):
            how.append("ignoring leading/trailing spaces")
        if v.get("case_insensitive"):
            how.append("ignoring case")
        c = str(v.get("compare") or "").upper()
        if c in ("NUMBER", "TEXT", "DATE"):
            how.append(f"compared as {c.lower()}")
        extra = f" ({', '.join(how)})" if how else ""
        return f"0 records matched on {_keys(v)}{where} have a different {v.get('column')} value in the target{extra}."
    if t == "RECON_MISSING":
        return f"0 expected records (matched on {_keys(v)}) are absent from the target file."
    if t == "RECON_EXTRA":
        return f"0 records in the target file (matched on {_keys(v)}) are absent from the expected data."
    if t == "ROW_COUNT":
        return "The target record count equals the expected record count (difference 0)."
    if t == "KEY_UNIQUE":
        return f"0 values of {' + '.join(v.get('columns') or [])} occur more than once in {_table(v.get('table'))}{where}."
    if t == "NOT_NULL":
        blank = " or blank" if v.get("include_blank") else ""
        return f"0 null{blank} values in {', '.join(v.get('columns') or [])} of {_table(v.get('table'))}{where}."
    if t == "DUPLICATE_ROWS":
        return f"0 fully duplicated records in {_table(v.get('table'))}."
    if t == "SCHEMA_MATCH":
        return "0 missing columns, 0 unexpected columns and 0 data-type family differences between expected and target."
    if t == "VALUE_PROPERTY":
        return f"0 values of {v.get('column')} in {_table(v.get('table'))}{where} are not {_prop(v)}."
    if t == "KEY_SUBSET":
        return f"0 records in {_table(v.get('table'))} come from outside {v.get('source_desc') or 'the allowed source records'}."
    if t == "KEY_COVERAGE":
        return f"0 {v.get('base')}.{v.get('base_key')} values are missing from {_table(v.get('table'))}."
    if t == "UNMATCHED_DEFAULTS":
        return (
            "0 unmatched records lack the required default values ("
            + ", ".join(f"{k}={x}" for k, x in (v.get("defaults") or {}).items())
            + ")."
        )
    if t == "FILE_CHECK":
        f = _table(v.get("table"))
        return {
            "readable": f"{f} is read without errors and has at least 1 column.",
            "not_empty": f"{f} contains at least 1 record.",
            "header": f"{f} has a header row with 0 duplicate and 0 blank column names.",
            "delimiter": f"{f} uses one delimiter"
            + (f" ('{v['expected_delimiter']}')" if v.get("expected_delimiter") else "")
            + " and 0 rows have a different number of fields than the header.",
        }.get(v.get("aspect"), f"{f} passes the file check.")
    if t == "SCHEMA_CHECK":
        return {
            "missing": "0 configured target columns are absent from the target file (unused source columns are allowed).",
            "extra": "0 target columns (not marked as ignored) are without a source column or a rule.",
            "count": "The number of target columns equals the number of configured columns (ignored columns excluded).",
            "names": "0 configured target column names are absent or written differently in the target file.",
            "order": "0 target columns are in a different position than their source columns.",
            "types": "0 column pairs have a target data type different from the source (or configured) type.",
        }.get(v.get("aspect"), "The schema check finds 0 differences.")
    if t == "SCHEMA_EXPECTED":
        return {
            "count": "The number of target columns equals the number of expected columns.",
            "missing": "0 expected columns are absent from the target file.",
            "extra": "0 columns in the target file are not expected.",
            "names": "0 column names are written differently (upper / lower case) than expected.",
            "order": "0 columns are in a different position than in the expected target.",
            "types": "0 columns have a data type family different from the expected column.",
        }.get(v.get("aspect"), "The schema check finds 0 differences.")
    if t == "CONTRACT_SCHEMA":
        return {
            "count": f"The target file has the {len(v.get('columns') or [])} columns of the data contract.",
            "missing": "0 data-contract columns are absent from the target file.",
            "extra": "0 columns in the target file are outside the data contract.",
            "names": "0 column names are written differently (upper / lower case) than in the data contract.",
            "order": "0 columns are in a different position than in the data contract.",
        }.get(v.get("aspect"), "The contract check finds 0 differences.")
    if t == "COLUMN_TYPE":
        return f"0 values of {v.get('column')} in the target file are invalid for the data type of the expected column."
    if t == "NULL_COUNT":
        return f"The number of null or blank {v.get('column')} values in the target equals the number in the expected data."
    if t == "AGGREGATE_MATCH":
        what = "non-null count, distinct count, sum, minimum and maximum" if v.get("numeric") else "non-null count and distinct count"
        tol = f" (numbers within ±{v['tolerance']} per record)" if v.get("tolerance") else ""
        return f"The {what} of {v.get('column')} are equal in the expected data and the target file{tol}."
    if t == "ROW_RULE":
        return f"0 records in {_table(v.get('table'))} fail the condition: {v.get('condition')}."
    if t == "MANUAL":
        return "Verified manually against the acceptance criterion (no automated check could be derived)."
    return "The check reports 0 violations."


def steps(v: dict, mode: str) -> list[str]:
    t = v.get("type")
    out: list[str] = []
    if t == "FILE_CHECK":
        return [
            f"Read how {_table(v.get('table'))} was parsed at upload (format, delimiter, header, columns, records)",
            "Compare it with the acceptance criterion",
            "Store the result",
        ]
    if t == "SCHEMA_CHECK":
        return [
            "List the columns and data types of the source files and of the target file",
            "Pair them through the saved column configuration",
            f"Check the {v.get('aspect')} of the paired columns",
            "Store the result and the differences found",
        ]
    if mode == "STANDALONE":
        out.append(
            "Build the expected data from the uploaded source files: the configured source columns and column rules "
            "(SQL, Python or visual), named as the target columns"
        )
    else:
        out.append("Run the approved SQL on the uploaded source files to build the expected target")
    if v.get("scope"):
        out.append(f"Find the records in the uploaded data with {v['scope']['desc']} (not evaluable if there are none)")
    label = {
        "COLUMN_MATCH": f"Match target and expected records on {_keys(v)} and compare {v.get('column')}",
        "RECON_MISSING": f"Look up every expected record in the target file by {_keys(v)}",
        "RECON_EXTRA": f"Look up every target record in the expected data by {_keys(v)}",
        "ROW_COUNT": "Count the records of the expected data and of the target file",
        "CONTRACT_SCHEMA": f"Compare the columns of the target file with the data contract ({v.get('aspect')})",
        "SCHEMA_EXPECTED": f"Compare the columns of the target file with the expected target ({v.get('aspect')})",
        "COLUMN_TYPE": f"Convert every {v.get('column')} value of the target file to the expected column's data type",
        "NULL_COUNT": f"Count the null or blank {v.get('column')} values in the expected data and in the target file",
        "AGGREGATE_MATCH": f"Compute the statistics of {v.get('column')} on both sides",
        "ROW_RULE": "Evaluate the condition on every record of the target file",
    }.get(t, f"Check {_table(v.get('table'))} ({t})")
    out += [label, "Store the result and the evidence records"]
    return out


def preconditions(mode: str, v: dict) -> str:
    if mode == "STANDALONE":
        base = "Source and target files uploaded; validation configuration saved."
        if v.get("type") in ("COLUMN_MATCH", "RECON_MISSING", "RECON_EXTRA") or v.get("scope"):
            base += " A key is configured, so records can be matched."
        return base
    return "Approved SQL and test pack; uploaded source and target files."
