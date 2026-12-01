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
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import httpx

from bvbrc_mcp.tools._clients import get_json_rpc

CATALOG_TTL_SECONDS = 300
HTTP_TIMEOUT_SECONDS = 30.0
SUBMIT_TIMEOUT_SECONDS = 150.0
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


async def _request(config: Any, method: str, path: str, body: Any = None, timeout: float = HTTP_TIMEOUT_SECONDS) -> Any:
    """One modpipe API call as the signed-in user; JSON back or ModpipeError."""
    headers = {"Accept": "application/json"}
    token = getattr(config, "bvbrc_auth_token", None)
    if token:
        headers["Authorization"] = token
    url = _base_url(config) + path
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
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
# Saved services: list, describe, run (Copilot phase C)
#
# A service is a workspace folder /<user>/home/services/<id>/ holding
# service.json (the current version: label, version, form, pipeline,
# chat_session_id) and versions/. A folder with deleted.json is hidden.
# Running one is POST /api/submit {service: {path, version}, inputs,
# options, disabled, output_path, output_file}; the API merges the form's
# values into that version's pipeline, checks it and submits it (GoWe).
# ---------------------------------------------------------------------------

SERVICES_LIMIT = 30
RUN_NAME_RE = re.compile(r"^[A-Za-z0-9 _.()+-]{1,100}$")

# What each input-source kind looks like in modpipe_run_service's `inputs`.
SOURCE_SHAPES: Dict[str, str] = {
    "paired_end_libs": '{"paired_end_libs": [{"read1": "<workspace path>", "read2": "<workspace path>", "sample_id": "<name>"}]}',
    "single_end_libs": '{"single_end_libs": [{"read": "<workspace path>", "sample_id": "<name>"}]}',
    "srr_ids": '{"srr_ids": ["<SRA run accession>"]}',
    "wsid": '{"wsid": "<workspace path>"}',
    "wsids": '{"wsids": ["<workspace path>"]}',
    "genome_ids": '{"genome_ids": ["<BV-BRC genome id>"]}',
    "genome_group": '{"genome_group": "<workspace path of the genome group>"}',
    "feature_group": '{"feature_group": "<workspace path of the feature group>"}',
    "feature_ids": '{"feature_ids": ["fig|<...>"]}',
    "fasta_data": '{"fasta_data": "<FASTA text>"}',
    "database_file": '{"database_file": "<one of the choices>"}',
}


def _token(config: Any) -> Optional[str]:
    return getattr(config, "bvbrc_auth_token", None)


def _user(config: Any) -> Optional[str]:
    m = re.search(r"(?:^|[|&])un=([^|&]+)", _token(config) or "")
    return m.group(1).strip() if m else None


def services_root(config: Any) -> str:
    user = _user(config)
    if not user:
        raise ModpipeError("No signed-in BV-BRC user, so your services cannot be read.", "NO_USER")
    return f"/{user}/home/services"


async def _ws(config: Any, method: str, params: Any) -> Any:
    url = getattr(config, "bvbrc_workspace_url", None) or "https://p3.theseed.org/services/Workspace"
    api = get_json_rpc(getattr(config, "mcp_server_path", None)).JsonRpcCaller(
        service_url=url, timeout=getattr(config, "tool_timeout_seconds", 30))
    try:
        got = await api.acall(method, params, token=_token(config))
    except Exception as exc:
        text = str(exc)
        if "not found" in text.lower() or "does not exist" in text.lower():
            raise ModpipeError("not found", "NOT_FOUND")
        raise ModpipeError(f"The workspace refused the request: {text[:200]}", "WORKSPACE_ERROR")
    return got[0] if isinstance(got, list) and len(got) == 1 else got


async def _service_docs(config: Any, folders: List[str]) -> Dict[str, Dict[str, Any]]:
    """``{folder: service.json}`` for the folders that hold a visible service."""
    if not folders:
        return {}
    listing = await _ws(config, "Workspace.ls", {"paths": folders})
    visible = []
    for folder in folders:
        names = {row[0] for row in (listing or {}).get(folder) or [] if isinstance(row, list) and row}
        if "service.json" in names and "deleted.json" not in names:
            visible.append(folder)
    if not visible:
        return {}
    got = await _ws(config, "Workspace.get", {"objects": [f + "/service.json" for f in visible]})
    docs: Dict[str, Dict[str, Any]] = {}
    for folder, obj in zip(visible, got or []):
        try:
            data = obj[1]
            doc = json.loads(data) if isinstance(data, str) else data
        except Exception:
            continue
        if isinstance(doc, dict) and doc.get("schema") == "modpipe/service/v1":
            docs[folder] = doc
    return docs


