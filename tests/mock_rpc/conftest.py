"""Atomic test inputs for mock bridges without a Designer library."""

import pytest

from sd_mcp_server.recipes import library


@pytest.fixture
def atomic_probe(monkeypatch):
    # Local to the transaction tests. Production recipes use library nodes.
    nodes = [
        {"ref": "seed", "type": "sbs::compositing::uniform", "params": {"colorswitch": False}},
        {"ref": "gain", "type": "sbs::compositing::levels", "params": {"levelouthigh": 0.75}},
        {"ref": "probe", "type": "sbs::compositing::normal", "params": {"intensity": 2.0, "inversedy": False}},
    ]
    probe = {
        "id": "atomic_probe",
        "title": "Atomic probe",
        "category": "test",
        "revision": 1,
        "links": ["technique.normal"],
        "inputs": {"height": {"pin": "gain.input1", "replace": "seed"}},
        "outputs": {"height": "gain.unique_filter_output", "normal": "probe.unique_filter_output"},
        "tunable_parameters": [
            {"node_ref": "probe", "param": "intensity", "role": "Scale", "suggested_range": [0, 10]},
            {"node_ref": "probe", "param": "inversedy", "role": "Y", "suggested_range": [False, True]},
        ],
        "batch_dsl": {
            "nodes": nodes,
            "connections": [
                {"from": "seed.unique_filter_output", "to": "gain.input1"},
                {"from": "gain.unique_filter_output", "to": "probe.input1"},
            ],
            "frame": {"title": "Probe"},
            "auto_layout": True,
        },
    }
    monkeypatch.setitem(library._catalog().by_id, probe["id"], probe)
    return probe["id"]
