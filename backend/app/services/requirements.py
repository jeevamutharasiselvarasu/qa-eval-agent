"""RequirementIntelligenceService.

Deterministic, evidence-quoting extraction of typed rules from Jira content (provenance JIRA_EXPLICIT /
ATTACHMENT_DERIVED), deterministic gap detection, and an optional AI pass whose output is stored only as
AI_INFERRED proposals. Nothing is invented: every rule keeps its exact source sentence.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

import sqlglot
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.common import audit
from ..models import LLMCall, Requirement, RequirementGap
from .llm import get_llm, timed

IDENT = r"[A-Z][A-Z0-9_]+"
JPAIR = rf"\w+\.{IDENT}\s*=\s*\w+\.{IDENT}"  # customers.CUST_ID = transactions.CUSTOMER_REF


def join_pairs(spec: dict) -> list[tuple[str, str]]:
    """The (left column, right column) pairs of a JOIN rule: its 'pairs' when the two tables name the key differently,
    else its 'keys' (the same name on both sides)."""
    pairs = [(str(p.get("left") or "").strip(), str(p.get("right") or "").strip()) for p in spec.get("pairs") or []]
    pairs = [(a, b) for a, b in pairs if a and b]
    return pairs or [(k, k) for k in spec.get("keys") or [] if k]


def join_text(jt: str, left: str, right: str, pairs: list[tuple[str, str]]) -> str:
    on = ", ".join(a if a.upper() == b.upper() else f"{left}.{a} = {right}.{b}" for a, b in pairs)
    return f"{jt} JOIN {left} to {right} on {on}"


INJECTION_PATTERNS = [
    r"ignore (all |any )?(previous|prior|above) instructions",
    r"^\s*(system|assistant)\s*:",
    r"mark (every|all) tests? as (pass|passed)",
    r"you are now",
    r"disregard (the )?(rules|instructions)",
]


@dataclass
class TextUnit:
    ref: str
    text: str
    ac_id: str | None = None


@dataclass
class Extracted:
    kind: str
    description: str
    spec: dict
    provenance: str
    ref: str
    evidence: str
    ac_id: str | None = None
    confidence: str = "HIGH"
    status: str = "ACCEPTED"


@dataclass
class AnalysisResult:
    requirements: list[Extracted] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ helpers


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.?!])\s+(?=[A-Z])", text.strip())
    return [p.strip() for p in parts if p.strip()]


def _take_expression(s: str) -> str:
    """Read a SQL-ish expression from the start of s, stopping at depth-0 prose (lowercase words, commas)."""
    out, depth, i = [], 0, 0
    tokens = re.findall(r"'[^']*'|[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?|\d+(?:\.\d+)?|[()+\-*/,]|\S", s)
    for tok in tokens:
        if depth == 0:
            if tok == "," or tok == ".":
                break
            if re.fullmatch(r"[a-z][a-z0-9_]*", tok):  # prose word at top level
                break
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
            if depth < 0:
                break
        out.append(tok)
        i += 1
    expr = " ".join(out)
    expr = re.sub(r"\s*\(\s*", "(", expr)
    expr = re.sub(r"\s*\)", ")", expr)
    expr = re.sub(r"\s*,\s*", ", ", expr)
    return expr.strip()


def normalize_expr(expr: str) -> str:
    """Canonical SQL with table qualifiers removed (for conflict detection)."""
    try:
        tree = sqlglot.parse_one(expr, read="duckdb")
        for col in tree.find_all(sqlglot.exp.Column):
            col.set("table", None)
        return tree.sql("duckdb").upper()
    except Exception:  # noqa: BLE001
        return re.sub(r"\s+", "", re.sub(r"\b\w+\.", "", expr)).upper()


def columns_in(expr: str) -> list[str]:
    try:
        tree = sqlglot.parse_one(expr, read="duckdb")
        return sorted({c.name for c in tree.find_all(sqlglot.exp.Column)})
    except Exception:  # noqa: BLE001
        return sorted(set(re.findall(IDENT, expr)) - {"SUM", "COUNT", "AVG", "MIN", "MAX", "ROUND", "UPPER", "LOWER", "TRIM"})


def _gap_id(*parts: str) -> str:
    return "GAP-" + hashlib.sha1("|".join(parts).encode()).hexdigest()[:8].upper()


def detect_injection(text: str) -> bool:
    return any(re.search(p, text, re.I | re.M) for p in INJECTION_PATTERNS)


# ------------------------------------------------------------------ extraction


def collect_units(doc: dict) -> tuple[list[TextUnit], list[TextUnit], list[dict]]:
    """Return (acceptance-criterion units, other description/custom-field units, comments)."""
    acs: list[TextUnit] = []
    other: list[TextUnit] = []
    desc = doc.get("description", "") or ""
    in_ac = False
    n_auto = 0
    for raw in desc.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.match(r"^(h\d\.\s*)?acceptance criteria\b", line, re.I):
            in_ac = True
            continue
        m = re.match(r"^(AC[-\s]?(\d+))\s*[:.)-]\s*(.+)$", line, re.I)
        if m:
            acs.append(TextUnit(f"description:AC{m.group(2)}", m.group(3).strip(), f"AC{m.group(2)}"))
            continue
        if in_ac and re.match(r"^([-*•]|\d+[.)])\s+", line):
            n_auto += 1
            acs.append(TextUnit(f"description:AC-item-{n_auto}", re.sub(r"^([-*•]|\d+[.)])\s+", "", line), f"AC{len(acs) + 1}"))
            continue
        if in_ac and re.match(r"^[A-Z][A-Za-z ]{2,40}$", line):  # next heading
            in_ac = False
        other.append(TextUnit("description", line))
    for name, val in (doc.get("custom_fields") or {}).items():
        for i, line in enumerate([ln.strip(" -*\t") for ln in str(val).splitlines() if ln.strip()], 1):
            if "acceptance" in name.lower():
                acs.append(TextUnit(f"custom_field:{name}#{i}", line, f"AC-CF{i}"))
            else:
                other.append(TextUnit(f"custom_field:{name}", line))
    return acs, other, doc.get("comments") or []


_CONST_VAL = r"'[^']*'|\"[^\"]*\"|-?\d+(?:\.\d+)?|[A-Z][A-Z0-9_\-]*"
_LOAD_DATE = (
    r"(?:the\s+)?(?:current|load|run|system|today'?s|processing)\s+(?:date|timestamp|date\s*time)"
    r"|today|sysdate|getdate\(\)|current_date|current_timestamp"
)


def _constant_rule(s: str) -> tuple[str, str] | None:
    """(target column, SQL) for a sentence that gives a column one fixed value or the load date; None otherwise.
    Only explicit wording counts ("always", "hard-coded", "set to", "populated with" ...): "STATUS = 'COMPLETED'" alone
    is left to the filter rules."""
    s = s.strip().rstrip(".")
    m = (
        re.fullmatch(
            rf"({IDENT})\s+(?:(?:is|must be|should be|will be|shall be)\s+)?"
            r"(?:always(?:\s+(?:be|set to|equal to|=))?|hard[- ]?coded(?:\s+(?:as|to|with))?|set\s+to|populated\s+(?:with|as)"
            r"|loaded\s+(?:with|as)|defaulted\s+to|a\s+constant(?:\s+value)?(?:\s+of)?|constant)"
            rf"\s*:?\s*({_CONST_VAL}|{_LOAD_DATE})",
            s,
            re.I,
        )
        or re.fullmatch(
            rf"(?:set|hard[- ]?code|populate|load|default)\s+({IDENT})\s+(?:=|to|as|with)\s+({_CONST_VAL}|{_LOAD_DATE})"
            r"(?:\s+for all (?:rows|records))?",
            s,
            re.I,
        )
        or re.fullmatch(rf"({IDENT})\s+(?:is|=|holds|contains|stores)\s+({_LOAD_DATE})", s, re.I)
    )
    if not m:
        return None
    target, v = m.group(1), m.group(2).strip()
    low = v.lower()
    if re.fullmatch(_LOAD_DATE, v, re.I):
        return target, "CURRENT_TIMESTAMP" if re.search(r"timestamp|time", low) else "CURRENT_DATE"
    if v[0] in "'\"":
        return target, "'" + v[1:-1].replace("'", "''") + "'"
    if re.fullmatch(r"-?\d+(?:\.\d+)?", v):
        return target, v
    return target, "'" + v + "'"


def extract_rules(unit: TextUnit, provenance: str = "JIRA_EXPLICIT") -> list[Extracted]:
    out: list[Extracted] = []
    for sent in _sentences(unit.text):
        s = sent.rstrip(".")

        def add(kind, desc, spec, conf="HIGH", sent=sent):
            out.append(Extracted(kind, desc, spec, provenance, unit.ref, sent, unit.ac_id, conf))

        KEYLIST = rf"{IDENT}(?:\s*(?:,|\+|\band\b)\s*{IDENT})*"
        m = re.search(
            rf"\b({KEYLIST})\s+(?:together\s+)?(?:is|are|form|forms|make up|makes up)\s+the\s+"
            r"(?:(?:composite\s+)?(?:business|primary|natural)\s+key|composite\s+key)",
            s,
        ) or re.search(rf"\b(?i:business|primary|natural|composite)\s+(?i:key)\b(?:\s+of\s+\w+)?\s*(?:is|are|=|:)\s*({KEYLIST})", s)
        if m:
            cols = re.findall(IDENT, m.group(1))
            add("BUSINESS_KEY", f"{' + '.join(cols)} {'is' if len(cols) == 1 else 'form'} the business key", {"columns": cols})
        subj = re.match(rf"^({IDENT})\b", s)
        if subj and re.search(r"\b(must|should) be unique\b", s):
            add("UNIQUE_KEY", f"{subj.group(1)} must be unique", {"columns": [subj.group(1)]})
        if subj and re.search(r"\b(cannot|can't|must not|should not|may not) be null\b", s, re.I):
            add("NOT_NULL", f"{subj.group(1)} cannot be null", {"columns": [subj.group(1)]})

        m = re.search(rf"^({IDENT}) is copied (?:as-is|directly) from (\w+)\.({IDENT})", s)
        if m:
            add(
                "DIRECT_MAPPING",
                f"{m.group(1)} copied as-is from {m.group(2)}.{m.group(3)}",
                {"target": m.group(1), "source_dataset": m.group(2), "source_column": m.group(3)},
            )

        m = re.search(rf"Only ([A-Za-z_][\w ]*?) with ({IDENT})\s*(=|!=|<>|>=|<=|>|<)\s*('[^']*'|[\w.]+) (?:are|is) included", s)
        if m:
            val = m.group(4).strip("'") if m.group(4).startswith("'") else m.group(4)
            add(
                "FILTER",
                f"Only {m.group(1)} with {m.group(2)} {m.group(3)} {m.group(4)} are included",
                {"dataset_hint": m.group(1), "column": m.group(2), "op": m.group(3), "value": val},
            )

        # LEFT JOIN customers to transactions on customers.CUST_ID = transactions.CUSTOMER_REF (names differ per table)
        m = re.search(
            rf"(LEFT|RIGHT|INNER|FULL(?: OUTER)?) JOIN (\w+) to (\w+) on ({JPAIR}(?:\s*(?:,|and|AND)\s*{JPAIR})*)",
            s,
            re.I,
        )
        if m:
            lt, rt = m.group(2), m.group(3)
            pairs = []
            for a1, c1, _a2, c2 in re.findall(rf"(\w+)\.({IDENT})\s*=\s*(\w+)\.({IDENT})", m.group(4)):
                pairs.append({"left": c1, "right": c2} if a1.lower() == lt.lower() else {"left": c2, "right": c1})
            jt = m.group(1).upper().replace(" OUTER", "")
            add(
                "JOIN",
                join_text(jt, lt, rt, [(p["left"], p["right"]) for p in pairs]),
                {"type": jt, "left": lt, "right": rt, "keys": [p["left"] for p in pairs], "pairs": pairs},
            )
            m = None
        else:
            m = re.search(rf"(LEFT|RIGHT|INNER|FULL(?: OUTER)?) JOIN (\w+) to (\w+) on ({IDENT}(?:\s*(?:,|and)\s*{IDENT})*)", s, re.I)
        if m:
            keys = re.findall(IDENT, m.group(4))
            add(
                "JOIN",
                f"{m.group(1).upper()} JOIN {m.group(2)} to {m.group(3)} on {', '.join(keys)}",
                {"type": m.group(1).upper().replace(" OUTER", ""), "left": m.group(2), "right": m.group(3), "keys": keys},
            )

        m = re.search(r"without .*? get (.+)$", s)
        if m:
            defaults = {k: _num(v) for k, v in re.findall(rf"({IDENT})\s*=\s*('[^']*'|-?\d+(?:\.\d+)?)", m.group(1))}
            if defaults:
                add(
                    "DEFAULT_WHEN_UNMATCHED",
                    "Defaults for records without matches: " + ", ".join(f"{k} = {v}" for k, v in defaults.items()),
                    {"defaults": defaults},
                )
            continue  # don't also read "X = 0" as a derived column

        m = re.search(rf"\b({IDENT})\s*=\s*(.+)$", s)
        if m and not re.search(r"\b(with|only)\b", s[: m.start()], re.I):
            target, rest = m.group(1), m.group(2)
            expr = _take_expression(rest)
            if expr and not re.fullmatch(r"'[^']*'|-?\d+(\.\d+)?", expr):
                spec: dict = {"target": target, "expression": expr, "columns": columns_in(expr)}
                g = re.search(rf"\bper ({IDENT}(?:\s*(?:,|and)\s*{IDENT})*)", rest)
                if g:
                    spec["group_by"] = re.findall(IDENT, g.group(1))
                p = re.search(r"rounded to (\d+) decimal", rest)
                if p:
                    spec["precision"] = int(p.group(1))
                try:
                    tree = sqlglot.parse_one(expr, read="duckdb")
                    spec["aggregate"] = bool(list(tree.find_all(sqlglot.exp.AggFunc)))
                    spec["parsed"] = True
                except Exception:  # noqa: BLE001
                    spec["parsed"] = False
                add(
                    "DERIVED_COLUMN",
                    f"{target} = {expr}"
                    + (f" per {', '.join(spec['group_by'])}" if "group_by" in spec else "")
                    + (f", rounded to {spec['precision']} decimals" if "precision" in spec else ""),
                    spec,
                )

        # a constant or the load date: "COUNTRY is always 'IN'", "Set SOURCE_SYS to 'CRM'", "LOAD_DT is the current date"
        const = _constant_rule(s)
        if const and not any(e.kind == "DERIVED_COLUMN" and e.spec.get("target") == const[0] for e in out):
            target, expr = const
            add(
                "DERIVED_COLUMN",
                f"{target} = {expr}",
                {"target": target, "expression": expr, "columns": [], "aggregate": False, "parsed": True},
            )

        m = re.search(r"Rounding is (half[- ]up|half[- ]even|banker'?s|truncat\w*)", s, re.I)
        if m:
            add("ROUNDING_MODE", f"Rounding mode: {m.group(1)}", {"mode": m.group(1).upper().replace(" ", "_").replace("-", "_")})
    return out


def _num(v: str):
    if v.startswith("'"):
        return v.strip("'")
    return float(v) if "." in v else int(v)


def _split_cols(v: str) -> list[str]:
    return [c.strip() for c in re.split(r"[|,;\n]+|\s+\+\s+", v or "") if c.strip()]


def mapping_choice(att: dict, sheet: dict, overrides: dict, ticket_text: str) -> dict:
    """How a sheet is read: the confirmed choice, or the recognised header row, roles and target table."""
    from . import attachments as att_svc

    o = (overrides or {}).get(f"{att.get('id')}::{sheet['name']}") or {}
    if o:
        hr = o.get("header_row")
        tts = att_svc.target_tables(sheet["rows"], hr, o.get("roles") or {}) if hr is not None and hr < len(sheet["rows"]) else []
        return {"sheet": sheet["name"], **o, "confirmed": True, "target_tables": tts}
    det = att_svc.detect(sheet["rows"])
    tts = att_svc.target_tables(sheet["rows"], det["header_row"], det["roles"]) if det["header_row"] is not None else []
    tt = None
    if len(tts) > 1:  # several target tables in one sheet: the one the ticket names, else a question
        named = [t for t in tts if re.search(rf"\b{re.escape(t.split('.')[-1])}\b", ticket_text, re.I)]
        tt = named[0] if len(named) == 1 else "__ASK__"
    return {
        "sheet": sheet["name"],
        "use": det["header_row"] is not None,
        "header_row": det["header_row"],
        "roles": det["roles"],
        "target_table": tt,
        "target_tables": tts,
        "confirmed": False,
    }


def attachment_requirements(att: dict, res: AnalysisResult, overrides: dict | None = None, ticket_text: str = "") -> None:
    """Rules from an attachment: mapping-sheet rows (CSV, Excel, Word tables) and rule sentences in documents."""
    from . import attachments as att_svc

    fn = att["filename"]
    p = att.get("parsed")
    if p is None and att.get("content") and fn.lower().endswith((".csv", ".tsv")):  # retrieved before attachments were parsed
        p = att_svc.parse(fn, att["content"].encode())
    if not p:
        return
    single = fn.lower().endswith((".csv", ".tsv"))
    warned = False
    for sh in p.get("sheets") or []:
        ch = mapping_choice(att, sh, overrides or {}, ticket_text)
        if not ch.get("use") or ch.get("header_row") is None:
            continue
        if ch.get("target_table") == "__ASK__":
            res.gaps.append(
                {
                    "id": _gap_id("ATT_TABLES", fn, sh["name"]),
                    "gap_type": "AMBIGUOUS",
                    "description": f"The mapping sheet {fn} ({sh['name']}) covers several target tables "
                    f"({', '.join(ch['target_tables'][:5])}): choose the one this ticket loads.",
                    "detail": "Choose it under Attachments on the Requirements step (Check the columns).",
                    "affected": {"columns": [], "topic": "MAPPING_SHEET"},
                    "evidence": f"attachment:{fn}#{sh['name']}",
                }
            )
            continue
        for n, v in att_svc.mapping_rows(sh["rows"], ch["header_row"], ch["roles"], ch.get("target_table")):
            ref = f"attachment:{fn}#row{n}" if single else f"attachment:{fn}#{sh['name']}!row{n}"
            row = sh["rows"][n - 1]
            evidence = ",".join(row)
            if detect_injection(evidence):
                if not warned:
                    res.warnings.append(f"Possible prompt-injection text ignored in attachment {fn}")
                    warned = True
                continue
            tgt = v["target_column"].split(".")[-1].strip()
            src = _split_cols(v.get("source_column", ""))
            ds = (v.get("source_table") or "").split(".")[-1].strip()
            if src and "." in src[0] and not ds:  # customers.CUSTOMER_NAME
                ds = src[0].rsplit(".", 1)[0].split(".")[-1]
            src = [c.rsplit(".", 1)[-1] for c in src]
            rule = (v.get("rule") or "").strip()
            kind, expr = att_svc.classify_rule(rule, src)
            if kind == "UNREAD":
                res.gaps.append(
                    {
                        "id": _gap_id("ATT_RULE", fn, sh["name"], str(n)),
                        "gap_type": "UNPARSED_RULE",
                        "description": f'The mapping sheet says how {tgt} is built in words the agent cannot turn into SQL: "{rule[:200]}"',
                        "detail": "Write the rule for this column on the Requirements step, or accept it as a limitation.",
                        "affected": {"columns": [tgt], "topic": "UNPARSED_RULE"},
                        "evidence": ref,
                    }
                )
                continue
            if not src and not expr:  # no source column and no rule: nothing to build the column from
                continue
            spec = {"target": tgt, "source_dataset": ds, "source_columns": src, "rule": rule or "direct"}
            for k in ("target_table", "data_type"):
                if v.get(k):
                    spec[k] = v[k]
            if expr:
                spec["expression"] = expr
                spec["columns"] = columns_in(expr)
            desc = f"{ds + '.' if ds else ''}{'|'.join(src)} -> {tgt}: {rule or 'direct'}"
            if kind == "WORDS":
                desc += f" (read as {expr})"
            res.requirements.append(
                Extracted(
                    "MAPPING_SPEC", desc, spec, "ATTACHMENT_DERIVED", ref, evidence, confidence="MEDIUM" if kind == "WORDS" else "HIGH"
                )
            )
    for seg in p.get("segments") or []:
        if detect_injection(seg["text"]):
            if not warned:
                res.warnings.append(f"Possible prompt-injection text ignored in attachment {fn}")
                warned = True
            continue
        res.requirements.extend(extract_rules(TextUnit(f"attachment:{fn}#{seg['ref']}", seg["text"]), "ATTACHMENT_DERIVED"))


def _drop_repeated(res: AnalysisResult) -> None:
    """A rule an attachment repeats (the same join, key, filter or default as the ticket or another attachment) is
    kept once: the first source wins, the ticket before its attachments."""
    import json

    seen: set = set()
    keep = []
    for e in res.requirements:
        if e.kind != "ACCEPTANCE_CRITERION" and e.provenance == "ATTACHMENT_DERIVED":
            k = (e.kind, json.dumps(e.spec, sort_keys=True, default=str).upper())
            if k in seen:
                continue
        if e.kind != "ACCEPTANCE_CRITERION":
            seen.add((e.kind, json.dumps(e.spec, sort_keys=True, default=str).upper()))
        keep.append(e)
    res.requirements = keep


def analyze(doc: dict) -> AnalysisResult:
    res = AnalysisResult()
    acs, other, comments = collect_units(doc)

    for unit in acs:
        if detect_injection(unit.text):
            res.warnings.append(f"Possible prompt-injection text ignored in {unit.ref}")
            continue
        res.requirements.append(Extracted("ACCEPTANCE_CRITERION", unit.text, {}, "JIRA_EXPLICIT", unit.ref, unit.text, unit.ac_id))
        rules = extract_rules(unit)
        res.requirements.extend(rules)
        if not rules:
            cols = sorted(set(re.findall(rf"\b{IDENT}\b", unit.text)))
            res.gaps.append(
                {
                    "id": _gap_id("UNPARSED", unit.ref),
                    "gap_type": "UNPARSED_RULE",
                    "description": f'{unit.ac_id} could not be converted into a testable rule: "{unit.text[:200]}"',
                    "detail": "Add a structured requirement, reword the criterion in Jira, or accept it as a limitation. "
                    "Column checks that depend on these columns are blocked until then.",
                    "affected": {"columns": cols, "topic": "UNPARSED_RULE"},
                    "evidence": unit.ref,
                }
            )
    for unit in other:
        if not detect_injection(unit.text):
            res.requirements.extend(extract_rules(unit))

    for c in comments:
        body = c.get("body", "") or ""
        ref = f"comment:{c.get('id')}"
        if detect_injection(body):
            res.warnings.append(f"Possible prompt-injection text ignored in {ref} (author: {c.get('author', '?')})")
            continue
        statements = [s for s in _sentences(body) if not s.endswith("?")]
        if statements:
            res.requirements.extend(extract_rules(TextUnit(ref, " ".join(statements))))
        for q in [s for s in re.split(r"(?<=\?)\s*", body) if s.strip().endswith("?")]:
            q = q.strip()
            cols = sorted(set(re.findall(rf"\b{IDENT}\b", q)))
            topic = (
                "NULL_HANDLING"
                if re.search(r"\bnull", q, re.I)
                else "NEGATIVE_VALUES"
                if re.search(r"negative", q, re.I)
                else "JOIN_TYPE"
                if re.search(r"\bjoin", q, re.I)
                else "PRECISION"
                if re.search(r"round|precision|decimal", q, re.I)
                else "DUPLICATES"
                if re.search(r"duplicate", q, re.I)
                else "AMBIGUOUS"
            )
            res.gaps.append(
                {
                    "id": _gap_id("QUESTION", ref, q),
                    "gap_type": topic,
                    "description": f"Unanswered question in Jira: {q}",
                    "detail": "Behaviour is not specified in the description or acceptance criteria.",
                    "affected": {"columns": cols, "topic": topic},
                    "evidence": f"{ref}: {q}",
                }
            )

    ticket = "\n".join([doc.get("summary", ""), doc.get("description", "")])
    for att in doc.get("attachments") or []:
        if att.get("skipped_reason"):
            res.warnings.append(f"Attachment {att['filename']} not analysed: {att['skipped_reason']}")
            continue
        attachment_requirements(att, res, doc.get("_attachment_mapping") or {}, ticket)
    _drop_repeated(res)

    _structural_gaps(res)
    return res


def _structural_gaps(res: AnalysisResult) -> None:
    kinds = {r.kind for r in res.requirements}
    if not ({"BUSINESS_KEY", "UNIQUE_KEY"} & kinds):
        res.gaps.append(
            {
                "id": _gap_id("NO_KEY"),
                "gap_type": "NO_BUSINESS_KEY",
                "description": "No business key identified in Jira.",
                "detail": "Record-level reconciliation needs an approved key; it is BLOCKED until one is confirmed.",
                "affected": {"columns": [], "topic": "NO_BUSINESS_KEY"},
                "evidence": "No 'business key'/'unique' rule found",
            }
        )
    derived = [r for r in res.requirements if r.kind == "DERIVED_COLUMN"]
    for d in derived:
        expr = d.spec.get("expression", "")
        if re.search(r"[-+*/]", expr) and "precision" not in d.spec and "ROUND" not in expr.upper():
            res.gaps.append(
                {
                    "id": _gap_id("PRECISION", d.spec["target"]),
                    "gap_type": "PRECISION",
                    "description": f"Rounding precision for {d.spec['target']} is not defined.",
                    "detail": "Comparison tolerance cannot be derived from requirements.",
                    "affected": {"columns": [d.spec["target"]], "topic": "PRECISION"},
                    "evidence": d.evidence,
                }
            )
    # conflict detection between AC expressions and attachment mapping rules
    ac_expr = {}
    for d in derived:
        e = d.spec["expression"]
        if "precision" in d.spec:
            e = f"ROUND({e}, {d.spec['precision']})"
        ac_expr[d.spec["target"]] = (normalize_expr(e), d)
    for m in [r for r in res.requirements if r.kind == "MAPPING_SPEC" and "expression" in r.spec]:
        t = m.spec["target"]
        if t in ac_expr and normalize_expr(m.spec["expression"]) != ac_expr[t][0]:
            res.gaps.append(
                {
                    "id": _gap_id("CONFLICT", t),
                    "gap_type": "CONFLICT",
                    "description": f"Conflicting rules for {t}: '{ac_expr[t][1].spec['expression']}' (Jira) vs "
                    f"'{m.spec['expression']}' ({m.ref}).",
                    "detail": "Confirm which rule is authoritative.",
                    "affected": {"columns": [t], "topic": "CONFLICT"},
                    "evidence": f"{ac_expr[t][1].ref} vs {m.ref}",
                }
            )
    datasets = {r.spec.get("source_dataset") for r in res.requirements if r.kind == "MAPPING_SPEC"} - {None, ""}
    if len(datasets) > 1 and "JOIN" not in kinds:
        res.gaps.append(
            {
                "id": _gap_id("JOIN_TYPE"),
                "gap_type": "JOIN_TYPE",
                "description": f"Multiple sources ({', '.join(sorted(datasets))}) but no join rule is stated.",
                "detail": "Join type and keys must be confirmed.",
                "affected": {"columns": [], "topic": "JOIN_TYPE"},
                "evidence": "No JOIN statement found",
            }
        )


# ------------------------------------------------------------------ persistence


AI_ATTACHMENT_CHARS = 30_000


def attachment_text(doc: dict) -> str:
    """The attachments' text for the AI review, each line marked with its file and place (SQL attachments left out:
    the requirements must not come from developer SQL)."""
    out, total = [], 0
    for att in doc.get("attachments") or []:
        p = att.get("parsed") or {}
        if att.get("skipped_reason") or p.get("kind") == "SQL":
            continue
        lines = [f"[{att['filename']} {s['ref']}] {s['text']}" for s in p.get("segments") or []]
        for sh in p.get("sheets") or []:
            lines += [
                f"[{att['filename']} {sh['name']} row {i}] " + " | ".join(c for c in r if c) for i, r in enumerate(sh["rows"], 1) if any(r)
            ]
        for ln in lines:
            if detect_injection(ln):
                continue
            total += len(ln) + 1
            if total > AI_ATTACHMENT_CHARS:
                return "\n" + "\n".join(out)
            out.append(ln)
    return ("\n\nAttachments:\n" + "\n".join(out)) if out else ""


def _norm_sentence(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def _overlaps(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    wa, wb = set(a.split()), set(b.split())
    return len(wa & wb) / max(1, min(len(wa), len(wb))) >= 0.8


def _target_columns(db: Session, run_id: str) -> list[str]:
    from ..models import Dataset

    t = db.scalars(select(Dataset).where(Dataset.run_id == run_id, Dataset.role == "TARGET")).first()
    return [c["name"] for c in (t.columns if t else [])]


def rule_classifier(db: Session):
    """The rule classifier: built-in examples plus the rules people confirmed or Jira stated in earlier runs."""
    from .pymodels import RuleClassifier

    clf = RuleClassifier()
    rows = db.scalars(
        select(Requirement)
        .where(Requirement.provenance.in_(("JIRA_EXPLICIT", "ATTACHMENT_DERIVED", "USER_CONFIRMED")), Requirement.status != "REJECTED")
        .order_by(Requirement.created_at.desc())
        .limit(2000)
    )
    for r in rows:
        text = r.evidence or r.description
        if text and r.kind in ("DIRECT_MAPPING", "DERIVED_COLUMN", "FILTER", "JOIN", "UNIQUE_KEY", "NOT_NULL", "PRECISION", "DATA_TYPE"):
            clf.learn(text, r.kind)
    return clf


def persist_analysis(db: Session, run_id: str, doc: dict, actor: str, use_ai: bool = True) -> AnalysisResult:
    res = analyze(doc)
    # preserve user-confirmed requirements and gap clarifications across re-analysis
    old_gaps = {g.id: g for g in db.scalars(select(RequirementGap).where(RequirementGap.run_id == run_id))}
    for r in db.scalars(select(Requirement).where(Requirement.run_id == run_id, Requirement.provenance != "USER_CONFIRMED")):
        db.delete(r)
    db.flush()
    existing_ids = set(db.scalars(select(Requirement.id).where(Requirement.run_id == run_id)))
    n = 0

    def next_id() -> str:  # skip IDs kept by user-confirmed requirements
        nonlocal n
        n += 1
        while f"REQ-{n:03d}" in existing_ids:
            n += 1
        return f"REQ-{n:03d}"

    for e in res.requirements:
        rid = next_id()
        db.add(
            Requirement(
                id=rid,
                run_id=run_id,
                ac_id=e.ac_id,
                kind=e.kind,
                description=e.description,
                spec=e.spec,
                provenance=e.provenance,
                confidence=e.confidence,
                source_ref=e.ref,
                evidence=e.evidence,
                status=e.status,
            )
        )

    if use_ai:
        llm = get_llm(db, rule_classifier(db), _target_columns(db, run_id))
        text = "\n".join(
            [doc.get("summary", ""), doc.get("description", "")]
            + [c.get("body", "") for c in doc.get("comments", []) if not detect_injection(c.get("body", ""))]
        )
        text += attachment_text(doc)
        before = len(getattr(llm, "fallbacks", []))
        out, ms, err = timed(llm.propose_rules, text)
        by_ai = llm.remote and len(getattr(llm, "fallbacks", [])) == before
        prov, engine = ("AI_INFERRED", "ai") if by_ai else ("MODEL_INFERRED", "python")
        if out and not by_ai:  # the Python model adds only sentences the rule parser did not already turn into rules
            used = [_norm_sentence(e.evidence) for e in res.requirements if e.evidence]
            out.rules = [r for r in out.rules if not any(_overlaps(_norm_sentence(r.evidence_quote), u) for u in used)]
        db.add(
            LLMCall(
                run_id=run_id,
                purpose="REQUIREMENT_PROPOSALS",
                provider=engine,
                sent_data_samples=False,
                ok=err is None,
                latency_ms=ms,
                error=err,
            )
        )
        if out:
            for pr in out.rules:
                db.add(
                    Requirement(
                        id=next_id(),
                        run_id=run_id,
                        kind=pr.kind,
                        description=pr.description,
                        spec={"target": pr.target_column} if pr.target_column else {},
                        provenance=prov,
                        confidence=pr.confidence,
                        source_ref=f"{engine}:{getattr(llm, 'model', '') or engine}",
                        evidence=pr.evidence_quote,
                        status="PROPOSED",
                    )
                )
            for g in out.gaps:
                res.gaps.append(
                    {
                        "id": _gap_id("AI", g),
                        "gap_type": "AMBIGUOUS",
                        "description": g,
                        "detail": "Raised by AI review; confirm or dismiss.",
                        "affected": {"columns": re.findall(IDENT, g)},
                        "evidence": f"{engine}:{getattr(llm, 'model', '') or engine}",
                        "provenance": prov,
                    }
                )
        elif err:
            res.warnings.append(f"Requirement review unavailable: {err[:200]}")

    for g in res.gaps:
        prev = old_gaps.pop(g["id"], None)
        if prev:
            prev.description, prev.detail, prev.affected, prev.evidence = g["description"], g["detail"], g["affected"], g["evidence"]
        else:
            db.add(
                RequirementGap(
                    id=g["id"],
                    run_id=run_id,
                    description=g["description"],
                    detail=g["detail"],
                    gap_type=g["gap_type"],
                    affected=g["affected"],
                    evidence=g["evidence"],
                    provenance=g.get("provenance", "DETERMINISTIC_CHECK"),
                )
            )
    for stale in old_gaps.values():  # gap no longer detected
        if stale.provenance != "PROFILE_CHECK" and stale.status == "OPEN":
            db.delete(stale)
    audit(
        db,
        actor,
        "REQUIREMENTS_ANALYZED",
        run_id,
        "QA_RUN",
        run_id,
        requirements=len(res.requirements),
        gaps=len(res.gaps),
        warnings=res.warnings,
    )
    return res


def profile_gaps(db: Session, run_id: str, profiles: dict[str, dict], alias_map: dict[str, str]) -> list[str]:
    """After profiling: nulls in columns referenced by derived rules with no null-handling rule -> gap
    (or evidence attached to an existing NULL_HANDLING question)."""
    reqs = list(db.scalars(select(Requirement).where(Requirement.run_id == run_id)))
    gaps = list(db.scalars(select(RequirementGap).where(RequirementGap.run_id == run_id)))
    created = []
    for r in reqs:
        if r.kind != "DERIVED_COLUMN" or r.status != "ACCEPTED":
            continue
        for col in r.spec.get("columns", []):
            for alias, prof in profiles.items():
                c = next((c for c in prof.get("columns", []) if c["name"].upper() == col.upper()), None)
                if not c or not c.get("null_count"):
                    continue
                ev = f"profile:{alias}.{c['name']} has {c['null_count']} null(s)"
                existing = next(
                    (g for g in gaps if g.affected.get("topic") == "NULL_HANDLING" and col in g.affected.get("columns", [])), None
                )
                if existing:
                    if ev not in existing.evidence:
                        existing.evidence = existing.evidence + " | " + ev
                    aff = dict(existing.affected)
                    aff["actual_data_nulls"] = sorted(set(aff.get("actual_data_nulls", []) + [f"{alias}.{c['name']}"]))
                    existing.affected = aff
                    continue
                gid = _gap_id("PROFILE_NULL", alias, col)
                if any(g.id == gid for g in gaps):
                    continue
                g = RequirementGap(
                    id=gid,
                    run_id=run_id,
                    gap_type="NULL_HANDLING",
                    provenance="PROFILE_CHECK",
                    description=f"Null handling for {col} is not specified, and the uploaded data contains nulls.",
                    detail=f"Affects {r.spec.get('target')} ({r.id}).",
                    affected={
                        "columns": [col, r.spec.get("target")],
                        "topic": "NULL_HANDLING",
                        "requirements": [r.id],
                        "actual_data_nulls": [f"{alias}.{c['name']}"],
                    },
                    evidence=ev,
                )
                db.add(g)
                gaps.append(g)
                created.append(gid)
    return created
