"""visualize_file: a link that draws a prepared chart from one workspace table.

The tool draws nothing and writes nothing. It checks the request against the
file (with ``summarize_file``: the file is a table, it is small enough for the
browser, the columns exist and have the right type) and returns ``chart_url``,
a link to the website's chart editor (``/view/Visualize/<path>#spec=...``).
The chat draws the chart under that link; the editor page lets the user change
it and save it. Charts come from a fixed list ("recipes"): the model picks a
recipe and columns, it never writes chart code.

``RECIPES`` mirrors ``bvbrc_website/public/js/p3/widget/viz/Recipes.js``; the
website checks every link again, so a mismatch shows as an error in the chart,
not as a wrong chart. ``tests/test_visualize.py`` compares the two lists when
the website checkout is next to this one.
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from bvbrc_mcp.tools.file_summary import summarize_file
from bvbrc_mcp.tools.url_utils import BVBRC_BASE_URL

VIEWER_PATH = "/view/Visualize"
MAX_FILE_BYTES = 10 * 1024 * 1024   # the browser reads the whole file
MAX_COLUMNS_PER_FIELD = 8
SPEC_VERSION = 1

# The order of names; every chart but 'bar' keeps the file's order unless asked.
SORT = ("choice", ["largest", "smallest", "file", "name"])

# field: (key, kind, required, multiple); kind "number" needs a numeric column.
# option: key -> ("number", min, max) | ("boolean",) | ("choice", [values])
RECIPES: Dict[str, Dict[str, Any]] = {
    "bar": {
        "label": "Ranked bars",
        "use": "one bar per name, largest first (top taxa, counts per category). "
               "Without 'value' it counts rows per name.",
        "fields": [("label", "any", True, False), ("value", "number", False, False)],
        "options": {"agg": ("choice", ["sum", "mean", "max", "count"]), "top": ("number", 1, 200),
                    "sort": SORT},
    },
    "stacked_bar": {
        "label": "Stacked bars",
        "use": "one bar per name split into parts (composition per sample): several numeric "
               "'values' columns, or one 'values' column split by a 'group' column.",
        "fields": [("label", "any", True, False), ("values", "number", True, True),
                   ("group", "any", False, False)],
        "options": {"top": ("number", 1, 100), "normalize": ("boolean",), "sort": SORT},
    },
    "histogram": {
        "label": "Histogram",
        "use": "the distribution of one numeric column (lengths, coverage, scores).",
        "fields": [("value", "number", True, False)],
        "options": {"bins": ("number", 2, 200), "logY": ("boolean",)},
    },
    "box": {
        "label": "Box plot",
        "use": "the spread of one numeric column, one box per value of 'group' when given.",
        "fields": [("value", "number", True, False), ("group", "any", False, False)],
        "options": {"top": ("number", 1, 60), "sort": SORT},
    },
    "scatter": {
        "label": "Scatter plot",
        "use": "two numeric columns against each other; 'color' and 'label' are optional columns.",
        "fields": [("x", "number", True, False), ("y", "number", True, False),
                   ("color", "any", False, False), ("label", "any", False, False)],
        "options": {"logX": ("boolean",), "logY": ("boolean",)},
    },
    "volcano": {
        "label": "Volcano plot",
        "use": "differential expression: 'fc' is the log fold change column, 'p' the (adjusted) "
               "P value column, 'label' the gene names.",
        "fields": [("fc", "number", True, False), ("p", "number", True, False),
                   ("label", "any", False, False)],
        "options": {"fcCut": ("number", 0, 100), "pCut": ("number", 0, 1)},
    },
    "line": {
        "label": "Line / coverage",
        "use": "numeric 'y' columns along a numeric 'x' (depth by position, values over time). "
               "Without 'x' the row number is used.",
        "fields": [("x", "number", False, False), ("y", "number", True, True)],
        "options": {"logY": ("boolean",)},
    },
    "heatmap": {
        "label": "Heatmap",
        "use": "a grid of colored cells, one row per 'label' (genes x samples, taxa x samples). "
               "Wide table: 'values' are the numeric columns (leave out for all of them, up to 40). "
               "Long table: 'group' is the column whose values become the grid's columns and the "
               "first 'values' column fills the cells. Option scale: value | log | row (each row "
               "compared with its own average, for expression across samples).",
        "fields": [("label", "any", True, False), ("values", "number", False, True),
                   ("group", "any", False, False)],
        "max_columns": {"values": 40},
        "options": {"scale": ("choice", ["value", "log", "row"]), "top": ("number", 2, 200),
                    "sort": SORT},
    },
}


def _recipe_help() -> List[Dict[str, Any]]:
    out = []
    for rid, r in RECIPES.items():
        out.append({
            "chart": rid,
            "use": r["use"],
            "columns": {
                key: ("numeric" if kind == "number" else "any") + (" column" if not multiple else " columns (list)")
                + ("" if required else ", optional")
                for key, kind, required, multiple in r["fields"]
            },
            "options": sorted(r["options"]),
        })
    return out


def encode_spec(spec: Dict[str, Any]) -> str:
    """One URL-safe value with no '&', '=' or '#': the website's router splits the hash on those."""
    raw = json.dumps(spec, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_spec(value: str) -> Dict[str, Any]:
    return json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8"))


def build_chart_url(workspace_path: str, spec: Optional[Dict[str, Any]] = None,
                    *, base_url: str = BVBRC_BASE_URL) -> str:
    """Same path encoding as ``build_workspace_url`` (the account name stays readable)."""
    parts = workspace_path.lstrip("/").split("/")
    keep = 2 if parts[0] == "public" else 1
    clean = "/".join(p if i < keep else quote(p, safe="!*'()") for i, p in enumerate(parts))
    url = f"{base_url}{VIEWER_PATH}/{clean}"
    return url + ("#spec=" + encode_spec(spec) if spec else "")


def _find_column(name: Any, known: Dict[str, Optional[str]]) -> Optional[str]:
    if not isinstance(name, str) or not name.strip():
        return None
    if name in known:
        return name
    want = name.strip().lower()
    for col in known:
        if col.strip().lower() == want:
            return col
    return None


def check_spec(chart: str, columns: Any, options: Any, title: Any,
               known: Dict[str, Optional[str]]) -> tuple[Optional[Dict[str, Any]], List[str]]:
    """Build the spec from the model's arguments.

    ``known`` maps column name -> "numeric" | "text" | None (type not reported
    for very wide tables). Returns (spec, errors); spec is None when there are
    errors.
    """
    recipe = RECIPES[chart]
    errors: List[str] = []
    cols_in = columns if isinstance(columns, dict) else {}
    opts_in = options if isinstance(options, dict) else {}
    field_keys = [f[0] for f in recipe["fields"]]
    for key in cols_in:
        if key not in field_keys:
            errors.append(f"'{chart}' has no column role '{key}' (roles: {', '.join(field_keys)}).")
    cols: Dict[str, Any] = {}
    for key, kind, required, multiple in recipe["fields"]:
        raw = cols_in.get(key)
        names = raw if isinstance(raw, list) else ([raw] if raw not in (None, "") else [])
        if not multiple and len(names) > 1:
            errors.append(f"'{key}' takes one column, not a list.")
            names = names[:1]
        limit = (recipe.get("max_columns") or {}).get(key, MAX_COLUMNS_PER_FIELD)
        if len(names) > limit:
            errors.append(f"'{key}' takes at most {limit} columns.")
            names = names[:limit]
        found: List[str] = []
        for name in names:
            col = _find_column(name, known)
            if col is None:
                errors.append(f"The file has no column named '{str(name)[:80]}'.")
            elif kind == "number" and known[col] == "text":
                errors.append(f"'{col}' is not a numeric column ('{key}' needs numbers).")
            elif col not in found:
                found.append(col)
        if required and not names:
            errors.append(f"'{chart}' needs a column for '{key}'.")
        if found:
            cols[key] = found if multiple else found[0]
    opts: Dict[str, Any] = {}
    for key, value in opts_in.items():
        rule = recipe["options"].get(key)
        if rule is None:
            errors.append(f"'{chart}' has no option '{key}' (options: {', '.join(sorted(recipe['options']))}).")
        elif rule[0] == "boolean":
            if not isinstance(value, bool):
                errors.append(f"Option '{key}' is true or false.")
            else:
                opts[key] = value
        elif rule[0] == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"Option '{key}' is a number.")
            else:
                opts[key] = min(rule[2], max(rule[1], value))
        elif value not in rule[1]:
            errors.append(f"Option '{key}' is one of {rule[1]}.")
        else:
            opts[key] = value
    if errors:
        return None, errors
    spec: Dict[str, Any] = {"v": SPEC_VERSION, "recipe": chart, "cols": cols, "opts": opts}
    if isinstance(title, str) and title.strip():
        spec["title"] = title.strip()[:200]
    return spec, []


