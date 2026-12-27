from __future__ import annotations

import json
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from ..protocol import BridgeRPCError, ErrorCode
from ..catalog.atomic_nodes import NORMAL_URI, PARAM_ALIASES, normal_params

PACKAGE_RECIPES_FILE = Path(__file__).resolve().parent / "recipes.json"
# A wheel may live in a shallow installation directory without a source checkout.
_REPO = next((p for p in PACKAGE_RECIPES_FILE.parents if p.name == "packages"), None)


def _resolve_recipes_file() -> Path:
    if PACKAGE_RECIPES_FILE.is_file():
        return PACKAGE_RECIPES_FILE
    if _REPO is not None:
        source = _REPO.parent / "knowledge/material-recipes/recipes.json"
        if source.is_file():
            return source
    raise FileNotFoundError(f"Recipe catalog missing at {PACKAGE_RECIPES_FILE}.")


@dataclass(frozen=True)
class _Index:
    data: dict[str, Any]
    by_id: dict[str, dict[str, Any]]
    categories: dict[str, int]


@lru_cache(maxsize=1)
def _read_catalog(path: Path, modified_ns: int, size: int) -> _Index:
    data = json.loads(path.read_text(encoding="utf-8"))
    recipes = data["recipes"]
    ids = [item["id"] for item in recipes]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate material recipe ID.")
    for item in recipes:
        dsl = item.get("batch_dsl") or {}
        if not item.get("category") or not isinstance(dsl.get("nodes"), list) or not dsl["nodes"]:
            raise ValueError(f"Malformed material recipe: {item.get('id')!r}")
    counts = Counter(item["category"].casefold() for item in recipes)
    return _Index(data, dict(zip(ids, recipes, strict=True)), dict(sorted(counts.items())))


def _catalog() -> _Index:
    path = _resolve_recipes_file()
    stat = path.stat()
    return _read_catalog(path, stat.st_mtime_ns, stat.st_size)


def load_recipe_catalog() -> dict[str, Any]:
    return deepcopy(_catalog().data)


def list_recipe_categories() -> dict[str, int]:
    return _catalog().categories.copy()


def _rank(item, terms):
    """Exact IDs and names outrank tags, partial names and description-only hits."""
    if not terms:
        return (0, 0)
    ident = item["id"].casefold()
    title = item["title"].casefold()
    labels = {
        s.casefold()
        for s in (
            *item.get("aliases", []),
            *item.get("tags", []),
            item["category"],
            item.get("difficulty", ""),
            *item.get("outputs", {}),
        )
    }
    phrase = " ".join(terms)
    if phrase == ident:
        exact = 4
    elif phrase == title:
        exact = 3
    elif phrase == item["category"].casefold() or phrase in item.get("aliases", []):
        exact = 2
    else:
        exact = int(phrase in labels)
    score = 0
    for term in terms:
        if term in labels or term in ident.split("_"):
            score += 8
        elif term in title or term in ident:
            score += 5
        elif any(term in label for label in labels):
            score += 3
        elif term in item.get("description", "").casefold():
            score += 1
        else:
            return None
    return (exact, score)


def _matches(category=None, query=None, difficulty=None):
    terms = (query or "").casefold().split()
    category = (category or "").strip().casefold()
    difficulty = (difficulty or "").strip().casefold()
    ranked = []
    for item in _catalog().by_id.values():
        if category and item["category"].casefold() != category:
            continue
        if difficulty and item.get("difficulty", "starter").casefold() != difficulty:
            continue
        score = _rank(item, terms)
        if score is not None:
            ranked.append((score, item))
    if terms:
        ranked.sort(key=lambda pair: (-pair[0][0], -pair[0][1], pair[1]["id"]))
    return [item for _, item in ranked]


def _controls(item):
    nodes = {node["ref"]: node for node in item["batch_dsl"]["nodes"]}
    result = {}
    for control in item["tunable_parameters"]:
        ref, key = control["node_ref"], control["param"]
        default = nodes[ref]["params"][key]
        linked = control.get("linked_refs", [])
        for peer in linked:
            if nodes[peer]["type"] != nodes[ref]["type"] or nodes[peer]["params"][key] != default:
                raise ValueError(f"Unsynchronized recipe control: {ref}.{key} -> {peer}")
        result[f"{ref}.{key}"] = {
            "default": default,
            "type": {bool: "boolean", int: "integer"}.get(type(default), "number"),
            "range": list(control["suggested_range"]),
            "role": control["role"],
            **({"linked_refs": list(linked)} if linked else {}),
        }
    return result


def _view(item, detail):
    if detail == "full":
        return get_recipe(item["id"])
    result = {key: item[key] for key in ("id", "title", "category", "difficulty")}
    if detail == "compact":
        return result
    result.update(
        description=item["description"],
        uses_library_nodes=item["uses_library_nodes"],
        inputs=deepcopy(item.get("inputs", {})),
        outputs=dict(item["outputs"]),
        controls=_controls(item),
    )
    return result


