from __future__ import annotations

from pathlib import Path

import pytest

from sd_mcp_server.catalog import NodeCatalog, SBSParseError, make_library_uri, parse_sbs_file
from sd_mcp_server.dsl import compile_batch_plan

SAMPLE_TILE_SBS = """<?xml version="1.0" encoding="UTF-8"?>
<package>
  <content>
    <graph>
      <identifier v="tile_generator"/>
      <attributes>
        <category v="Generators/Patterns"/>
        <label v="Tile generator grayscale"/>
        <description v="Generates procedural tiles and bricks."/>
        <tags v="brick;tile;pattern"/>
        <hideInLibrary v="0"/>
      </attributes>
      <paraminputs>
        <paraminput>
          <identifier v="x_amount"/>
          <attributes><label v="X amount"/></attributes>
          <type v="16"/>
          <defaultValue><constantValueInt1 v="10"/></defaultValue>
        </paraminput>
        <paraminput>
          <identifier v="y_amount"/>
          <attributes><label v="Y amount"/></attributes>
          <type v="16"/>
          <defaultValue><constantValueInt1 v="10"/></defaultValue>
        </paraminput>
      </paraminputs>
      <graphOutputs>
        <graphoutput>
          <identifier v="output"/>
          <attributes><label v="Output"/></attributes>
          <channels v="2"/>
        </graphoutput>
      </graphOutputs>
    </graph>
  </content>
</package>
"""

LEGACY_HIDDEN_TILE_SBS = """<?xml version="1.0" encoding="UTF-8"?>
<package>
  <content>
    <graph>
      <identifier v="tile_generator"/>
      <attributes>
        <category v="Legacy"/>
        <label v="Tile generator (Legacy)"/>
        <hideInLibrary v="1"/>
      </attributes>
      <graphOutputs>
        <graphoutput><identifier v="output"/><channels v="2"/></graphoutput>
      </graphOutputs>
    </graph>
  </content>
</package>
"""

SAMPLE_SLOPE_BLUR_SBS = """<?xml version="1.0" encoding="UTF-8"?>
<package>
  <content>
    <graph>
      <identifier v="slope_blur_grayscale_2"/>
      <attributes>
        <category v="Filters/Effects"/>
        <label v="Slope Blur Grayscale"/>
        <tags v="erode;blur;slope"/>
      </attributes>
      <paraminputs>
        <paraminput>
          <identifier v="Samples"/>
          <type v="16"/>
          <defaultValue><constantValueInt1 v="16"/></defaultValue>
        </paraminput>
        <paraminput>
          <identifier v="Intensity"/>
          <type v="256"/>
          <defaultValue><constantValueFloat1 v="0.5"/></defaultValue>
        </paraminput>
        <paraminput>
          <identifier v="Source"/>
          <type v="2"/>
        </paraminput>
        <paraminput>
          <identifier v="Effect"/>
          <type v="2"/>
        </paraminput>
      </paraminputs>
      <graphOutputs>
        <graphoutput><identifier v="output"/><channels v="2"/></graphoutput>
      </graphOutputs>
    </graph>
  </content>
</package>
"""


def test_sbs_xml_parser_security_and_case_preservation(tmp_path: Path) -> None:
    sbs = tmp_path / "slope_blur.sbs"
    sbs.write_text(SAMPLE_SLOPE_BLUR_SBS, encoding="utf-8")
    graphs = parse_sbs_file(sbs)
    assert len(graphs) == 1
    g = graphs[0]
    assert g["identifier"] == "slope_blur_grayscale_2"
    in_ids = [p["id"] for p in g["inputs"]]
    # Exact case preserved!
    assert in_ids == ["Samples", "Intensity", "Source", "Effect"]
    src_pin = next(p for p in g["inputs"] if p["id"] == "Source")
    assert src_pin["connectable"] is True
    assert src_pin["channel"] == "grayscale"

    # Rejects DOCTYPE / ENTITY (XXE defense)
    evil = tmp_path / "evil.sbs"
    evil.write_text('<!DOCTYPE foo [<!ENTITY xxe "bad">]><package/>', encoding="utf-8")
    with pytest.raises(SBSParseError, match="DOCTYPE|ENTITY"):
        parse_sbs_file(evil)


