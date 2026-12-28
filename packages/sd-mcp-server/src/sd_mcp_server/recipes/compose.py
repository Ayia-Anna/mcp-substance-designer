"""Expand ordered recipe instances into a single batch, without touching a graph."""

from __future__ import annotations

import re
from typing import Any

from ..protocol import BridgeRPCError, ErrorCode
from .library import prepare_recipe


def _invalid(message, **data):
    return BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", message, data=data)


def _bind(recipe, port, overrides):
    """Replace only a declared seed, bind a free input or modulate an existing mask."""
    dsl = recipe["batch_dsl"]
    edges = dsl["connections"]
    if "multiply" in port:
        role = port["multiply"]
        ref = "gate_" + role
        dsl["nodes"].append(
            {
                "ref": ref,
                "type": "sbs::compositing::blend",
                "params": {"blendingmode": 3, "opacitymult": 1.0},
            }
        )
        edges.append({"from": recipe["outputs"][role], "to": ref + ".destination"})
        recipe["outputs"][role] = ref + ".unique_filter_output"
        return ref + ".source"
    pin = port["pin"]
    seed = port.get("replace")
    if seed:
        outgoing = [e for e in edges if e["from"].split(".", 1)[0] == seed]
        if len(outgoing) != 1 or outgoing[0]["to"] != pin:
            raise _invalid(f"Invalid replacement declaration for {pin}.")
        # A sample source can itself depend on several generators. Walk back
        # only through its exclusive inputs, keeping shared and exported nodes.
        exported = {p.split(".", 1)[0] for p in recipe["outputs"].values()}
        discard = {seed}
        if seed in exported:
            raise _invalid(f"Cannot replace an exported seed for {pin}.")
        consumers, parents = {}, {}
        for edge in edges:
            src = edge["from"].split(".", 1)[0]
            dst = edge["to"].split(".", 1)[0]
            consumers.setdefault(src, set()).add(dst)
            parents.setdefault(dst, set()).add(src)
        pending = [seed]
        while pending:
            for ref in parents.get(pending.pop(), ()):
                if ref not in exported and ref not in discard and consumers[ref] <= discard:
                    discard.add(ref)
                    pending.append(ref)
        if any(key.split(".")[0] in discard for key in overrides):
            raise _invalid(f"Cannot override the sample branch replaced at {pin}.")
        edges[:] = [
            e for e in edges
            if e["from"].split(".", 1)[0] not in discard and e["to"].split(".", 1)[0] not in discard
        ]
        dsl["nodes"] = [n for n in dsl["nodes"] if n["ref"] not in discard]
    if any(e["to"] == pin for e in edges):
        raise _invalid(f"Refusing to replace occupied input {pin}.")
    return pin


def compose_recipes(
    recipes: list[str | dict[str, Any]],
    links: dict[str, str] | None = None,
    auto_wire: bool = True,
) -> dict[str, Any]:
    if not 2 <= len(recipes) <= 8:
        raise _invalid("Provide 2 to 8 recipes in source-to-consumer order.")
    pending = dict(links or {})
    nodes, edges = [], []
    aliases, outputs, bindings = {}, {}, {}
    for index, part in enumerate(recipes):
        spec = {"recipe_id": part} if isinstance(part, str) else part
        if not isinstance(spec, dict) or set(spec) - {"recipe_id", "alias", "overrides"}:
            raise _invalid("Use recipe_id, alias and overrides only.")
        rid = spec.get("recipe_id")
        alias = spec.get("alias", f"r{index + 1}")
        overrides = spec.get("overrides", {})
        if not isinstance(rid, str) or not isinstance(overrides, dict):
            raise _invalid("Each step needs a recipe_id and optional overrides object.")
        if (
            not isinstance(alias, str)
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", alias)
            or alias in aliases
        ):
            raise _invalid(f"Invalid or duplicate alias {alias!r}.")
        recipe = prepare_recipe(rid, overrides)
        aliases[alias] = recipe["id"]
        dsl = recipe["batch_dsl"]
        # Internal identifiers are independent of user aliases, even for repeated recipes.
        prefix = f"r{index + 1}_"
        for role, port in recipe.get("inputs", {}).items():
            target = f"{alias}.{role}"
            candidates = [key for key in outputs if key.endswith("." + role)]
            if role == "unit_mask":
                candidates += [key for key in outputs if key.endswith(".tile_mask")]
            if target in pending:
                source = pending.pop(target)
                if source not in candidates:
                    raise _invalid(f"{target} needs a compatible earlier output.", candidates=candidates)
            elif auto_wire and len(candidates) > 1:
                raise _invalid(f"Ambiguous input {target}. Set links['{target}'].", candidates=candidates)
            elif auto_wire and candidates:
                source = candidates[0]
            elif port.get("required"):
                raise _invalid(f"Missing source for {target}.", candidates=candidates)
            else:
                continue
            pin = _bind(recipe, port, overrides)
            edges.append({"from": outputs[source], "to": prefix + pin})
            bindings[target] = source

        for node in dsl["nodes"]:
            node["ref"] = prefix + node["ref"]
            nodes.append(node)
        for edge in dsl["connections"]:
            edges.append({"from": prefix + edge["from"], "to": prefix + edge["to"]})
        for role, pin in recipe["outputs"].items():
            outputs[f"{alias}.{role}"] = prefix + pin
    if pending:
        raise _invalid(f"Unknown recipe input(s): {sorted(pending)}")
    return {
        "id": "composition",
        "parts": aliases,
        "links": bindings,
        "outputs": outputs,
        "batch_dsl": {
            "nodes": nodes,
            "connections": edges,
            "auto_layout": True,
            "undo_label": "MCP: Compose Recipes",
            "frame": {"title": "Recipes: " + ", ".join(aliases)},
        },
    }
