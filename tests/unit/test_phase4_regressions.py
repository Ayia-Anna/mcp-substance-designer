import json
import os
import subprocess
from pathlib import Path

import pytest

from sd_mcp_server.cli import build_parser
from sd_mcp_server.config import ServerConfig
from sd_mcp_server.http_transport import (
    MCPHttpSecurityMiddleware,
    build_streamable_http_app,
    is_origin_allowed,
)
from sd_mcp_server.protocol import BridgeRPCError
from sd_mcp_server.recipes import get_recipe, list_recipes
from sd_mcp_server.sat import SATBackend
from sd_mcp_server.server import create_server
from scripts import build_release


@pytest.fixture
def backend(tmp_path, monkeypatch):
    (tmp_path / "input.sbsar").write_bytes(b"input")
    (tmp_path / "input.sbs").write_bytes(b"input")
    sat = SATBackend(allowed_roots=[tmp_path])
    monkeypatch.setattr(sat, "_find_binary", lambda name: Path(name))
    return sat


@pytest.mark.parametrize(
    "variant",
    [
        {"name": "FIRST"},
        {"params": {"$outputsize": [15, 15]}},
        {"params": {"alpha": float("nan")}},
        {"randomseed": True},
        {"params": {"tint": [None]}},
        {"name": "../x"},
        {"params": []},
    ],
)
def test_preflight_entire_batch(backend, tmp_path, monkeypatch, variant):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("SAT started before validation"))
    with pytest.raises(BridgeRPCError) as err:
        backend.render_sbsar_variants(
            sbsar_path="input.sbsar", output_dir="out", variants=[{"name": "first"}, variant]
        )
    assert err.value.error_type == "INVALID_PARAMS"
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("failure", ["timeout", "missing", "empty", "commit"])
def test_failed_batch_keeps_previous_results(backend, tmp_path, monkeypatch, failure):
    for name in ("a", "b"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "result.png").write_bytes(b"old")
    timeouts = []

    def run(cmd, **kwargs):
        timeouts.append(kwargs["timeout"])
        directory = Path(cmd[cmd.index("--output-path") + 1])
        if directory.name == "a" or failure == "commit":
            (directory / "result.png").write_bytes(b"new")
        elif failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 1)
        elif failure == "empty":
            (directory / "result.png").touch()
        return subprocess.CompletedProcess(cmd, 0)

    replace = os.replace

    def fail_second(src, dst):
        if dst == tmp_path / "b/result.png":
            raise OSError("locked")
        replace(src, dst)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(os, "replace", fail_second)
    with pytest.raises(BridgeRPCError) as err:
        backend.render_sbsar_variants(
            sbsar_path="input.sbsar",
            output_dir=".",
            allow_overwrite=True,
            variants=[{"name": "a"}, {"name": "b"}],
            timeout_sec=2,
        )
    assert err.value.error_type == {"timeout": "SAT_TIMEOUT", "commit": "SAT_IO_ERROR"}.get(
        failure, "SAT_RENDER_FAILED"
    )
    assert 0 < timeouts[1] <= timeouts[0] <= 2
    assert not list(tmp_path.glob(".sat-*"))
    for name in ("a", "b"):
        assert (tmp_path / name / "result.png").read_bytes() == b"old"


def test_cook_cannot_reuse_existing_archive(backend, tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0))
    with pytest.raises(BridgeRPCError) as err:
        backend.cook_sbs_to_sbsar(sbs_path="input.sbs", output_dir=".", allow_overwrite=True)
    assert err.value.error_type == "SAT_COOK_FAILED"
    assert (tmp_path / "input.sbsar").read_bytes() == b"input"


def test_cli_invalid_http_config(monkeypatch, tmp_path, capsys):
    from sd_mcp_server.cli import main

    monkeypatch.setenv("SD_MCP_HTTP_TOKEN", "short")
    monkeypatch.setenv("SD_MCP_STATE_DIR", str(tmp_path))
    assert main(["--transport", "streamable-http", "--http-port", "65536"]) == 2
    assert main(["--transport", "streamable-http", "--http-token-env", "SD_MCP_HTTP_TOKEN"]) == 2
    assert "short" not in capsys.readouterr().err


def test_native_failure_reports_bounded_log_tail(backend, monkeypatch):
    def fail(cmd, **kwargs):
        kwargs["stdout"].write(b"prefix" + b"x" * 5000 + b"diagnostic")
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(BridgeRPCError, match="diagnostic") as err:
        backend.cook_sbs_to_sbsar(sbs_path="input.sbs", output_dir="out")
    assert "prefix" not in str(err.value)


def test_cli_honors_http_env(monkeypatch):
    monkeypatch.setenv("SD_MCP_TRANSPORT", "streamable-http")
    cfg = ServerConfig.from_env(
        transport=build_parser().parse_args([]).transport, enable_developer_tools=True
    )
    assert cfg.transport == "streamable-http" and not cfg.enable_developer_tools


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:abc",
        "http://localhost:65536",
        "http://localhost///",
        "http://localhost?",
        "http://localhost\n",
    ],
)
def test_strict_origins(origin):
    assert not is_origin_allowed(origin)


@pytest.mark.asyncio
async def test_duplicate_headers_and_non_ascii_token_fail_cleanly():
    token = "a" * 32
    auth = (b"authorization", b"Bearer " + token.encode())
    origin = (b"origin", b"http://localhost")

    async def unexpected(*args):
        pytest.fail("unexpected dispatch")

    middleware = MCPHttpSecurityMiddleware(unexpected, bearer_token=token)
    for headers, status in [
        ([auth, auth], 401),
        ([auth, origin, origin], 403),
        ([(b"authorization", b"Bearer \xff")], 401),
    ]:
        messages = []

        async def send(message, sink=messages):
            sink.append(message)

        await middleware({"type": "http", "headers": headers}, unexpected, send)
        assert messages[0]["status"] == status


@pytest.mark.asyncio
async def test_http_wrapper_does_not_expose_stdio_developer_tool(tmp_path):
    mcp, client = create_server(ServerConfig(state_dir=tmp_path, enable_developer_tools=True))
    try:
        assert "sd_execute_python" in {t.name for t in await mcp.list_tools()}
        build_streamable_http_app(mcp, bearer_token="a" * 32)
        assert "sd_execute_python" not in {t.name for t in await mcp.list_tools()}
    finally:
        client.close_all()


def test_recipe_source_fallback(monkeypatch, tmp_path):
    from sd_mcp_server.recipes import library

    monkeypatch.setattr(library, "PACKAGE_RECIPES_FILE", tmp_path / "missing.json")
    assert (
        library._resolve_recipes_file()
        == Path(__file__).resolve().parents[2] / "knowledge/material-recipes/recipes.json"
    )


def test_recipe_cache_does_not_share_mutable_values():
    first = list_recipes()[0]
    first["tags"].append("changed")
    get_recipe(first["id"])["batch_dsl"]["nodes"].clear()
    assert "changed" not in list_recipes()[0]["tags"]
    assert get_recipe(first["id"])["batch_dsl"]["nodes"]


def test_partial_release_never_replaces_previous_archive(tmp_path, monkeypatch):
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "plugin.json").write_text(json.dumps({"name": "plugin", "version": "1.2.3"}))
    monkeypatch.setattr(build_release, "AGY_PLUGIN_SRC", source)
    previous = tmp_path / "antigravity-plugin-1.2.3.zip"
    previous.write_bytes(b"previous")
    with pytest.raises(FileNotFoundError):
        build_release.build_antigravity_plugin_zip(tmp_path)
    assert previous.read_bytes() == b"previous"
