"""Release staging and validation using a small stand-in for the bundled runtime."""

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts import build_release as release

WHEEL = "sd_mcp_server-0.0.1-py3-none-any.whl"
BEKKO = "sd_mcp_server/knowledge/bekko/"


@pytest.fixture
def wheel_files(tmp_path, monkeypatch):
    package = tmp_path / "sd_mcp_server"
    catalogs = tmp_path / "catalogs"
    monkeypatch.setattr(release, "SERVER_SRC", package)
    monkeypatch.setattr(release, "CATALOGS", catalogs)
    package.mkdir()
    (package / "__init__.py").write_bytes(b"")
    files = {
        "sd_mcp_server/LICENSE": release.LICENSE_FILE.read_bytes(),
        "sd_mcp_server/__init__.py": b"",
    }
    catalogs.mkdir()
    for name in ("recipes.json", "materials.json"):
        (catalogs / name).write_bytes(b"{}")
        files["sd_mcp_server/recipes/" + name] = b"{}"
    for name in (
        "model.gguf",
        "win-x64/llama-server.exe",
        "win-x64/ggml.dll",
        "licenses/LICENSE-Bekko",
        "NOTICE.md",
        "index.json",
        "vectors.npy",
    ):
        path = tmp_path / BEKKO / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        files[BEKKO + name] = name.encode()
    return files


def _write_wheel(dest, files):
    with zipfile.ZipFile(dest / WHEEL, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)


def test_release_checks_then_builds_and_isolates_assets(
    tmp_path, monkeypatch, wheel_files
):
    out = tmp_path / "dist"
    calls = []

    def run(args, *, cwd, check):
        assert cwd == release.REPO_ROOT and check
        calls.append(args)
        if args[0] == "uv":
            _write_wheel(Path(args[-1]), wheel_files)

    monkeypatch.setattr(release.subprocess, "run", run)
    assert release.main(["--out-dir", str(out)]) == 0
    assert calls[0] == [
        sys.executable,
        str(release.REPO_ROOT / "scripts/build_vector_index.py"),
        "--check",
    ]
    assert calls[1][:-1] == [
        "uv",
        "build",
        "--wheel",
        "--package",
        "sd-mcp-server",
        "--out-dir",
    ]
    assert (out / WHEEL).is_file()
    assert len(list(out.iterdir())) == 3
    for path in out.iterdir():
        if path.suffix != ".whl":
            with zipfile.ZipFile(path) as archive:
                assert not any(
                    "bekko/" in name or name.endswith((".gguf", ".npy", ".dll", ".exe"))
                    for name in archive.namelist()
                )


@pytest.mark.parametrize(
    "name, replacement",
    [
        (BEKKO + "model.gguf", b"wrong model"),
        (BEKKO + "vectors.npy", None),
        (BEKKO + "win-x64/ggml.dll", b"ggml.dll+unexpected"),
        (BEKKO + "licenses/LICENSE-Bekko", None),
        ("sd_mcp_server/recipes/materials.json", b"stale"),
        (BEKKO + "extra.gguf", b"wrong model"),
        ("sd_mcp_server/knowledge/embedding.json", b"settings"),
        ("sd_mcp_server/knowledge/vectors.sqlite3", b"cache"),
    ],
)
def test_rejects_missing_changed_or_private_data(
    tmp_path, wheel_files, name, replacement
):
    if replacement is None:
        del wheel_files[name]
    else:
        wheel_files[name] = replacement
    _write_wheel(tmp_path, wheel_files)
    with pytest.raises(ValueError, match="Missing|Mismatched|Unexpected"):
        release._verify_server_wheel(tmp_path / WHEEL)


def test_stale_index_does_not_replace_existing_release(tmp_path, monkeypatch):
    def fail(args, **kwargs):
        assert args[-1] == "--check"
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(release.subprocess, "run", fail)
    (tmp_path / WHEEL).write_bytes(b"previous")
    assert release.main(["--out-dir", str(tmp_path)]) == 1
    assert list(tmp_path.iterdir()) == [tmp_path / WHEEL]
    assert (tmp_path / WHEEL).read_bytes() == b"previous"
