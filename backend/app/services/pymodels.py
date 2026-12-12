"""Python models: the "without AI" engine. Everything here runs locally with the standard library and sqlglot, gives the
same answer for the same input, and never sends anything outside the machine.

  * Column-name model   - splits names into words, expands common abbreviations (CUST -> CUSTOMER, DT -> DATE ...)
                          and scores how alike two names are (CUST_ID ~ CUSTOMER_ID, JOIN_DATE ~ JOINED_ON).
  * Rule classifier     - a small multinomial naive Bayes model that sorts requirement sentences into rule types. It
                          starts from built-in examples and also learns from the rules people have confirmed.
  * SQL explainer       - reads the SQL with sqlglot and describes every output column, the joins, filters and grouping.
  * SQL fixer           - finds the likely mistake behind an error (misspelt column or table, a column missing from
                          GROUP BY, a parse error) and proposes the corrected code.
  * Failure patterns    - looks at the differing values of a failed test for known patterns (rounding, scale, sign,
                          constant offset, case, spaces, truncation, empty vs 0, date formats).
"""

from __future__ import annotations

import difflib
import math
import re
from collections import Counter, defaultdict
from datetime import datetime

import sqlglot
from sqlglot import exp

# ----------------------------------------------------------------------------------------------- column-name model
ABBREVIATIONS = {
    "CUST": "CUSTOMER",
    "CUSTOMERS": "CUSTOMER",
    "CUS": "CUSTOMER",
    "CLT": "CLIENT",
    "ID": "ID",
    "IDS": "ID",
    "IDENTIFIER": "ID",
    "KEY": "ID",
    "NO": "NUMBER",
    "NUM": "NUMBER",
    "NBR": "NUMBER",
    "NR": "NUMBER",
    "DT": "DATE",
    "DTE": "DATE",
    "DAT": "DATE",
    "TS": "TIMESTAMP",
    "TMSTMP": "TIMESTAMP",
    "TM": "TIME",
    "NM": "NAME",
    "NME": "NAME",
    "FNAME": "FIRST NAME",
    "LNAME": "LAST NAME",
    "FIRSTNAME": "FIRST NAME",
    "LASTNAME": "LAST NAME",
    "AMT": "AMOUNT",
    "AMNT": "AMOUNT",
    "QTY": "QUANTITY",
    "QNTY": "QUANTITY",
    "CNT": "COUNT",
    "PCT": "PERCENT",
    "ADDR": "ADDRESS",
    "ADD": "ADDRESS",
    "TEL": "PHONE",
    "PH": "PHONE",
    "MOB": "MOBILE",
    "MAIL": "EMAIL",
    "E": "EMAIL",
    "DESC": "DESCRIPTION",
    "DSC": "DESCRIPTION",
    "CD": "CODE",
    "TYP": "TYPE",
    "TP": "TYPE",
    "STS": "STATUS",
    "STAT": "STATUS",
    "TXN": "TRANSACTION",
    "TRX": "TRANSACTION",
    "TRANS": "TRANSACTION",
    "TRAN": "TRANSACTION",
    "ORD": "ORDER",
    "PROD": "PRODUCT",
    "PRD": "PRODUCT",
    "ACCT": "ACCOUNT",
    "ACC": "ACCOUNT",
    "DEPT": "DEPARTMENT",
    "EMP": "EMPLOYEE",
    "MGR": "MANAGER",
    "ORG": "ORGANIZATION",
    "CTRY": "COUNTRY",
    "CNTRY": "COUNTRY",
    "ST": "STATE",
    "CRT": "CREATED",
    "UPD": "UPDATED",
    "MOD": "MODIFIED",
    "LST": "LAST",
    "FST": "FIRST",
    "BAL": "BALANCE",
    "LMT": "LIMIT",
    "LIM": "LIMIT",
    "CR": "CREDIT",
    "DISC": "DISCOUNT",
    "PRC": "PRICE",
    "VAL": "VALUE",
    "SEG": "SEGMENT",
    "JOINED": "JOIN",
    "JOINING": "JOIN",
    "ON": "DATE",
    "AT": "TIMESTAMP",
}
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def name_words(name: str) -> list[str]:
    """CUST_ID -> [CUSTOMER, ID]; customerName -> [CUSTOMER, NAME]; JOINED_ON -> [JOIN, DATE]."""
    parts = re.split(r"[^A-Za-z0-9]+", _CAMEL.sub(" ", str(name)))
    out: list[str] = []
    for p in parts:
        p = p.upper()
        if not p:
            continue
        w = ABBREVIATIONS.get(p, p)
        if w == p and len(p) > 3 and p.endswith("S") and not p.endswith("SS"):
            w = p[:-1]  # simple plural
        out.extend(w.split())
    return out


