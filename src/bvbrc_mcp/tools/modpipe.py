"""ModularService (modpipe) tools: the module catalog, the curated templates and
the pipeline check, read through the modpipe API (``config.modpipe_url``).

Prototype (``service-builder`` branch). These tools are deliberately **not** in
``ALL_TOOL_SCHEMAS`` / ``TOOL_DISPATCH``: the MCP servers and the six existing
Copilot agents never see them. The harness offers them to its pipeline builder
agent only (``MODPIPE_TOOL_SCHEMAS`` / ``MODPIPE_TOOL_DISPATCH``).

A **module** wraps one tool (fastp, SPAdes, ...) with typed input and output
**ports** and **parameters**. A **pipeline** wires modules into steps:

    {"schema": "modpipe/pipeline/v1", "name": ..., "description": ...,
     "inputs":  {"<name>": {"type": "<type>"}},
     "steps":   {"<step>": {"module": "<module>",
                            "in": {"<port>": "$inputs.<name>" | "<step>.<port>" | [..]},
                            "params": {"<param>": value}}},
     "outputs": {"<name>": "<step>.<port>"},
     "ui":      {"expose": ["<step>.params.<param>", ...]}}

Types are dotted names; ``a.b.c`` is-a ``a.b`` is-a ``a`` (the same rule as
``modpipe.types.TypeSystem``). The check runs on the modpipe server
(``POST /api/validate`` with ``service: true``: a service's inputs carry no data,
the form supplies it).
"""

from __future__ import annotations

import difflib
import json
import time
from typing import Any, Dict, List, Optional

import httpx

CATALOG_TTL_SECONDS = 300
HTTP_TIMEOUT_SECONDS = 30.0
MAX_DESCRIBE = 8
MAX_SEARCH = 25

# modpipe_url -> (fetched_at, catalog)
_CATALOG_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}


class ModpipeError(Exception):
    def __init__(self, message: str, error_type: str = "MODPIPE_ERROR"):
        super().__init__(message)
        self.error_type = error_type


def _error(exc: ModpipeError) -> Dict[str, Any]:
    return {"error": str(exc), "errorType": exc.error_type}


def clear_catalog_cache() -> None:
    _CATALOG_CACHE.clear()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _base_url(config: Any) -> str:
    url = (getattr(config, "modpipe_url", None) or "").strip().rstrip("/")
    if not url:
        raise ModpipeError(
            "The pipeline builder is not configured on this server (no modpipe_url). "
            "Tell the user it is unavailable here.",
            "NOT_CONFIGURED",
        )
    return url


