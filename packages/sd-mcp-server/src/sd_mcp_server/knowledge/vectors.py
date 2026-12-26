"""Read-only index of the shipped knowledge. Only the release tool encodes documents."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np

from .index import Index
from .vector_data import ASSETS, DIMENSION, read_manifest


def documents(catalog: Index) -> dict[str, tuple[str, str]]:
    """Project the catalog into the bilingual documents used for retrieval."""
    result = {}
    for key, row in catalog.rows.items():
        recipe = catalog.recipes.get(key, {})
        lines = [row["title"], row["kind"] + " " + key.replace("_", " ")]
        lines.append(" / ".join(dict.fromkeys(row["terms"])))
        if recipe:
            lines.append(recipe["description"])
        guide = catalog.rows[row["assembly"]] if row["kind"] == "material" else row
        if row["kind"] == "material":
            lines.append(catalog.rows[row["base"]]["title"])
        if guide.get("layers"):
            lines.extend(catalog.rows[r]["title"] for r in guide["layers"].values())
        lines.extend(guide[field] for field in ("method", "check") if guide.get(field))
        if row["kind"] in {"recipe", "technique"}:
            lines.append(" / ".join(row["channels"]))
        text = "\n".join(dict.fromkeys(lines)).strip()
        # Both source edits and changes inherited from referenced entries matter.
        payload = json.dumps([row, recipe, text], ensure_ascii=False, sort_keys=True)
        result[key] = hashlib.sha256(payload.encode()).hexdigest(), text
    return result


def read_matrix(directory: Path) -> tuple[dict[str, str], np.ndarray]:
    meta = read_manifest(directory)
    matrix = np.load(directory / "vectors.npy", allow_pickle=False)
    if (
        not isinstance(matrix, np.ndarray)
        or matrix.dtype != np.dtype("<f4")
        or matrix.shape != (len(meta["rows"]), DIMENSION)
        or not np.isfinite(matrix).all()
        or not np.allclose(np.linalg.norm(matrix, axis=1), 1, atol=1e-5)
    ):
        raise ValueError("Invalid Bekko matrix.")
    matrix.flags.writeable = False
    return meta["rows"], matrix


def load_index(catalog: Index, directory: Path = ASSETS):
    docs = documents(catalog)
    stamps, matrix = read_matrix(directory)
    if stamps != {key: row[0] for key, row in docs.items()}:
        raise ValueError("Outdated knowledge vectors.")
    # Always use sorted ID order, independent of JSON object order.
    return {k: docs[k][1] for k in sorted(docs)}, matrix