def name_score(a: str, b: str) -> float:
    """0..1: how alike two column names are, after splitting into words and expanding abbreviations."""
    if str(a).upper() == str(b).upper():
        return 1.0
    wa, wb = name_words(a), name_words(b)
    if not wa or not wb:
        return 0.0
    if wa == wb:
        return 0.97
    sa, sb = set(wa), set(wb)
    jac = len(sa & sb) / len(sa | sb)
    seq = difflib.SequenceMatcher(None, " ".join(wa), " ".join(wb)).ratio()
    return round(max(jac * 0.9 + seq * 0.1, seq * 0.85), 3)


def best_match(name: str, candidates: list[str], cutoff: float = 0.8) -> tuple[str, float] | None:
    """The candidate most like `name` if it scores at least `cutoff` and clearly beats the runner-up."""
    scored = sorted(((name_score(name, c), c) for c in candidates), reverse=True)
    if not scored or scored[0][0] < cutoff:
        return None
    if len(scored) > 1 and scored[1][0] >= scored[0][0] - 0.02 and scored[1][0] < 1:
        return None  # two equally good candidates: leave it to a person
    return scored[0][1], scored[0][0]


# ----------------------------------------------------------------------------------------------- rule classifier
SEED = {
    "DIRECT_MAPPING": [
        "CUSTOMER_ID is copied from the source as it is",
        "map SEGMENT directly from customers.SEGMENT",
        "the target column is loaded from the source column without change",
        "populate EMAIL from the source email column",
        "carry over the name field unchanged",
    ],
    "DERIVED_COLUMN": [
        "NET_AMOUNT is the sum of AMOUNT minus DISCOUNT",
        "TXN_COUNT is the number of transactions per customer",
        "total value is calculated as quantity multiplied by price",
        "derive the age from the date of birth",
        "CUSTOMER_NAME is the trimmed upper case name",
        "the full name is first name concatenated with last name",
        "average balance per account",
    ],
    "FILTER": [
        "only completed transactions are included",
        "exclude records where status is cancelled",
        "consider only rows with STATUS = COMPLETED",
        "deleted records must be filtered out",
        "load only active customers",
    ],
    "JOIN": [
        "transactions are joined to customers on CUSTOMER_ID",
        "left join the orders table with products using PRODUCT_ID",
        "every customer is kept even without transactions",
        "match records between the two tables by account number",
    ],
    "UNIQUE_KEY": [
        "CUSTOMER_ID must be unique in the target",
        "there is one row per customer",
        "no duplicate keys are allowed",
        "the grain of the table is one record per order",
        "ORDER_ID must be unique",
        "ACCOUNT_NO is the primary key of the table",
        "each key appears only once",
    ],
    "NOT_NULL": [
        "CUSTOMER_ID must not be null",
        "email is mandatory",
        "the column cannot be empty",
        "every record must have a value for the key",
        "NET_AMOUNT is never null",
        "PRODUCT_CODE is required",
        "a value must always be present for the status",
    ],
    "PRECISION": [
        "amounts are rounded to 2 decimal places",
        "keep 4 decimals for the rate",
        "round the value to the nearest whole number",
    ],
    "DATA_TYPE": [
        "the date is stored as YYYY-MM-DD",
        "CREDIT_LIMIT is a decimal number",
        "the column type is integer",
        "store the timestamp in UTC",
        "the code is a varchar of length 10",
    ],
    "BUSINESS_RULE": [
        "if no transactions exist the amount is 0",
        "default the segment to UNKNOWN when it is missing",
        "negative amounts are not allowed",
        "the discount can never exceed the amount",
        "allowed values for SEGMENT are RETAIL, CORPORATE and SME",
    ],
    "OTHER": [
        "this story is part of the customer master release",
        "please refer to the attached document",
        "the job runs daily at midnight",
        "contact the data owner for questions",
        "the dashboard will use this table",
    ],
}
_STOP = set("a an the is are be to of for in on and or with as by from per it this that each every its".split())
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_]*|\d+")


