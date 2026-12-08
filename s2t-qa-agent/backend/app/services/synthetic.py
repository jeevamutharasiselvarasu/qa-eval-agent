"""Synthetic test data for a Jira run: source files that contain every negative and edge case the test pack looks for,
plus the target file the approved transformation produces from them.

Nothing is copied from the uploaded records except short code lists (category values such as a status or segment),
which the filters and CASE rules need to be exercised. Keys, names, e-mails, numbers and dates are generated from the
column's type and value range. The files are written in the uploaded column order and read back through the same
parser the application uses for uploads, so they can be uploaded as they are into a new run.

Contents of the zip:
  sources/<file>.csv       one file per source, same columns as the uploaded source
  target/<file>.csv        what the approved SQL (or Python / Visual definition) produces from those sources
  synthetic_records.csv    which records were added for which edge case
  coverage.csv             for every test case: how many synthetic records hit its edge case
  README.txt
"""

from __future__ import annotations

import csv
import io
import random
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import duckdb
import sqlglot
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlglot import exp

from ..models import Dataset, QARun, TestCase
from . import approvals as approval_svc
from .approvals import current_version
from .datasets import parse_file
from .rule_model import Model, base_key, build_model, right_key
from .studio import actual_inputs
from .transform.contract import TransformationDefinition
from .transform.engine import execute
from .transform.visual import compile_visual

NORMAL_RECORDS = 20
NAMES = ["Asha", "Ravi", "Maria", "Chen", "Fatima", "John", "Lena", "Kofi", "Yuki", "Omar", "Sara", "Pavel"]
SURNAMES = ["Kumar", "Silva", "Novak", "Okafor", "Tanaka", "Haddad", "Larsen", "Moreau", "Iyer", "Brown"]


class SyntheticError(Exception):
    pass


def _q(n: str) -> str:
    return '"' + str(n).replace('"', '""') + '"'


def _fam(t: str) -> str:
    t = (t or "").lower()
    if "bool" in t:
        return "bool"
    if any(x in t for x in ("int",)) and "interval" not in t:
        return "int"
    if any(x in t for x in ("double", "float", "decimal", "numeric", "real")):
        return "num"
    if "timestamp" in t:
        return "ts"
    if "date" in t:
        return "date"
    return "str"


@dataclass
class Col:
    name: str
    fam: str
    unique: bool = False
    categories: list = field(default_factory=list)
    lo: float | None = None
    hi: float | None = None
    decimals: int = 2
    dlo: date | None = None
    dhi: date | None = None
    prefix: str = ""
    width: int = 4
    kind: str = "text"  # text | email | name | code
    literals: list = field(default_factory=list)  # values the transformation compares this column with


def _profile(path: str, columns: list[dict]) -> dict[str, Col]:
    out: dict[str, Col] = {}
    with duckdb.connect(":memory:") as c:
        c.execute(f"CREATE VIEW t AS SELECT * FROM read_parquet('{path.replace(chr(39), chr(39) * 2)}')")
        for col in columns:
            name, q = col["name"], _q(col["name"])
            p = Col(name, _fam(col["type"]))
            nn, nd = c.execute(f"SELECT COUNT({q}), COUNT(DISTINCT {q}) FROM t").fetchone()
            p.unique = nn > 1 and nn == nd
            if p.fam == "int" and (p.unique or re.search(r"(^|_)(ID|KEY|NO|NUM)$", name.upper())):
                p.kind = "code"
            if p.fam in ("int", "num"):
                lo, hi = c.execute(f"SELECT MIN({q}), MAX({q}) FROM t").fetchone()
                p.lo, p.hi = (float(lo) if lo is not None else 0.0), (float(hi) if hi is not None else 1000.0)
                if p.fam == "num":
                    vals = [r[0] for r in c.execute(f"SELECT CAST({q} AS VARCHAR) FROM t WHERE {q} IS NOT NULL LIMIT 200").fetchall()]
                    p.decimals = min(4, max([len(v.split(".")[1].rstrip("0")) for v in vals if "." in v] + [0]))
            elif p.fam in ("date", "ts"):
                lo, hi = c.execute(f"SELECT MIN({q})::DATE, MAX({q})::DATE FROM t").fetchone()
                p.dlo, p.dhi = lo or date(2024, 1, 1), hi or date(2024, 12, 31)
            elif p.fam == "str":
                sample = [r[0] for r in c.execute(f"SELECT {q} FROM t WHERE {q} IS NOT NULL LIMIT 200").fetchall()]
                first = (sample or [""])[0].strip()
                idlike = re.search(r"(^|_)(ID|KEY|NO|NUM|CODE)$", name.upper())
                if any("@" in v for v in sample) or "MAIL" in name.upper():
                    p.kind = "email"
                elif "NAME" in name.upper() and not idlike:
                    p.kind = "name"
                elif idlike or (p.unique and all(re.search(r"\d", v) for v in sample)):
                    p.kind = "code"
                    m = re.match(r"^(\D*)(\d+)$", first)
                    p.prefix, p.width = (
                        (m.group(1), max(4, len(m.group(2)))) if m else ((re.sub(r"[^A-Za-z]", "", first)[:3] or "K").upper(), 4)
                    )
                elif nd <= 12 and nd < max(2, nn) * 0.6:
                    p.kind = "category"
                    p.categories = sorted({v.strip() for v in sample if v.strip()})
            out[name] = p
    return out


