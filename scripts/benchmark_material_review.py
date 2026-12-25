"""Local MCP comparison. Run with server deps and tiktoken. No images leave the machine."""

import argparse
import asyncio
import base64
import io
import json
import math
from pathlib import Path
from time import perf_counter

import tiktoken
from PIL import Image

from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server


async def run(args):
    enc = tiktoken.get_encoding("o200k_base")
    mcp, client = create_server(ServerConfig())
    try:

        def snapshot():
            status = client.call("workspace.get_status", {}, instance_id=args.instance)
            graph = client.call(
                "workspace.get_graph_summary",
                {"graph_id": status["active_graph_id"], "internal_preflight": True},
                instance_id=args.instance,
            )
            return (
                graph["graph_id"],
                graph["revision"],
                len(graph["nodes"]),
                len(graph["connections"]),
                status["open_user_packages_count"],
            )

        before = snapshot()
        print("graph", before, flush=True)
        common = {"graph_id": before[0], "instance_id": args.instance, "exposure": args.exposure}

        async def measure(name, calls):
            start = perf_counter()
            text_tokens = png_bytes = tiles = patches = patch_tokens = 0
            for kw in calls:
                payload = {**common, **kw}
                result = await mcp.call_tool(name, payload)
                if result.is_error:
                    raise RuntimeError(result.content[-1].text)
                text = result.content[-1].text
                assert json.loads(text)["revision"] == before[1]
                request = json.dumps({"name": name, "arguments": payload}, separators=(",", ":"))
                text_tokens += len(enc.encode_ordinary(request)) + len(enc.encode_ordinary(text))
                png = base64.b64decode(result.content[0].data)
                png_bytes += len(png)
                with Image.open(io.BytesIO(png)) as image:
                    w, h = image.size
                    patch_count = math.ceil(w / 32) * math.ceil(h / 32)
                    patches += patch_count
                    patch_tokens += math.ceil(patch_count * 1.2)
                    scale = min(1, 2048 / max(w, h), 768 / min(w, h))
                    tiles += math.ceil(math.floor(w * scale) / 512) * math.ceil(math.floor(h * scale) / 512)
                if name == "sd_review_material":
                    print(text)
                    if args.out:
                        args.out.write_bytes(png)
            assert before == snapshot(), "Graph changed during benchmark"
            image_estimate = 85 * len(calls) + 170 * tiles
            print(
                name,
                dict(
                    calls=len(calls),
                    text=text_tokens,
                    png_bytes=png_bytes,
                    gpt41_high_estimate=image_estimate,
                    total_estimate=image_estimate + text_tokens,
                    raw_patches=patches,
                    patch_total_estimate=patch_tokens + text_tokens,
                    seconds=round(perf_counter() - start, 2),
                ),
                flush=True,
            )

        size = {"size": args.size} if args.size != 512 else {}
        await measure(
            "sd_review_material",
            [
                {
                    "tile_size": args.size,
                    "views": ["front", "grazing", "closeup", "tiling", "sphere", "cylinder"],
                }
            ],
        )
        await measure(
            "sd_render_material",
            [
                {**size, "preset": view}
                if view in ("grazing", "closeup", "tiling")
                else {**size, "mesh": view, "distance": 2.5}
                if view in ("sphere", "cylinder")
                else size
                for view in ("front", "grazing", "closeup", "tiling", "sphere", "cylinder")
            ],
        )
    finally:
        client.close_all()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--size", type=int, choices=[256, 512], default=256)
    parser.add_argument("--exposure", type=float, default=0)
    parser.add_argument("--out", type=Path)
    asyncio.run(run(parser.parse_args()))
