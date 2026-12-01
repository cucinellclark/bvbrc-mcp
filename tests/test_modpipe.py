"""bvbrc_mcp.tools.modpipe: catalog lookups, type rules, the check, and the HTTP edge."""

import inspect
import json
from types import SimpleNamespace

import httpx
import pytest

from bvbrc_mcp.registry import TOOL_DISPATCH
from bvbrc_mcp.tools import modpipe
from bvbrc_mcp.tools.schemas import ALL_TOOL_SCHEMAS

CATALOG = {
    "version": "abc123",
    "types": {
        "reads": {"abstract": True, "description": "Sequencing reads"},
        "reads.short": {"abstract": True, "description": "Short reads"},
        "reads.short.paired": {"kind": "files", "description": "Paired-end reads"},
        "reads.short.interleaved": {"kind": "file"},
        "sequences": {"abstract": True, "description": "Unaligned sequences"},
        "sequences.dna": {"kind": "file"},
        "sequences.dna.contigs": {"kind": "file", "description": "Contigs"},
        "sequences.dna.reads": {"kind": "file"},
        "sequences.protein": {"kind": "file"},
        "alignment.msa": {"kind": "file"},
        "report.html": {"kind": "file"},
        "report.tsv": {"kind": "file"},
        "registry.thing": {"registry_only": True},
    },
    "converters": [
        {"from": "reads", "to": "sequences.dna.reads", "module": "seqtk_seq_fasta", "status": "available"},
        {"from": "reads.short.interleaved", "to": "reads.short.paired", "module": "x", "status": "planned"},
    ],
    "categories": {"read_qc": ["fastp"], "assembly": ["spades", "quast"], "phylogeny": ["mafft"]},
    "modules": {
        "fastp": {
            "id": "fastp", "label": "fastp: adapter/quality trimming", "description": "Trims adapters",
            "category": "read_qc", "tool": {"id": "fastp", "version": "1.3.2"},
            "inputs": [{"id": "reads", "type": "reads.short"}],
            "outputs": [{"id": "trimmed_reads", "type": "reads.short", "type_from": {"port": "reads"}},
                        {"id": "report_html", "type": "report.html"}],
            "params": [{"id": "length_required", "type": "int", "default": 50, "min": 1, "label": "Min length"}],
        },
        "spades": {
            "id": "spades", "label": "SPAdes: genome assembly", "description": "De novo assembly",
            "category": "assembly", "tool": {"id": "spades", "version": "4.0.0"},
            "inputs": [{"id": "reads", "type": "reads.short"},
                       {"id": "long_reads", "type": "reads.long", "required": False}],
            "outputs": [{"id": "contigs", "type": "sequences.dna.contigs"}],
            "params": [{"id": "mode", "type": "enum", "enum": ["isolate", "meta"], "default": "isolate",
                        "enum_help": {"isolate": "bacteria", "meta": "metagenomes"}}],
        },
        "quast": {
            "id": "quast", "label": "QUAST: assembly quality", "description": "Assembly metrics",
            "category": "assembly", "tool": {"id": "quast"},
            "inputs": [{"id": "contigs", "type": "sequences.dna.contigs"}],
            "outputs": [{"id": "report", "type": "report.tsv"}],
            "params": [],
        },
        "mafft": {
            "id": "mafft", "label": "MAFFT: multiple sequence alignment", "description": "Aligns sequences",
            "category": "phylogeny", "tool": {"id": "mafft"},
            "inputs": [{"id": "sequences", "type": "sequences"}],
            "outputs": [{"id": "alignment", "type": "alignment.msa"}],
            "params": [],
        },
    },
}

REAL_REQUEST = modpipe._request   # before the fixture replaces it

CONFIG = SimpleNamespace(modpipe_url="http://modpipe.test", bvbrc_auth_token="un=u@patricbrc.org|sig=x")