def _literals(sql: str, profiles: dict[str, dict[str, Col]]) -> None:
    """Values the transformation compares source columns with (filters, CASE branches, joins on constants)."""
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError:
        return
    pairs = []
    for node in tree.find_all(exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE):
        a, b = node.left, node.right
        if isinstance(b, exp.Column) and isinstance(a, exp.Literal):
            a, b = b, a
        if isinstance(a, exp.Column) and isinstance(b, exp.Literal):
            pairs.append((a.name, b))
    for node in tree.find_all(exp.In):
        if isinstance(node.this, exp.Column):
            pairs += [(node.this.name, x) for x in node.expressions if isinstance(x, exp.Literal)]
    for node in tree.find_all(exp.Between):
        if isinstance(node.this, exp.Column):
            pairs += [(node.this.name, x) for x in (node.args.get("low"), node.args.get("high")) if isinstance(x, exp.Literal)]
    for col, lit in pairs:
        for cols in profiles.values():
            p = next((c for k, c in cols.items() if k.upper() == col.upper()), None)
            if not p:
                continue
            v = lit.this
            if p.fam in ("int", "num") and not lit.is_string:
                try:
                    x = float(v)
                except ValueError:
                    continue
                for y in (x - 1, x, x + 1):  # both sides of a boundary
                    if y not in p.literals:
                        p.literals.append(int(y) if p.fam == "int" else y)
            elif p.fam == "str" and v not in p.literals:
                p.literals.append(v)
                if p.kind == "category" and v not in p.categories:
                    p.categories.append(v)
            elif p.fam in ("date", "ts") and lit.is_string and re.match(r"\d{4}-\d{2}-\d{2}", v):
                d = date.fromisoformat(v[:10])
                for y in (d - timedelta(days=1), d, d + timedelta(days=1)):
                    if y not in p.literals:
                        p.literals.append(y)


class _Gen:
    def __init__(self, seed: str):
        self.rnd = random.Random(seed)
        self.seq: dict[str, int] = {}

    def code(self, p: Col) -> str:
        self.seq[p.name] = self.seq.get(p.name, 0) + 1
        return f"{p.prefix}{self.seq[p.name]:0{p.width}d}"

    def value(self, p: Col):
        r = self.rnd
        if p.fam == "int" and p.kind == "code":
            self.seq[p.name] = self.seq.get(p.name, 0) + 1
            return int(max(p.lo or 0, 0)) + self.seq[p.name]
        if p.fam == "int":
            return r.randint(int(max(p.lo, 0) if p.lo is not None and p.lo >= 0 else p.lo or 0), int(max(p.hi or 1, 1)))
        if p.fam == "num":
            lo = p.lo if p.lo is not None else 0.0
            return round(r.uniform(max(lo, 0.0) if lo >= 0 else lo, max(p.hi or 1.0, 1.0)), p.decimals)
        if p.fam in ("date", "ts"):
            span = max((p.dhi - p.dlo).days, 1)
            d = p.dlo + timedelta(days=r.randint(0, span))
            return d.isoformat() + (" 10:30:00" if p.fam == "ts" else "")
        if p.fam == "bool":
            return r.choice(["true", "false"])
        if p.kind == "code":
            return self.code(p)
        if p.kind == "email":
            return f"user{r.randint(1000, 9999)}@example.com"
        if p.kind == "category":
            return r.choice(p.categories) if p.categories else "A"
        if p.kind == "name":
            u = p.name.upper()
            if "FIRST" in u or "GIVEN" in u:
                return r.choice(NAMES)
            if "LAST" in u or "SURNAME" in u or "FAMILY" in u:
                return r.choice(SURNAMES)
            return f"{r.choice(NAMES)} {r.choice(SURNAMES)}"
        return f"Value {r.randint(100, 999)}"


