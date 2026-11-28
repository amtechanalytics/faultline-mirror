"""Model rendering: a dbt-compatible subset (ref, source, config, var, Jinja control flow) plus two introspective
macros that read the catalog at build time, as dbt-utils' union_relations and pivot do:
  fl_union_relations([rel, ...])          union by column name; a column missing in one input is NULL there
  fl_pivot(column, rel, agg, prefix)      one output column per distinct value of `column` present at build time
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import jinja2

from .spec import Warehouse, slug


class RenderError(Exception):
    pass


@dataclass
class Rendered:
    sql: str
    deps: list = field(default_factory=list)          # relation ids (schema.name) read by the model
    union_inputs: list = field(default_factory=list)  # relation ids unioned by fl_union_relations
    pivots: list = field(default_factory=list)        # [(relation, column)] read by fl_pivot


class _Rel(str):
    """A relation id that renders as schema.name."""


def _env() -> jinja2.Environment:
    return jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False, keep_trailing_newline=True)


_ENV = _env()


def render(wh: Warehouse, model_name: str, catalog=None, distinct=None, template: str | None = None) -> Rendered:
    """catalog(rel) -> [(column, type)], distinct(rel, column) -> sorted values. Both None: dependency scan only."""
    out = Rendered(sql="")
    deps: list = []

    def ref(name, *_args, **_kw):
        if name in wh.models:
            r = wh.models[name].rel
        elif name in wh.providers:
            r = f"raw.{name.lower()}"
        else:
            raise RenderError(f"ref('{name}') is not a model or seed of {wh.name}")
        if r not in deps:
            deps.append(r)
        return _Rel(r)

    def source(_src, tbl):
        if tbl in wh.providers:
            r = f"raw.{tbl.lower()}"
        else:
            raise RenderError(f"source(..., '{tbl}') has no provider file in {wh.name}")
        if r not in deps:
            deps.append(r)
        return _Rel(r)

    def config(**_kw):
        return ""

    def var(_name, default=None):
        return default

    def union_relations(relations, **_kw):
        rels = [str(r) for r in relations]
        out.union_inputs = rels
        if catalog is None:
            return "select 1 as _fl_dep_scan"
        cols: list[tuple[str, str]] = []
        seen = set()
        per = {}
        for r in rels:
            cs = catalog(r)
            if not cs:
                raise RenderError(f"fl_union_relations: relation {r} has no columns (not built?)")
            per[r] = {c for c, _ in cs}
            for c, t in cs:
                if c not in seen:
                    seen.add(c)
                    cols.append((c, t))
        parts = []
        for r in rels:
            sel = ",\n    ".join((f'"{c}"' if c in per[r] else f'cast(null as {t}) as "{c}"') for c, t in cols)
            parts.append(f"select\n    {sel}\nfrom {r}")
        return "\nunion all\n".join(parts)

    def pivot(column, relation, agg="count(*)", prefix="v", **_kw):
        rel = str(relation)
        out.pivots.append((rel, column))
        if distinct is None:
            return "1 as _fl_dep_scan"
        m = re.fullmatch(r"\s*(\w+)\s*\(\s*(.*?)\s*\)\s*", agg)
        if not m:
            raise RenderError(f"fl_pivot: cannot parse aggregate {agg!r}")
        fn, arg = m.group(1), m.group(2)
        vals = distinct(rel, column)
        cols = []
        names = set()
        for v in vals:
            name = f"{prefix}_{slug(v)}"
            while name in names:
                name += "_x"
            names.add(name)
            lit = "'" + str(v).replace("'", "''") + "'"
            inner = "1" if arg == "*" else arg
            cols.append(f'{fn}(case when {column} = {lit} then {inner} end) as "{name}"')
        return ",\n    ".join(cols) if cols else f"count(*) as {prefix}_none"

    ctx = {"ref": ref, "source": source, "config": config, "var": var, "is_incremental": lambda: False,
           "fl_union_relations": union_relations, "fl_pivot": pivot,
           "target": {"name": "fl", "schema": "mart", "type": "postgres"}, "env_var": lambda n, d="": d}
    try:
        t = _ENV.from_string(template if template is not None else wh.models[model_name].template)
        out.sql = t.render(**ctx).strip()
    except RenderError:
        raise
    except jinja2.TemplateError as e:
        raise RenderError(f"{model_name}: template error: {e}") from e
    out.deps = deps
    return out


def dag(wh: Warehouse) -> dict:
    """model -> list of upstream model names (raw inputs excluded)."""
    rel2model = {m.rel: n for n, m in wh.models.items()}
    out = {}
    for n in wh.models:
        r = render(wh, n)
        out[n] = [rel2model[d] for d in r.deps if d in rel2model]
    return out


def topo(wh: Warehouse) -> list[str]:
    g = dag(wh)
    order, state = [], {}

    def visit(n, stack):
        if state.get(n) == 2:
            return
        if state.get(n) == 1:
            raise RenderError(f"cycle through {' -> '.join(stack + [n])}")
        state[n] = 1
        for d in sorted(g[n]):
            visit(d, stack + [n])
        state[n] = 2
        order.append(n)

    for n in sorted(g):
        visit(n, [])
    return order


def raw_inputs(wh: Warehouse) -> dict:
    """model -> raw tables it reads directly."""
    out = {}
    for n in wh.models:
        r = render(wh, n)
        out[n] = [d for d in r.deps if d.startswith("raw.")]
    return out


def descendants_of_raw(wh: Warehouse, raw_tables: set) -> list[str]:
    g = dag(wh)
    raws = raw_inputs(wh)
    hit = {n for n, rs in raws.items() if set(rs) & raw_tables}
    changed = True
    while changed:
        changed = False
        for n, ups in g.items():
            if n not in hit and set(ups) & hit:
                hit.add(n)
                changed = True
    return [n for n in topo(wh) if n in hit]