def recipe_page(*, category=None, query=None, difficulty=None, offset=0, limit=5, detail="compact"):
    cap = {"compact": 20, "summary": 5, "full": 2}.get(detail)
    if cap is None or type(limit) is not int or not 1 <= limit <= 20 or type(offset) is not int or offset < 0:
        raise BridgeRPCError(
            ErrorCode.INVALID_PARAMS,
            "INVALID_PARAMS",
            "Use offset >= 0, limit 1..20 and detail compact, summary or full.",
        )
    matches = _matches(category, query, difficulty)
    page = matches[offset : offset + min(limit, cap)]
    end = offset + len(page)
    return {
        "count": len(page),
        "total": len(matches),
        "offset": offset,
        "next_offset": end if end < len(matches) else None,
        "categories": list_recipe_categories(),
        "recipes": [_view(item, detail) for item in page],
    }


def recipe_detail(recipe_id, detail="full"):
    item = _catalog().by_id.get(recipe_id.strip())
    if item is None:
        raise BridgeRPCError(
            ErrorCode.INVALID_PARAMS,
            "RECIPE_NOT_FOUND",
            f"Unknown recipe {recipe_id!r}. Search with sd_list_recipes.",
        )
    return _view(item, detail)


def prepare_recipe(recipe_id, overrides):
    """Edit a private copy. Reject unknown controls and values outside the recipe contract."""
    return apply_overrides(recipe_detail(recipe_id), overrides)


def apply_overrides(item, overrides):
    """Apply the same control contract to a private recipe or a catalog preset."""
    controls = _controls(item)
    nodes = {node["ref"]: node for node in item["batch_dsl"]["nodes"]}
    values = dict(overrides or {})
    for ref, node in nodes.items():
        for old, new in PARAM_ALIASES.get(node["type"], {}).items():
            legacy = f"{ref}.{old}"
            current = f"{ref}.{new}"
            if current not in controls or legacy not in values:
                continue
            try:
                if current in values:
                    raise ValueError(f"Use only one spelling of {current}.")
                value = values.pop(legacy)
                if node["type"] == NORMAL_URI:
                    value = normal_params({old: value})[new]
                values[current] = value
            except ValueError as exc:
                raise BridgeRPCError(ErrorCode.INVALID_PARAMS, "INVALID_PARAMS", str(exc)) from exc
    for name, value in values.items():
        if name not in controls:
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                f"Unknown control {name!r}. Use sd_get_recipe(detail='summary').",
            )
        control = controls[name]
        lo, hi = control["range"]
        if control["type"] == "boolean":
            invalid = type(value) is not bool
        else:
            invalid = (
                type(value) not in (int, float)
                or not lo <= value <= hi
                or (control["type"] == "integer" and type(value) is not int)
            )
        if invalid:
            raise BridgeRPCError(
                ErrorCode.INVALID_PARAMS,
                "INVALID_PARAMS",
                f"{name} requires {control['type']} in [{lo}, {hi}].",
            )
        ref, key = name.split(".", 1)
        if isinstance(control["default"], list):
            # A single weave gap control keeps the X and Y spacing in sync.
            value = [float(value)] * len(control["default"])
        elif control["type"] == "number":
            value = float(value)
        nodes[ref]["params"][key] = value
        for peer in control.get("linked_refs", ()):
            nodes[peer]["params"][key] = deepcopy(value)
    return item


def list_recipes(
    *,
    category: Optional[str] = None,
    query: Optional[str] = None,
    difficulty: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Unpaged summaries for internal callers and the explicit MCP index resource."""
    out = []
    for item in _matches(category, query, difficulty):
        dsl = item.get("batch_dsl", {})
        wiring = item.get("recommended_wiring") or {}
        out.append(
            {
                "id": item["id"],
                "title": item["title"],
                "category": item["category"],
                "difficulty": item.get("difficulty", "starter"),
                "tags": list(item.get("tags", [])),
                "aliases": list(item.get("aliases", [])),
                "uses_library_nodes": bool(item.get("uses_library_nodes", False)),
                "node_count": len(dsl.get("nodes", [])),
                "connection_count": len(dsl.get("connections", [])),
                "tunable_parameter_count": len(item.get("tunable_parameters", [])),
                "wiring_ports": sorted(wiring.keys()),
                "description": item.get("description", ""),
            }
        )
    return out


def get_recipe(recipe_id: str) -> Optional[dict[str, Any]]:
    target = str(recipe_id or "").strip()
    if not target:
        return None
    index = _catalog()
    item = index.by_id.get(target)
    if item is None:
        return None
    return {
        "schema_version": index.data.get("schema_version"),
        "license": index.data.get("license"),
        "verified_designer_version": index.data.get("verified_designer_version"),
        **deepcopy(item),
    }