def test_catalog_disambiguation_hidden_filter_and_incremental_refresh(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "packages"
    pkg_dir.mkdir()
    (pkg_dir / "pattern_tile_generator.sbs").write_text(SAMPLE_TILE_SBS, encoding="utf-8")
    (pkg_dir / "tile_generator.sbs").write_text(LEGACY_HIDDEN_TILE_SBS, encoding="utf-8")
    (pkg_dir / "slope_blur.sbs").write_text(SAMPLE_SLOPE_BLUR_SBS, encoding="utf-8")

    cat = NodeCatalog(tmp_path / "state")
    res1 = cat.refresh({"builtin": pkg_dir}, designer_version="15.1.3")
    assert res1["files_scanned"] == 3
    assert res1["files_reused_from_cache"] == 0

    # Both same-named graphs get distinct URIs
    uri_new = make_library_uri("builtin", "pattern_tile_generator.sbs", "tile_generator")
    uri_old = make_library_uri("builtin", "tile_generator.sbs", "tile_generator")
    assert uri_new != uri_old
    assert cat.get_entry(uri_new) is not None
    assert cat.get_entry(uri_old) is not None

    # Default search hides hideInLibrary=1 legacy node
    hits = cat.search("tile generator")
    hit_uris = [h["type_uri"] for h in hits]
    assert uri_new in hit_uris
    assert uri_old not in hit_uris

    # include_hidden=True surfaces legacy node
    all_hits = cat.search("tile generator", include_hidden=True)
    assert uri_old in [h["type_uri"] for h in all_hits]

    # Second refresh reuses unchanged files from cache
    res2 = cat.refresh({"builtin": pkg_dir}, designer_version="15.1.3")
    assert res2["files_scanned"] == 0
    assert res2["files_reused_from_cache"] == 3

    # Removing a file prunes it from cache
    (pkg_dir / "tile_generator.sbs").unlink()
    res3 = cat.refresh({"builtin": pkg_dir}, designer_version="15.1.3")
    assert res3["files_removed"] == 1
    assert cat.get_entry(uri_old) is None


def test_dsl_compiler_channel_mismatch_autoconvert_and_cycle_rejection(tmp_path: Path) -> None:
    cat = NodeCatalog(tmp_path / "state")
    summary = {
        "graph_id": "g_1",
        "revision": "rev_abc",
        "nodes": [],
        "connections": [],
    }

    # Color (gradient -> color output) connected to Grayscale (normal -> grayscale input)
    nodes = [
        {"ref": "grad", "type": "sbs::compositing::gradient"},
        {"ref": "norm", "type": "sbs::compositing::normal"},
    ]
    conns = [{"from": "grad.unique_filter_output", "to": "norm.input1"}]

    # Without auto_convert_channels -> blocking PIN_TYPE_MISMATCH
    res_fail = compile_batch_plan(
        nodes=nodes, connections=conns, graph_summary=summary, catalog=cat, auto_convert_channels=False
    )
    assert res_fail["valid"] is False
    assert any("PIN_TYPE_MISMATCH" in c for c in res_fail["conflicts"])

    # With auto_convert_channels=True -> inserts grayscaleconversion cleanly
    res_ok = compile_batch_plan(
        nodes=nodes,
        connections=conns,
        graph_summary=summary,
        catalog=cat,
        auto_convert_channels=True,
        frame={"title": "Auto Conv Test"},
    )
    assert res_ok["valid"] is True
    assert len(res_ok["planned_conversions"]) == 1
    assert res_ok["planned_nodes_count"] == 3
    assert res_ok["compiled_payload"]["frame"]["position"] is not None

    # Cycle detection rejects circular batch
    cyc = compile_batch_plan(
        nodes=[
            {"ref": "a", "type": "sbs::compositing::levels"},
            {"ref": "b", "type": "sbs::compositing::levels"},
        ],
        connections=[
            {"from": "a.unique_filter_output", "to": "b.input1"},
            {"from": "b.unique_filter_output", "to": "a.input1"},
        ],
        graph_summary=summary,
        catalog=cat,
    )
    assert cyc["valid"] is False
    assert any("Cycle" in c for c in cyc["conflicts"])