def _edges(p: Col) -> list[tuple[object, str]]:
    """Negative / edge values for one column: (value, description). None means an empty (null) field."""
    out: list[tuple[object, str]] = [(None, f"null {p.name}")]
    if p.kind == "code":
        return out
    if p.fam == "int":
        lo, hi = int(p.lo if p.lo is not None else 0), int(p.hi if p.hi is not None else 100)
        out += [
            (0, f"zero {p.name}"),
            (-1, f"negative {p.name}"),
            (lo, f"{p.name} at the lowest uploaded value ({lo})"),
            (hi, f"{p.name} at the highest uploaded value ({hi})"),
            (lo - 1, f"{p.name} just below the uploaded range ({lo - 1})"),
            (hi + 1, f"{p.name} just above the uploaded range ({hi + 1})"),
            (2_147_483_000, f"very large {p.name}"),
        ]
    elif p.fam == "num":
        hi = max(p.hi or 1000.0, 1.0)
        lo = p.lo if p.lo is not None else 0.0
        dp = max(p.decimals, 2)
        step = 10**-dp
        f = lambda x: f"{x:.{dp}f}"  # noqa: E731
        out += [
            (0, f"zero {p.name}"),
            (-round(hi / 3, 2), f"negative {p.name}"),
            (-step, f"smallest negative {p.name} ({f(-step)})"),
            (step, f"smallest positive {p.name} ({f(step)})"),
            (lo, f"{p.name} at the lowest uploaded value ({f(lo)})"),
            (hi, f"{p.name} at the highest uploaded value ({f(hi)})"),
            (round(lo - step, 6), f"{p.name} just below the uploaded range ({f(lo - step)})"),
            (round(hi + step, 6), f"{p.name} just above the uploaded range ({f(hi + step)})"),
            (round(hi / 7, 6), f"{p.name} with more decimals than the rounding keeps"),
            (round(hi * 1000, 2), f"very large {p.name}"),
        ]
    elif p.fam in ("date", "ts"):
        sfx = " 00:00:00" if p.fam == "ts" else ""
        out += [
            ("2024-02-29" + sfx, f"leap-day {p.name}"),
            (p.dlo.isoformat() + sfx, f"{p.name} at the earliest uploaded date"),
            (p.dhi.isoformat() + sfx, f"{p.name} at the latest uploaded date"),
            ((p.dlo - timedelta(days=1)).isoformat() + sfx, f"{p.name} just before the uploaded range"),
            ((p.dhi + timedelta(days=1)).isoformat() + sfx, f"{p.name} just after the uploaded range"),
            ("2099-12-31" + sfx, f"far-future {p.name}"),
        ]
    elif p.fam == "str" and p.kind == "category":
        v = (p.categories or ["A"])[0]
        out += [
            ("   ", f"blank {p.name}"),
            (f"  {v.lower()} ", f"{p.name} in another case with surrounding spaces"),
            ("UNLISTED_VALUE", f"{p.name} value outside the known list"),
        ]
    elif p.fam == "str" and p.kind == "email":
        out += [
            ("   ", f"blank {p.name}"),
            ("not-an-email", f"malformed {p.name}"),
            (" Upper.Case@Example.com ", f"{p.name} with spaces and capitals"),
        ]
    elif p.fam == "str" and p.kind != "code":
        out += [
            ("   ", f"blank {p.name}"),
            ("  padded value  ", f"{p.name} with leading and trailing spaces"),
            ("mIxEd cAsE value", f"{p.name} in mixed case"),
            ("O'Brien & Sons", f"{p.name} with an apostrophe"),
            ("José Müller Ñandú", f"{p.name} with accents"),
            ("X" * 120, f"very long {p.name} (120 characters)"),
            ("Smith, John", f"{p.name} with a comma inside the value"),
            ('He said "hi"', f"{p.name} with double quotes"),
        ]
    for v in p.literals:
        val = v.isoformat() if isinstance(v, date) else v
        out.append((val, f"{p.name} = {val} (a value the transformation tests for)"))
    return out


def kind_of(case: str) -> str:
    """Kind of a planted record, from its description: negative value, boundary value, error condition or edge case."""
    c = case.lower()
    if "negative" in c or "larger than" in c:
        return "Negative value"
    if any(
        w in c
        for w in (
            "zero",
            "lowest",
            "highest",
            "just below",
            "just above",
            "smallest",
            "very large",
            "more decimals",
            "leap-day",
            "earliest",
            "latest",
            "just before",
            "just after",
            "far-future",
            "very long",
            "(a value the",
        )
    ):
        return "Boundary value"
    if any(
        w in c
        for w in (
            "null",
            "blank",
            "malformed",
            "outside the known list",
            "duplicate",
            "no matching",
            "has no",
            "fails the filter",
            "fail the filter",
        )
    ):
        return "Error condition"
    return "Edge case"


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return repr(v) if v != int(v) else f"{v:.1f}"
    return str(v)


@dataclass
class _Table:
    alias: str
    cols: list[str]
    rows: list[dict] = field(default_factory=list)


