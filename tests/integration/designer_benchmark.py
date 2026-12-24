"""Run inside a dedicated Designer session with sd_mcp_bridge enabled."""
from statistics import median
from time import perf_counter
from uuid import uuid4

from sd_mcp_bridge import _bridge_state, build_handler_registry
from sd_mcp_bridge.revisions import compute_graph_revision
from sd_mcp_bridge.sd_value_codec import SDValueCodec


def benchmark(state, sizes=(100, 250, 500), repeats=5):
    env = state["env"]
    handles = state["handles"]
    iid = state["instance_id"]
    codec = SDValueCodec(env)
    handlers = build_handler_registry(instance_id=iid, env=env, handles=handles,
                                      state_dir=state["registry"].state_dir)
    mgr = env.get_package_mgr()
    pkg = mgr.newUserPackage()
    results = []
    try:
        graph = env.new_comp_graph(pkg)
        graph.setIdentifier("Bench_" + uuid4().hex[:10])
        graph.setDefaultParentSize(env.make_int2(256, 256))
        gid = handles.get_graph_id(graph)
        cat = env.get_property_category()
        count = 0
        for size in sizes:
            with env.undo_group("Build benchmark fixture"):
                while count < size:
                    src = graph.newNode("sbs::compositing::uniform")
                    dst = graph.newNode("sbs::compositing::levels")
                    pin = next(p.getId() for p in dst.getProperties(cat.Input) if p.isConnectable())
                    src.newPropertyConnectionFromId("unique_filter_output", dst, pin)
                    count += 2
            samples = []
            for i in range(repeats):
                t0 = perf_counter()
                rev = compute_graph_revision(iid, gid, graph, env, codec)
                t1 = perf_counter()
                summary = handlers["workspace.get_graph_summary"]({"graph_id": gid})
                t2 = perf_counter()
                assert len(summary["connections"]) == size // 2 and summary["revision"] == rev
                update = {"node_id": src.getIdentifier(), "params": {"outputcolor": [i % 2, 0, 1, 1]}}
                result = handlers["graph.set_node_parameters"](
                    {"graph_id": gid, "expected_revision": rev, "updates": [update]}
                )
                t3 = perf_counter()
                assert result["revision"] != rev
                samples.append([(b - a) * 1000 for a, b in ((t0,t1),(t1,t2),(t2,t3))])
            results.append(dict(nodes=size, median_ms=[round(median(x),2) for x in zip(*samples, strict=True)]))
        return results
    finally:
        mgr.unloadUserPackage(pkg)


if __name__ == "__main__":
    print(benchmark(_bridge_state))