async def visualize_file(
    path: str,
    chart: Optional[str] = None,
    columns: Optional[Dict[str, Any]] = None,
    options: Optional[Dict[str, Any]] = None,
    title: Optional[str] = None,
    config: Any = None,
    headers: Optional[Dict[str, str]] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Check a chart request against the file and return the link that draws it."""
    if chart is not None and chart not in RECIPES:
        return {"error": f"Unknown chart '{str(chart)[:40]}'.", "errorType": "INVALID_PARAMETERS",
                "charts": _recipe_help()}

    summary = await summarize_file(path, config=config, headers=headers)
    if summary.get("error"):
        return summary
    resolved = summary.get("workspace_path") or path
    if summary.get("format_detected") != "table":
        return {"error": f"Charts are drawn from table files (tsv, csv, tab-separated text); this file "
                         f"was read as {summary.get('format_detected')}.",
                "errorType": "UNSUPPORTED_FILE", "workspace_path": resolved,
                "hint": "FASTA / FASTQ statistics come from summarize_file; trees, alignments and "
                        "genome tracks have their own viewers."}
    if summary.get("gzip"):
        return {"error": "Compressed (.gz) files cannot be charted yet.", "errorType": "UNSUPPORTED_FILE",
                "workspace_path": resolved}
    size = summary.get("total_size") or 0
    if size > MAX_FILE_BYTES or summary.get("partial"):
        return {"error": f"The file is {size / 1048576:.1f} MB; charts are limited to "
                         f"{MAX_FILE_BYTES // 1048576} MB because the browser reads the whole file.",
                "errorType": "FILE_TOO_LARGE", "workspace_path": resolved, "total_size": size,
                "hint": "Give the numbers from summarize_file instead (where / sort_by / top_n)."}

    known: Dict[str, Optional[str]] = {c["name"]: c.get("type") for c in summary.get("columns") or []}
    for name in summary.get("more_columns") or []:
        known.setdefault(name, None)
    available = [{"name": n, "type": t or "unknown"} for n, t in known.items()]
    base = {
        "workspace_path": resolved,
        "row_count": summary.get("row_count"),
        "header": summary.get("header"),
    }

    if chart is None:
        if columns or options:
            return {"error": "Give 'chart' together with 'columns' / 'options'.",
                    "errorType": "INVALID_PARAMETERS", "charts": _recipe_help(),
                    "available_columns": available, **base}
        return {
            **base,
            "chart": "chosen by the website from the file's columns",
            "chart_url": build_chart_url(resolved),
            "available_columns": available,
            "charts": _recipe_help(),
            "note": "Put chart_url in the answer as a markdown link; the chat draws the chart under it. "
                    "Call again with chart and columns for a specific chart.",
        }

    spec, errors = check_spec(chart, columns, options, title, known)
    if spec is None:
        return {"error": " ".join(errors), "errorType": "INVALID_PARAMETERS",
                "available_columns": available, "charts": [h for h in _recipe_help() if h["chart"] == chart],
                **base}
    return {
        **base,
        "chart": chart,
        "chart_label": RECIPES[chart]["label"],
        "columns_used": spec["cols"],
        "options_used": spec["opts"],
        "chart_url": build_chart_url(resolved, spec),
        "note": "Put chart_url in the answer as a markdown link ([text](<chart_url>)); the chat draws "
                "the chart under it and the link opens the chart editor. Nothing was saved: the user "
                "saves a chart with the Save button.",
    }