class Builder:
    def __init__(self, db: Session, run: QARun):
        self.db, self.run = db, run
        self.standalone = (run.mode or "JIRA") == "STANDALONE"
        self.cfg = None
        if self.standalone:
            from . import standalone as sa

            if not run.comparison:
                raise SyntheticError("Save the validation configuration first (step 1).")
            try:
                self.cfg = sa.normalize(db, run, run.comparison)
            except sa.ConfigError as e:
                raise SyntheticError(str(e)) from e
            self.inputs = {a: d for a, d in actual_inputs(db, run.id).items() if a in self.cfg["sources"]}
        else:
            self.inputs = actual_inputs(db, run.id)
        if not self.inputs:
            raise SyntheticError("Upload the source files first.")
        self.target = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
        if not self.target:
            raise SyntheticError("Upload the target file first: the synthetic target uses its columns.")
        if self.standalone:  # no SQL: the expected data is the source as it is, renamed to the target columns
            self.version, self.approved = None, None
            alias = self.cfg["sources"][0]
            self.model = Model(aliases=[alias], base=alias, columns={alias: self.inputs[alias].columns})
            self.model.key = [k["source"] for k in self.cfg["keys"]]
        else:
            self.version = self._version()
            self.model = build_model(db, run.id)
        self.base = self.model.base
        self.join = self.model.join if self.model.join and self.model.join["right"] in self.inputs else None
        self.right = self.join["right"] if self.join else None
        self.prof = {a: _profile(d.parquet_path, d.columns) for a, d in self.inputs.items()}
        self.bk = base_key(self.model) or self._guess_key(self.base)
        self.rk = right_key(self.model) if self.join else None
        jk = (self.join or {}).get("keys") or []
        self.jb = next((c for c in self.prof[self.base] if jk and c.upper() == jk[0].upper()), None) if self.rk else None
        for cols in self.prof.values():  # keys are generated codes, never edge values
            for k in (self.bk, self.rk, self.jb):
                if k and k in cols and cols[k].fam in ("str", "int"):
                    cols[k].kind = "code"
        sql = self._sql() if self.version else None
        if sql:
            _literals(sql, self.prof)
        self.gen = _Gen(f"{run.id}:{self.version.content_hash if self.version else ''}")
        self.tables = {a: _Table(a, [c["name"] for c in d.columns]) for a, d in self.inputs.items()}
        self.records: list[dict] = []

    # ---------------------------------------------------------------- setup
    def _version(self):
        state = approval_svc.approval_state(self.db, self.run.id).get("TRANSFORMATION", {})
        v = current_version(self.db, self.run.id)
        if not v:
            raise SyntheticError("There is no SQL yet. Create or generate it on the SQL step first.")
        self.approved = state.get("status") == "APPROVED"
        return v

    def _sql(self) -> str | None:
        v = self.version
        if v.mode == "SQL":
            return v.code
        if v.mode == "VISUAL":
            try:
                return compile_visual(v.visual_spec or {})
            except Exception:  # noqa: BLE001
                return None
        return None

    def _guess_key(self, alias: str) -> str | None:
        cols = self.prof[alias]
        return next((n for n, p in cols.items() if p.unique and p.fam != "num"), None) or next(iter(cols), None)

    # ---------------------------------------------------------------- rows
    def _row(self, alias: str, **fixed) -> dict:
        r = {}
        for n, p in self.prof[alias].items():
            r[n] = fixed[n] if n in fixed else self.gen.value(p)
        self._passing(alias, r, fixed)
        return r

    def _passing(self, alias: str, r: dict, fixed: dict) -> None:
        """Normal rows satisfy the transformation's filter so they reach the target."""
        f = self.model.filter
        if f and f["alias"] == alias and f["column"] in r and f["column"] not in fixed and not _passes(f, r[f["column"]]):
            r[f["column"]] = _pass_value(f, self.prof[alias][f["column"]], True)

    def _add(self, alias: str, row: dict, case: str | None, key=None) -> None:
        t = self.tables[alias]
        t.rows.append(row)
        if case:
            self.records.append({"file": alias, "row": len(t.rows), "key": "" if key is None else key, "kind": kind_of(case), "case": case})

    def _newkey(self, p: Col):
        if p.fam == "str":
            return self.gen.code(p)
        if p.fam == "int":
            return self.gen.value(p)
        self.gen.seq[p.name] = self.gen.seq.get(p.name, 0) + 1
        n = self.gen.seq[p.name]
        if p.fam in ("date", "ts"):
            return (p.dlo + timedelta(days=n % 3650)).isoformat()
        return float(10_000 + n)

    def _links(self, alias: str) -> list[tuple[str, str]]:
        """(column of `alias`, base column) pairs that tie its rows to a base record."""
        if alias == self.right:
            return [(self.rk, self.jb)] if self.rk and self.jb else []
        out = []
        for b in {self.bk, self.jb} - {None}:
            c = next((n for n in self.prof[alias] if n.upper() == b.upper()), None)
            if c:
                out.append((c, b))
        return out

    def _record(
        self, case: str | None = None, base_fixed: dict | None = None, children: int | None = None, child_fixed: dict | None = None
    ) -> dict:
        """One base record plus its matching rows in the other sources. Returns the base row."""
        fixed = dict(base_fixed or {})
        for k in {self.bk, self.jb} - {None}:
            if k not in fixed:
                fixed[k] = self._newkey(self.prof[self.base][k])
        row = self._row(self.base, **fixed)
        key = row.get(self.bk) if self.bk else None
        self._add(self.base, row, case if not child_fixed else None, key)
        for a in self.tables:
            links = self._links(a) if a != self.base else []
            if not links:
                continue
            n = children if children is not None else (1 if (a != self.right or self.model.right_unique) else self.gen.rnd.randint(1, 3))
            tie = {c: row[b] for c, b in links}
            for i in range(n):
                cf = {**tie, **(child_fixed or {})} if i == 0 else tie
                self._add(a, self._row(a, **cf), case if (child_fixed and i == 0 and a == self.right) else None, key)
        if child_fixed and not self.right:
            self.records.append(
                {"file": self.base, "row": len(self.tables[self.base].rows), "key": key, "kind": kind_of(case), "case": case}
            )
        return row

    def build(self) -> None:
        for _ in range(NORMAL_RECORDS):
            self._record()
        keys = {self.bk, self.jb} - {None}
        # base-record edge cases
        if self.bk:
            first = self._record("duplicate base key (the same key twice)")
            dup = self._row(self.base, **{k: first[k] for k in keys})
            self._add(self.base, dup, "duplicate base key (the same key twice)", first[self.bk])
            self._record(f"null {self.base}.{self.bk}", base_fixed={self.bk: None})
        for n, p in self.prof[self.base].items():
            if n in keys:
                continue
            for v, desc in _edges(p):
                self._record(f"{self.base}: {desc}", base_fixed={n: v})
        # relationship edge cases
        if self.right and self.rk and self.jb:
            self._record(f"{self.base} record with no matching {self.right} row", children=0)
            if not self.model.right_unique:
                self._record(f"{self.base} record with several matching {self.right} rows", children=4)
            orphan = self._row(self.right, **{self.rk: self._newkey(self.prof[self.right][self.rk])})
            self._add(self.right, orphan, f"{self.right} row whose key has no {self.base} record", orphan[self.rk])
        f = self.model.filter
        if f and f["alias"] in self.prof and f["column"] in self.prof[f["alias"]]:
            fail = _pass_value(f, self.prof[f["alias"]][f["column"]], False)
            if f["alias"] == self.right and self.jb:
                row = self._record(
                    f"{self.right} rows that fail the filter {f['column']} {f['op']} {f['value']} (only)",
                    children=2,
                    child_fixed={f["column"]: fail},
                )
                for r in self.tables[self.right].rows:
                    if r.get(self.rk) == row[self.jb]:
                        r[f["column"]] = fail
                self._record(f"{self.right} row that fails the filter next to one that passes", children=2, child_fixed={f["column"]: fail})
            elif f["alias"] == self.base:
                self._record(
                    f"{self.base} record that fails the filter {f['column']} {f['op']} {f['value']}", base_fixed={f["column"]: fail}
                )
        # edge values in the other sources' columns
        for a in self.tables:
            if a == self.base:
                continue
            links = self._links(a)
            linked = {c for c, _ in links}
            for n, p in self.prof[a].items():
                if n in linked:
                    continue
                for v, desc in _edges(p):
                    if links and a == self.right:
                        self._record(f"{a}: {desc}", children=1, child_fixed={n: v})
                    elif links:
                        row = self._record()
                        self._add(a, self._row(a, **{c: row[b] for c, b in links}, **{n: v}), f"{a}: {desc}", row.get(self.bk))
                    else:
                        self._add(a, self._row(a, **{n: v}), f"{a}: {desc}")
        # subtraction rules: the subtracted value larger than the other one (negative result)
        for rr in self.model.numeric_rules:
            for (a1, c1), (a2, c2) in rr["minus"]:
                if a1 == a2 and a1 in self.prof and c1 in self.prof[a1] and c2 in self.prof[a1]:
                    vals = {c1: 10.0, c2: 25.5}
                    case = f"{a1}.{c2} larger than {a1}.{c1} (negative {rr['target']})"
                    if a1 == self.base:
                        self._record(case, base_fixed=vals)
                    elif a1 == self.right:
                        self._record(case, children=1, child_fixed=vals)


