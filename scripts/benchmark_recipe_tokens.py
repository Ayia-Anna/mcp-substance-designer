"""Measure model-facing tool payloads against a deterministic empty graph, without a live Designer.

Run with tiktoken alongside server dependencies. Compare expanded DSL with recipe calls on
the same checkout and verify every compiled plan. No commits or external model calls are made.
"""

import argparse
import asyncio
import hashlib
import json
import sys
import tempfile
from pathlib import Path
from statistics import mean, median
from unittest.mock import patch

import tiktoken

ROOT = Path(__file__).resolve().parents[1]


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def change_first_control(recipe):
    """Edit the full DSL independently of the server's override implementation."""
    knob = recipe["tunable_parameters"][0]
    ref, param = knob["node_ref"], knob["param"]
    nodes = {node["ref"]: node for node in recipe["batch_dsl"]["nodes"]}
    default = nodes[ref]["params"][param]
    lo, hi = knob["suggested_range"]
    scalar = default[0] if isinstance(default, list) else default
    value = type(scalar)(hi if scalar != hi else lo)
    for name in [ref, *knob.get("linked_refs", [])]:
        params = nodes[name]["params"]
        if params[param] != default:
            raise ValueError(f"{recipe['id']}: inconsistent default for {name}.{param}")
        params[param] = [value] * len(default) if isinstance(default, list) else value
    return f"{ref}.{param}", value


def costs(read_in, read_out, dry_in, dry_out):
    return {
        "detail_input": read_in,
        "detail_output": read_out,
        "dry_input": dry_in,
        "dry_output": dry_out,
        "input": read_in + dry_in,
        "output": read_out + dry_out,
        "total": read_in + dry_in + read_out + dry_out,
    }


def summarize(rows):
    keys = ("detail_input", "detail_output", "dry_input", "dry_output", "input", "output", "total")
    return {
        "mean": {k: round(mean(r[k] for r in rows), 2) for k in keys},
        "median_total": median(r["total"] for r in rows),
        "total": sum(r["total"] for r in rows),
    }


