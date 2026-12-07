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
from .rule_model import base_key, build_model, right_key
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
            return f"{r.choice(NAMES)} {r.choice(SURNAMES)}"
        return f"Value {r.randint(100, 999)}"


def _edges(p: Col) -> list[tuple[object, str]]:
    """Negative / edge values for one column: (value, description). None means an empty (null) field."""
    out: list[tuple[object, str]] = [(None, f"null {p.name}")]
    if p.kind == "code":
        return out
    if p.fam == "int":
        out += [(0, f"zero {p.name}"), (-1, f"negative {p.name}"), (2_147_483_000, f"very large {p.name}")]
    elif p.fam == "num":
        hi = max(p.hi or 1000.0, 1.0)
        out += [
            (0, f"zero {p.name}"),
            (-round(hi / 3, 2), f"negative {p.name}"),
            (round(hi / 7, 6), f"{p.name} with more decimals than the rounding keeps"),
            (round(hi * 1000, 2), f"very large {p.name}"),
        ]
    elif p.fam in ("date", "ts"):
        sfx = " 00:00:00" if p.fam == "ts" else ""
        out += [
            ("2024-02-29" + sfx, f"leap-day {p.name}"),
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
        ]
    for v in p.literals:
        val = v.isoformat() if isinstance(v, date) else v
        out.append((val, f"{p.name} = {val} (a value the transformation tests for)"))
    return out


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
        self.inputs = actual_inputs(db, run.id)
        if not self.inputs:
            raise SyntheticError("Upload the source files first.")
        self.target = db.scalars(select(Dataset).where(Dataset.run_id == run.id, Dataset.role == "TARGET")).first()
        if not self.target:
            raise SyntheticError("Upload the target file first: the synthetic target uses its columns.")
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
        sql = self._sql()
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
            self.records.append({"file": alias, "row": len(t.rows), "key": "" if key is None else key, "case": case})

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
            self.records.append({"file": self.base, "row": len(self.tables[self.base].rows), "key": key, "case": case})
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


def generate(db: Session, run: QARun) -> dict:
    """Build the synthetic files and the coverage summary. Returns {"zip": bytes, "summary": {...}}."""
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
        out_path = tdir / "target.parquet"
        res = execute(defn, out_path)
        if res.status != "SUCCESS":
            raise SyntheticError("The SQL could not run on the synthetic sources: " + "; ".join(e.message for e in res.errors)[:800])
        tcols = [c["name"] for c in b.target.columns]
        with duckdb.connect(":memory:") as c:
            c.execute(f"CREATE VIEW o AS SELECT * FROM read_parquet('{str(out_path).replace(chr(39), chr(39) * 2)}')")
            ocols = [r[0] for r in c.execute("DESCRIBE o").fetchall()]
            omap = {x.upper(): x for x in ocols}
            sel = ", ".join((f"CAST({_q(omap[n.upper()])} AS VARCHAR)" if n.upper() in omap else "NULL") + f" AS {_q(n)}" for n in tcols)
            trows = [dict(zip(tcols, r, strict=False)) for r in c.execute(f"SELECT {sel} FROM o ORDER BY 1 NULLS LAST").fetchall()]
            tdelim = (b.target.parse_info or {}).get("delimiter") or ","
            files[f"target/{_csv_name(b.target)}"] = _write_csv(tcols, trows, tdelim if tdelim in (",", ";", "|", "\t") else ",")
            missing_target = [n for n in tcols if n.upper() not in omap]
            # coverage: run every test case's edge-case query on the synthetic sources
            for a, p in parquet.items():
                c.execute(f"CREATE VIEW {_q('src_' + a)} AS SELECT * FROM read_parquet('{str(p).replace(chr(39), chr(39) * 2)}')")
            c.execute(f"CREATE VIEW actual AS SELECT * FROM read_parquet('{str(out_path).replace(chr(39), chr(39) * 2)}')")
            c.execute("CREATE VIEW expected AS SELECT * FROM actual")
            coverage = []
            tcs = db.scalars(select(TestCase).where(TestCase.run_id == run.id, TestCase.status != "REJECTED")).all()
            for tc in sorted(tcs, key=lambda x: x.id):
                scope = (tc.validation or {}).get("scope")
                row = {"test_case": tc.id, "title": tc.title, "type": tc.test_type, "edge_case": "", "records": "", "covered": "WHOLE DATA"}
                if scope:
                    row["edge_case"] = scope.get("desc", "")
                    try:
                        n = c.execute(f"SELECT COUNT(*) FROM ({scope['sql']}) AS s(k) WHERE k IS NOT NULL").fetchone()[0]
                        row["records"], row["covered"] = n, "YES" if n else "NO"
                    except duckdb.Error as e:
                        row["covered"], row["records"] = "ERROR", str(e).split("\n")[0][:200]
                coverage.append(row)
    scoped = [r for r in coverage if r["covered"] != "WHOLE DATA"]
    summary = {
        "version": v.version,
        "mode": v.mode,
        "approved": b.approved,
        "sources": {_csv_name(b.inputs[a]): len(t.rows) for a, t in b.tables.items()},
        "target": {"file": _csv_name(b.target), "rows": len(trows), "missing_columns": missing_target},
        "edge_records": len(b.records),
        "test_cases": len(coverage),
        "edge_case_tests": len(scoped),
        "covered": sum(1 for r in scoped if r["covered"] == "YES"),
        "uncovered": [
            {
                "test_case": r["test_case"],
                "title": r["title"],
                "edge_case": r["edge_case"],
                "why": r["records"] if r["covered"] == "ERROR" else "no synthetic record hits it",
            }
            for r in scoped
            if r["covered"] != "YES"
        ],
        "type_changes": type_changes,
        "coverage": coverage,
    }
    files["synthetic_records.csv"] = _write_csv(["file", "row", "key", "case"], b.records)
    files["coverage.csv"] = _write_csv(["test_case", "title", "type", "edge_case", "records", "covered"], coverage)
    files["README.txt"] = _readme(run, summary).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return {"zip": buf.getvalue(), "summary": summary}