def _passes(f: dict, x) -> bool:
    v, op = f["value"], f["op"]
    try:
        if isinstance(v, (int, float)):
            x = float(x)
        return {"=": x == v, "!=": x != v, "<>": x != v, ">": x > v, ">=": x >= v, "<": x < v, "<=": x <= v}.get(op, False)
    except (TypeError, ValueError):
        return False


def _pass_value(f: dict, p: Col, passing: bool):
    v, op = f["value"], f["op"]
    if isinstance(v, (int, float)) and p.fam in ("int", "num"):
        step = 1
        table = {
            "=": (v, v + step),
            "!=": (v + step, v),
            "<>": (v + step, v),
            ">": (v + step, v),
            ">=": (v, v - step),
            "<": (v - step, v),
            "<=": (v, v + step),
        }
        x = table.get(op, (v, v + step))[0 if passing else 1]
        return int(x) if p.fam == "int" else float(x)
    s = str(v)
    other = next((c for c in p.categories if c != s), "OTHER_VALUE")
    if op in ("!=", "<>"):
        return other if passing else s
    return s if passing else other


# -------------------------------------------------------------------- files
def _write_csv(cols: list[str], rows: list[dict], delim: str = ",") -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=delim, lineterminator="\n")
    w.writerow(cols)
    for r in rows:
        w.writerow([_fmt(r.get(c)) for c in cols])
    return buf.getvalue().encode("utf-8")


