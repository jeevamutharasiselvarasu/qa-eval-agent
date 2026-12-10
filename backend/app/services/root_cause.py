"""Root-cause investigation of failed tests (deterministic, no AI).

Mutation analysis: small, named variations of the reference logic are run on the uploaded sources and compared with
the uploaded target. A variation that reproduces the target's wrong values (or its missing / extra records) while
still agreeing with the records that are right is a strong, checkable explanation of the defect: for example "the
target equals the SQL without TRIM" or "the filter on STATUS is applied after the LEFT JOIN".

  * Jira runs: variations of the reference SQL (sqlglot): a function left out (TRIM, UPPER, ROUND, COALESCE, CAST
    ...), another rounding, one side of a calculation left out or added instead of subtracted, COUNT(*) for
    COUNT(col), a filter condition not applied or moved between the JOIN and the WHERE, LEFT <-> INNER join.
  * Standalone runs: the source column trimmed, upper / lower case, rounded, empty values filled, or another source
    column altogether.

Each failing record is also traced to the source rows behind it. Results are facts ("reproduces 3 of 3 differing
records and agrees with the other 7"), never guesses; when nothing reproduces the target, that is said too.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import duckdb
import sqlglot
from sqlglot import exp

from .validation import _family, key_expr, lit, q

TIME_BUDGET_S = 30.0  # per execution
MAX_VARIANTS = 60  # per failing test
UNWRAP = {
    exp.Trim: "TRIM",
    exp.Upper: "UPPER",
    exp.Lower: "LOWER",
    exp.Coalesce: "COALESCE",
    exp.Cast: "CAST",
    exp.TryCast: "TRY_CAST",
    exp.Abs: "ABS",
    exp.Round: "ROUND",
}
OPS = {exp.Sub: "-", exp.Add: "+", exp.Mul: "*", exp.Div: "/"}
KEY_CHECKS = ("RECON_MISSING", "RECON_EXTRA", "ROW_COUNT", "KEY_COVERAGE", "UNMATCHED_DEFAULTS")


def _sql(e: exp.Expression) -> str:
    return e.sql(dialect="duckdb")


def pretty(s: str) -> str:
    """SQL for people: "customers"."NAME" -> customers.NAME (quotes only where a name needs them)."""
    return re.sub(r'"([A-Za-z_][A-Za-z0-9_]*)"', r"\1", s or "")


class Investigator:
    """One per execution: the sources, the expected and the uploaded target loaded once; variant results cached."""

    def __init__(self, expected: Path | None, actual: Path | None, sources: dict[str, Path], sql: str | None, mode: str, cfg: dict | None):
        self.t0 = time.perf_counter()
        self.con = duckdb.connect(":memory:")
        self.con.execute("SET threads=2")
        self.sources = list(sources)
        for a, p in sources.items():  # the source aliases are the table names the SQL uses
            self.con.execute(f"CREATE TABLE {q(a)} AS SELECT * FROM read_parquet({lit(str(p))})")
        if expected:
            self.con.execute(f"CREATE TABLE __expected AS SELECT * FROM read_parquet({lit(str(expected))})")
        if actual:
            self.con.execute(f"CREATE TABLE __actual AS SELECT * FROM read_parquet({lit(str(actual))})")
        self.con.execute("SET enable_external_access=false")
        self.con.execute("SET lock_configuration=true")
        self.sql, self.mode, self.cfg = sql, mode, cfg or {}
        self.cache: dict[str, str | None] = {}
        self.tree = None
        if sql:
            try:
                self.tree = sqlglot.parse_one(sql, read="duckdb")
            except sqlglot.errors.SqlglotError:
                self.tree = None

    def close(self):
        self.con.close()

    def _time_left(self) -> bool:
        return time.perf_counter() - self.t0 < TIME_BUDGET_S

    def _cols(self, t: str) -> dict[str, str]:
        return {r[0]: r[1] for r in self.con.execute(f"DESCRIBE {q(t)}").fetchall()}

    def _col(self, t: str, name: str) -> str | None:
        return next((c for c in self._cols(t) if c.upper() == name.upper()), None)

    def _materialize(self, sql: str) -> str | None:
        """Run a variant once and keep its output as a table; None if it does not run."""
        if sql in self.cache:
            return self.cache[sql]
        name = f"__v{len(self.cache)}"
        try:
            self.con.execute(f"CREATE TEMP TABLE {name} AS {sql}")
            self.cache[sql] = name
        except duckdb.Error:
            self.cache[sql] = None
        return self.cache[sql]

    # ------------------------------------------------------------------ variants
    def sql_variants(self, column: str | None) -> list[dict]:
        """Named variations of the reference SQL: [{sql, change, before, after, level}]."""
        if self.tree is None:
            return []
        out: list[dict] = []
        tree = self.tree
        nodes = list(tree.walk())
        sel = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
        proj_ids: set[int] = set()
        if column and sel is not None:
            proj = next((p for p in sel.expressions if p.alias_or_name.upper() == column.upper()), None)
            if proj is not None:
                proj_ids = {id(n) for n in proj.walk()}

        def variant(i: int, fn, change: str, level: str) -> None:
            t2 = tree.copy()
            n2 = list(t2.walk())[i]
            before = _sql(n2)
            try:
                rep = fn(n2)
            except Exception:  # noqa: BLE001 - a variation that does not apply to this node
                return
            if rep is None:
                return
            after = _sql(rep) if isinstance(rep, exp.Expression) else ""
            if isinstance(rep, exp.Expression) and rep is not n2:
                n2.replace(rep)
            out.append({"sql": _sql(t2), "change": change, "before": before, "after": after, "level": level})

        for i, n in enumerate(nodes):
            if id(n) not in proj_ids:
                continue
            for cls, fname in UNWRAP.items():
                if isinstance(n, cls) and isinstance(n.this, exp.Expression):
                    variant(i, lambda x: x.this.copy(), f"{fname} is not applied", "value")
            if isinstance(n, exp.Round):
                d = n.args.get("decimals")
                cur = int(d.this) if isinstance(d, exp.Literal) and str(d.this).isdigit() else None
                for k in range(0, 5):
                    if cur is not None and k != cur:
                        variant(
                            i,
                            lambda x, k=k: exp.Round(this=x.this.copy(), decimals=exp.Literal.number(k)),
                            f"rounded to {k} decimal place(s) instead of {cur}",
                            "value",
                        )
                if cur == 0:
                    variant(i, lambda x: exp.Floor(this=x.this.copy()), "truncated instead of rounded", "value")
            for cls, op in OPS.items():
                if type(n) is cls:
                    r = _sql(n.expression)
                    lft = _sql(n.this)
                    variant(i, lambda x: x.this.copy(), f"'{op} {r}' is left out", "value")
                    variant(i, lambda x: x.expression.copy(), f"'{lft} {op}' is left out", "value")
                    if cls is exp.Sub:
                        variant(
                            i,
                            lambda x: exp.Add(this=x.this.copy(), expression=x.expression.copy()),
                            f"{r} is added instead of subtracted",
                            "value",
                        )
                    if cls is exp.Add:
                        variant(
                            i,
                            lambda x: exp.Sub(this=x.this.copy(), expression=x.expression.copy()),
                            f"{r} is subtracted instead of added",
                            "value",
                        )
            if isinstance(n, exp.Count) and not isinstance(n.this, exp.Star):
                variant(i, lambda x: exp.Count(this=exp.Star()), "rows are counted (COUNT(*)), including rows without a match", "value")
                variant(
                    i,
                    lambda x: exp.Count(this=exp.Distinct(expressions=[x.this.copy()])) if not isinstance(x.this, exp.Distinct) else None,
                    "distinct values are counted",
                    "value",
                )
            if isinstance(n, exp.Sum):
                variant(i, lambda x: exp.Max(this=x.this.copy()), "the largest value is taken instead of the sum", "value")
                variant(i, lambda x: exp.Avg(this=x.this.copy()), "the average is taken instead of the sum", "value")

        if sel is not None:
            idx = {id(n): i for i, n in enumerate(nodes)}
            where = sel.args.get("where")
            if where is not None:
                conds = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
                for c in conds:
                    out.append(self._drop_condition(sel, c, f"the filter {_sql(c)} is not applied"))
            for j in sel.args.get("joins") or []:
                tname = j.this.alias_or_name
                side = (j.args.get("side") or "").upper()
                ji = idx[id(j)]
                if side == "LEFT":
                    variant(
                        ji,
                        lambda x: _set_side(x, None),
                        f"an INNER JOIN is used with {tname} instead of a LEFT JOIN: records without a match are dropped",
                        "records",
                    )
                elif not side:
                    variant(
                        ji,
                        lambda x: _set_side(x, "LEFT"),
                        f"a LEFT JOIN is used with {tname} instead of an INNER JOIN: records without a match are kept",
                        "records",
                    )
                inner = j.this.this if isinstance(j.this, exp.Subquery) and isinstance(j.this.this, exp.Select) else None
                iw = inner.args.get("where") if inner is not None else None
                if iw is not None:  # a filter on the joined data before the join (a sub-query)
                    for c in list(iw.this.flatten()) if isinstance(iw.this, exp.And) else [iw.this]:
                        out.append(self._inner_filter(ji, c, tname, move_out=False))
                        if side == "LEFT":
                            out.append(self._inner_filter(ji, c, tname, move_out=True))
                on = j.args.get("on")
                if side == "LEFT" and where is not None:
                    for c in conds:
                        if tname.upper() in {t.upper() for t in _tables(c)}:
                            out.append(self._move_to_where(sel, j, c, tname, reverse=True))
                if side == "LEFT" and isinstance(on, exp.And):
                    for c in list(on.flatten())[1:]:
                        out.append(self._move_to_where(sel, j, c, tname))
            having = sel.args.get("having")
            if having is not None:
                out.append(self._drop_having(sel))
        seen, uniq = set(), []
        for v in out:
            if v and v["sql"] not in seen and v["sql"] != _sql(tree):
                seen.add(v["sql"])
                uniq.append(v)
        return uniq[:MAX_VARIANTS]

    def pair_variants(self, column: str) -> list[dict]:
        """Two functions left out together (e.g. neither UPPER nor TRIM): tried when no single variation fits."""
        if self.tree is None:
            return []
        nodes = list(self.tree.walk())
        sel = self.tree if isinstance(self.tree, exp.Select) else self.tree.find(exp.Select)
        proj = next((p for p in sel.expressions if p.alias_or_name.upper() == column.upper()), None) if sel is not None else None
        if proj is None:
            return []
        pids = {id(n) for n in proj.walk()}
        fn = [i for i, n in enumerate(nodes) if id(n) in pids and type(n) in UNWRAP and isinstance(n.this, exp.Expression)]
        out = []
        for a in fn:
            for b in fn:
                if b <= a:
                    continue
                t2 = self.tree.copy()
                n2 = list(t2.walk())
                inner, outer = n2[b], n2[a]  # walk order: an ancestor comes first, so b is never above a
                names = [UNWRAP[type(outer)], UNWRAP[type(inner)]]
                inner.replace(inner.this.copy())
                outer.replace(outer.this.copy())
                out.append(
                    {
                        "sql": _sql(t2),
                        "change": f"neither {names[0]} nor {names[1]} is applied",
                        "before": _sql(proj),
                        "after": "",
                        "level": "value",
                    }
                )
        return out[:20]

    def _copy_sel(self):
        t2 = self.tree.copy()
        return t2, (t2 if isinstance(t2, exp.Select) else t2.find(exp.Select))

    def _drop_condition(self, sel, c, change: str) -> dict | None:
        t2, s2 = self._copy_sel()
        w = s2.args.get("where")
        conds = list(w.this.flatten()) if isinstance(w.this, exp.And) else [w.this]
        keep = [x for x in conds if _sql(x) != _sql(c)]
        if keep:
            s2.set("where", exp.Where(this=exp.and_(*[k.copy() for k in keep])))
        else:
            s2.set("where", None)
        return {
            "sql": _sql(t2),
            "change": change,
            "before": _sql(w.this),
            "after": " AND ".join(_sql(k) for k in keep) or "(no filter)",
            "level": "records",
        }

    def _move_to_where(self, sel, j, c, tname: str, reverse: bool = False) -> dict | None:
        """reverse=False: an ON condition moved to WHERE; True: a WHERE condition moved into the LEFT JOIN's ON."""
        t2, s2 = self._copy_sel()
        j2 = next(x for x in s2.args.get("joins") or [] if x.this.alias_or_name == tname)
        on, w = j2.args.get("on"), s2.args.get("where")
        if not reverse:
            parts = list(on.flatten())
            keep = [p.copy() for p in parts if _sql(p) != _sql(c)]
            j2.set("on", exp.and_(*keep))
            new_w = exp.and_(w.this.copy(), c.copy()) if w is not None else c.copy()
            s2.set("where", exp.Where(this=new_w))
            change = (
                f"the condition {_sql(c)} is applied after the LEFT JOIN (in WHERE): records without a matching {tname} row are dropped"
            )
        else:
            conds = list(w.this.flatten()) if isinstance(w.this, exp.And) else [w.this]
            keep = [x.copy() for x in conds if _sql(x) != _sql(c)]
            s2.set("where", exp.Where(this=exp.and_(*keep)) if keep else None)
            j2.set("on", exp.and_(on.copy(), c.copy()) if on is not None else c.copy())
            change = (
                f"the condition {_sql(c)} is applied inside the LEFT JOIN (in ON) instead of filtering the result: "
                "unmatched records are kept"
            )
        return {"sql": _sql(t2), "change": change, "before": _sql(c), "after": _sql(c), "level": "records"}

    def _inner_filter(self, join_index: int, c, tname: str, move_out: bool) -> dict | None:
        """A filter inside the joined sub-query: left out, or (move_out) applied to the joined result instead."""
        t2 = self.tree.copy()
        j2 = list(t2.walk())[join_index]
        inner = j2.this.this
        w = inner.args["where"]
        conds = list(w.this.flatten()) if isinstance(w.this, exp.And) else [w.this]
        keep = [x.copy() for x in conds if _sql(x) != _sql(c)]
        inner.set("where", exp.Where(this=exp.and_(*keep)) if keep else None)
        if move_out:
            outer = j2.find_ancestor(exp.Select)
            ow = outer.args.get("where")
            outer.set("where", exp.Where(this=exp.and_(ow.this.copy(), c.copy()) if ow is not None else c.copy()))
            change = (
                f"the filter {_sql(c)} is applied after the LEFT JOIN instead of before it: records without a "
                f"{tname} row that passes the filter are dropped"
            )
        else:
            change = f"the filter {_sql(c)} on {tname} is not applied"
        return {"sql": _sql(t2), "change": change, "before": _sql(c), "after": "" if not move_out else _sql(c), "level": "records"}

    def _drop_having(self, sel) -> dict:
        t2, s2 = self._copy_sel()
        before = _sql(s2.args["having"].this)
        s2.set("having", None)
        return {
            "sql": _sql(t2),
            "change": f"the HAVING condition {before} is not applied",
            "before": before,
            "after": "",
            "level": "records",
        }

    def standalone_variants(self, target_col: str, source: str) -> list[dict]:
        """Variations of a direct copy: the source column transformed, or another source column."""
        alias, col = source.split(".", 1)
        keys = self.cfg.get("keys") or []
        if not keys or alias not in self.sources:
            return []
        sel_keys = ", ".join(f"{q(k['source'])} AS {q(k['target'])}" for k in keys)
        typ = self._cols(alias).get(self._col(alias, col) or col, "VARCHAR")
        c = q(self._col(alias, col) or col)
        v = f"CAST({c} AS VARCHAR)"
        cands = []
        if _family(typ) == "string":
            cands += [
                (f"TRIM({v})", "the target value is the source value with leading / trailing spaces removed"),
                (f"UPPER({v})", "the target value is the source value in upper case"),
                (f"LOWER({v})", "the target value is the source value in lower case"),
                (f"UPPER(TRIM({v}))", "the target value is the source value trimmed and in upper case"),
                (f"COALESCE({c}, '')", "empty source values became blank text"),
                (f"NULLIF(TRIM({v}), '')", "blank source values became empty (null)"),
            ]
        if _family(typ) == "numeric":
            n = f"TRY_CAST({c} AS DOUBLE)"
            cands += [(f"ROUND({n}, {k})", f"the source value rounded to {k} decimal place(s)") for k in range(0, 3)]
            cands += [
                (f"COALESCE({n}, 0)", "empty source values became 0"),
                (f"ABS({n})", "negative source values became positive"),
                (f"FLOOR({n})", "the source value truncated to a whole number"),
            ]
        if _family(typ) == "temporal":
            cands += [(f"CAST({c} AS DATE)", "the time part of the source value was dropped")]
        for other in self._cols(alias):
            if other.upper() != col.upper() and other.upper() not in {k["source"].upper() for k in keys}:
                cands.append((q(other), f"the target holds the values of the source column {other}"))
        return [
            {
                "sql": f"SELECT {sel_keys}, {e} AS {q(target_col)} FROM {q(alias)}",
                "change": why,
                "before": col,
                "after": e.replace('"', ""),
                "level": "value",
            }
            for e, why in cands
        ]

    # ------------------------------------------------------------------ evaluation
    def _values(self, table: str, keys: list[str], column: str) -> dict | None:
        cs = [self._col(table, k) for k in keys]
        c = self._col(table, column)
        if not all(cs) or not c:
            return None
        kx = key_expr(cs)
        rows = self.con.execute(f"SELECT {kx}, {q(c)} FROM {q(table)} LIMIT 200000").fetchall()
        out: dict = {}
        for k, val in rows:
            out.setdefault(k, []).append(val)
        return {k: v[0] for k, v in out.items() if len(v) == 1}  # duplicate keys cannot be compared

    def _keys(self, table: str, keys: list[str]) -> set | None:
        cs = [self._col(table, k) for k in keys]
        if not all(cs):
            return None
        return {r[0] for r in self.con.execute(f"SELECT DISTINCT {key_expr(cs)} FROM {q(table)}").fetchall()}

    def column(self, keys: list[str], column: str, tol: float, variants: list[dict], pairs: list[dict] | None = None) -> dict:
        exp_v, act_v = self._values("__expected", keys, column), self._values("__actual", keys, column)
        if exp_v is None or act_v is None:
            return {"explanations": [], "note": "The column or the key is missing, so values cannot be compared"}
        common = exp_v.keys() & act_v.keys()
        fail = {k for k in common if not _same(exp_v[k], act_v[k], tol)}
        ok = common - fail
        found, partial = [], None
        for v in variants:
            if not self._time_left():
                break
            t = self._materialize(v["sql"])
            if not t:
                continue
            mv = self._values(t, keys, column)
            if mv is None:
                continue
            exp_n = sum(1 for k in fail if k in mv and _same(mv[k], act_v[k], tol))
            con_n = sum(1 for k in ok if k in mv and _same(mv[k], act_v[k], tol))
            if fail and exp_n / len(fail) >= 0.8 and (not ok or con_n / len(ok) >= 0.9):
                found.append({**_public(v), "explains": exp_n, "of": len(fail), "consistent": con_n, "of_other": len(ok)})
            elif fail and exp_n == len(fail) and partial is None:  # fits the bad records only: a record-specific defect
                partial = {**_public(v), "explains": exp_n, "of": len(fail), "consistent": con_n, "of_other": len(ok)}
        found.sort(key=lambda x: (-x["explains"] / max(1, x["of"]), -x["consistent"], x["level"] != "value"))
        if not found and variants and pairs:  # nothing single: two changes together
            res = self.column(keys, column, tol, pairs, None)
            if res["explanations"] or res.get("record_specific"):
                return res
        out = {"explanations": _confidence(found[:2]), "differing": len(fail), "compared": len(common)}
        if not found and partial:
            out["record_specific"] = partial
        return out

    def records(self, keys: list[str], variants: list[dict]) -> dict:
        e, a = self._keys("__expected", keys), self._keys("__actual", keys)
        if e is None or a is None:
            return {"explanations": [], "note": "The key is missing, so records cannot be matched"}
        missing, extra = e - a, a - e
        if not missing and not extra:
            return {"explanations": [], "note": "The same records are present; the difference is in the number of rows per key"}
        found = []
        for v in variants:
            if not self._time_left():
                break
            t = self._materialize(v["sql"])
            m = self._keys(t, keys) if t else None
            if m is None:
                continue
            got = len(missing - m) + len(extra & m)
            if got / (len(missing) + len(extra)) >= 0.8:
                agree = len(a & m)
                found.append(
                    {
                        **_public(v),
                        "explains": got,
                        "of": len(missing) + len(extra),
                        "consistent": agree,
                        "of_other": len(a),
                        "exact": m == a,
                    }
                )
        found.sort(key=lambda x: (not x["exact"], -x["explains"], -x["consistent"]))
        return {"explanations": _confidence(found[:2]), "missing": len(missing), "extra": len(extra)}

    def trace(self, keys: list[str], column: str | None, n: int = 3) -> list[dict]:
        """The first differing records with the source rows behind them (sources that hold every key column)."""
        out = []
        try:
            if column:
                ev, av = self._values("__expected", keys, column), self._values("__actual", keys, column)
                if not ev or av is None:
                    return []
                bad = [k for k in sorted(ev.keys() & av.keys()) if not _same(ev[k], av[k], 0.0)][:n]
                pairs = [(k, ev[k], av[k]) for k in bad]
            else:
                e, a = self._keys("__expected", keys) or set(), self._keys("__actual", keys) or set()
                pairs = [(k, "present", "missing") for k in sorted(e - a)[:n]] + [(k, "absent", "present") for k in sorted(a - e)[:n]]
            for k, ev_, av_ in pairs[:n]:
                rows = {}
                for s in self.sources:
                    cs = [self._col(s, kk) for kk in keys]
                    if all(cs):
                        names, data = self._rows(f"SELECT * FROM {q(s)} WHERE {key_expr(cs)} = {lit(k)} LIMIT 5")
                        if data:
                            rows[s] = data
                    elif len(keys) == 1 and (c1 := self._col(s, keys[0])):
                        names, data = self._rows(f"SELECT * FROM {q(s)} WHERE CAST({q(c1)} AS VARCHAR) = {lit(k)} LIMIT 5")
                        if data:
                            rows[s] = data
                out.append(
                    {
                        "key": k.replace("\x1f", " | ").replace("\x00", "∅"),
                        "expected": _plain(ev_),
                        "actual": _plain(av_),
                        "source_rows": rows,
                    }
                )
        except duckdb.Error:
            return out
        return out

    def _rows(self, sql: str):
        cur = self.con.execute(sql)
        names = [d[0] for d in cur.description]
        return names, [{n: _plain(v) for n, v in zip(names, r, strict=True)} for r in cur.fetchall()]