def _features(text: str) -> list[str]:
    words = []
    for t in _TOKEN.findall(text):
        if t.isdigit():
            words.append("<NUM>")
        elif re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", t) and "_" in t or (t.isupper() and len(t) > 3):
            words.append("<COL>")
            words.extend(w.lower() for w in name_words(t))
        elif t.lower() not in _STOP:
            words.append(t.lower())
    return words + [f"{a}_{b}" for a, b in zip(words, words[1:], strict=False)]


class RuleClassifier:
    """Multinomial naive Bayes over words and word pairs, with Laplace smoothing."""

    def __init__(self, examples: dict[str, list[str]] | None = None):
        self.counts: dict[str, Counter] = defaultdict(Counter)
        self.docs: Counter = Counter()
        for label, texts in (examples or SEED).items():
            for t in texts:
                self.learn(t, label)

    def learn(self, text: str, label: str) -> None:
        self.counts[label].update(_features(text))
        self.docs[label] += 1

    def predict(self, text: str) -> tuple[str, float]:
        feats = _features(text)
        vocab = {f for c in self.counts.values() for f in c}
        total_docs = sum(self.docs.values())
        scores = {}
        for label, c in self.counts.items():
            denom = sum(c.values()) + len(vocab)
            scores[label] = math.log(self.docs[label] / total_docs) + sum(math.log((c[f] + 1) / denom) for f in feats)
        best = max(scores, key=scores.get)
        m = max(scores.values())
        probs = {k: math.exp(v - m) for k, v in scores.items()}
        return best, probs[best] / sum(probs.values())


def sentences(text: str) -> list[str]:
    out = []
    for part in re.split(r"(?<=[.!?])\s+|\n+|;\s+", text or ""):
        s = re.sub(r"^[\s\-*•\d.)]+", "", part).strip()
        if 12 <= len(s) <= 400:
            out.append(s)
    return out


COLUMN_KINDS = {"DIRECT_MAPPING", "DERIVED_COLUMN", "UNIQUE_KEY", "NOT_NULL", "PRECISION", "DATA_TYPE"}


def propose_rules(text: str, classifier: RuleClassifier | None = None, known_columns: list[str] | None = None) -> list[dict]:
    """Requirement sentences sorted into rule types, with the column each one is about. Only confident ones are kept."""
    clf = classifier or RuleClassifier()
    cols = {c.upper() for c in known_columns or []}
    seen, out = set(), []
    for s in sentences(text):
        if s.rstrip().endswith("?") or re.match(r"(?i)(can|could|should|shall|what|which|who|why|how|is|are|do|does)\b", s):
            continue  # a question is not a rule
        kind, p = clf.predict(s)
        if kind == "OTHER" or p < 0.55:
            continue
        idents = re.findall(r"\b[A-Z][A-Z0-9_]{2,}\b", s)
        target = next((t for t in idents if t in cols), None) if kind in COLUMN_KINDS else None
        if kind in COLUMN_KINDS and not target:
            continue  # a column rule must name a column of the target
        key = (kind, target, s.lower()[:80])
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "kind": kind,
                "target_column": target,
                "description": f"{kind.replace('_', ' ').capitalize()}{f' for {target}' if target else ''}: {s}",
                "evidence_quote": s[:300],
                "confidence": "MEDIUM" if p >= 0.8 else "LOW",
                "probability": round(p, 2),
            }
        )
    return out[:30]


# ----------------------------------------------------------------------------------------------- SQL explainer
_FUNC_WORDS = {
    "SUM": "the sum of",
    "COUNT": "the number of",
    "AVG": "the average of",
    "MIN": "the smallest",
    "MAX": "the largest",
    "UPPER": "upper-cased",
    "LOWER": "lower-cased",
    "TRIM": "trimmed",
    "LTRIM": "trimmed on the left",
    "RTRIM": "trimmed on the right",
    "ABS": "the absolute value of",
    "LENGTH": "the length of",
    "SUBSTRING": "part of",
}