def _csv_name(d: Dataset) -> str:
    stem = Path(d.filename or d.alias).stem or d.alias
    return f"{stem}.csv"


ERROR_VALUES = {
    "int": [("abc", "text in a whole-number column"), ("12.5", "decimal in a whole-number column"), ("1,000", "thousands separator")],
    "num": [("abc", "text in a number column"), ("1.234.567,89", "European number format"), ("12..5", "two decimal points")],
    "date": [("2024-02-30", "impossible date (30 February)"), ("31/12/2024", "day/month/year instead of ISO"), ("not a date", "text")],
    "ts": [("2024-13-01 10:00:00", "month 13"), ("yesterday", "text")],
    "bool": [("maybe", "not true/false")],
}


def _error_files(b: Builder) -> tuple[dict[str, bytes], list[dict]]:
    """Files with values that break the column types (and rows with a wrong number of fields), to test the file and
    data-type checks. They are separate because one bad value would change how the whole column is read."""
    files, rows = {}, []
    for a, t in b.tables.items():
        d = b.inputs[a]
        stem = Path(_csv_name(d)).stem
        bad = []
        for n, p in b.prof[a].items():
            for v, why in ERROR_VALUES.get(p.fam, []):
                r = b._row(a)
                r[n] = v
                bad.append(r)
                rows.append({"file": f"error_conditions/{stem}_invalid_values.csv", "row": len(bad), "column": n, "value": v, "error": why})
        if bad:
            files[f"error_conditions/{stem}_invalid_values.csv"] = _write_csv(t.cols, bad)
        good = _write_csv(t.cols, [b._row(a) for _ in range(3)]).decode().splitlines()
        ragged = good[:2] + [",".join(good[2].split(",")[:-1]), good[3] + ",EXTRA_FIELD"]
        files[f"error_conditions/{stem}_wrong_field_count.csv"] = ("\n".join(ragged) + "\n").encode()
        rows += [
            {"file": f"error_conditions/{stem}_wrong_field_count.csv", "row": 2, "column": "", "value": "", "error": "one field missing"},
            {
                "file": f"error_conditions/{stem}_wrong_field_count.csv",
                "row": 3,
                "column": "",
                "value": "EXTRA_FIELD",
                "error": "one field too many",
            },
        ]
    return files, rows