def _readme(run: QARun, s: dict) -> str:
    lines = [
        f"Synthetic test data for {run.id} ({run.jira_key or ''})",
        "",
        "sources/   upload these as the source files of a new QA run (same columns as the originals)",
        f"target/    {s['target']['file']}: the output of SQL v{s['version']} ({s['mode']}"
        + (", approved" if s["approved"] else ", NOT approved yet")
        + ") on these sources; upload it as the target file",
        "synthetic_records.csv   which record was added for which negative / edge case (file, data row number, key)",
        "coverage.csv            for every test case, how many synthetic records hit its edge case",
        "",
        f"Records: {', '.join(f'{k}: {n}' for k, n in s['sources'].items())}; target: {s['target']['rows']}.",
        f"Edge-case test cases covered: {s['covered']} of {s['edge_case_tests']}.",
        "",
        "No uploaded record is copied. Keys, names, e-mails, numbers and dates are generated from each column's type and",
        "value range; only short code lists (for example a status or segment) are reused so filters and CASE rules apply.",
        "Empty fields are nulls; '   ' (spaces only) is the blank-text case.",
        "The target is produced by the SQL itself, so tests that compare the target with the SQL's result pass. Tests of",
        "data rules (for example a unique or non-null key) fail where the SQL does not handle a planted case such as a",
        "duplicated or null source key: those failures show what the SQL still has to handle. To check that the",
        "comparison tests catch errors, edit some values in the target file before uploading it.",
    ]
    if s["uncovered"]:
        lines += ["", "Not covered (no synthetic record hits the edge case):"] + [
            f"  {u['test_case']}: {u['edge_case']} ({u['why']})" for u in s["uncovered"]
        ]
    if s["type_changes"]:
        lines += ["", "Columns read with a different type than in the uploaded file:"] + [f"  {t}" for t in s["type_changes"]]
    if s["target"]["missing_columns"]:
        lines += ["", "Target columns the SQL does not produce (left empty): " + ", ".join(s["target"]["missing_columns"])]
    return "\n".join(lines) + "\n"