@pytest.fixture(autouse=True)
def _fake_api(monkeypatch):
    """Answer the modpipe API from CATALOG; record every request."""
    modpipe.clear_catalog_cache()
    calls = []

    async def fake_request(config, method, path, body=None):
        modpipe._base_url(config)
        calls.append((method, path, body))
        if path == "/api/catalog":
            return CATALOG
        if path == "/api/templates":
            return [{"template": "t1", "label": "T one", "category": "assembly", "description": "d",
                     "steps": [{"id": "trim", "module": "fastp"}, {"id": "asm", "module": "spades"}],
                     "inputs": [{"name": "reads", "type": "reads.short.paired"}],
                     "params": [{"key": "asm.params.mode"}]}]
        if path == "/api/templates/t1":
            return {"template": "t1", "label": "T one", "pipeline": {"steps": {}}, "source_options": {}}
        if path.startswith("/api/templates/"):
            raise modpipe.ModpipeError("unknown template", "NOT_FOUND")
        if path == "/api/validate":
            steps = body["pipeline"].get("steps") or {}
            return {"ok": True, "errors": [], "warnings": [], "issues": [],
                    "pipeline": {"steps": {**steps, "conv": {"module": "seqtk_seq_fasta", "auto": True}}},
                    "resources": {"cpu": 16},
                    "steps": {sid: {"module": st.get("module"), "outputs": {}} for sid, st in steps.items()}}
        raise AssertionError(path)

    monkeypatch.setattr(modpipe, "_request", fake_request)
    yield calls
    modpipe.clear_catalog_cache()


# --- kept out of the shared tool list -----------------------------------------------------------


def test_not_in_the_shared_tool_list():
    names = {s["function"]["name"] for s in ALL_TOOL_SCHEMAS}
    assert not names & modpipe.MODPIPE_TOOL_NAMES
    assert not set(TOOL_DISPATCH) & modpipe.MODPIPE_TOOL_NAMES


@pytest.mark.parametrize("schema", modpipe.MODPIPE_TOOL_SCHEMAS, ids=lambda s: s["function"]["name"])
def test_schema_and_function_agree(schema):
    fn = modpipe.MODPIPE_TOOL_DISPATCH[schema["function"]["name"]]
    accepted = {n for n, p in inspect.signature(fn).parameters.items()
                if n not in ("config", "headers") and p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)}
    assert set(schema["function"]["parameters"]["properties"]) == accepted


# --- type rules ---------------------------------------------------------------------------------


def test_connection_rules():
    assert modpipe.connection(CATALOG, "sequences.dna.contigs", "sequences") == "yes"
    assert modpipe.connection(CATALOG, "sequences.dna", "sequences.dna.contigs") == "no"
    assert modpipe.connection(CATALOG, "reads.short", "reads.short.paired") == "maybe"   # abstract source
    assert modpipe.connection(CATALOG, "report.tsv", "reads.short.paired", derived=True) == "no"
    assert modpipe.connection(CATALOG, "reads.short.paired", "sequences") == "convert"
    # a planned converter does not count
    assert modpipe.connection(CATALOG, "reads.short.interleaved", "reads.short.paired") == "no"


# --- search / describe / next -------------------------------------------------------------------


async def test_search_by_text_needs_every_word_when_possible():
    r = await modpipe.modpipe_search_modules(text="assembly quality", config=CONFIG)
    assert [m["id"] for m in r["modules"]] == ["quast"]
    assert r["modules"][0]["inputs"] == ["contigs:sequences.dna.contigs"]


async def test_search_falls_back_to_best_partial_match():
    r = await modpipe.modpipe_search_modules(text="trimming bananas", config=CONFIG)
    assert [m["id"] for m in r["modules"]] == ["fastp"]


async def test_search_consumes_and_produces():
    r = await modpipe.modpipe_search_modules(consumes="sequences.dna.contigs", config=CONFIG)
    assert {m["id"] for m in r["modules"]} == {"quast", "mafft"}
    r = await modpipe.modpipe_search_modules(produces="reads.short.paired", config=CONFIG)
    assert [m["id"] for m in r["modules"]] == ["fastp"]      # type follows the input


async def test_search_nothing_says_so_and_unknown_type_is_an_error():
    r = await modpipe.modpipe_search_modules(text="crispr", config=CONFIG)
    assert r["count"] == 0 and "Do not invent" in r["note"]
    r = await modpipe.modpipe_search_modules(consumes="sequences.dnaa", config=CONFIG)
    assert r["errorType"] == "UNKNOWN_TYPE" and "sequences.dna" in r["close_matches"]


async def test_describe_ports_params_and_unknown_ids():
    r = await modpipe.modpipe_describe_modules(["spades", "fastp", "spadez"], config=CONFIG)
    spades, fastp = r["modules"]
    assert spades["params"][0]["enum"] == ["isolate", "meta"] and spades["tool_version"] == "4.0.0"
    assert fastp["outputs"][0]["type_follows_input"] == "reads"
    assert r["unknown"] == {"spadez": ["spades"]}