def generate(db: Session, run: QARun) -> dict:
    """Build the synthetic files and say which data-validation test cases they recreate.

    Returns {"zip": bytes, "summary": {...}}. The summary splits the validation test cases into those the uploaded
    data already covers and those it does not, and says for the second group whether the synthetic data recreates
    them; overall coverage is given for the uploaded data and with the synthetic data."""
    from . import coverage as cov

    b = Builder(db, run)
    b.build()
    files: dict[str, bytes] = {}
    with tempfile.TemporaryDirectory() as tmp:
        tdir = Path(tmp)
        parquet: dict[str, Path] = {}
        type_changes: list[str] = []
        for a, t in b.tables.items():
            d = b.inputs[a]
            delim = (d.parse_info or {}).get("delimiter") or ","
            delim = delim if delim in (",", ";", "|", "\t") else ","
            raw = _write_csv(t.cols, t.rows, delim)
            files[f"sources/{_csv_name(d)}"] = raw
            src = tdir / f"{a}.csv"
            src.write_bytes(raw)
            parsed = parse_file(src, tdir / f"{a}.parquet", {"delimiter": delim})
            parquet[a] = parsed.parquet_path
            orig = {c["name"]: c["type"] for c in d.columns}
            type_changes += [
                f"{a}.{c['name']}: {orig.get(c['name'])} → {c['type']}"
                for c in parsed.columns
                if _fam(orig.get(c["name"], "")) != _fam(c["type"])
            ]
        out_path = tdir / "target.parquet"
        lit = lambda p: "'" + str(p).replace("'", "''") + "'"  # noqa: E731
        if b.standalone:
            from .standalone import expected_sql

            with duckdb.connect(":memory:") as c:
                for a, p in parquet.items():
                    c.execute(f"CREATE VIEW {_q('src_' + a)} AS SELECT * FROM read_parquet({lit(p)})")
                c.execute(f"COPY ({expected_sql(b.cfg)}) TO {lit(out_path)} (FORMAT PARQUET)")
        else:
            v = b.version
            defn = TransformationDefinition(
                transformation_id=v.transformation_id,
                qa_run_id=run.id,
                mode=v.mode,
                inputs={a: p for a, p in parquet.items() if a in (v.input_aliases or list(parquet))},
                code=v.code,
                visual_spec=v.visual_spec,
                version=v.version,
                content_hash=v.content_hash,
                execution_configuration={"timeout_s": 120},
            )
            res = execute(defn, out_path)
            if res.status != "SUCCESS":
                raise SyntheticError("The SQL could not run on the synthetic sources: " + "; ".join(e.message for e in res.errors)[:800])
        tcols = [c["name"] for c in b.target.columns]
        with duckdb.connect(":memory:") as c:
            c.execute(f"CREATE VIEW o AS SELECT * FROM read_parquet({lit(out_path)})")
            omap = {r[0].upper(): r[0] for r in c.execute("DESCRIBE o").fetchall()}
            sel = ", ".join((f"CAST({_q(omap[n.upper()])} AS VARCHAR)" if n.upper() in omap else "NULL") + f" AS {_q(n)}" for n in tcols)
            trows = [dict(zip(tcols, r, strict=False)) for r in c.execute(f"SELECT {sel} FROM o ORDER BY 1 NULLS LAST").fetchall()]
        tdelim = (b.target.parse_info or {}).get("delimiter") or ","
        files[f"target/{_csv_name(b.target)}"] = _write_csv(tcols, trows, tdelim if tdelim in (",", ";", "|", "\t") else ",")
        ignored = {x.upper() for x in ((b.cfg or {}).get("ignore_target") or [])}
        missing_target = [n for n in tcols if n.upper() not in omap and n.upper() not in ignored]

        # which validation test cases the uploaded data covers, and which of the others the synthetic data recreates
        current = cov.data_coverage(db, run)
        tcs = {
            t.id: t
            for t in db.scalars(select(TestCase).where(TestCase.run_id == run.id))
            if t.status != "REJECTED" and t.state != "EXCLUDED"
        }
        scoped = {
            i["test_case"]: tcs[i["test_case"]].validation["scope"]["sql"]
            for i in current["not_covered"]
            if (tcs[i["test_case"]].validation or {}).get("scope")
        }
        syn_counts = cov.scope_counts(parquet, scoped)
        rows = []
        for i in current["covered"]:
            rows.append({**i, "group": "Covered by the current data", "synthetic_records": ""})
        recreated, still = [], []
        for i in current["not_covered"]:
            n = syn_counts.get(i["test_case"], len(trows) if i["situation"] == "whole target" else 0)
            ok = isinstance(n, int) and n > 0
            item = {
                **i,
                "synthetic_records": n if isinstance(n, int) else "",
                "why_synthetic": "" if ok else (n if isinstance(n, str) else "no synthetic record has this situation"),
            }
            item["group"] = (
                "Not covered by the current data: recreated by the synthetic data"
                if ok
                else "Not covered by the current data or the synthetic data"
            )
            (recreated if ok else still).append(item)
            rows.append(item)
    total, n_ver, n_val = current["test_cases"], current["verification"], current["validation"]
    n_cov = len(current["covered"])
    summary = {
        "mode": run.mode or "JIRA",
        "version": b.version.version if b.version else None,
        "sql_mode": b.version.mode if b.version else None,
        "approved": b.approved,
        "sources": {_csv_name(b.inputs[a]): len(t.rows) for a, t in b.tables.items()},
        "target": {"file": _csv_name(b.target), "rows": len(trows), "missing_columns": missing_target},
        "records": {
            k: sum(1 for r in b.records if r["kind"] == k) for k in ("Boundary value", "Negative value", "Error condition", "Edge case")
        },
        "edge_records": len(b.records),
        "coverage": {
            "test_cases": total,
            "verification": n_ver,
            "validation": n_val,
            "covered_by_current_data": n_cov,
            "not_covered_by_current_data": len(current["not_covered"]),
            "recreated_by_synthetic_data": len(recreated),
            "still_not_covered": len(still),
            "overall_current_pct": current["overall_pct"],
            "overall_with_synthetic_pct": cov.pct(n_ver + n_cov + len(recreated), total),
            "validation_current_pct": current["validation_pct"],
            "validation_with_synthetic_pct": cov.pct(n_cov + len(recreated), n_val),
        },
        "covered": current["covered"],
        "recreated": recreated,
        "still_not_covered": still,
        "type_changes": type_changes,
    }
    err_files, err_rows = _error_files(b)
    files.update(err_files)
    files["synthetic_records.csv"] = _write_csv(["file", "row", "key", "kind", "case"], b.records)
    files["error_conditions.csv"] = _write_csv(["file", "row", "column", "value", "error"], err_rows)
    files["test_case_coverage.csv"] = _write_csv(
        ["test_case", "title", "test_type", "situation", "group", "records", "synthetic_records"],
        [{**r, "records": "" if r["records"] is None else r["records"]} for r in rows],
    )
    files["README.txt"] = _readme(run, summary).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return {"zip": buf.getvalue(), "summary": summary}


