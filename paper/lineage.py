"""Column lineage from the database's own planner: EXPLAIN (VERBOSE, FORMAT JSON) of each model's SQL.

For every output column (in target-list order) we record
  kind        pass (a bare column), agg (aggregate), pivot (aggregate over CASE WHEN <col> = const), case, expr
  refs        input columns whose VALUES reach the output
  cond        input columns inside CASE WHEN conditions (pivot keys)
and per model the control references (join, filter and grouping keys). References are resolved through subquery
scans, CTE scans and UNION ALL branches down to relations scanned by the plan. In the lineage database every model is
materialised as a table, so references stop at the model's direct inputs (one hop)."""
from __future__ import annotations

import json
import re

from . import pg

REF = re.compile(r'(?:"((?:[^"]|"")+)"|([A-Za-z_][\w$]*))\.(?:"((?:[^"]|"")+)"|([A-Za-z_][\w$]*))')
AGG = re.compile(r"\b(count|sum|avg|min|max|array_agg|string_agg|bool_and|bool_or|every|stddev\w*|variance)\s*\(",
                 re.I)
CASE_COND = re.compile(r"WHEN\s+(.*?)\s+THEN", re.I | re.S)
CAST_ONLY = re.compile(r'^\(*\s*((?:"(?:[^"]|"")+"|[A-Za-z_][\w$]*)\.(?:"(?:[^"]|"")+"|[A-Za-z_][\w$]*))\s*\)*'
                       r'(\s*::\s*[\w\s\[\]()",.]+)?\s*$')
CTRL_KEYS = ("Filter", "Join Filter", "Hash Cond", "Merge Cond", "Index Cond", "Recheck Cond", "One-Time Filter")
LIST_CTRL_KEYS = ("Group Key",)
TYPE_PREFIXES = {"pg_catalog", "public"}


def _refs(expr: str) -> list[tuple[str, str]]:
    out = []
    for m in REF.finditer(expr or ""):
        a = (m.group(1) or m.group(2) or "").replace('""', '"')
        c = (m.group(3) or m.group(4) or "").replace('""', '"')
        if a in TYPE_PREFIXES or not c:
            continue
        # skip numeric literals such as 1.5 (REF needs a leading letter/underscore, so these never match)
        out.append((a, c))
    return out


def _skip_ws(sql: str, i: int) -> int:
    n = len(sql)
    while i < n:
        if sql[i].isspace():
            i += 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
        elif sql.startswith("/*", i):
            j = sql.find("*/", i)
            i = n if j < 0 else j + 2
        else:
            break
    return i


def _close(sql: str, i: int) -> int:
    """Index of the parenthesis closing the one at sql[i] (quotes and comments respected), or -1."""
    depth, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c in "'\"":
            j = sql.find(c, i + 1)
            while j >= 0 and j + 1 < n and sql[j + 1] == c:
                j = sql.find(c, j + 2)
            if j < 0:
                return -1
            i = j + 1
            continue
        if sql.startswith("--", i) or sql.startswith("/*", i):
            i = _skip_ws(sql, i)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def top_ctes(sql: str) -> tuple[str, dict]:
    """(the leading WITH clause, {cte name: body}) of a statement; ("", {}) when there is none."""
    i = _skip_ws(sql, 0)
    if not re.match(r"with\b", sql[i:], re.I):
        return "", {}
    i += 4
    out = {}
    while True:
        i = _skip_ws(sql, i)
        m = re.match(r'(?:"((?:[^"]|"")+)"|([A-Za-z_][\w$]*))', sql[i:])
        if not m:
            return "", {}
        name = (m.group(1) or m.group(2)).replace('""', '"')
        i = _skip_ws(sql, i + m.end())
        if sql[i:i + 1] == "(":                      # column list
            j = _close(sql, i)
            if j < 0:
                return "", {}
            i = _skip_ws(sql, j + 1)
        m = re.match(r"as\s+(?:not\s+)?(?:materialized\s+)?", sql[i:], re.I)
        if not m:
            return "", {}
        i += m.end()
        if sql[i:i + 1] != "(":
            return "", {}
        j = _close(sql, i)
        if j < 0:
            return "", {}
        out[name.lower() if m and not name.startswith('"') else name] = sql[i + 1:j]
        i = _skip_ws(sql, j + 1)
        if sql[i:i + 1] == ",":
            i += 1
            continue
        return sql[:i], out