def describe_expr(e: exp.Expression, depth: int = 0) -> str:
    """Plain words for one SQL expression (falls back to the SQL itself where words would not help)."""
    if depth > 6:
        return e.sql("duckdb")
    d = lambda x: describe_expr(x, depth + 1)  # noqa: E731
    if isinstance(e, exp.Alias):
        return d(e.this)
    if isinstance(e, exp.Paren):
        return d(e.this)
    if isinstance(e, exp.Column):
        return e.sql("duckdb")
    if isinstance(e, exp.Literal):
        return e.sql("duckdb")
    if isinstance(e, exp.Null):
        return "empty (NULL)"
    if isinstance(e, exp.Coalesce):
        alts = [d(x) for x in e.expressions]
        return f"{d(e.this)}, or {' or '.join(alts)} when that is empty"
    if isinstance(e, exp.Round):
        dec = e.args.get("decimals")
        inner = d(e.this)
        if isinstance(e.this, exp.Binary):
            inner = f"({inner})"
        return f"{inner} rounded to {dec.sql() if dec else 0} decimal(s)"
    if isinstance(e, exp.Cast):
        return f"{d(e.this)} as {e.to.sql('duckdb')}"
    if isinstance(e, exp.Count):
        inner = e.this
        if inner is None or isinstance(inner, exp.Star):
            return "the number of rows"
        return f"the number of {d(inner.this if isinstance(inner, exp.Distinct) else inner)}" + (
            " (distinct)" if isinstance(inner, exp.Distinct) else ""
        )
    if isinstance(e, (exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Upper, exp.Lower, exp.Trim, exp.Abs, exp.Length)):
        inner = d(e.this)
        if isinstance(e.this, (exp.Binary, exp.Coalesce)):
            inner = f"({inner})"
        return f"{_FUNC_WORDS.get(e.key.upper(), e.key.lower())} {inner}"
    if isinstance(e, exp.Sub):
        return f"{d(e.this)} minus {d(e.expression)}"
    if isinstance(e, exp.Add):
        return f"{d(e.this)} plus {d(e.expression)}"
    if isinstance(e, exp.Mul):
        return f"{d(e.this)} times {d(e.expression)}"
    if isinstance(e, exp.Div):
        return f"{d(e.this)} divided by {d(e.expression)}"
    if isinstance(e, exp.DPipe) or isinstance(e, exp.Concat):
        parts = e.expressions if isinstance(e, exp.Concat) else [e.this, e.expression]
        return "joined text of " + ", ".join(d(p) for p in parts)
    if isinstance(e, exp.Case):
        n = len(e.args.get("ifs") or [])
        default = e.args.get("default")
        return f"a value chosen by {n} condition(s)" + (f", otherwise {d(default)}" if default is not None else "")
    if isinstance(e, exp.If):
        return f"{d(e.args['true'])} when {e.this.sql('duckdb')}, otherwise {d(e.args['false']) if e.args.get('false') else 'empty'}"
    return e.sql("duckdb")


def _plain(sql: str) -> str:
    """SQL text with the quotes around plain names removed, for reading."""
    return re.sub(r'"([A-Za-z_][A-Za-z0-9_]*)"', r"\1", sql)


def _source(node: exp.Expression) -> str:
    """Plain words for a FROM / JOIN source: a table, or a filtered sub-select of one."""
    alias = node.alias
    if isinstance(node, exp.Table):
        name = _plain(node.this.sql("duckdb"))
        return name if not alias or alias.lower() == name.lower() else f"{name} (called {alias})"
    if isinstance(node, exp.Subquery) and isinstance(node.this, exp.Select):
        inner = node.this
        ifrm = inner.args.get("from") or inner.args.get("from_")
        star = len(inner.expressions) == 1 and isinstance(inner.expressions[0], exp.Star)
        if star and ifrm is not None and isinstance(ifrm.this, exp.Table) and not inner.args.get("joins") and not inner.args.get("group"):
            base = _source(ifrm.this)
            notes = [f"called {alias}"] if alias and alias.lower() != ifrm.this.name.lower() else []
            w = inner.args.get("where")
            if w is not None:
                notes.append(f"only rows where {_plain(w.this.unnest().sql('duckdb'))}")
            return base + (f" ({'; '.join(notes)})" if notes else "")
        return f"a sub-select{f' called {alias}' if alias else ''}"
    return _plain(node.sql("duckdb"))