def _set_side(j: exp.Join, side: str | None) -> exp.Join:
    j2 = j.copy()
    j2.set("side", side)
    j2.set("kind", None)
    return j2


def _tables(e: exp.Expression) -> set[str]:
    return {c.table for c in e.find_all(exp.Column) if c.table}


def _same(a, b, tol: float) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) <= tol + 1e-9
    except (TypeError, ValueError):
        return str(a) == str(b)


def _plain(v):
    if v is None or isinstance(v, (int, float, str, bool)):
        return v
    return str(v)


def _public(v: dict) -> dict:
    return {"change": pretty(v["change"]), "before": pretty(v["before"]), "after": pretty(v["after"]), "level": v["level"]}


def _confidence(found: list[dict]) -> list[dict]:
    for f in found:
        full = f["explains"] == f["of"] and f["consistent"] == f["of_other"]
        f["confidence"] = "HIGH" if full else "MEDIUM"
    return found


def investigate(inv: Investigator, validation: dict, run_mode: str) -> dict | None:
    """Root cause of one failed test: verified explanations and traced records (None when it does not apply)."""
    t = validation.get("type")
    keys = validation.get("keys") or ([validation["key"]] if validation.get("key") else None)
    if not keys and t in KEY_CHECKS:
        keys = (inv.cfg.get("keys") and [k["target"] for k in inv.cfg["keys"]]) or validation.get("keys")
    if not keys:
        return None
    column = validation.get("column") if t == "COLUMN_MATCH" else None
    if t == "COLUMN_MATCH":
        if run_mode == "STANDALONE":
            pair = next((p for p in inv.cfg.get("columns") or [] if p["target"].upper() == str(column).upper()), None)
            variants = inv.standalone_variants(column, pair["source"]) if pair else []
        else:
            variants = inv.sql_variants(column)
        pairs = None if run_mode == "STANDALONE" else inv.pair_variants(column)
        res = inv.column(keys, column, float(validation.get("tolerance") or 0.0), variants, pairs)
    elif t in KEY_CHECKS and run_mode != "STANDALONE":
        res = inv.records(keys, [v for v in inv.sql_variants(None) if v["level"] == "records"])
    else:
        return None
    res["method"] = (
        "Variations of the source column were compared with the target"
        if run_mode == "STANDALONE"
        else "Variations of the reference SQL were run on the uploaded sources and compared with the target"
    )
    res["traced_records"] = inv.trace(keys, column)
    res["tried"] = len(inv.cache) if run_mode != "STANDALONE" or t == "COLUMN_MATCH" else 0
    if not res["explanations"] and res.get("record_specific"):
        p = res["record_specific"]
        res["summary"] = (
            f"Record-specific: the {p['of']} differing record(s) look as if {p['change']}, but the other records follow "
            "the rule, so the pipeline's rule is right and these records were changed or handled differently "
            "(for example a manual correction or a special case)."
        )
    elif not res["explanations"]:
        res["summary"] = (
            "No single change to the rule reproduces the target: the difference is not a systematic rule error. "
            "Compare the traced records with their source rows."
        )
    else:
        top = res["explanations"][0]
        res["summary"] = f"Likely cause: {top['change']} (reproduces {top['explains']} of {top['of']})."
    return res
