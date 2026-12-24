"""Opt-in Designer test. Creates a fresh package and leaves it open for inspection."""

import asyncio
import base64
import io
import json
import sys
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree

from PIL import Image
from sd_mcp_server.config import ServerConfig
from sd_mcp_server.server import create_server


async def run(state: Path):
    mcp, client = create_server(ServerConfig(state_dir=state))
    name = "Live_" + uuid4().hex[:12]

    async def call(tool, **kwargs):
        res = await mcp.call_tool("sd_" + tool, kwargs)
        blocks = res.content if hasattr(res, "content") else res[0]
        data = json.loads(blocks[-1].text)
        assert not getattr(res, "isError", False) and data.get("ok") is not False, data
        if tool == "preview_node":
            assert data["original_size"] == [1024, 1024]
            with Image.open(io.BytesIO(base64.b64decode(blocks[0].data))) as image:
                assert image.size == (128, 128)
                assert image.convert("RGB").getpixel((64, 64)) == (255, 0, 0)
            assert blocks[0].type == "image" and data["returned_size"] == [128, 128]
        print(tool, data.get("evaluation_mode", ""), flush=True)
        return data

    try:
        await call("list_instances")
        status = await call("get_status")
        print(status.get("designer_version"))
        pkg = await call(
            "create_package",
            graph_name=name,
            template="pbr_metallic_roughness",
            operation_id=name,
        )
        assert len(pkg["output_nodes"]) == 6
        op = await call(
            "get_operation_status", operation_id=name, instance_id=status["instance_id"]
        )
        assert op["status"] == "succeeded"
        gid = pkg["graph_id"]
        rev = pkg["revision"]

        async def edit(tool, **kwargs):
            nonlocal rev
            result = await call(tool, graph_id=gid, expected_revision=rev, **kwargs)
            assert result["revision"] != rev
            rev = result["revision"]
            return result

        await call("get_selection", graph_id=gid)
        node = await edit(
            "create_node", type_uri="sbs::compositing::uniform", position=[-288, 0]
        )
        nid = node["node_id"]
        await edit(
            "set_node_parameters",
            updates=[{"node_id": nid, "params": {"outputcolor": [1, 0, 0, 1]}}],
        )
        await call("preview_node", graph_id=gid, node_id=nid, preview_size=128)
        out = next(o for o in pkg["output_nodes"] if o["usage"] == "baseColor")
        edge = dict(
            from_node=nid,
            from_pin="unique_filter_output",
            to_node=out["node_id"],
            to_pin="inputNodeOutput",
        )
        second = next(o for o in pkg["output_nodes"] if o["usage"] == "normal")
        branch = dict(edge, to_node=second["node_id"])
        await edit("connect_nodes", connections=[edge, branch])
        await edit("disconnect_nodes", connections=[edge])
        assert (await call("get_graph_summary", graph_id=gid))["connections"] == [branch]
        await edit("disconnect_nodes", connections=[branch])
        await edit("connect_nodes", connections=[edge])
        await call("compute_graph", graph_id=gid)
        await call("preview_node", graph_id=gid, node_id=nid, preview_size=128)
        assert (await call("get_graph_summary", graph_id=gid))["revision"] == rev
        packages = (await call("list_packages"))["packages"]
        entry = next(p for p in packages if p["package_id"] == pkg["package_id"])
        saved = await call(
            "save_package",
            package_id=entry["package_id"],
            expected_revision=entry["revision"],
            mode="save_as",
            file_path=name + ".sbs",
        )
        path = Path(saved["saved_path"])

        xml = ElementTree.parse(path)
        assert xml.find(f".//graph/identifier[@v='{name}']") is not None
        assert xml.find(".//constantValueFloat4[@v='1 0 0 1']") is not None
        assert xml.find(".//connection/identifier[@v='inputNodeOutput']") is not None
        assert not list((state / "tmp" / status["instance_id"]).glob("prev_*"))
        print(path)
    finally:
        client.close_all()


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1])))
