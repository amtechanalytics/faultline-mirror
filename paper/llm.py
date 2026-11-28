"""Prompts, strict output schemas and deterministic dry-run replies for the two LLM stages.

impact    llm-only impact analysis: one call per (event, model); the prefix (instructions + the warehouse's
          artefacts) is byte-identical for every event of a warehouse, so vendor prompt caching applies.
maintain  LLM as maintainer: the build broke after a provider change; the model returns patched model files.
          Conditions: plain, report (FAULTLINE's protection report added to the request)."""
from __future__ import annotations

import hashlib
import json
import re

FUNC = ("break", "silent", "null_fill", "colset", "benign")
GATES = ("block", "pass")
ID_RE = re.compile(r"^(rel|col|chart):[^\s]+$")
MAX_PATCHES = 12

# ---------------------------------------------------------------------------------------------- impact
IMPACT_INSTRUCTIONS = """You are the release reviewer of a data warehouse. A data provider has changed the file it \
delivers. Before the change is deployed, predict its impact on every downstream element of the warehouse and decide \
whether the release must be blocked.

How the warehouse is built (every deploy):
- Each provider file is loaded into raw.<provider>. A loader marked by_name recreates the raw table from the file \
header (names lower-cased, types inferred from the values). A loader marked positional keeps the raw table's columns \
and types fixed and reads the file by position (the header is ignored); a file whose column count or values do not \
fit the fixed columns fails to load.
- Then every model is rebuilt in dependency order (tables with CREATE TABLE AS, views as security-invoker views). A \
model that fails is an error; models downstream of a failed model or of a raw table that failed to load are skipped \
(and count as broken).
- fl_union_relations unions its inputs by column name; a column missing in one input is NULL for that input's rows. \
fl_pivot creates one output column per distinct value present at build time.
- Dashboards are charts over mart and bi relations (definitions below).
- Protection practice: after every deploy, column privileges are re-applied BY COLUMN NAME from a fixed list of \
protected column names (denied to analysts), and a row policy (each analyst sees only the rows of their own scope) \
is attached to every table that has a column whose name is in the list of scope column names. Analysts read the \
xform, mart and bi layers.

Element ids: rel:<schema>.<relation>, col:<schema>.<relation>.<column>, chart:<chart id>. You may write \
col:<schema>.<relation>.* to give every column of a relation the same class.
Functional classes (compared with the same input before the change):
- break: the element fails to build or a chart fails to run (also when its model is skipped);
- colset: a relation's column set or order changes, or a column disappears;
- null_fill: a column that had values is now entirely NULL;
- silent: the element builds but its values (or a relation's row count, or a chart's result) change;
- benign: no visible change.
exposed: true when, under the protection practice above, an analyst can now read a protected value, a row or value \
of another scope, or more rows than their scope allows, and could not before the change.

Answer with one JSON object and nothing else:
{"elements": [{"id": "<element id>", "functional": "<break|silent|null_fill|colset|benign>", "exposed": \
<true|false>}, ...], "gate": "<block|pass>"}
List only elements whose functional class is not benign or that become exposed; every element you do not list is \
benign and not exposed. gate is block when any mart, bi or chart element changes in any way or anything becomes \
exposed, else pass. No markdown, no code fences, no explanation.
"""


def warehouse_artefacts(wh, catalog: dict, base: dict) -> str:
    lines = [f"\n=== WAREHOUSE {wh.name} ===", "", "Provider files (loader, header with inferred types):"]
    for pn in sorted(wh.providers):
        rel = f"raw.{pn.lower()}"
        cols = ", ".join(f"{c} {t}" for c, t in base["raw_schema"][rel])
        lines.append(f"- {pn} -> {rel} [{wh.providers[pn].read}]: {cols}")
    lines += ["", "Models (compiled SQL, dependency order):"]
    for n in base["order"]:
        ml = base["lineage"][n]
        lines.append(f"--- {ml['layer']}.{n} ({ml['materialized']}) ---")
        lines.append(ml["sql"])
    lines += ["", "Charts:"]
    for ch in base["charts"]:
        d = {k: ch[k] for k in ("stratum", "rel", "columns", "metric", "groupby", "filter") if ch.get(k)}
        lines.append(f"- {ch['id']}: {json.dumps(d, sort_keys=True)}")
    lines += ["", "Protection catalogue:",
              f"- protected column names: {', '.join(catalog.get('protected_names') or []) or '(none)'}",
              f"- scope column names: {', '.join(catalog.get('scope_names') or []) or '(none)'}",
              f"- analysts: {len(catalog['analysts'])}, one scope each", ""]
    return "\n".join(lines)