async def test_describe_caps_the_number_of_modules():
    r = await modpipe.modpipe_describe_modules(["fastp"] + [f"m{i}" for i in range(10)], config=CONFIG)
    assert len(r["skipped"]) == 3


async def test_next_modules_from_a_port_and_from_a_type():
    r = await modpipe.modpipe_next_modules("spades.contigs", config=CONFIG)
    assert "quast.contigs (sequences.dna.contigs)" in r["fits"]
    assert "mafft.sequences (sequences)" in r["fits"]
    r = await modpipe.modpipe_next_modules("reads.short.paired", config=CONFIG)
    assert "spades.reads (reads.short)" in r["fits"]
    assert any(e.startswith("mafft.sequences") and "seqtk_seq_fasta" in e for e in r["fits_after_converter"])
    r = await modpipe.modpipe_next_modules("spades.nope", config=CONFIG)
    assert r["errorType"] == "UNKNOWN_PORT"


# --- templates and the check --------------------------------------------------------------------


async def test_templates():
    r = await modpipe.modpipe_list_templates(config=CONFIG)
    assert r["templates"][0]["steps"] == "trim:fastp -> asm:spades"
    assert (await modpipe.modpipe_get_template("t1", config=CONFIG))["label"] == "T one"
    assert (await modpipe.modpipe_get_template("nope", config=CONFIG))["errorType"] == "NOT_FOUND"


PIPELINE = {
    "schema": "modpipe/pipeline/v1", "name": "x",
    "inputs": {"reads": {"type": "reads.short.paired"}},
    "steps": {"trim": {"module": "fastp", "in": {"reads": "$inputs.reads"}},
              "asm": {"module": "spades", "in": {"reads": "trim.trimmed_reads"}}},
    "outputs": {"contigs": "asm.contigs"},
    "ui": {"expose": ["asm.params.mode"]},
}


async def test_validate_sends_a_service_check(_fake_api):
    r = await modpipe.modpipe_validate_pipeline(PIPELINE, config=CONFIG)
    assert r["ok"] and r["chain"] == "trim:fastp -> asm:spades"
    assert r["converters_inserted"] == ["conv"]
    method, path, body = _fake_api[-1]
    assert (method, path, body["service"]) == ("POST", "/api/validate", True)


async def test_validate_checks_the_form_options():
    bad = json.loads(json.dumps(PIPELINE))
    bad["ui"]["expose"] = ["asm.params.kmers", "nostep.params.x", "asm.mode"]
    r = await modpipe.modpipe_validate_pipeline(bad, config=CONFIG)
    assert not r["ok"] and len(r["errors"]) == 3


async def test_validate_accepts_a_json_string_and_refuses_garbage():
    assert (await modpipe.modpipe_validate_pipeline(json.dumps(PIPELINE), config=CONFIG))["ok"]
    assert (await modpipe.modpipe_validate_pipeline("{not json", config=CONFIG))["errorType"] == "INVALID_PARAMETERS"
    assert (await modpipe.modpipe_validate_pipeline([1], config=CONFIG))["errorType"] == "INVALID_PARAMETERS"


async def test_not_configured():
    r = await modpipe.modpipe_search_modules(text="x", config=SimpleNamespace(modpipe_url=None))
    assert r["errorType"] == "NOT_CONFIGURED"


# --- prompt digests -----------------------------------------------------------------------------


def test_module_index_and_type_vocabulary():
    idx = modpipe.module_index(CATALOG)
    assert "- spades [assembly] in(reads:reads.short, long_reads:reads.long?) out(contigs:sequences.dna.contigs)" in idx
    voc = modpipe.type_vocabulary(CATALOG)
    assert "- reads.short (abstract): Short reads" in voc and "registry.thing" not in voc


# --- HTTP edge ----------------------------------------------------------------------------------