def explain_sql(code: str) -> str:
    try:
        tree = sqlglot.parse_one(code, read="duckdb")
    except Exception as e:  # noqa: BLE001
        return f"The SQL does not parse, so it cannot be explained yet: {str(e).splitlines()[0][:300]}"
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None:
        return "This is not a SELECT statement."
    lines = []
    frm = select.args.get("from") or select.args.get("from_")
    base = _source(frm.this) if frm is not None else "no table"
    lines.append(f"It reads {base}.")
    for j in select.args.get("joins") or []:
        side = (j.args.get("side") or j.args.get("kind") or "INNER").upper()
        on = j.args.get("on")
        keep = (
            " (keeping every row of the first table, even without a match)"
            if side == "LEFT"
            else (" (only rows that match)" if side == "INNER" else "")
        )
        lines.append(
            f"It joins {_source(j.this)} with a {side} join" + (f" on {_plain(on.sql('duckdb'))}" if on is not None else "") + f"{keep}."
        )
    where = select.args.get("where")
    if where is not None:
        lines.append(f"It keeps only the rows where {_plain(where.this.sql('duckdb'))}.")
    group = select.args.get("group")
    if group is not None:
        g = _plain(group.sql("duckdb")[len("GROUP BY ") :])
        lines.append("It makes one row per group of the non-aggregated columns." if g.upper() == "ALL" else f"It makes one row per {g}.")
    having = select.args.get("having")
    if having is not None:
        lines.append(f"It keeps only the groups where {_plain(having.this.sql('duckdb'))}.")
    lines.append("Output columns:")
    for s in select.expressions:
        inner = s.this if isinstance(s, exp.Alias) else s
        body = _plain(describe_expr(inner))
        lines.append(f"• {s.alias_or_name}: copied from {body}" if isinstance(inner, exp.Column) else f"• {s.alias_or_name}: {body}")
    order = select.args.get("order")
    if order is not None:
        lines.append(f"Rows are sorted by {_plain(order.sql('duckdb')[len('ORDER BY ') :])}.")
    return "\n".join(lines)


def explain_python(code: str) -> str:
    ops = {
        "merge": "joins tables",
        "groupby": "groups rows",
        "agg": "aggregates",
        "fillna": "fills empty values",
        "round": "rounds numbers",
        "query": "filters rows",
        "drop_duplicates": "removes duplicates",
        "rename": "renames columns",
        "str.upper": "upper-cases text",
        "str.strip": "trims text",
        "astype": "changes types",
    }
    found = [w for k, w in ops.items() if re.search(rf"\.{re.escape(k)}\(", code)]
    return "The Python transform " + (", ".join(dict.fromkeys(found)) if found else "does not use the common pandas steps") + "."


