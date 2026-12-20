"""Tests for visualize_file: the chart link the Copilot gives for a table file.

The tool draws nothing; it checks the request against the file and returns
a link to the website's chart editor. Same local file server as
test_file_summary.py, so no network is needed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from test_file_reading import (  # noqa: F401  (range_server is a fixture)
    MockConfig,
    _mock_headers,
    _patch_download_url,
    _write,
    range_server,
)

from bvbrc_mcp.tools import visualize
from bvbrc_mcp.tools.output_knowledge import SERVICE_CHARTS, SERVICE_KNOWLEDGE, get_expected_outputs
from bvbrc_mcp.tools.visualize import RECIPES, build_chart_url, check_spec, decode_spec, visualize_file

DE = "gene\tlog2FoldChange\tpadj\tbaseMean\n" + "".join(
    f"g{i}\t{(i % 9 - 4) * 0.5}\t{(i % 100) / 100:.2f}\t{100 + i}\n" for i in range(200))


async def _viz(base_url, filename, **kw):
    kw.setdefault("config", MockConfig())
    kw.setdefault("headers", _mock_headers())
    with _patch_download_url(base_url, filename):
        return await visualize_file(path=f"/test@patricbrc.org/home/{filename}", **kw)


def _spec_of(url: str) -> dict:
    return decode_spec(url.split("#spec=", 1)[1])


async def test_volcano_link_carries_the_checked_spec(range_server):
    root, base = range_server
    _write(root, "de.tsv", DE)
    r = await _viz(base, "de.tsv", chart="volcano",
                   columns={"fc": "log2foldchange", "p": "padj", "label": "gene"},
                   options={"pCut": 0.01}, title="Treated vs control")
    assert "error" not in r
    assert r["chart_url"].startswith("https://www.bv-brc.org/view/Visualize/test@patricbrc.org/home/de.tsv#spec=")
    assert _spec_of(r["chart_url"]) == {
        "v": 1, "recipe": "volcano",
        "cols": {"fc": "log2FoldChange", "p": "padj", "label": "gene"},   # the file's own spelling
        "opts": {"pCut": 0.01}, "title": "Treated vs control"}
    assert r["row_count"] == 200
    spec_value = r["chart_url"].split("#spec=", 1)[1]
    assert not set(spec_value) & set("&=#+/ ")


async def test_path_only_gives_a_link_and_what_the_charts_need(range_server):
    root, base = range_server
    _write(root, "de.tsv", DE)
    r = await _viz(base, "de.tsv")
    assert r["chart_url"] == "https://www.bv-brc.org/view/Visualize/test@patricbrc.org/home/de.tsv"
    assert {"name": "padj", "type": "numeric"} in r["available_columns"]
    assert [c["chart"] for c in r["charts"]] == list(RECIPES)


async def test_wrong_columns_are_refused_with_the_columns_listed(range_server):
    root, base = range_server
    _write(root, "de.tsv", DE)
    r = await _viz(base, "de.tsv", chart="scatter", columns={"x": "gene", "y": "pvalue"})
    assert r["errorType"] == "INVALID_PARAMETERS" and "chart_url" not in r
    assert "'gene' is not a numeric column" in r["error"]
    assert "no column named 'pvalue'" in r["error"]
    assert any(c["name"] == "padj" for c in r["available_columns"])

    r = await _viz(base, "de.tsv", chart="histogram")
    assert "needs a column for 'value'" in r["error"]
    r = await _viz(base, "de.tsv", chart="pie")
    assert r["errorType"] == "INVALID_PARAMETERS" and len(r["charts"]) == len(RECIPES)


async def test_headerless_file_uses_column_n_names(range_server):
    root, base = range_server
    _write(root, "depth.txt", "".join(f"NC_1\t{i}\t{i % 40}\n" for i in range(1, 300)))
    r = await _viz(base, "depth.txt", chart="line", columns={"x": "column_2", "y": ["column_3"]})
    assert _spec_of(r["chart_url"])["cols"] == {"x": "column_2", "y": ["column_3"]}


async def test_not_a_table_too_large_and_missing(range_server, monkeypatch):
    root, base = range_server
    _write(root, "contigs.fasta", ">c1\nACGT\n>c2\nGGCC\n")
    r = await _viz(base, "contigs.fasta")
    assert r["errorType"] == "UNSUPPORTED_FILE"

    _write(root, "de.tsv", DE)
    monkeypatch.setattr(visualize, "MAX_FILE_BYTES", 1000)
    r = await _viz(base, "de.tsv", chart="histogram", columns={"value": "padj"})
    assert r["errorType"] == "FILE_TOO_LARGE" and "chart_url" not in r

    r = await visualize_file(path="/test@patricbrc.org/home/x.tsv", config=MockConfig(), headers={})
    assert r["errorType"] == "AUTHENTICATION_ERROR"


def test_options_and_roles_are_checked():
    known = {"a": "numeric", "b": "text", "wide": None}
    spec, errors = check_spec("bar", {"label": "b", "value": "a"}, {"top": 5000, "agg": "mean"}, None, known)
    assert errors == [] and spec["opts"] == {"top": 200, "agg": "mean"}
    _, errors = check_spec("bar", {"label": "b", "size": "a"}, {"agg": "median", "logY": True}, None, known)
    assert len(errors) == 3
    _, errors = check_spec("histogram", {"value": ["a", "wide"]}, {"bins": "many"}, None, known)
    assert len(errors) == 2
    # a column whose type was not reported (very wide table) is accepted
    spec, errors = check_spec("histogram", {"value": "wide"}, None, None, known)
    assert errors == [] and spec["cols"] == {"value": "wide"}


def test_heatmap_takes_many_columns_or_none():
    known = {"gene": "text", **{f"s{i}": "numeric" for i in range(45)}}
    spec, errors = check_spec("heatmap", {"label": "gene"}, {"scale": "row"}, None, known)
    assert errors == [] and spec["cols"] == {"label": "gene"} and spec["opts"] == {"scale": "row"}
    spec, errors = check_spec("heatmap", {"label": "gene", "values": [f"s{i}" for i in range(40)]}, None, None, known)
    assert errors == [] and len(spec["cols"]["values"]) == 40
    _, errors = check_spec("heatmap", {"label": "gene", "values": [f"s{i}" for i in range(45)]}, None, None, known)
    assert errors == ["'values' takes at most 40 columns."]


def test_link_encodes_names_like_the_website():
    url = build_chart_url("/u@patricbrc.org/home/My Jobs/run #2/out.tsv")
    assert url == "https://www.bv-brc.org/view/Visualize/u@patricbrc.org/home/My%20Jobs/run%20%232/out.tsv"
    spec = {"v": 1, "recipe": "bar", "cols": {"label": "Gène & co=1"}, "opts": {}}
    assert _spec_of(build_chart_url("/u@x.org/home/f.tsv", spec)) == spec


def test_recipes_match_the_website():
    """The website draws the charts; this list only has to name the same ones."""
    recipes_js = Path(__file__).resolve().parents[2] / "bvbrc_website/public/js/p3/widget/viz/Recipes.js"
    node = shutil.which("node")
    if not recipes_js.exists() or not node:
        pytest.skip("website checkout or node not available")
    out = subprocess.run(
        [node, "-e", "process.stdout.write(JSON.stringify(require(process.argv[1]).RECIPES))", str(recipes_js)],
        capture_output=True, text=True, timeout=30, check=True).stdout
    site = {r["id"]: r for r in json.loads(out)}
    assert set(site) == set(RECIPES)
    for rid, mine in RECIPES.items():
        fields = [(f["key"], f["kind"], bool(f.get("required")), bool(f.get("multiple"))) for f in site[rid]["fields"]]
        assert fields == mine["fields"], rid
        assert {f["key"]: f["max"] for f in site[rid]["fields"] if f.get("max")} == mine.get("max_columns", {}), rid
        assert site[rid]["label"] == mine["label"]
        theirs = {}
        for o in site[rid]["options"]:
            theirs[o["key"]] = (("number", o["min"], o["max"]) if o["type"] == "number"
                                else ("choice", o["choices"]) if o["type"] == "choice" else ("boolean",))
        assert theirs == mine["options"], rid


def test_chart_presets_are_valid_calls_for_known_services():
    """Every preset names a real chart, real roles and options, and a file of a known service."""
    assert SERVICE_CHARTS
    for service, presets in SERVICE_CHARTS.items():
        assert service in SERVICE_KNOWLEDGE, service
        for preset in presets:
            assert preset["file"].startswith("${output_folder}/") and preset["shows"], preset
            names = []
            for value in preset["columns"].values():
                names += value if isinstance(value, list) else [value]
            known = {n: None for n in names}   # types are checked against the real file at call time
            spec, errors = check_spec(preset["chart"], preset["columns"], preset.get("options"), None, known)
            assert errors == [], (service, preset["file"], errors)
            assert spec["cols"] == preset["columns"]
        out = get_expected_outputs(service)
        assert out["charts"] == presets and "visualize_file" in out["charts_note"]
    assert "charts" not in get_expected_outputs("GenomeAssembly2")


async def test_deseq_preset_draws_from_a_deseq_table(range_server):
    root, base = range_server
    _write(root, "c.deseq2.tsv", "Gene_Name\tbaseMean\tlog2FoldChange\tlfcSE\tstat\tpvalue\tpadj\n" + "".join(
        f"g{i}\t{100 + i}\t{(i % 9 - 4) * 0.5}\t0.2\t1.0\t0.01\t{'NA' if i % 50 == 0 else (i % 100) / 100}\n"
        for i in range(300)))
    preset = SERVICE_CHARTS["RNASeq"][0]
    r = await _viz(base, "c.deseq2.tsv", chart=preset["chart"], columns=preset["columns"])
    assert "error" not in r and _spec_of(r["chart_url"])["cols"] == preset["columns"]
