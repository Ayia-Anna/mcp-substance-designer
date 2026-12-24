"""Measure model-facing tool payloads against a deterministic empty graph, without a live Designer.

Run with tiktoken installed alongside server dependencies. Use --src to measure a previous server
checkout. Both versions must use the same catalog. No commits or external model calls are made.
"""

import argparse
import asyncio
import hashlib
import json
import sys
import tempfile
from unittest.mock import patch
from pathlib import Path
from statistics import mean, median

import tiktoken

ROOT = Path(__file__).resolve().parents[1]


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


async def benchmark(args, state):
    sys.path.insert(0, str(args.src.resolve()))
    from sd_mcp_server.catalog import NodeCatalog
    from sd_mcp_server.config import ServerConfig
    from sd_mcp_server.recipes import load_recipe_catalog
    from sd_mcp_server.server import create_server
    from sd_mcp_server.tools import authoring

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
    plans = []
    compile_plan = authoring.compile_batch_plan

    def observe(**kwargs):
        plan = compile_plan(**kwargs)
        canonical = json.dumps(plan["compiled_payload"], sort_keys=True, ensure_ascii=False)
        plans.append(hashlib.sha256(canonical.encode("utf8")).hexdigest())
        return plan

    async def call(name, arguments):
        result = await mcp.call_tool(name, arguments)
        assert not result.is_error, result.content
        text = result.content[0].text
        return json.loads(text), tokens(text), tokens(encode({"name": name, "arguments": arguments}))

    try:
        page, page_tokens, _ = await call("sd_list_recipes", {})
        full_scan = page_tokens
        while page.get("next_offset") is not None:
            page, cost, _ = await call("sd_list_recipes", {"offset": page["next_offset"]})
            full_scan += cost
        for item in load_recipe_catalog()["recipes"]:
            key = item["id"]
            info, read_in, read_out = await call(
                "sd_get_recipe", {"recipe_id": key, **({"detail": "summary"} if optimized else {})}
            )
            # Change exactly one documented scalar in both paths.
            knob = item["tunable_parameters"][0]
            ref, param = knob["node_ref"], knob["param"]
            node = next(n for n in item["batch_dsl"]["nodes"] if n["ref"] == ref)
            lo, hi = knob["suggested_range"]
            default = node["params"][param]
            value = type(default)(hi if default != hi else lo)
            if optimized:
                field = f"{ref}.{param}"
                assert info["controls"][field]["range"] == [lo, hi]
                name = "sd_apply_recipe"
                payload = {**target, "recipe_id": key, "overrides": {field: value}}
            else:
                name = "sd_build_graph_batch"
                payload = {**target, **info["batch_dsl"]}
                next(n for n in payload["nodes"] if n["ref"] == ref)["params"][param] = value
            with patch.object(authoring, "compile_batch_plan", observe):
                plan, dry_in, dry_out = await call(name, payload)
            assert len(plans) == len(rows) + 1
            assert plan["valid"] and not plan["unverified_items"] and not plan["warnings"], plan
            assert plan["planned_nodes_count"] == len(item["batch_dsl"]["nodes"])
            rows.append(
                {
                    "id": key,
                    "plan": plans[-1],
                    "detail_input": read_in,
                    "detail_output": read_out,
                    "dry_input": dry_in,
                    "dry_output": dry_out,
                    "input": read_in + dry_in,
                    "output": read_out + dry_out,
                    "total": read_in + dry_in + read_out + dry_out,
                }
            )
        compositions = []
        if any(t.name == "sd_compose_recipes" for t in tools):
            from sd_mcp_server.recipes.compose import compose_recipes

            for parts in [
                ["dragon_scale_armor", "atlas_contour_lines"],
                ["brick_wall_height", "pbr_height_to_maps"],
                ["brick_wall_height", "surface_dirt_cavity_mask", "moss_patch_clusters"],
            ]:
                dsl = compose_recipes(parts)["batch_dsl"]
                # Compare one dry run on each path, with no lookup cost on either side.
                with patch.object(authoring, "compile_batch_plan", observe):
                    manual, mi, mo = await call("sd_build_graph_batch", {**target, **dsl})
                    auto, ai, ao = await call("sd_compose_recipes", {**target, "recipes": parts})
                assert manual["valid"] and auto["valid"] and plans[-1] == plans[-2], auto
                del plans[-2:]
                compositions.append({
                    "recipes": parts, "nodes": auto["planned_nodes_count"],
                    "connections": auto["planned_connections_count"],
                    "manual": mi + mo, "compose": ai + ao,
                })
        return {
            "compositions": compositions,
            "mode": "apply" if optimized else "legacy",
            "encoding": args.encoding,
            "recipes": len(rows),
            "first_page_input": page_tokens,
            "all_pages_input": full_scan,
            "tool_definitions": tokens(
                encode([t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools])
            ),
            "mean": {k: round(mean(r[k] for r in rows), 2) for k in rows[0] if k not in {"id", "plan"}},
            "median_total": median(r["total"] for r in rows),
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