class Namer:
    """Column names, in definition order, of a CTE or derived table of the model SQL (the planner prints a subquery
    scan's outputs in use order, its child's outputs in definition order)."""

    def __init__(self, db: str | None, sql: str | None):
        self.db, self.sql = db, sql
        self.prefix, self.ctes = top_ctes(sql) if sql else ("", {})
        self.memo: dict = {}

    def __call__(self, alias: str | None):
        if not self.db or not alias:
            return None
        if alias in self.memo:
            return self.memo[alias]
        names = None
        for a in (alias, re.sub(r"_\d+$", "", alias)):
            q = None
            cte = self._cte_of_alias(a)
            if cte is not None:
                a = cte
            if a.lower() in self.ctes or a in self.ctes:
                q = f"{self.prefix} SELECT * FROM {pg.q(a) if a not in self.ctes and a.lower() not in self.ctes else a}"
            else:
                m = re.search(r'\)\s*(?:as\s+)?(?:"%s"|%s)\b' % (re.escape(a), re.escape(a)), self.sql, re.I)
                if m:
                    end = m.start()
                    depth, k = 0, end
                    while k >= 0:
                        if self.sql[k] == ")":
                            depth += 1
                        elif self.sql[k] == "(":
                            depth -= 1
                            if depth == 0:
                                break
                        k -= 1
                    body = self.sql[k + 1:end] if k >= 0 else ""
                    if re.match(r"\s*(select|with)\b", body, re.I):
                        q = f"{self.prefix} SELECT * FROM ({body}) AS __fl_s"
            if q is None:
                continue
            try:
                e = pg.engine()
                e.execute(self.db, f"DROP TABLE IF EXISTS sec.__fl_cols; CREATE TABLE sec.__fl_cols AS {q} LIMIT 0")
                rows = e.query(self.db, "SELECT a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                                        "JOIN pg_namespace ns ON ns.oid = c.relnamespace WHERE ns.nspname = 'sec' "
                                        "AND c.relname = '__fl_cols' AND a.attnum > 0 AND NOT a.attisdropped "
                                        "ORDER BY a.attnum")
                e.execute(self.db, "DROP TABLE IF EXISTS sec.__fl_cols")
                names = [r[0] for r in rows]
                break
            except pg.SQLError:
                names = None
        self.memo[alias] = names
        return names


    def _cte_of_alias(self, alias: str) -> str | None:
        """The CTE an alias names (`from email_aggregated e`): PostgreSQL inlines a CTE read once and prints the
        alias as a subquery scan, so the alias must be traced to the CTE to get the definition order. None when the
        alias is a CTE itself, names no CTE, or names different CTEs in different scopes."""
        if not self.ctes or alias in self.ctes or alias.lower() in self.ctes:
            return None
        found = set()
        for name in self.ctes:
            pat = r'(?<![\w."])"?%s"?\s+(?:as\s+)?"?%s"?(?![\w"])' % (re.escape(name), re.escape(alias))
            if re.search(pat, self.sql, re.I):
                found.add(name)
        return found.pop() if len(found) == 1 else None