def _readme(run: QARun, s: dict) -> str:
    c = s["coverage"]
    made_by = (
        f"the output of SQL v{s['version']} ({s['sql_mode']}"
        + (", approved" if s["approved"] else ", NOT approved yet")
        + ") on these sources"
        if s["mode"] == "JIRA"
        else "the source columns renamed to the target columns, as the saved configuration compares them"
    )
    lines = [
        f"Synthetic test data for {run.id} ({run.jira_key or run.name})",
        "",
        "sources/   upload these as the source file(s) of a new QA run (same columns as the originals)",
        f"target/    {s['target']['file']}: {made_by}; upload it as the target file",
        "error_conditions/   files with values that break the column types and rows with a wrong number of fields:",
        "                    upload one as a source or target to test the file and data-type checks (error_conditions.csv lists them)",
        "synthetic_records.csv    which record was added for which case, and its kind (boundary value, negative value,",
        "                         error condition or edge case)",
        "test_case_coverage.csv   every data-validation test case: covered by the current data, recreated by the synthetic",
        "                         data, or not covered",
        "",
        "Coverage",
        f"  Overall (all {c['test_cases']} test cases): {c['overall_current_pct']}% with the current data, "
        f"{c['overall_with_synthetic_pct']}% with the synthetic data",
        f"  Data validation ({c['validation']} test cases): {c['validation_current_pct']}% with the current data, "
        f"{c['validation_with_synthetic_pct']}% with the synthetic data",
        f"  Not covered by the current data: {c['not_covered_by_current_data']}; recreated by the synthetic data: "
        f"{c['recreated_by_synthetic_data']}; still not covered: {c['still_not_covered']}",
        "  (verification test cases check the files themselves, so they count as covered once the files are uploaded)",
        "",
        f"Records: {', '.join(f'{k}: {n}' for k, n in s['sources'].items())}; target: {s['target']['rows']}. "
        + ", ".join(f"{k.lower()}s: {n}" for k, n in s["records"].items()),
        "",
        "No uploaded record is copied. Keys, names, e-mails, numbers and dates are generated from each column's type and",
        "value range; only short code lists (for example a status or segment) are reused so filters and rules apply.",
        "Boundary values use the lowest and highest uploaded values and the values just outside them.",
        "Empty fields are nulls; '   ' (spaces only) is the blank-text case.",
    ]
    if s["mode"] == "JIRA":
        lines += [
            "The target is produced by the SQL itself, so tests that compare the target with the SQL's result pass. Tests of",
            "data rules (for example a unique or non-null key) fail where the SQL does not handle a planted case such as a",
            "duplicated or null source key: those failures show what the SQL still has to handle.",
        ]
    else:
        lines += [
            "The target equals the source, so comparison tests pass. Data-rule tests (for example a unique or non-null key)",
            "fail where a planted case breaks them, which shows that those checks work.",
        ]
    lines += ["To check that the comparison tests catch errors, edit some values in the target file before uploading it."]
    if s["still_not_covered"]:
        lines += ["", "Not covered by the current data or the synthetic data:"] + [
            f"  {u['test_case']}: {u['situation']} ({u['why_synthetic']})" for u in s["still_not_covered"]
        ]
    if s["type_changes"]:
        lines += ["", "Columns read with a different type than in the uploaded file:"] + [f"  {t}" for t in s["type_changes"]]
    if s["target"]["missing_columns"]:
        lines += ["", "Target columns the expected data does not produce (left empty): " + ", ".join(s["target"]["missing_columns"])]
    return "\n".join(lines) + "\n"
