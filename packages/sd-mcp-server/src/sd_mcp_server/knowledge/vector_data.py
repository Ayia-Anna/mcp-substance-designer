"""Offline search asset contract. Hatch loads this file with only the standard library."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ASSETS = Path(__file__).resolve().parent / "bekko"
DIMENSION = 384
MODEL_SHA256 = "ae8a84b4f37c0e9deefed77bcf32b15ef0215b71715fe156fa19d98433c65676"
RUNTIME_SHA256 = "c6545154feaffe83839be05dd2e202d89eaa2a83329c1487d2593c37d3ccf286"
# Bump when the input template, tokenization or numerical contract changes.
ENCODING = "sd-bekko-v1-raw-ctx1024-mean-l2-f32"
CONTRACT = {
    "format": 1,
    "model_sha256": MODEL_SHA256,
    "encoding": ENCODING,
    "dimension": DIMENSION,
}


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_runtime(directory: Path = ASSETS) -> None:
    """Check the fixed model and every library before running the packaged executable."""
    if digest(directory / "model.gguf") != MODEL_SHA256:
        raise ValueError("Unexpected Bekko model.")
    paths = sorted((directory / "win-x64").iterdir(), key=lambda p: p.name)
    files = "".join(f"{p.name} {digest(p)}\n" for p in paths)
    if hashlib.sha256(files.encode()).hexdigest() != RUNTIME_SHA256:
        raise ValueError("Unexpected llama.cpp runtime.")


def source_hashes(catalogs: Path) -> dict[str, str]:
    # read_text normalizes Git's LF/CRLF conversion on Windows.
    return {
        name: hashlib.sha256(
            (catalogs / name).read_text(encoding="utf-8").encode()
        ).hexdigest()
        for name in ("recipes.json", "materials.json")
    }


def read_manifest(directory: Path) -> dict:
    meta = json.loads((directory / "index.json").read_text(encoding="utf-8"))
    if (
        not isinstance(meta, dict)
        or any(meta.get(k) != v for k, v in CONTRACT.items())
        or not isinstance(meta.get("rows"), dict)
        or not meta["rows"]
        or not all(isinstance(v, str) and len(v) == 64 for v in meta["rows"].values())
        or meta.get("vectors_sha256") != digest(directory / "vectors.npy")
    ):
        raise ValueError("Incompatible or damaged Bekko index.")
    return meta


def validate_release(directory: Path, catalogs: Path) -> None:
    """Fail closed for both source and wheel builds, including builds from an sdist."""
    verify_runtime(directory)
    if not (directory / "NOTICE.md").is_file() or not any(
        (directory / "licenses").iterdir()
    ):
        raise ValueError("Missing third-party notices for offline search.")
    meta = read_manifest(directory)
    if meta.get("sources") != source_hashes(catalogs):
        raise ValueError("Stale Bekko index. Run scripts/build_vector_index.py.")