async def _request(config: Any, method: str, path: str, body: Any = None) -> Any:
    """One modpipe API call as the signed-in user; JSON back or ModpipeError."""
    headers = {"Accept": "application/json"}
    token = getattr(config, "bvbrc_auth_token", None)
    if token:
        headers["Authorization"] = token
    url = _base_url(config) + path
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(HTTP_TIMEOUT_SECONDS)) as client:
            resp = await client.request(method, url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        raise ModpipeError(f"The modpipe server did not answer ({type(exc).__name__}).", "UNAVAILABLE")
    if resp.status_code == 404:
        raise ModpipeError(_api_message(resp) or f"not found: {path}", "NOT_FOUND")
    if resp.status_code >= 400:
        raise ModpipeError(
            f"The modpipe server refused the request (HTTP {resp.status_code}): {_api_message(resp)}",
            "API_ERROR",
        )
    try:
        return resp.json()
    except ValueError:
        raise ModpipeError("The modpipe server sent something that is not JSON.", "API_ERROR")


def _api_message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            return str(data.get("error") or data.get("message") or "")[:300]
    except ValueError:
        pass
    return resp.text[:300]


async def get_catalog(config: Any, refresh: bool = False) -> Dict[str, Any]:
    """``GET /api/catalog``, cached per server for a few minutes."""
    key = _base_url(config)
    hit = _CATALOG_CACHE.get(key)
    if hit and not refresh and time.time() - hit[0] < CATALOG_TTL_SECONDS:
        return hit[1]
    catalog = await _request(config, "GET", "/api/catalog")
    if not isinstance(catalog, dict) or not isinstance(catalog.get("modules"), dict):
        raise ModpipeError("The modpipe catalog has an unexpected shape.", "API_ERROR")
    _CATALOG_CACHE[key] = (time.time(), catalog)
    return catalog


# ---------------------------------------------------------------------------
# Type rules (mirror modpipe.types.TypeSystem)
# ---------------------------------------------------------------------------


def is_a(sub: str, sup: str) -> bool:
    return sub == sup or sub.startswith(sup + ".")


def _is_abstract(catalog: Dict[str, Any], tid: str) -> bool:
    return bool((catalog.get("types") or {}).get(tid, {}).get("abstract"))


def _converters(catalog: Dict[str, Any], src: str, dst: str) -> List[str]:
    return [
        c["module"] for c in catalog.get("converters") or []
        if c.get("status") == "available" and is_a(src, c.get("from", "")) and is_a(c.get("to", ""), dst)
    ]


def connection(catalog: Dict[str, Any], src: str, dst: str, derived: bool = False) -> str:
    """Can a value of type *src* feed an input port of type *dst*?

    ``yes`` (src is-a dst), ``maybe`` (dst is narrower and src is abstract or
    follows an input's type: the check decides), ``convert`` (a converter module
    is inserted), ``no``.
    """
    if is_a(src, dst):
        return "yes"
    if is_a(dst, src) and (derived or _is_abstract(catalog, src)):
        return "maybe"
    if _converters(catalog, src, dst):
        return "convert"
    return "no"


# ---------------------------------------------------------------------------
# Compact views
# ---------------------------------------------------------------------------


def _port(p: Dict[str, Any]) -> str:
    return f"{p['id']}:{p['type']}" + ("?" if p.get("required") is False else "")


def _row(m: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": m["id"],
        "label": m.get("label"),
        "category": m.get("category"),
        "inputs": [_port(p) for p in m.get("inputs") or []],
        "outputs": [_port(p) for p in m.get("outputs") or []],
    }


def module_index(catalog: Dict[str, Any]) -> str:
    """One line per module, for the builder's prompt (``?`` = optional port)."""
    lines = []
    for m in sorted(catalog["modules"].values(), key=lambda m: (m.get("category") or "", m["id"])):
        ins = ", ".join(_port(p) for p in m.get("inputs") or [])
        outs = ", ".join(_port(p) for p in m.get("outputs") or [])
        lines.append(f"- {m['id']} [{m.get('category')}] in({ins}) out({outs})")
    return "\n".join(lines)


def type_vocabulary(catalog: Dict[str, Any]) -> str:
    """The type tree, one line per type, for the builder's prompt."""
    lines = []
    for tid, d in sorted((catalog.get("types") or {}).items()):
        if d.get("registry_only"):
            continue
        desc = d.get("description") or ""
        lines.append(f"- {tid}{' (abstract)' if d.get('abstract') else ''}{': ' + desc if desc else ''}")
    return "\n".join(lines)


def _param(spec: Dict[str, Any]) -> Dict[str, Any]:
    keep = ("id", "type", "default", "enum", "enum_help", "min", "max", "pattern", "label", "description",
            "advanced", "db_type")
    out = {k: spec[k] for k in keep if spec.get(k) is not None}
    if spec.get("choices"):
        out["choices"] = [c.get("value") for c in spec["choices"]]
    return out


def _describe(m: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": m["id"], "label": m.get("label"), "description": m.get("description"),
        "category": m.get("category"),
    }
    if m.get("service"):
        out["runs_bvbrc_service"] = m["service"]
    tool = m.get("tool") or {}
    if tool.get("version"):
        out["tool_version"] = tool["version"]
    out["inputs"] = [
        {k: p[k] for k in ("id", "type", "required", "cardinality", "description") if p.get(k) is not None}
        for p in m.get("inputs") or []
    ]
    outputs = []
    for p in m.get("outputs") or []:
        o = {k: p[k] for k in ("id", "type", "description", "when") if p.get(k) is not None}
        if p.get("type_from"):
            o["type_follows_input"] = (p["type_from"] or {}).get("port")
        outputs.append(o)
    out["outputs"] = outputs
    out["params"] = [_param(s) for s in m.get("params") or []]
    return out


def _unknown(catalog: Dict[str, Any], ids: List[str]) -> Dict[str, Any]:
    known = list(catalog["modules"])
    return {i: difflib.get_close_matches(i, known, n=3, cutoff=0.5) for i in ids}


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


async def modpipe_search_modules(
    text: Optional[str] = None,
    category: Optional[str] = None,
    consumes: Optional[str] = None,
    produces: Optional[str] = None,
    limit: int = 15,
    config: Any = None,
    headers: Any = None,
) -> Dict[str, Any]:
    """Modules matching every filter given, as compact rows."""
    try:
        catalog = await get_catalog(config)
    except ModpipeError as exc:
        return _error(exc)
    types = catalog.get("types") or {}
    for name, t in (("consumes", consumes), ("produces", produces)):
        if t and t not in types:
            close = difflib.get_close_matches(t, list(types), n=5, cutoff=0.4)
            return {"error": f"Unknown type {t!r} for {name}.", "errorType": "UNKNOWN_TYPE", "close_matches": close}
    if category and category not in (catalog.get("categories") or {}):
        return {"error": f"Unknown category {category!r}.", "errorType": "UNKNOWN_CATEGORY",
                "categories": sorted(catalog.get("categories") or {})}

    words = [w for w in (text or "").lower().split() if w]
    scored = []
    for m in catalog["modules"].values():
        if category and m.get("category") != category:
            continue
        if consumes and not any(
            connection(catalog, consumes, p["type"]) != "no" for p in m.get("inputs") or []
        ):
            continue
        if produces and not any(
            is_a(p["type"], produces)
            or (is_a(produces, p["type"]) and (p.get("type_from") or _is_abstract(catalog, p["type"])))
            for p in m.get("outputs") or []
        ):
            continue
        score = 0
        if words:
            hay = " ".join(str(x) for x in (
                m["id"], m.get("label"), m.get("description"), m.get("category"), (m.get("tool") or {}).get("id"),
            )).lower()
            score = sum(1 for w in words if w in hay)
            if score == 0:
                continue
        scored.append((score, m))
    if words:
        best = max((s for s, _ in scored), default=0)
        all_words = [m for s, m in scored if s == len(words)]
        matched = all_words or [m for s, m in sorted(scored, key=lambda x: -x[0]) if s == best]
    else:
        matched = [m for _, m in scored]
    limit = max(1, min(int(limit or 15), MAX_SEARCH))
    rows = [_row(m) for m in sorted(matched, key=lambda m: m["id"])]
    result: Dict[str, Any] = {"count": len(rows), "modules": rows[:limit]}
    if len(rows) > limit:
        result["truncated"] = True
    if not rows:
        result["note"] = "No module matches. Do not invent one; tell the user the catalog has no module for this."
    return result


async def modpipe_describe_modules(
    modules: List[str],
    config: Any = None,
    headers: Any = None,
) -> Dict[str, Any]:
    """Ports and parameters of the named modules."""
    if isinstance(modules, str):
        modules = [modules]
    if not modules:
        return {"error": "Give at least one module id.", "errorType": "INVALID_PARAMETERS"}
    try:
        catalog = await get_catalog(config)
    except ModpipeError as exc:
        return _error(exc)
    ids = list(dict.fromkeys(str(m) for m in modules))[:MAX_DESCRIBE]
    found = [_describe(catalog["modules"][i]) for i in ids if i in catalog["modules"]]
    missing = [i for i in ids if i not in catalog["modules"]]
    result: Dict[str, Any] = {"modules": found}
    if missing:
        result["unknown"] = _unknown(catalog, missing)
        result["note"] = "Unknown module ids are not in the catalog; use only ids from the catalog."
    if len(modules) > MAX_DESCRIBE:
        result["skipped"] = [str(m) for m in modules[MAX_DESCRIBE:]]
        result["note_limit"] = f"At most {MAX_DESCRIBE} modules per call; ask again for the rest."
    return result


async def modpipe_next_modules(
    output: str,
    config: Any = None,
    headers: Any = None,
) -> Dict[str, Any]:
    """Module inputs that can take a module output (``module.port``) or a type."""
    try:
        catalog = await get_catalog(config)
    except ModpipeError as exc:
        return _error(exc)
    output = (output or "").strip()
    derived = False
    if "." in output and output.split(".", 1)[0] in catalog["modules"]:
        mid, port = output.split(".", 1)
        ports = {p["id"]: p for p in catalog["modules"][mid].get("outputs") or []}
        if port not in ports:
            return {"error": f"{mid} has no output {port!r}.", "errorType": "UNKNOWN_PORT",
                    "outputs": [_port(p) for p in ports.values()]}
        src = ports[port]["type"]
        derived = bool(ports[port].get("type_from"))
    elif output in (catalog.get("types") or {}):
        src = output
    else:
        return {"error": f"{output!r} is neither <module>.<output port> nor a known type.",
                "errorType": "INVALID_PARAMETERS"}
    yes, maybe, convert = [], [], []
    for m in sorted(catalog["modules"].values(), key=lambda m: m["id"]):
        for p in m.get("inputs") or []:
            c = connection(catalog, src, p["type"], derived)
            entry = f"{m['id']}.{p['id']} ({p['type']})"
            if c == "yes":
                yes.append(entry)
            elif c == "maybe":
                maybe.append(entry)
            elif c == "convert":
                convert.append(f"{entry} via {', '.join(_converters(catalog, src, p['type']))}")
    return {
        "from": output, "type": src, "type_follows_input": derived,
        "fits": yes, "fits_if_concrete_type_matches": maybe, "fits_after_converter": convert,
    }


async def modpipe_list_templates(config: Any = None, headers: Any = None) -> Dict[str, Any]:
    """The curated templates: name, purpose, step chain, inputs and form options."""
    try:
        rows = await _request(config, "GET", "/api/templates")
    except ModpipeError as exc:
        return _error(exc)
    out = []
    for t in rows if isinstance(rows, list) else []:
        out.append({
            "template": t.get("template"),
            "label": t.get("label"),
            "category": t.get("category"),
            "description": t.get("description"),
            "steps": " -> ".join(f"{s.get('id')}:{s.get('module')}" for s in t.get("steps") or []),
            "inputs": [f"{i.get('name')}:{i.get('type')}" for i in t.get("inputs") or []],
            "form_options": [p.get("key") for p in t.get("params") or []],
        })
    return {"count": len(out), "templates": out}


async def modpipe_get_template(name: str, config: Any = None, headers: Any = None) -> Dict[str, Any]:
    """A curated template as an editable pipeline (example data removed)."""
    try:
        res = await _request(config, "GET", f"/api/templates/{name}")
    except ModpipeError as exc:
        if exc.error_type == "NOT_FOUND":
            return {"error": f"There is no template {name!r}. Call modpipe_list_templates.",
                    "errorType": "NOT_FOUND"}
        return _error(exc)
    return {"template": res.get("template"), "label": res.get("label"), "pipeline": res.get("pipeline")}


def _check_expose(catalog: Dict[str, Any], pipeline: Dict[str, Any]) -> List[str]:
    """Problems with ``ui.expose`` (the service form's options); the server does not check them."""
    problems = []
    steps = pipeline.get("steps") or {}
    for key in (pipeline.get("ui") or {}).get("expose") or []:
        parts = str(key).split(".")
        if len(parts) != 3 or parts[1] != "params":
            problems.append(f"ui.expose: {key!r} must be <step>.params.<param>")
            continue
        step = steps.get(parts[0])
        if not isinstance(step, dict):
            problems.append(f"ui.expose: {key!r}: no step {parts[0]!r}")
            continue
        mod = catalog["modules"].get(step.get("module"))
        if mod and parts[2] not in {p["id"] for p in mod.get("params") or []}:
            problems.append(f"ui.expose: {key!r}: {mod['id']} has no parameter {parts[2]!r}")
    return problems


def pipeline_chain(pipeline: Dict[str, Any]) -> str:
    """``trim:fastp -> assemble:spades -> qc:quast`` in step order."""
    steps = pipeline.get("steps") if isinstance(pipeline, dict) else None
    if not isinstance(steps, dict):
        return ""
    return " -> ".join(f"{sid}:{(st or {}).get('module')}" for sid, st in steps.items())


async def modpipe_validate_pipeline(
    pipeline: Any,
    config: Any = None,
    headers: Any = None,
) -> Dict[str, Any]:
    """Check a pipeline as a service stores it (inputs without data)."""
    if isinstance(pipeline, str):
        try:
            pipeline = json.loads(pipeline)
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"pipeline is not valid JSON: {exc}", "errorType": "INVALID_PARAMETERS"}
    if not isinstance(pipeline, dict):
        return {"ok": False, "error": "pipeline must be a JSON object.", "errorType": "INVALID_PARAMETERS"}
    try:
        catalog = await get_catalog(config)
        res = await _request(config, "POST", "/api/validate", {"pipeline": pipeline, "service": True})
    except ModpipeError as exc:
        return {"ok": False, **_error(exc)}
    expose = _check_expose(catalog, pipeline)
    errors = list(res.get("errors") or []) + expose
    checked = res.get("pipeline") or {}
    auto = [sid for sid, st in (checked.get("steps") or {}).items() if (st or {}).get("auto")]
    steps = {
        sid: {"module": st.get("module"), "outputs": st.get("outputs")}
        for sid, st in (res.get("steps") or {}).items()
    }
    out: Dict[str, Any] = {
        "ok": not errors,
        "errors": errors,
        "warnings": list(res.get("warnings") or []),
        "chain": pipeline_chain(pipeline),
        "steps": steps,
        "resources": res.get("resources"),
    }
    if auto:
        out["converters_inserted"] = auto
        out["note"] = (
            "The check inserted converter steps automatically; the builder does the same, "
            "so you do not need to add them."
        )
    return out