async def test_request_sends_the_token_and_maps_errors(monkeypatch):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        if request.url.path == "/api/templates/missing":
            return httpx.Response(404, json={"error": "unknown template 'missing'"})
        if request.url.path == "/api/validate":
            return httpx.Response(400, json={"error": "body must be {pipeline: {...}}"})
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient
    monkeypatch.setattr(modpipe.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert await REAL_REQUEST(CONFIG, "GET", "/api/health") == {"ok": True}
    assert seen["auth"] == CONFIG.bvbrc_auth_token
    with pytest.raises(modpipe.ModpipeError) as e:
        await REAL_REQUEST(CONFIG, "GET", "/api/templates/missing")
    assert e.value.error_type == "NOT_FOUND"
    with pytest.raises(modpipe.ModpipeError) as e:
        await REAL_REQUEST(CONFIG, "POST", "/api/validate", {})
    assert e.value.error_type == "API_ERROR" and "HTTP 400" in str(e.value)


# --- saved services: list, describe, run (Copilot phase C) --------------------------------------

USER_TOKEN = "un=u@patricbrc.org|tokenid=x|sig=y"
RUN_CFG = SimpleNamespace(modpipe_url="http://modpipe.test", bvbrc_auth_token=USER_TOKEN,
                          session_id="sess1", workspace_path="/u@patricbrc.org/home")
ROOT = "/u@patricbrc.org/home/services"
SERVICE_DOC = {
    "schema": "modpipe/service/v1", "id": "asm", "label": "Assembly compare", "version": 2,
    "description": "d", "updated": "2026-12-01T10:00:00", "chat_session_id": "sess1",
    "form": {"inputs": [{"input": "reads", "label": "Reads"}],
             "options": [{"key": "asm.params.mode", "label": "Mode", "default": "isolate"}],
             "optional_steps": []},
    "pipeline": PIPELINE,
}


def _fake_ws(monkeypatch, docs, hidden=()):
    """docs: {folder: service.json}; hidden folders hold deleted.json."""
    calls = []

    async def fake_ws(config, method, params):
        calls.append((method, params))
        if method == "Workspace.ls":
            out = {}
            for p in params["paths"]:
                if p == ROOT:
                    out[p] = [[f.rsplit("/", 1)[-1], "folder"] for f in list(docs) + list(hidden)]
                elif p in docs or p in hidden:
                    out[p] = [["service.json", "json"]] + ([["deleted.json", "json"]] if p in hidden else [])
                else:                       # the real service fails the whole call for a missing path
                    raise modpipe.ModpipeError("not found", "NOT_FOUND")
            return out
        if method == "Workspace.get":
            return [[["service.json"], json.dumps(docs[o.rsplit("/", 1)[0]])] for o in params["objects"]]
        raise AssertionError(method)

    monkeypatch.setattr(modpipe, "_ws", fake_ws)
    return calls


async def test_list_services_puts_this_chat_first_and_skips_deleted(monkeypatch):
    other = {**SERVICE_DOC, "label": "Other", "chat_session_id": "elsewhere", "updated": "2026-12-01T12:00:00"}
    _fake_ws(monkeypatch, {f"{ROOT}/asm": SERVICE_DOC, f"{ROOT}/other": other}, hidden=[f"{ROOT}/gone"])
    r = await modpipe.modpipe_list_services(config=RUN_CFG)
    assert [s["label"] for s in r["services"]] == ["Assembly compare", "Other"]
    assert r["services"][0]["saved_from_this_chat"] and not r["services"][1]["saved_from_this_chat"]
    assert r["services"][0]["steps"] == "trim:fastp -> asm:spades"


async def test_list_services_without_a_folder_or_a_user(monkeypatch):
    async def missing(config, method, params):
        raise modpipe.ModpipeError("not found", "NOT_FOUND")
    monkeypatch.setattr(modpipe, "_ws", missing)
    assert (await modpipe.modpipe_list_services(config=RUN_CFG))["count"] == 0
    r = await modpipe.modpipe_list_services(config=SimpleNamespace(modpipe_url="x", bvbrc_auth_token=None))
    assert r["errorType"] == "NO_USER"


async def test_describe_service_gives_kinds_shapes_and_option_specs(monkeypatch, _fake_api):
    _fake_ws(monkeypatch, {f"{ROOT}/asm": SERVICE_DOC})
    real = modpipe._request

    async def req(config, method, path, body=None, timeout=None):
        if path.startswith("/api/source_options"):
            assert "type=reads.short.paired" in path
            return [{"kind": "paired_end_libs", "label": "Paired"}, {"kind": "srr_ids", "label": "SRA"}]
        return await real(config, method, path, body)
    monkeypatch.setattr(modpipe, "_request", req)
    r = await modpipe.modpipe_describe_service(f"{ROOT}/asm/", config=RUN_CFG)
    assert r["version"] == 2 and r["path"] == f"{ROOT}/asm"
    kinds = {k["kind"]: k["shape"] for k in r["inputs"][0]["accepts"]}
    assert '"read1"' in kinds["paired_end_libs"] and '"srr_ids"' in kinds["srr_ids"]
    assert r["options"][0]["enum"] == ["isolate", "meta"] and r["options"][0]["default"] == "isolate"


async def test_describe_service_unknown_path(monkeypatch):
    _fake_ws(monkeypatch, {})
    r = await modpipe.modpipe_describe_service(f"{ROOT}/nope", config=RUN_CFG)
    assert r["errorType"] == "NOT_FOUND"


def test_run_body_writes_to_the_chat_folder_and_needs_a_version():
    doc = {**SERVICE_DOC, "path": f"{ROOT}/asm"}
    body = modpipe.run_body({"version": 2, "inputs": {"reads": {"srr_ids": ["SRR1"]}}}, RUN_CFG, doc)
    assert body["service"] == {"path": f"{ROOT}/asm", "version": 2}
    assert body["output_path"] == "/u@patricbrc.org/home/chats/sess1"
    assert body["output_file"] == "Assembly compare"
    with pytest.raises(modpipe.ModpipeError):
        modpipe.run_body({"inputs": {}}, RUN_CFG, doc)
    with pytest.raises(modpipe.ModpipeError):
        modpipe.run_body({"version": 2, "run_name": "a/b"}, RUN_CFG, doc)


async def test_plan_run_previews_and_summarizes(monkeypatch):
    _fake_ws(monkeypatch, {f"{ROOT}/asm": SERVICE_DOC})
    sent = {}

    async def req(config, method, path, body=None, timeout=None):
        sent[path] = body
        return {"ok": True, "errors": [], "warnings": [], "resources": {"cpu": 16, "memory_gb": 64, "runtime": "15h00m"}}
    monkeypatch.setattr(modpipe, "_request", req)
    args = {"path": f"{ROOT}/asm", "version": 2, "run_name": "trial",
            "inputs": {"reads": {"paired_end_libs": [{"read1": "/u/r/S1_R1.fq", "read2": "/u/r/S1_R2.fq", "sample_id": "S1"}]}}}
    err, summary = await modpipe.plan_run(args, RUN_CFG)
    assert err is None
    assert "Run service 'Assembly compare' (version 2) on reads: 1 read pair (S1)" in summary
    assert "/u@patricbrc.org/home/chats/sess1/trial" in summary and "16 CPU" in summary
    assert sent["/api/services/preview"] == {"service": {"path": f"{ROOT}/asm", "version": 2},
                                             "inputs": args["inputs"], "options": {}}


async def test_plan_run_turns_a_failing_preview_into_an_error(monkeypatch):
    _fake_ws(monkeypatch, {f"{ROOT}/asm": SERVICE_DOC})

    async def req(config, method, path, body=None, timeout=None):
        return {"ok": False, "errors": ["inputs.reads: needs a source object"], "warnings": []}
    monkeypatch.setattr(modpipe, "_request", req)
    err, summary = await modpipe.plan_run({"path": f"{ROOT}/asm", "version": 2, "inputs": {}}, RUN_CFG)
    assert summary is None and "would not pass" in err["error"] and err["errors"]


async def test_run_service_submits_and_returns_the_gowe_submission(monkeypatch):
    _fake_ws(monkeypatch, {f"{ROOT}/asm": SERVICE_DOC})
    sent = {}

    async def req(config, method, path, body=None, timeout=None):
        sent["path"], sent["body"], sent["timeout"] = path, body, timeout
        return {"job": {"id": "j1", "gowe_submission": "sub_9", "gowe_workflow": "wf_9", "warnings": []}}
    monkeypatch.setattr(modpipe, "_request", req)
    r = await modpipe.modpipe_run_service(f"{ROOT}/asm", 2, {"reads": {"srr_ids": ["SRR1"]}}, run_name="t1", config=RUN_CFG)
    assert sent["path"] == "/api/submit" and sent["timeout"] == modpipe.SUBMIT_TIMEOUT_SECONDS
    assert sent["body"]["output_path"] == "/u@patricbrc.org/home/chats/sess1" and sent["body"]["output_file"] == "t1"
    assert r["submitted"] and r["submission_id"] == "sub_9" and r["workflow_id"] == "wf_9"
    assert r["output_path"] == "/u@patricbrc.org/home/chats/sess1/t1"
