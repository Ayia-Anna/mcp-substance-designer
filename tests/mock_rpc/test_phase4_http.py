"""Exercise the stateful transport over real loopback sockets, without a Designer UI."""

import asyncio
import json
import secrets
import socket

import httpx2
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from sd_mcp_server.config import ServerConfig
from sd_mcp_server.http_transport import build_streamable_http_app
from sd_mcp_server.server import create_server
from tests.mock_rpc.test_mcp_server_e2e import _start_fake_plugin, _stop_fake_plugin, _parse_text_result


@pytest.mark.asyncio
async def test_two_http_sessions_route_to_separate_instances(tmp_path):
    state = tmp_path / "state"
    cfg = ServerConfig(state_dir=state, transport="streamable-http")
    mcp, bridge = create_server(cfg)
    token = secrets.token_hex(24)
    origin = "https://trusted.local:9443"
    app = build_streamable_http_app(mcp, bearer_token=token, allowed_origins=[origin])
    plugins = [_start_fake_plugin(state, tmp_path) for _ in range(2)]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        endpoint = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, ws="none"))
        task = asyncio.create_task(server.serve(sockets=[sock]))

        async def check(instance):
            headers = {"Authorization": f"Bearer {token}", "Origin": origin}
            async with httpx2.AsyncClient(headers=headers, trust_env=False) as client:
                async with streamable_http_client(endpoint, http_client=client) as streams:
                    async with ClientSession(*streams) as session:
                        await session.initialize()
                        result = await session.call_tool("sd_list_packages", {"instance_id": instance})
                        assert _parse_text_result(result)["instance_id"] == instance
                        recipe = await session.read_resource("sd://recipes/brick_wall_height")
                        assert json.loads(recipe.contents[0].text)["id"] == "brick_wall_height"
                        assert len((await session.list_resources()).resources) == 7
                        assert len((await session.list_resource_templates()).resource_templates) == 1
                        assert len((await session.list_prompts()).prompts) == 3
                        assert "sd_execute_python" not in {t.name for t in (await session.list_tools()).tools}

        try:
            for _ in range(200):
                if server.started or task.done():
                    break
                await asyncio.sleep(0.01)
            assert server.started
            await asyncio.wait_for(asyncio.gather(*(check(p["instance_id"]) for p in plugins)), 15)
        finally:
            server.should_exit = True
            try:
                await asyncio.wait_for(task, 5)
            finally:
                bridge.close_all()
                for plugin in plugins:
                    _stop_fake_plugin(plugin)