async def read_service(config: Any, path: str) -> Dict[str, Any]:
    """The current service.json of one service, or ModpipeError (NOT_FOUND, HIDDEN)."""
    folder = (path or "").rstrip("/")
    if folder.endswith("/service.json"):
        folder = folder[: -len("/service.json")]
    if not folder.startswith("/"):
        raise ModpipeError("Give the service's workspace folder path (from modpipe_list_services).", "INVALID_PARAMETERS")
    try:
        docs = await _service_docs(config, [folder])
    except ModpipeError as exc:
        if exc.error_type != "NOT_FOUND":
            raise
        docs = {}
    if folder not in docs:
        raise ModpipeError(f"There is no service at {folder} (or it was deleted).", "NOT_FOUND")
    return {**docs[folder], "path": folder}


async def modpipe_list_services(config: Any = None, headers: Any = None) -> Dict[str, Any]:
    """The user's saved services, the ones saved from this chat first."""
    try:
        root = services_root(config)
        listing = await _ws(config, "Workspace.ls", {"paths": [root]})
    except ModpipeError as exc:
        if exc.error_type == "NOT_FOUND":
            return {"count": 0, "services": [], "note": "The user has no saved services yet."}
        return _error(exc)
    folders = [f"{root}/{row[0]}" for row in (listing or {}).get(root) or []
               if isinstance(row, list) and len(row) > 1 and row[1] == "folder"]
    try:
        docs = await _service_docs(config, folders)
    except ModpipeError as exc:
        return _error(exc)
    session = getattr(config, "session_id", None)
    rows = []
    for folder, doc in docs.items():
        rows.append({
            "path": folder, "label": doc.get("label"), "version": doc.get("version"),
            "description": doc.get("description"), "updated": doc.get("updated"),
            "steps": pipeline_chain(doc.get("pipeline") or {}),
            "saved_from_this_chat": bool(session and doc.get("chat_session_id") == session),
        })
    this_chat = [r for r in rows if r["saved_from_this_chat"]]
    others = sorted((r for r in rows if not r["saved_from_this_chat"]), key=lambda r: r.get("updated") or "", reverse=True)
    rows = (sorted(this_chat, key=lambda r: r.get("updated") or "", reverse=True) + others)[:SERVICES_LIMIT]
    result: Dict[str, Any] = {"count": len(docs), "services": rows}
    if not rows:
        result["note"] = ("The user has no saved services. They save one with Save as service on a "
                          "pipeline card, or in the builder.")
    return result


async def modpipe_describe_service(path: str, config: Any = None, headers: Any = None) -> Dict[str, Any]:
    """A saved service's form: inputs with the data kinds each accepts, options, optional steps."""
    try:
        doc = await read_service(config, path)
        catalog = await get_catalog(config)
    except ModpipeError as exc:
        return _error(exc)
    pipeline = doc.get("pipeline") or {}
    form = doc.get("form") or {}
    inputs = []
    for f in form.get("inputs") or []:
        name = f.get("input")
        decl = (pipeline.get("inputs") or {}).get(name) or {}
        tid, coll = decl.get("type"), bool(decl.get("collection"))
        try:
            q = urlencode({"type": tid or "", "collection": "1" if coll else "0"})
            opts = await _request(config, "GET", f"/api/source_options?{q}")
        except ModpipeError:
            opts = []
        kinds = []
        for o in opts if isinstance(opts, list) else []:
            kind = o.get("kind")
            entry = {"kind": kind, "label": o.get("label"), "shape": SOURCE_SHAPES.get(kind, "")}
            if o.get("choices"):
                entry["choices"] = [c.get("value") for c in o["choices"]]
            kinds.append(entry)
        inputs.append({"input": name, "label": f.get("label"), "type": tid, "several_items": coll,
                       "accepts": kinds})
    options = []
    for o in form.get("options") or []:
        key = o.get("key") or ""
        parts = key.split(".")
        spec: Dict[str, Any] = {}
        step = (pipeline.get("steps") or {}).get(parts[0]) if len(parts) == 3 else None
        mod = catalog["modules"].get((step or {}).get("module"))
        for p in (mod or {}).get("params") or []:
            if len(parts) == 3 and p.get("id") == parts[2]:
                spec = _param(p)
        options.append({"key": key, "label": o.get("label"), "default": o.get("default"),
                        **{k: spec[k] for k in ("type", "enum", "min", "max", "description") if k in spec}})
    return {
        "path": doc["path"], "label": doc.get("label"), "version": doc.get("version"),
        "description": doc.get("description"), "steps": pipeline_chain(pipeline),
        "inputs": inputs, "options": options,
        "optional_steps": [{"step": s.get("step"), "label": s.get("label"), "on_by_default": s.get("default", True)}
                           for s in form.get("optional_steps") or []],
    }


