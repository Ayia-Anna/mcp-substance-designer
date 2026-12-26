"""The shipped SD index must work without a model invocation on the document side."""

import json
import shutil

import numpy as np
import pytest
from sd_mcp_server.knowledge.index import Index, index
from sd_mcp_server.knowledge.vector_data import ASSETS, DIMENSION, digest
from sd_mcp_server.knowledge.vectors import load_index, read_matrix

from scripts import build_vector_index as builder
from scripts.check_knowledge import neighbors, source


@pytest.fixture
def staged(tmp_path, monkeypatch):
    for name in ("index.json", "vectors.npy"):
        shutil.copyfile(ASSETS / name, tmp_path / name)
    for name in ("materials.json", "recipes.json"):
        shutil.copyfile(builder.CATALOGS / name, tmp_path / name)
    calls = []

    class Encoder:
        def encode(self, text):
            calls.append(text)
            arr = np.zeros(DIMENSION, dtype="f")
            arr[len(calls) % DIMENSION] = 1
            return arr

        def close(self):
            pass

    monkeypatch.setattr(builder, "BekkoEncoder", Encoder)
    return tmp_path, calls


def test_precalculated_index_is_complete_and_read_only(staged):
    folder, calls = staged
    n = len(index().rows)
    assert builder.check() == {"ready": True, "total": n, "encoded": 0}
    assert builder.update(folder, folder)["reused"] == n and not calls
    ids, matrix = load_index(index(), folder)
    assert set(ids) == set(index().rows) and not matrix.flags.writeable
    assert matrix.shape == (n, 384)
    report = neighbors(index(), {"technique.normal", "retired"}, set())
    assert report["absent_seeds"] == ["retired"]
    assert all(
        c["id"] != "technique.normal" and c["id"] in ids
        for c in report["candidates"].get("technique.normal", [])
    )


def test_add_edit_delete_and_full_refresh(staged):
    folder, calls = staged
    data, recipes = source()
    n = len(index().rows)
    entries = data["entries"]
    entry = next(v for v in entries if v["id"] == "diagnostic.seam")
    path = folder / "materials.json"

    def save():
        path.write_text(json.dumps(data), encoding="utf-8")
        return builder.update(folder, folder)

    entries.append({**entry, "id": "diagnostic.new"})
    assert save()["encoded"] == 1
    entry["method"] += " changed"
    with pytest.raises(ValueError, match="Outdated"):
        load_index(Index(data, recipes), folder)
    changed = save()
    assert changed["encoded"] == 1 and changed["reused"] == n
    assert "changed" in calls[-1]
    entries.pop()
    assert save() == {
        "ready": True,
        "total": n,
        "reused": n,
        "removed": 1,
        "encoded": 0,
    }
    assert len(calls) == 2
    assert builder.update(folder, folder, rebuild=True)["encoded"] == n


def test_changed_parent_text_invalidates_dependent_documents():
    data, recipes = source()
    row = next(v for v in data["entries"] if v["id"].startswith("material."))
    parent = next(v for v in data["entries"] if v["id"] == row["assembly"])
    docs = builder.documents(Index(data, recipes))
    parent["check"] += " added test"
    fresh = builder.documents(Index(data, recipes))
    assert fresh[row["id"]] != docs[row["id"]]


@pytest.mark.parametrize(
    "field", ["model_sha256", "encoding", "dimension", "format", "vectors_sha256"]
)
def test_contract_mismatch_rejects_all_previous_vectors(staged, field):
    folder, _ = staged
    manifest = folder / "index.json"
    obj = json.loads(manifest.read_text())
    obj[field] = "different"
    manifest.write_text(json.dumps(obj))
    with pytest.raises(ValueError):
        read_matrix(folder)
    assert builder.update(folder, folder)["encoded"] == len(index().rows)


def test_invalid_vector_rejected_even_with_matching_digest(staged):
    folder, _ = staged
    path = folder / "vectors.npy"
    matrix = np.load(path, allow_pickle=False)
    matrix[0, 0] = np.nan
    np.save(path, matrix, allow_pickle=False)
    manifest = folder / "index.json"
    obj = json.loads(manifest.read_text())
    obj["vectors_sha256"] = digest(path)
    manifest.write_text(json.dumps(obj))
    with pytest.raises(ValueError, match="matrix"):
        read_matrix(folder)


def test_release_gate_rejects_source_drift(staged):
    folder, _ = staged
    with (folder / "materials.json").open("a") as stream:
        stream.write(" ")
    with pytest.raises(ValueError, match="Stale"):
        builder.check(ASSETS, folder)