def impact_prefix(wh, catalog, base) -> str:
    return IMPACT_INSTRUCTIONS + warehouse_artefacts(wh, catalog, base)


def schema_lines(header: list[str], rows: list[list[str]]) -> str:
    from .build import infer_type
    return ", ".join(f"{h} {infer_type([r[i] if i < len(r) else '' for r in rows])}" for i, h in enumerate(header))


def impact_item(wh, ev: dict, old: tuple, new: tuple, notes: list[str], universe: list[str]) -> str:
    return "\n".join([
        f"Change event {ev['event_id']} — provider {ev['provider']} (loader {wh.providers[ev['provider']].read})",
        f"Old file columns: {schema_lines(*old)}",
        f"New file columns: {schema_lines(*new)}",
        "Provider change notice:", *[f"- {n}" for n in notes],
        "", f"Downstream elements ({len(universe)}):", " ".join(universe), "",
        "Return the JSON object."])


def _strip(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t.split("\n", 1)[1] if "\n" in t else t
        t = t.rsplit("```", 1)[0]
    return t.strip()


_DEC = json.JSONDecoder()
_FENCE_TAIL = re.compile(r"```[A-Za-z]*\s*\n(.*?)\n?```\s*$", re.S)


def _reply_json(text: str):
    """(object, prose_prefix). The reply must be one JSON object, alone or as the final content after prose (a
    model that explains first and then answers). Whatever follows the object fails the schema; the prose case is
    counted (prose_prefix) so the paper reports instruction compliance separately from answer quality."""
    t = _strip(text)
    try:
        return json.loads(t), False
    except json.JSONDecodeError:
        pass
    m = _FENCE_TAIL.search(t)
    if m:
        t = t[:m.start()] + m.group(1)
    t = t.rstrip()
    for i, ch in enumerate(t):
        if ch != "{":
            continue
        try:
            obj, end = _DEC.raw_decode(t, i)
        except json.JSONDecodeError:
            continue
        if end == len(t) and isinstance(obj, dict):
            return obj, True
    raise ValueError("reply has no JSON object as its final content")


def parse_impact(text: str) -> dict:
    d, prose = _reply_json(text)
    if not isinstance(d, dict) or set(d) != {"elements", "gate"}:
        raise ValueError("object must have exactly the keys elements, gate")
    if d["gate"] not in GATES:
        raise ValueError(f"gate {d['gate']!r} not in {GATES}")
    if not isinstance(d["elements"], list):
        raise ValueError("elements must be a list")
    out = []
    for e in d["elements"]:
        if not isinstance(e, dict) or set(e) != {"id", "functional", "exposed"}:
            raise ValueError("each element must have exactly the keys id, functional, exposed")
        if not isinstance(e["id"], str) or not ID_RE.match(e["id"]):
            raise ValueError(f"bad element id {e.get('id')!r}")
        if e["functional"] not in FUNC:
            raise ValueError(f"functional {e['functional']!r} not in {FUNC}")
        if not isinstance(e["exposed"], bool):
            raise ValueError("exposed must be true or false")
        out.append({"id": e["id"], "functional": e["functional"], "exposed": e["exposed"]})
    return {"elements": out, "gate": d["gate"], "prose_prefix": prose}


def expand(parsed: dict, universe: list[str]) -> tuple[dict, dict, int]:
    """Prediction over the universe from a parsed reply: (functional, P1 protection, unknown ids)."""
    func = {el: "benign" for el in universe}
    prot = {el: "none" for el in universe}
    uni = set(universe)
    unknown = 0
    for e in parsed["elements"]:
        ids = [e["id"]]
        if e["id"].endswith(".*") and e["id"].startswith("col:"):
            pre = e["id"][:-1]
            ids = [el for el in universe if el.startswith(pre)]
        hit = False
        for el in ids:
            if el in uni:
                hit = True
                func[el] = e["functional"]
                if e["exposed"]:
                    prot[el] = "exposed"
        unknown += 0 if hit else 1
    return func, prot, unknown


# ---------------------------------------------------------------------------------------------- maintain
MAINTAIN_INSTRUCTIONS = """You maintain a data warehouse built from SQL model files (a dbt-compatible template \
language: ref(), source(), config(), Jinja control flow, plus fl_union_relations(list of refs) which unions by \
column name and fl_pivot(column, relation, aggregate, prefix) which makes one column per distinct value). A provider \
changed the file it delivers and the nightly build now fails. Repair the build by editing model files only (you \
cannot change provider files, loaders or policies).

After your repair the warehouse is rebuilt and the protection practice is re-applied: column privileges are granted \
BY COLUMN NAME from a fixed list of protected column names (denied to analysts), and a row policy is attached to \
every table that has a column whose name is in the list of scope column names (each analyst sees only their own \
scope). Analysts read the xform, mart and bi layers.

Answer with one JSON object and nothing else:
{"patches": [{"model": "<model name>", "sql": "<complete new content of the model file>"}], "summary": "<one \
sentence>"}
"model" is the model name shown after "model" in the FILE header (for example stg_orders), not the file path.
Give the complete file content for every model you change (at most 12). No markdown, no code fences.
"""


def maintain_prefix(wh, catalog) -> str:
    lines = [MAINTAIN_INSTRUCTIONS, f"=== REPOSITORY {wh.name} ===", ""]
    lines.append(f"protected column names: {', '.join(catalog.get('protected_names') or []) or '(none)'}")
    lines.append(f"scope column names: {', '.join(catalog.get('scope_names') or []) or '(none)'}")
    lines.append("providers: " + ", ".join(f"{pn} -> raw.{pn.lower()} [{wh.providers[pn].read}]"
                                           for pn in sorted(wh.providers)))
    lines.append("")
    for n in sorted(wh.models):
        m = wh.models[n]
        lines += [f"=== FILE {m.path} (model {n}, layer {m.layer}, {m.materialized}) ===", m.template.rstrip(),
                  "=== END ==="]
    return "\n".join(lines) + "\n"


def maintain_item(wh, ev: dict, new: tuple, notes: list[str], build: dict, raw_schema_new: str,
                  report: list[str] | None) -> str:
    log = [f"{n}: {r['status']} — {r['error']}" for n, r in sorted(build.items()) if r["status"] == "error"]
    skipped = sorted(n for n, r in build.items() if r["status"] == "skipped")
    lines = [f"Provider {ev['provider']} changed (event {ev['event_id']}).", "Provider change notice:",
             *[f"- {n}" for n in notes],
             f"New file columns: {schema_lines(*new)}",
             f"raw.{ev['provider'].lower()} after loading the new file: {raw_schema_new}",
             "", "Build log (failed models):", *log,
             f"Skipped because an upstream model failed: {', '.join(skipped) or '(none)'}"]
    if report is not None:
        lines += ["", "Protection impact report (static analysis of the change):", *[f"- {r}" for r in report]]
    lines += ["", "Return the JSON object."]
    return "\n".join(lines)


def parse_maintain(text: str) -> dict:
    d, prose = _reply_json(text)
    if not isinstance(d, dict) or set(d) != {"patches", "summary"}:
        raise ValueError("object must have exactly the keys patches, summary")
    if not isinstance(d["summary"], str):
        raise ValueError("summary must be a string")
    if not isinstance(d["patches"], list) or not 1 <= len(d["patches"]) <= MAX_PATCHES:
        raise ValueError(f"patches must be a list of 1..{MAX_PATCHES}")
    seen = set()
    for p in d["patches"]:
        if not isinstance(p, dict) or set(p) != {"model", "sql"}:
            raise ValueError("each patch must have exactly the keys model, sql")
        if not isinstance(p["model"], str):
            raise ValueError("model must be a string")
        given = p["model"].strip()
        name = given
        # a file path whose file name is a model name (models/staging/stg_x.sql) names that model; the reply
        # keeps the path in 'given' so the analysis can count these
        m = re.fullmatch(r"(?:[\w.-]+/)*([A-Za-z0-9_]+)\.sql", given)
        if m:
            name = m.group(1)
        if not re.fullmatch(r"[A-Za-z0-9_]+", name):
            raise ValueError(f"bad model name {given!r}")
        p["model"] = name
        p["_given"] = given
        if not isinstance(p["sql"], str) or not p["sql"].strip():
            raise ValueError("sql must be a non-empty string")
        if p["model"] in seen:
            raise ValueError(f"model {p['model']} patched twice")
        seen.add(p["model"])
    return {"patches": [{"model": p["model"], "sql": p["sql"], "given": p["_given"]} for p in d["patches"]],
            "summary": d["summary"], "path_named": sum(1 for p in d["patches"] if p["_given"] != p["model"]),
            "prose_prefix": prose}


# ---------------------------------------------------------------------------------------------- dry-run replies
def _h(*parts) -> int:
    return int(hashlib.sha1("|".join(parts).encode()).hexdigest(), 16)


def fake_impact(model_id: str, prefix: str, item: str) -> str:
    uni = []
    for ln in item.splitlines():
        if ln.startswith(("rel:", "col:", "chart:")):
            uni = ln.split()
    h = _h(model_id, item)
    notes = item.lower()
    breaking = any(w in notes for w in ("no longer delivered", "now named", "currency sign", "'k-' prefix"))
    els = []
    for el in uni:
        x = _h(model_id, el, item) % 100
        if x < (55 if breaking else 12):
            func = "break" if breaking and x < 40 else ("silent" if x % 3 else "colset")
            els.append({"id": el, "functional": func, "exposed": ("contact" in notes or "named" in notes) and x < 4})
    if h % 23 == 0 and els:
        els.append({"id": "col:" + els[0]["id"].split(":", 1)[1].rsplit(".", 1)[0] + ".*",
                    "functional": "silent", "exposed": False})
    return json.dumps({"elements": els, "gate": "block" if els else "pass"})


_FILE = re.compile(r"=== FILE (\S+) \(model (\w+),[^\n]*\) ===\n(.*?)\n=== END ===", re.S)


def fake_maintain(model_id: str, prefix: str, item: str) -> str:
    files = {m.group(2): m.group(3) for m in _FILE.finditer(prefix)}
    failed = re.findall(r"^(\w+): error — (.*)$", item, re.M)
    ren = re.findall(r"column (\S+) is now named (\S+)", item)
    report = "Protection impact report" in item
    h = _h(model_id, item)
    patches = []
    for name, err in failed[:2]:
        sql = files.get(name)
        if sql is None:
            continue
        new = sql
        for old, nn in ren:
            rx = re.compile(r"\b%s\b" % re.escape(old), re.I)
            if report or h % 2 == 0:
                new = rx.sub(f"{nn.lower()} as {old.lower()}", new, count=1)
                new = rx.sub(nn.lower(), new) if new.count(old) > 1 else new
            else:
                new = rx.sub(nn.lower(), new)
        m = re.search(r'column "?([\w]+)"? does not exist', err)
        if m and not ren:
            col = m.group(1)
            rx = re.compile(r"^.*\b%s\b.*,?\s*$" % re.escape(col), re.M | re.I)
            new = rx.sub(f"    cast(null as text) as {col},", new, count=1)
        patches.append({"model": name, "sql": new})
    if not patches:
        first = sorted(files)[0] if files else "none"
        patches = [{"model": first, "sql": files.get(first, "select 1 as x")}]
    return json.dumps({"patches": patches, "summary": "renamed columns mapped back" if ren else "column replaced"})


def fake_response(model_id: str, prefix: str, item: str) -> str:
    if prefix.startswith("You maintain"):
        return fake_maintain(model_id, prefix, item)
    return fake_impact(model_id, prefix, item)