def run_output_path(config: Any) -> str:
    """Where a run from the chat writes: the chat's folder, like every Copilot job."""
    session = getattr(config, "session_id", None)
    home = getattr(config, "workspace_path", None)
    if session and home:
        return f"{home.rstrip('/')}/chats/{session}"
    user = _user(config)
    if not user:
        raise ModpipeError("No signed-in BV-BRC user, so there is nowhere to write the results.", "NO_USER")
    return f"/{user}/home/Copilot runs"


def _run_name(run_name: Optional[str], label: str) -> str:
    name = (run_name or "").strip() or re.sub(r"[^A-Za-z0-9 _.()+-]+", "_", label or "run").strip("_ ")[:80] or "run"
    if not RUN_NAME_RE.match(name):
        raise ModpipeError("run_name: letters, digits, spaces and _ . ( ) + - only, at most 100 characters.",
                           "INVALID_PARAMETERS")
    return name


def run_body(arguments: Dict[str, Any], config: Any, doc: Dict[str, Any]) -> Dict[str, Any]:
    """The POST /api/submit body for a modpipe_run_service call (output in the chat's folder)."""
    if not isinstance(arguments.get("version"), int):
        raise ModpipeError("version is required: the version shown by modpipe_describe_service.", "INVALID_PARAMETERS")
    body: Dict[str, Any] = {
        "service": {"path": doc["path"], "version": arguments["version"]},
        "inputs": arguments.get("inputs") or {},
        "options": arguments.get("options") or {},
        "output_path": run_output_path(config),
        "output_file": _run_name(arguments.get("run_name"), doc.get("label") or ""),
    }
    if arguments.get("disabled_steps"):
        body["disabled"] = list(arguments["disabled_steps"])
    return body


def _source_summary(src: Any) -> str:
    if not isinstance(src, dict) or not src:
        return "?"
    kind, value = next(iter(src.items()))
    if kind == "paired_end_libs" and isinstance(value, list):
        names = [(lib or {}).get("sample_id") or str((lib or {}).get("read1", "")).rsplit("/", 1)[-1] for lib in value]
        return f"{len(value)} read pair{'s' if len(value) != 1 else ''} ({', '.join(names[:3])}{', ...' if len(names) > 3 else ''})"
    if kind == "single_end_libs" and isinstance(value, list):
        names = [(lib or {}).get("sample_id") or str((lib or {}).get("read", "")).rsplit("/", 1)[-1] for lib in value]
        return f"{len(value)} read file{'s' if len(value) != 1 else ''} ({', '.join(names[:3])}{', ...' if len(names) > 3 else ''})"
    if isinstance(value, list):
        return f"{kind.replace('_', ' ')}: {', '.join(str(v) for v in value[:3])}{' ...' if len(value) > 3 else ''}"
    if kind == "fasta_data":
        return "pasted FASTA"
    return f"{str(value).rsplit('/', 1)[-1]}"


def run_summary(body: Dict[str, Any], doc: Dict[str, Any]) -> str:
    ins = "; ".join(f"{k}: {_source_summary(v)}" for k, v in (body.get("inputs") or {}).items()) or "no input data"
    return (f"Run service '{doc.get('label')}' (version {body['service']['version']}) on {ins} "
            f"→ {body['output_path']}/{body['output_file']}")