async def benchmark(args, state):
    sys.path.insert(0, str(args.src.resolve()))
    from sd_mcp_server.catalog import NodeCatalog
    from sd_mcp_server.config import ServerConfig
    from sd_mcp_server.recipes import load_recipe_catalog
    from sd_mcp_server.server import create_server
    from sd_mcp_server.tools import authoring

    if not Path(authoring.__file__).resolve().is_relative_to(args.src.resolve()):
        raise ValueError("The imported server does not belong to --src.")
    encoding = tiktoken.get_encoding(args.encoding)

    def tokens(text):
        return len(encoding.encode_ordinary(text))

    NodeCatalog(state).refresh({"builtin": args.packages}, designer_version="15.1.3")
    mcp, client = create_server(ServerConfig(state_dir=state))
    target = {"graph_id": "g_benchmark", "expected_revision": "rev_0000000000000000", "dry_run": True}

    def read_graph(method, params, **kwargs):
        if method == "workspace.get_graph_summary":
            return {
                "graph_id": target["graph_id"],
                "revision": target["expected_revision"],
                "nodes": [],
                "connections": [],
            }
        if method == "graph.get_node_bboxes":
            return {"bboxes": {}}
        raise AssertionError(method)

    client.call = read_graph
    tools = await mcp.list_tools()
    optimized = any(t.name == "sd_apply_recipe" for t in tools)
    rows = []
    compile_plan = authoring.compile_batch_plan

    async def call(name, arguments):
        result = await mcp.call_tool(name, arguments)
        if result.is_error:
            raise RuntimeError(f"{name}: {result.content}")
        text = result.content[0].text
        return json.loads(text), tokens(text), tokens(encode({"name": name, "arguments": arguments}))

    async def preflight(name, payload):
        compiled = []

        def observe(**kwargs):
            plan = compile_plan(**kwargs)
            compiled.append(plan["compiled_payload"])
            return plan

        with patch.object(authoring, "compile_batch_plan", observe):
            report, cost_in, cost_out = await call(name, {**target, **payload})
        if (
            not report["valid"]
            or report["unverified_items"]
            or report["warnings"]
            or len(compiled) != 1
            or compiled[0] is None
        ):
            raise RuntimeError(f"{name}: expected one verified plan, got {report}")
        canonical = json.dumps(compiled[0], sort_keys=True, ensure_ascii=False)
        return report, cost_in, cost_out, hashlib.sha256(canonical.encode("utf8")).hexdigest()

    try:
        catalog = load_recipe_catalog()["recipes"]
        page, page_tokens, _ = await call("sd_list_recipes", {})
        full_scan = page_tokens
        pages = 1
        seen = [r["id"] for r in page["recipes"]]
        offset = 0
        while page.get("next_offset") is not None:
            if not offset < page["next_offset"] < len(catalog):
                raise RuntimeError("The recipe list returned an invalid page offset.")
            offset = page["next_offset"]
            page, cost, _ = await call("sd_list_recipes", {"offset": offset})
            full_scan += cost
            pages += 1
            seen.extend(r["id"] for r in page["recipes"])
        if sorted(seen) != sorted(item["id"] for item in catalog):
            raise RuntimeError("The paginated list does not match the recipe catalog.")
        for item in catalog:
            key = item["id"]
            full, read_in, read_out = await call("sd_get_recipe", {"recipe_id": key})
            field, value = change_first_control(full)
            plan, dry_in, dry_out, digest = await preflight("sd_build_graph_batch", full["batch_dsl"])
            if plan["planned_nodes_count"] != len(item["batch_dsl"]["nodes"]):
                raise RuntimeError(f"{key}: unexpected node count")
            manual = costs(read_in, read_out, dry_in, dry_out)
            row = {"id": key, "plan": digest}
            if optimized:
                info, read_in, read_out = await call("sd_get_recipe", {"recipe_id": key, "detail": "summary"})
                control = info["controls"][field]
                knob = item["tunable_parameters"][0]
                if (
                    control["range"] != knob["suggested_range"]
                    or control.get("linked_refs", []) != knob.get("linked_refs", [])
                ):
                    raise RuntimeError(f"{key}: inconsistent summary for {field}")
                _, dry_in, dry_out, applied = await preflight(
                    "sd_apply_recipe", {"recipe_id": key, "overrides": {field: value}}
                )
                if digest != applied:
                    raise RuntimeError(f"{key}: expanded DSL and {field} override compile differently")
                row.update(costs(read_in, read_out, dry_in, dry_out), manual=manual)
            else:
                row.update(manual)
            rows.append(row)
        compositions = []
        if any(t.name == "sd_compose_recipes" for t in tools):
            from sd_mcp_server.recipes.compose import compose_recipes

            for parts in [
                ["pooled_finish", "island_splits"],
                ["seated_caps", "source_trails"],
                ["broken_contour", "pressed_borders", "interrupted_trim"],
            ]:
                dsl = compose_recipes(parts)["batch_dsl"]
                # Compare one dry run on each path, with no lookup cost on either side.
                _, mi, mo, digest = await preflight("sd_build_graph_batch", dsl)
                auto, ai, ao, composed = await preflight("sd_compose_recipes", {"recipes": parts})
                if digest != composed:
                    raise RuntimeError(f"{parts}: expanded DSL and composition compile differently")
                compositions.append({
                    "recipes": parts, "nodes": auto["planned_nodes_count"],
                    "connections": auto["planned_connections_count"],
                    "manual": mi + mo, "compose": ai + ao, "plan": digest,
                })
        plans = [row["plan"] for row in rows]
        return {
            "compositions": compositions,
            "mode": "apply" if optimized else "legacy",
            "encoding": args.encoding,
            "recipes": len(rows),
            "catalog_sha256": hashlib.sha256(encode(catalog).encode("utf8")).hexdigest(),
            "pages": pages,
            "first_page_input": page_tokens,
            "all_pages_input": full_scan,
            "tool_definitions": tokens(
                encode([t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools])
            ),
            **summarize(rows),
            **({"manual": summarize([r["manual"] for r in rows])} if optimized else {}),
            "plans_sha256": hashlib.sha256(encode(plans).encode("utf8")).hexdigest(),
            "rows": rows,
        }
    finally:
        client.close_all()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", type=Path, required=True)
    parser.add_argument("--src", type=Path, default=ROOT / "packages/sd-mcp-server/src")
    parser.add_argument("--encoding", default="o200k_base")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        data = asyncio.run(benchmark(args, Path(temp)))
    if args.out:
        args.out.write_text(json.dumps(data, indent=2), encoding="utf8")
    print(encode({k: v for k, v in data.items() if k != "rows"}))


if __name__ == "__main__":
    main()