# ----------------------------------------------------------------------------------------------- SQL fixer
def fix_sql(code: str, error: str, known_columns: list[str], known_tables: list[str] | None = None) -> tuple[str, str]:
    """(code, explanation). The code is unchanged when no confident fix is found."""
    err = error or ""
    m = (
        re.search(r'[Cc]olumn (?:with name )?"?([A-Za-z0-9_]+)"? (?:not found|does not exist)', err)
        or re.search(r'Referenced column "?([A-Za-z0-9_]+)', err)
        or re.search(r'does not have a column named "?([A-Za-z0-9_]+)', err)
    )
    if m and known_columns:
        bad = m.group(1)
        hit = best_match(bad, known_columns, cutoff=0.6) or (
            (lambda c: (c[0], 0.6) if c else None)(
                difflib.get_close_matches(bad.upper(), [c.upper() for c in known_columns], n=1, cutoff=0.6)
            )
        )
        if hit:
            real = next((c for c in known_columns if c.upper() == hit[0].upper()), hit[0])
            return re.sub(
                rf"\b{re.escape(bad)}\b", real, code
            ), f"'{bad}' is not a column; the closest known column is '{real}'. Replaced it."
    m = re.search(r'Table (?:with name )?"?([A-Za-z0-9_.]+)"? does not exist', err)
    if m and known_tables:
        bad = m.group(1)
        hit = best_match(bad, known_tables, cutoff=0.6)
        if hit:
            return re.sub(rf"\b{re.escape(bad)}\b", hit[0], code), f"'{bad}' is not a dataset; the closest is '{hit[0]}'. Replaced it."
    if re.search(r"must appear in the GROUP BY clause|must be part of an aggregate function", err):
        try:
            tree = sqlglot.parse_one(code, read="duckdb")
            sel = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
            if sel is not None:
                sel.set("group", exp.Group(expressions=[exp.var("ALL")]))
                return sel.sql(
                    "duckdb", pretty=True
                ), "A column is neither grouped nor aggregated: GROUP BY ALL groups by every non-aggregated column."
        except Exception:  # noqa: BLE001
            pass
    try:
        sqlglot.parse_one(code, read="duckdb")
    except sqlglot.errors.ParseError as pe:
        info = (pe.errors or [{}])[0]
        where = f" near line {info.get('line')}, column {info.get('col')}" if info.get("line") else ""
        if code.count("(") != code.count(")"):
            return (
                code,
                f"The SQL does not parse{where}: the brackets do not pair up ({code.count('(')} opening, {code.count(')')} closing).",
            )
        if code.count("'") % 2:
            return code, f"The SQL does not parse{where}: a quote (') is not closed. Check the text values."
        return code, f"The SQL does not parse{where}: {info.get('description', str(pe))[:200]}"
    return code, "No confident fix found. The error was: " + err[:400]


# ----------------------------------------------------------------------------------------------- failure patterns
def _num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _as_date(v):
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d.%m.%Y", "%Y%m%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(v).strip(), fmt).date()
        except ValueError:
            continue
    return None


def value_patterns(diffs: list[dict]) -> list[str]:
    """Known patterns in (expected, actual) pairs, each stated with how many samples show it."""
    pairs = [(d.get("expected"), d.get("actual")) for d in diffs]
    n = len(pairs)
    if not n:
        return []
    out = []

    def say(k: int, text: str) -> None:
        if k:
            out.append(f"{k} of {n} sampled values: {text}")

    nums = [(_num(e), _num(a)) for e, a in pairs]
    both = [(e, a) for e, a in nums if e is not None and a is not None]
    if both:
        deltas = [round(a - e, 6) for e, a in both]
        say(
            sum(1 for e, a in both if e != 0 and abs(a - e) <= 0.011 and abs(a - e) > 0),
            "differ by at most 0.01 (rounding at a different step or to fewer decimals)",
        )
        say(sum(1 for e, a in both if e not in (0, None) and a == -e), "have the opposite sign")
        for k in (10, 100, 1000):
            say(
                sum(1 for e, a in both if e and (abs(a - e * k) < 1e-6 or abs(a * k - e) < 1e-6)),
                f"are {k} times too big or too small (a unit or scale mix-up)",
            )
        common = Counter(deltas).most_common(1)[0]
        if common[1] >= 2 and common[0] != 0:
            say(common[1], f"are off by the same amount ({common[0]:+g}), which points at one added or missing component")
    say(sum(1 for e, a in pairs if e in (None, "", "None") and _num(a) == 0), "are 0 in the target where the expected value is empty")
    say(
        sum(1 for e, a in pairs if _num(e) == 0 and a in (None, "", "None")),
        "are empty in the target where 0 is expected (a missing default)",
    )
    txt = [(str(e), str(a)) for e, a in pairs if e is not None and a is not None and _num(e) is None]
    say(sum(1 for e, a in txt if e != a and e.upper() == a.upper()), "differ only in upper/lower case")
    say(sum(1 for e, a in txt if e != a and e.strip() == a.strip()), "differ only by leading or trailing spaces")
    say(
        sum(1 for e, a in txt if e != a and e.strip().upper() == a.strip().upper() and e.strip() != a.strip() and e.upper() != a.upper()),
        "differ by spaces and case together",
    )
    say(sum(1 for e, a in txt if len(a) < len(e) and e.startswith(a) and a), "are cut short (truncated)")
    say(sum(1 for e, a in txt if e != a and _as_date(e) and _as_date(e) == _as_date(a)), "are the same date written in a different format")
    return out