# ---------------------------------------------------------------------------
# Schemas and dispatch (harness-only; see the module docstring)
# ---------------------------------------------------------------------------


def _schema(name: str, description: str, properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required},
    }}


MODPIPE_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    _schema(
        "modpipe_search_modules",
        "Find ModularService tool modules. Every filter given must match: text (words in the id, label, "
        "description or tool name), category, consumes (a type the module can take as input) or produces "
        "(a type it outputs). Returns compact rows with typed ports (port:type, ? = optional). An empty "
        "result means the catalog has no such module.",
        {
            "text": {"type": "string", "description": "Words to look for, e.g. a tool name or a task"},
            "category": {"type": "string", "description": "A catalog category, e.g. read_qc, assembly"},
            "consumes": {"type": "string", "description": "A type the module must accept, e.g. sequences.protein"},
            "produces": {"type": "string", "description": "A type the module must output"},
            "limit": {"type": "integer", "description": f"Rows to return (default 15, max {MAX_SEARCH})"},
        },
        [],
    ),
    _schema(
        "modpipe_describe_modules",
        "Full description of up to 8 modules: input ports, output ports (type_follows_input = the output's "
        "type follows that input's, e.g. paired in -> paired out) and parameters with type, default, allowed "
        "values and help. Call this before using a module's port or parameter names.",
        {"modules": {"type": "array", "items": {"type": "string"}, "description": "Module ids"}},
        ["modules"],
    ),
    _schema(
        "modpipe_next_modules",
        "Which module inputs can take a given output. Give '<module>.<output port>' (e.g. spades.contigs) or "
        "a type. Returns inputs that fit, inputs that fit if the concrete type matches at run time, and inputs "
        "that fit after an automatic converter.",
        {"output": {"type": "string", "description": "'<module>.<output port>' or a type"}},
        ["output"],
    ),
    _schema(
        "modpipe_list_templates",
        "The curated pipeline templates: name, purpose, step chain, inputs and the options on their form. "
        "Good starting points; get one with modpipe_get_template.",
        {},
        [],
    ),
    _schema(
        "modpipe_get_template",
        "One curated template as an editable pipeline JSON (example data removed).",
        {"name": {"type": "string", "description": "Template name from modpipe_list_templates"}},
        ["name"],
    ),
    _schema(
        "modpipe_validate_pipeline",
        "Check a pipeline as a reusable service: modules exist, every connection's types fit, parameter "
        "values are allowed, outputs and ui.expose refer to real steps. Inputs carry no data (the service's "
        "form supplies it). Returns ok, errors and warnings located by step and port, the step chain and a "
        "resource estimate. Call it after every change and fix every error it reports.",
        {"pipeline": {
            "type": "object",
            "description": "The whole pipeline: schema, name, description, inputs, steps, outputs, ui.expose",
        }},
        ["pipeline"],
    ),
]

MODPIPE_TOOL_DISPATCH = {
    "modpipe_search_modules": modpipe_search_modules,
    "modpipe_describe_modules": modpipe_describe_modules,
    "modpipe_next_modules": modpipe_next_modules,
    "modpipe_list_templates": modpipe_list_templates,
    "modpipe_get_template": modpipe_get_template,
    "modpipe_validate_pipeline": modpipe_validate_pipeline,
}

MODPIPE_TOOL_NAMES: frozenset[str] = frozenset(MODPIPE_TOOL_DISPATCH)

assert {s["function"]["name"] for s in MODPIPE_TOOL_SCHEMAS} == set(MODPIPE_TOOL_NAMES)
