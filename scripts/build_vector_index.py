"""Refresh or verify the public SD index. No user state or external service is used."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
CATALOGS = ROOT / "knowledge/material-recipes"
sys.path.insert(0, str(ROOT / "packages/sd-mcp-server/src"))

from sd_mcp_server.knowledge.embedding import BekkoEncoder
from sd_mcp_server.knowledge.index import Index
from sd_mcp_server.knowledge.vector_data import (
    ASSETS,
    CONTRACT,
    digest,
    source_hashes,
    validate_release,
    verify_runtime,
)
from sd_mcp_server.knowledge.vectors import documents, load_index, read_matrix


def catalog(folder: Path) -> Index:
    def read(name):
        return json.loads((folder / name).read_text(encoding="utf-8"))

    return Index(read("materials.json"), read("recipes.json")["recipes"])


def check(directory: Path = ASSETS, catalogs: Path = CATALOGS) -> dict:
    validate_release(directory, catalogs)
    docs, _ = load_index(catalog(catalogs), directory)
    return {"ready": True, "total": len(docs), "encoded": 0}


def update(
    directory: Path = ASSETS, catalogs: Path = CATALOGS, *, rebuild=False
) -> dict:
    current = catalog(catalogs)
    records = documents(current)
    previous = {}
    if not rebuild:
        try:
            stamps, old = read_matrix(directory)
            previous = {
                key: (stamps[key], old[i]) for i, key in enumerate(sorted(stamps))
            }
        except (OSError, ValueError, EOFError):
            # An absent, corrupt or incompatible index cannot contribute any rows.
            previous = {}

    ids = sorted(records)
    vectors = []
    encoded = 0
    encoder = None
    try:
        for key in ids:
            stamp, text = records[key]
            if key in previous and previous[key][0] == stamp:
                vector = previous[key][1]
            else:
                if encoder is None:
                    encoder = BekkoEncoder()
                vector = encoder.encode(text)
                encoded += 1
            vectors.append(vector)
    finally:
        if encoder is not None:
            encoder.close()

    with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
        stage = Path(tmp)
        matrix = stage / "vectors.npy"
        np.save(matrix, np.stack(vectors).astype("<f4"), allow_pickle=False)
        meta = {
            **CONTRACT,
            "sources": source_hashes(catalogs),
            "rows": {key: records[key][0] for key in ids},
            "vectors_sha256": digest(matrix),
        }
        (stage / "index.json").write_text(
            json.dumps(meta, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        # Re-read the inputs in case the catalog changed during encoding.
        load_index(catalog(catalogs), stage)
        for name in ("vectors.npy", "index.json"):
            target = directory / name
            if (
                not target.exists()
                or (stage / name).read_bytes() != target.read_bytes()
            ):
                (stage / name).replace(target)
    return {
        "ready": True,
        "total": len(ids),
        "reused": len(ids) - encoded,
        "encoded": encoded,
        "removed": len(previous.keys() - records.keys()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check", action="store_true", help="Verify without inference or writes"
    )
    mode.add_argument("--rebuild", action="store_true", help="Re-encode every document")
    args = parser.parse_args()
    try:
        if args.check:
            report = check()
        else:
            verify_runtime()
            report = update(rebuild=args.rebuild)
    except (OSError, ValueError, RuntimeError, EOFError) as exc:
        print(f"Bekko index error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