class Plan:
    def __init__(self, root: dict, namer: Namer | None = None):
        self.namer = namer or Namer(None, None)
        self.root = root
        self.parent: dict[int, dict] = {}
        self.nodes: list[dict] = []
        self.ctes: dict[str, dict] = {}
        self._memo: dict = {}
        self._kmemo: dict = {}
        self._cur: set = set()          # kinds and CASE-condition refs met below the expression being resolved
        self._index(root, None)

    def _index(self, n: dict, parent: dict | None) -> None:
        self.nodes.append(n)
        if parent is not None:
            self.parent[id(n)] = parent
        sp = n.get("Subplan Name") or ""
        if sp.startswith("CTE "):
            self.ctes[sp[4:].strip()] = n
        for ch in n.get("Plans") or []:
            self._index(ch, n)

    def _subtree(self, n: dict):
        yield n
        for ch in n.get("Plans") or []:
            yield from self._subtree(ch)

    def find_alias(self, alias: str, within: dict) -> dict | None:
        for n in self._subtree(within):
            if n.get("Alias") == alias:
                return n
        for n in self.nodes:                      # correlated references reach outside the subtree
            if n.get("Alias") == alias and n.get("Relation Name"):
                return n
        return None

    def resolve(self, alias: str, col: str, within: dict, depth: int = 0, seen: frozenset = frozenset()) -> set:
        """Set of (relation, column) at scans with a relation name."""
        n = self.find_alias(alias, within)
        if n is None or depth > 30:
            return set()
        key = (id(n), col)
        if key in seen:
            return set()
        if key in self._memo:
            self._cur |= self._kmemo.get(key, set())
            return self._memo[key]
        seen = seen | {key}
        outer, self._cur = self._cur, set()
        try:
            found = self._resolve(n, alias, col, depth, seen)
        finally:
            below, self._cur = self._cur, outer | self._cur
        self._memo[key] = found
        self._kmemo[key] = below
        return found

    def _resolve(self, n: dict, alias: str, col: str, depth: int, seen: frozenset) -> set:
        if n.get("Relation Name"):
            found = {(f"{n.get('Schema', 'public')}.{n['Relation Name']}", col)}
            par = self.parent.get(id(n))
            if par is not None and par.get("Node Type") in ("Append", "MergeAppend"):
                found |= self._siblings(par, n, col, depth, seen)
            return found
        outs = n.get("Output") or []
        idx = self._index_of(outs, alias, col)
        found: set = set()
        if idx is not None and n.get("Node Type") in ("Subquery Scan", "CTE Scan"):
            # the child lists the subquery's columns in definition order: position by name, not by use order
            names = self.namer(n.get("CTE Name") or alias)
            if names and col in names:
                idx = names.index(col)
        if idx is not None:
            if n.get("Node Type") == "CTE Scan" and n.get("CTE Name") in self.ctes:
                src = self.ctes[n["CTE Name"]]
                if idx < len(src.get("Output") or []):
                    found |= self.expr_refs(src["Output"][idx], src, depth + 1, seen)
            else:
                ks = kids(n)
                if ks:
                    kid = ks[0]
                    if kid.get("Node Type") in ("Append", "MergeAppend"):
                        for br in kids(kid):
                            node = br
                            while not node.get("Output") and kids(node):
                                node = kids(node)[0]
                            if idx < len(node.get("Output") or []):
                                found |= self.expr_refs(node["Output"][idx], node, depth + 1, seen)
                    elif idx < len(kid.get("Output") or []):
                        found |= self.expr_refs(kid["Output"][idx], kid, depth + 1, seen)
            par = self.parent.get(id(n))
            if par is not None and par.get("Node Type") in ("Append", "MergeAppend"):
                found |= self._siblings(par, n, col, depth, seen, idx)
        return found

    def _siblings(self, append: dict, node: dict, col: str, depth: int, seen: frozenset, idx: int | None = None) -> set:
        found: set = set()
        if idx is None:
            idx = self._index_of(node.get("Output") or [], node.get("Alias"), col)
        if idx is None:
            return found
        for sib in kids(append):
            if sib is node:
                continue
            target = sib
            while not target.get("Output") and kids(target):
                target = kids(target)[0]
            so = target.get("Output") or []
            if idx < len(so):
                found |= self.expr_refs(so[idx], target, depth + 1, seen | {(id(node), col)})
        return found

    @staticmethod
    def _index_of(outs: list, alias: str, col: str) -> int | None:
        for i, o in enumerate(outs):
            for a, c in _refs(o):
                if a == alias and c == col and o.strip().startswith(("(", '"', alias[:1])):
                    return i
        for i, o in enumerate(outs):
            if any(c == col for _, c in _refs(o)):
                return i
        return None

    def expr_refs(self, expr: str, within: dict, depth: int = 0, seen: frozenset = frozenset()) -> set:
        out: set = set()
        refs = _refs(expr)
        if refs and depth > 0:
            k = classify(expr)
            if k != "pass":
                self._cur.add(("kind", k))
        for a, c in refs:
            out |= self.resolve(a, c, within, depth, seen)
        if depth > 0 and "CASE" in (expr or "").upper():
            saved = set(self._cur)
            cond = set()
            for a, c in _refs(_cond_text(expr)):
                cond |= self.resolve(a, c, within, depth, seen)
            self._cur = saved | {("cond", r) for r in cond}
        return out


def kids(n: dict) -> list:
    """Children that produce the node's rows (CTE and sub-plans attached to a node are not its inputs)."""
    return [c for c in (n.get("Plans") or []) if c.get("Parent Relationship") not in ("InitPlan", "SubPlan")
            and not str(c.get("Subplan Name", "")).startswith("CTE ")]


def classify(expr: str) -> str:
    if CAST_ONLY.match(expr.strip()):
        return "pass"
    has_agg = bool(AGG.search(expr))
    has_case = "CASE" in expr.upper()
    if has_agg and has_case:
        return "pivot"
    if has_agg:
        return "agg"
    if has_case:
        return "case"
    return "expr"


def _cond_text(expr: str) -> str:
    return " ".join(CASE_COND.findall(expr or ""))


def explain(db: str, sql: str) -> dict:
    rows = pg.engine().query(db, f"EXPLAIN (VERBOSE, FORMAT JSON, COSTS OFF) {sql}")
    return json.loads("".join(r[0] for r in rows))[0]["Plan"]


