"""Exercise the existing public search path with and without the bundled model."""

import sys

import pytest
from sd_mcp_server import ServerConfig, create_server
from sd_mcp_server.knowledge import semantic
from sd_mcp_server.knowledge.index import index
from sd_mcp_server.knowledge.vectors import load_index


@pytest.fixture
def search(monkeypatch):
    backend = semantic.SemanticSearch()
    docs, vectors = load_index(index())
    calls = []

    def encode(text, *, query):
        assert query
        calls.append(text)
        return vectors[list(docs).index("assembly.peel")]

    monkeypatch.setattr(backend._encoder, "encode", encode)
    yield backend, calls
    backend.close()


def test_hybrid_ranking_respects_limits_and_exact_lookup(search):
    backend, calls = search
    kb = index()
    for question in [
        "",
        "material.glazed",
        "glazed tile without rain",
        "没有凹凸",
        "no sss",
    ]:
        assert kb.search(question, ranker=backend.rank) == kb.search(question)
    assert not calls
    missing = kb.search("material.nonexistent", ranker=backend.rank)
    assert missing["retrieval"]["reason"] == "unknown_id"
    assert not missing["results"] and not calls
    args = {"query": "peeling paint on metal surface", "ranker": backend.rank}
    page = kb.search(limit=1, **args)
    assert page["retrieval"]["mode"] == "hybrid"
    assert page["results"][0]["id"] == "assembly.peel"
    assert page["results"][0]["similarity"] == 1
    assert len(calls) == 1 and page["next_offset"] == 1
    second = kb.search(limit=1, offset=1, **args)
    assert page["results"] + second["results"] == kb.search(limit=2, **args)["results"]
    assert (
        kb.search("technique.seam", ranker=backend.rank)["results"][0]["id"]
        == "technique.seam"
    )
    for options in ({"kind": "recipe"}, {"channel": "deposit"}, {"category": "effects"}):
        actual = kb.search("局部流痕", ranker=backend.rank, **options)
        assert actual["results"]
        for hit in actual["results"]:
            row = kb.rows[hit["id"]]
            for field, value in options.items():
                if field == "channel":
                    assert value in row["channels"]
                else:
                    assert row.get(field) == value


@pytest.mark.parametrize("missing", ["engine", "index"])
def test_stale_index_or_unavailable_runtime_uses_keyword_results(
    monkeypatch, search, missing
):
    backend, calls = search

    def unavailable(*args, **kwargs):
        raise ValueError("local paths and model errors must not leak")

    if missing == "engine":
        monkeypatch.setattr(backend._encoder, "encode", unavailable)
    else:
        monkeypatch.setattr(semantic, "load_index", unavailable)
    result = index().search("plaster", ranker=backend.rank)
    assert result["retrieval"] == {
        "mode": "keyword",
        "reason": missing + "_unavailable",
    }
    assert result["results"] == index().search("plaster")["results"]
    assert not calls


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Windows x64 CPU runtime")
async def test_hybrid_mcp_first_query_requires_no_configuration_or_reindex(
    tmp_path, monkeypatch
):
    calls = []
    encode = semantic.BekkoEncoder.encode

    def observe(self, text, *, query=False):
        assert query
        calls.append(text)
        return encode(self, text, query=query)

    monkeypatch.setattr(semantic.BekkoEncoder, "encode", observe)
    mcp, client = create_server(ServerConfig(state_dir=tmp_path, toolsets={"inspect"}))
    monkeypatch.setattr(
        client, "call", lambda *a, **kw: pytest.fail("Unexpected Designer RPC")
    )

    async def find(question, **kwargs):
        response = await mcp.call_tool(
            "sd_search_knowledge", {"query": question, **kwargs}
        )
        assert not response.is_error
        return response.structured_content

    try:
        query = "边角露出底下另一层漆"
        assert (await find(query, mode="keyword"))["retrieval"]["mode"] == "keyword"
        assert not calls
        result = await find(query)
        assert calls == [query] and result["retrieval"]["mode"] == "hybrid"
        assert "assembly.peel" in [r["id"] for r in result["results"][:3]]
        assert (await find("rusty metal"))["results"][0][
            "id"
        ] == "technique.oxidation"
        assert not (await find("How to fix a bike tire"))["results"]
        for q in ("手绘木板", "painted wood planks"):
            for mode in ("keyword", "hybrid"):
                hits = (await find(q, mode=mode))["results"]
                assert hits and all(
                    hit["kind"] != "material" or index().rows[hit["id"]]["category"] == "wood"
                    for hit in hits
                )
                assert "material.burnt_wood" not in {hit["id"] for hit in hits}
        assert (await find("burnt wood"))["results"][0]["id"] == "material.burnt_wood"
        assert (await find("木纹和手绘岩壁", mode="keyword"))["results"][0]["id"] == "material.painted_rock"
        assert not (tmp_path / "knowledge").exists()
    finally:
        client.close_all()
