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
    if t == "RUNTIME_VALUE":
        return (
            f"Every {v.get('column')} value is a valid {v.get('kind', 'date')}, never empty, not in the future, "
            f"and {'the same date' if v.get('kind') == 'date' else 'within one day'} for the whole load."
        )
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
        out.append("Run the reference SQL on the source data to build the expected target")
    if v.get("scope"):
        out.append(f"Find the records in the uploaded data with {v['scope']['desc']} (the test is not run when there are none)")
    label = {
        "COLUMN_MATCH": f"Match target and expected records on {_keys(v)} and compare {v.get('column')}",
        "RUNTIME_VALUE": f"Check every {v.get('column')} value of the target file as the load date (it is not compared with today)",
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
    return "The reference SQL is generated from the requirements; the source and target data are uploaded or read from the database."


# ------------------------------------------------------------------ phrasing: "Verify that ..." / "Validate that ..."
LEAD_WORDS = (  # sentence-initial words that become lower case after "Verify that" / "Validate that"
    "Every",
    "Target",
    "Source",
    "Key",
    "Column",
    "Columns",
    "Configured",
    "Paired",
    "No",
    "Uploaded",
    "The",
    "Unmatched",
    "Records",
    "Primary",
    "All",
    "Only",
    "Statistics",
)
_RULES = [  # (pattern on the generated title, clause); applied in order, first match wins
    (r"^(\w+) in the uploaded target follows (.+)$", r"\1 in the target equals \2 for every record"),
    (r"^(\w+) in the uploaded target equals (.+)$", r"\1 in the target equals \2 for every record"),
    (r"^(\w+) for (\w+) records with no matching (\w+) is (.+)$", r"\1 is \4 for \2 records with no matching \3 row"),
    (r"^(\w+) for (\w+) records with no matching (\w+)$", r"\1 is correct for \2 records with no matching \3 row"),
    (r"^(\w+) for records whose (.+)$", r"\1 is correct for records whose \2"),
    (r"^(\w+) handles unusual text: (.+)$", r"\1 is correct for unusual text (\2)"),
    (r"^(\w+) counts the (\w+) rows with (.+)$", r"\1 includes only the \2 rows with \3"),
    (r"^(\w+) ignores (\w+) rows that fail (.+)$", r"\1 excludes the \2 rows that fail \3"),
    (
        r"^(\w+) adds up every matching (\w+) row \(records with several matches\)$",
        r"\1 adds up every matching \2 row for records with several matches",
    ),
    (r"^(\w+) rounds to (\d+) decimals correctly when (.+)$", r"\1 is rounded correctly to \2 decimals when \3"),
    (r"^(\w+) when (\S+) is (null|zero)$", r"\1 is calculated correctly when \2 is \3 in the source"),
    (r"^(\w+) when (.+)$", r"\1 is calculated correctly when \2"),
    (r"^(\w+): counts and distinct values match the source$", r"the non-null and distinct value counts of \1 match the source"),
    (r"^(\w+): counts, sum, minimum and maximum match the source$", r"the counts, sum, minimum and maximum of \1 match the source"),
    (r"^Every (\S+) value has the expected data type$", r"every \1 value has the data type of the expected column"),
    (r"^(\w+) has the expected number of null(.*)$", r"\1 has the expected number of null\2"),
    (r"^(AC\d+): (.+)$", r"acceptance criterion \1 is met (manual check): \2"),
]


def clause(title: str) -> str:
    """The generated title as the clause after 'Verify that' / 'Validate that'."""
    import re

    t = (title or "").strip().rstrip(".")
    for pat, rep in _RULES:
        if re.match(pat, t):
            t = re.sub(pat, rep, t)
            break
    else:
        first = t.split(" ", 1)[0]
        if first in LEAD_WORDS:
            t = t[0].lower() + t[1:]
            if first == "Uploaded":
                t = "the " + t[len("uploaded ") :]
            elif first in ("Target", "Key", "Column", "Columns", "Configured", "Paired", "Primary", "Source"):
                t = "the " + t
    t = re.sub(r"\bthe uploaded target\b", "the target", t)
    return re.sub(r"\buploaded target\b", "target", t)


def phrase(title: str, validation: dict | None) -> str:
    """'Verify that ...' for verification (structure) and 'Validate that ...' for validation (data) test cases."""
    from .coverage import VERIFICATION, vv_class

    lead = "Verify that" if vv_class(validation) == VERIFICATION else "Validate that"
    if (title or "").startswith(("Verify that", "Validate that")):
        return title
    return f"{lead} {clause(title)}."


def scenario(validation: dict | None, category: str = "") -> str:
    """The situation a test case looks at, in a few words."""
    v = validation or {}
    t, col = v.get("type"), v.get("column")
    if v.get("scope"):
        d = v["scope"].get("desc", "")
        return f"Records with {d}" if not d.startswith(("only", "a matching", "several")) else f"Records with {d}"
    table = _table(v.get("table"))
    return {
        "FILE_CHECK": f"How {table} is written ({v.get('aspect', '').replace('_', ' ')})",
        "ROW_COUNT": "Number of records in the target",
        "SCHEMA_MATCH": "Columns and data types of the target",
        "SCHEMA_EXPECTED": f"Target columns ({v.get('aspect', '')})",
        "SCHEMA_CHECK": f"Target columns against the configuration ({v.get('aspect', '')})",
        "CONTRACT_SCHEMA": f"Target columns against the data contract ({v.get('aspect', '')})",
        "KEY_UNIQUE": f"Uniqueness of {' + '.join(v.get('columns') or [])} in {table}",
        "NOT_NULL": f"Null values in {', '.join(v.get('columns') or [])}",
        "NULL_COUNT": f"Null values in {col}",
        "COLUMN_TYPE": f"Data type of {col}",
        "DUPLICATE_ROWS": f"Duplicate records in {table}",
        "COLUMN_MATCH": f"{col} for every matched record",
        "RUNTIME_VALUE": f"{col} holds the load date",
        "RECON_MISSING": "Expected records missing from the target",
        "RECON_EXTRA": "Target records that are not expected",
        "KEY_COVERAGE": f"Every {v.get('base')} record in the target",
        "UNMATCHED_DEFAULTS": "Records without a match in the joined data",
        "KEY_SUBSET": "Records the logic allows into the target",
        "AGGREGATE_MATCH": f"Statistics of {col}",
        "ROW_RULE": v.get("description") or "User rule on every record",
        "MANUAL": "Acceptance criterion without an automated check",
    }.get(t) or (f"{col}: {_prop(v)}" if t == "VALUE_PROPERTY" else category or "Whole target")


def expected_text(expected: str, validation: dict | None) -> str:
    """The expected result as a sentence: a terse figure ('0 missing records') becomes the measurable criterion."""
    e = (expected or "").strip()
    if not e or e[0].isdigit() or len(e.split()) < 5:
        return acceptance(validation or {})
    return e[0].upper() + e[1:] + ("" if e.endswith((".", ")")) else ".")


def tidy_steps(steps: list[str]) -> list[str]:
    """Steps as sentences: capital letter, full stop, 'reference SQL' (approval is a separate sign-off)."""
    out = []
    for s in steps or []:
        s = s.strip().replace("approved SQL", "reference SQL")
        if s:
            out.append(s[0].upper() + s[1:] + ("" if s.endswith((".", ")", ":")) else "."))
    return out