def model_lineage(db: str, sql: str, out_cols: list[str]) -> dict:
    """{"columns": {col: {"kind", "refs": [[rel, col]], "cond": [[rel, col]]}}, "ctrl": [[rel, col]],
    "unresolved": [cols]}"""
    # a second range-table entry makes the planner print every column reference qualified; it is optimised away
    root = explain(db, f"SELECT __fl_q.* FROM ({sql}) AS __fl_q, (SELECT 1 AS __fl_one) AS __fl_dummy")
    plan = Plan(root, Namer(db, sql))
    top = root
    while top.get("Node Type") in ("Result", "Sort", "Limit", "Unique", "Subquery Scan") and kids(top) \
            and (not top.get("Output") or top.get("Node Type") == "Subquery Scan"):
        if top.get("Node Type") == "Subquery Scan" and top.get("Output"):
            break
        top = kids(top)[0]
    # a top-level UNION ALL (Append) has no output list of its own: each branch contributes position by position
    branches = kids(top) if top.get("Node Type") in ("Append", "MergeAppend") else [top]
    cols: dict = {}
    unresolved = []
    for i, name in enumerate(out_cols):
        refs, cond, kinds, exprs = set(), set(), [], []
        for br in branches:
            node = br
            while not node.get("Output") and kids(node):
                node = kids(node)[0]
            outs = node.get("Output") or []
            if i >= len(outs):
                continue
            e = outs[i]
            exprs.append(e)
            plan._cur = set()
            refs |= plan.expr_refs(e, node)
            deep = plan._cur
            if "CASE" in e.upper():
                cond |= plan.expr_refs(_cond_text(e), node)
            cond |= {r for t, r in deep if t == "cond"}
            k = classify(e)
            dk = {r for t, r in deep if t == "kind"}
            if k == "pass" and dk:
                k = ("pivot" if "pivot" in dk or {"agg", "case"} <= dk else "agg" if "agg" in dk
                     else "case" if "case" in dk else "expr")
            kinds.append(k)
        if not exprs:
            unresolved.append(name)
            cols[name] = {"kind": "expr", "refs": [], "cond": [], "cast": False}
            continue
        if any(_refs(e) for e in exprs) and not refs:
            unresolved.append(name)
        real = [k for k, e in zip(kinds, exprs) if _refs(e)] or kinds
        kind = real[0] if len(set(real)) == 1 else ("pass" if set(real) <= {"pass"} else "expr")
        if len(branches) > 1 and set(real) == {"pass"}:
            kind = "pass"
        cols[name] = {"kind": kind, "refs": sorted(map(list, refs - cond if kind == "pivot" else refs)),
                      "cond": sorted(map(list, cond)), "cast": any("::" in e for e in exprs)}
    ctrl: set = set()
    detail = []

    def side_rels(sd):
        return {f"{x.get('Schema', 'public')}.{x['Relation Name']}" for x in plan._subtree(sd) if x.get("Relation Name")}

    def inside_nullable(node):
        """Relations of the nullable side of the nearest outer join above node (node inside that side), else []."""
        child, par = node, plan.parent.get(id(node))
        while par is not None:
            jt2 = par.get("Join Type")
            sides = kids(par)
            if jt2 in ("Left", "Right", "Full") and len(sides) == 2:
                nullable_side = sides[1] if jt2 == "Left" else sides[0] if jt2 == "Right" else None
                if nullable_side is child or jt2 == "Full":
                    return sorted(side_rels(child))
            child, par = par, plan.parent.get(id(par))
        return []

    for n in plan.nodes:
        jt = n.get("Join Type")
        nullable: set = set()
        if jt in ("Left", "Right", "Full"):
            sides = kids(n)
            pick = {"Left": sides[1:2], "Right": sides[:1], "Full": sides}[jt]
            for sd in pick:
                for x in plan._subtree(sd):
                    if x.get("Relation Name"):
                        nullable.add(f"{x.get('Schema', 'public')}.{x['Relation Name']}")
        for k in CTRL_KEYS + LIST_CTRL_KEYS:
            v = n.get(k)
            if not v:
                continue
            refs: set = set()
            for e in (v if isinstance(v, list) else [v]):
                refs |= plan.expr_refs(e, n)
            if not refs:
                continue
            ctrl |= refs
            kind = "group" if k in LIST_CTRL_KEYS else ("join" if k in ("Hash Cond", "Merge Cond", "Join Filter")
                                                        else "filter")
            detail.append({"kind": kind, "join_type": jt or "", "refs": sorted(map(list, refs)),
                           "nullable": sorted(nullable) if kind == "join" else [],
                           "within_nullable": inside_nullable(n)})
    return {"columns": cols, "ctrl": sorted(map(list, ctrl)), "ctrl_detail": detail, "unresolved": unresolved}