async def plan_run(arguments: Dict[str, Any], config: Any) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(error, summary)`` for a gated modpipe_run_service call: the service is read and the run previewed
    (the merge and the check the submit will do), so an impossible run is an error, not a question."""
    args = {k: v for k, v in (arguments or {}).items() if k not in ("config", "headers")}
    try:
        doc = await read_service(config, args.get("path") or "")
        body = run_body(args, config, doc)
        preview = await _request(config, "POST", "/api/services/preview",
                                 {k: body[k] for k in ("service", "inputs", "options", "disabled") if k in body})
    except ModpipeError as exc:
        return {**_error(exc), "tool": "modpipe_run_service", "arguments": args}, None
    errors = list(preview.get("errors") or [])
    if errors or preview.get("ok") is False:
        return {"error": "This run would not pass the service's check, so it was not prepared. Fix these and "
                         "prepare it again: " + "; ".join(errors[:8]),
                "errors": errors, "warnings": preview.get("warnings") or [],
                "tool": "modpipe_run_service", "arguments": args}, None
    summary = run_summary(body, doc)
    res = preview.get("resources") or {}
    if res.get("runtime"):
        summary += f" (about {res.get('cpu')} CPU, {res.get('memory_gb')} GB, {res.get('runtime')})"
    return None, summary


async def modpipe_run_service(
    path: str,
    version: int,
    inputs: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
    disabled_steps: Optional[List[str]] = None,
    run_name: Optional[str] = None,
    config: Any = None,
    headers: Any = None,
) -> Dict[str, Any]:
    """Submit one run of a saved service (always asked first; reached only through the Yes answer)."""
    args = {"path": path, "version": version, "inputs": inputs, "options": options,
            "disabled_steps": disabled_steps, "run_name": run_name}
    try:
        doc = await read_service(config, path)
        body = run_body(args, config, doc)
        # Submitting compiles and registers a GoWe workflow before the submission.
        res = await _request(config, "POST", "/api/submit", body, timeout=SUBMIT_TIMEOUT_SECONDS)
    except ModpipeError as exc:
        return _error(exc)
    job = res.get("job") if isinstance(res, dict) else None
    if not isinstance(job, dict):
        return {"error": "The modpipe API did not return a job.", "errorType": "API_ERROR"}
    return {
        "submitted": True,
        "job_id": job.get("id"),
        "submission_id": job.get("gowe_submission"),
        "workflow_id": job.get("gowe_workflow"),
        "service": doc.get("label"),
        "version": body["service"]["version"],
        "output_path": f"{body['output_path']}/{body['output_file']}",
        "runs_page": "/app/ServiceRuns",
        "warnings": job.get("warnings") or [],
    }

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

MODPIPE_TOOL_SCHEMAS += [
    _schema(
        "modpipe_list_services",
        "The user's saved services (My Services): path, name, version, steps; the ones saved from this chat "
        "come first (saved_from_this_chat). Call it before running a service.",
        {},
        [],
    ),
    _schema(
        "modpipe_describe_service",
        "A saved service's form: its version, each input with the kinds of data it accepts and the exact JSON "
        "shape of each kind, the options with their defaults and allowed values, and the optional steps. Call it "
        "before modpipe_run_service and build the inputs from these shapes.",
        {"path": {"type": "string", "description": "The service's folder path, from modpipe_list_services"}},
        ["path"],
    ),
    _schema(
        "modpipe_run_service",
        "Run a saved service on the user's data. It is never run straight away: the user is shown the exact run "
        "(service, version, data, output folder) and answers Yes or No first. inputs: one source object per form "
        "input, in the shape modpipe_describe_service gives. Results go to this chat's folder.",
        {
            "path": {"type": "string", "description": "The service's folder path"},
            "version": {"type": "integer", "description": "The version from modpipe_describe_service"},
            "inputs": {"type": "object",
                       "description": "{<form input>: <source object>}, e.g. a paired_end_libs or srr_ids source"},
            "options": {"type": "object",
                        "description": "Only options the user asked to change: {<step>.params.<param>: value}"},
            "disabled_steps": {"type": "array", "items": {"type": "string"},
                               "description": "Optional steps to switch off, only if the user asked"},
            "run_name": {"type": "string",
                         "description": "A short name for this run (the results folder); letters, digits, _ . ( ) + -"},
        },
        ["path", "version", "inputs"],
    ),
]

MODPIPE_TOOL_DISPATCH = {
    "modpipe_search_modules": modpipe_search_modules,
    "modpipe_describe_modules": modpipe_describe_modules,
    "modpipe_next_modules": modpipe_next_modules,
    "modpipe_list_templates": modpipe_list_templates,
    "modpipe_get_template": modpipe_get_template,
    "modpipe_validate_pipeline": modpipe_validate_pipeline,
    "modpipe_list_services": modpipe_list_services,
    "modpipe_describe_service": modpipe_describe_service,
    "modpipe_run_service": modpipe_run_service,
}

# Starts a job: gated by the harness like submit_gowe_job, and always asked
# (shared.tools EXECUTE_ONLY_TOOLS / ALWAYS_ASK_TOOLS).
MODPIPE_RUN_TOOL = "modpipe_run_service"

MODPIPE_TOOL_NAMES: frozenset[str] = frozenset(MODPIPE_TOOL_DISPATCH)

assert {s["function"]["name"] for s in MODPIPE_TOOL_SCHEMAS} == set(MODPIPE_TOOL_NAMES)
