"""Normalize legacy edit keys only after establishing the target definition."""

from __future__ import annotations

from typing import Any

from ..catalog.atomic_nodes import (
    LEVEL_DEFAULTS,
    PARAM_ALIASES,
    PIN_ALIASES,
    atomic_params,
    canonical_keys,
    canonical_pin,
)
from ..protocol import BridgeRPCError, ErrorCode
from ..rpc_client import BridgeClientManager

_PARAM_NAMES = {name for aliases in PARAM_ALIASES.values() for name in aliases} | set(
    LEVEL_DEFAULTS
)
_INPUT_NAMES = {name for aliases in PIN_ALIASES.values() for name in aliases}


def _candidate(item: dict[str, Any]) -> bool:
    if item.get("param_id") in _PARAM_NAMES:
        return True
    for field in ("params", "inheritance"):
        values = item.get(field)
        if isinstance(values, dict) and _PARAM_NAMES.intersection(values):
            return True
    return (
        item.get("to_pin") in _INPUT_NAMES
        or item.get("pin_id") in _INPUT_NAMES
        or item.get("pin_id") == "unique_filter_output"
        or item.get("from_pin") == "unique_filter_output"
    )


def _convert(item: dict[str, Any], definitions: dict[str, str]) -> dict[str, Any]:
    result = dict(item)
    uri = definitions.get(str(item.get("node_id")), "")
    if isinstance(item.get("params"), dict):
        result["params"] = atomic_params(uri, item["params"])
    if isinstance(item.get("inheritance"), dict):
        result["inheritance"] = canonical_keys(uri, item["inheritance"])
    if "param_id" in item:
        key = item["param_id"]
        new_key = PARAM_ALIASES.get(uri, {}).get(key, key)
        result["param_id"] = new_key
        if "default" in item:
            result["default"] = atomic_params(uri, {key: item["default"]})[new_key]
    if "pin_id" in item:
        result["pin_id"] = canonical_pin(
            uri, item["pin_id"], output=item.get("direction") == "output"
        )
    for prefix in ("from", "to"):
        field = prefix + "_pin"
        if field in item:
            definition = definitions.get(str(item.get(prefix + "_node")), "")
            result[field] = canonical_pin(
                definition, item[field], output=prefix == "from"
            )
    return result


def edit_existing(
    client: BridgeClientManager,
    method: str,
    payload: dict[str, Any],
    instance_id: str | None,
) -> dict[str, Any]:
    field = next((k for k in ("connections", "updates") if k in payload), None)
    items = payload[field] if field else [payload]
    if any(_candidate(item) for item in items):
        # The same name can be valid on an instance node (e.g. "angle").
        # Resolve once for all edits and leave the expected_revision guard on the write intact.
        graph = client.call(
            "workspace.get_graph_summary",
            {"graph_id": payload["graph_id"], "internal_preflight": True},
            instance_id=instance_id,
        )
        definitions = {
            str(n["node_id"]): n.get("definition_id", "")
            for n in graph.get("nodes", ())
        }
        try:
            converted = [_convert(item, definitions) for item in items]
        except ValueError as exc:
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", str(exc)
            ) from exc
        payload = {**payload, field: converted} if field else converted[0]
        instance_id = instance_id or graph.get("instance_id")
    return client.call(method, payload, instance_id=instance_id)
