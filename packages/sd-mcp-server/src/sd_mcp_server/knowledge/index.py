"""Index the shipped catalog. Explicit references and the DSL are checked independently."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from copy import deepcopy
from functools import lru_cache
from graphlib import TopologicalSorter

from ..protocol import BridgeRPCError
from ..recipes.library import (
    _resolve_recipes_file,
    apply_overrides,
    load_recipe_catalog,
    recipe_detail,
)

DATA = _resolve_recipes_file().with_name("materials.json")
KINDS = {"technique", "recipe", "assembly", "material", "diagnostic"}
PBR = {"basecolor", "height", "normal", "roughness", "metallic", "ambientocclusion"}
COAT_CHANNELS = {"emissive": "technique.light", "translucency": "technique.sss"}


def _number(value: object, low: float = 0, high: float = 1) -> bool:
    return type(value) in (float, int) and low <= value <= high


def _vector(value: object, size: int) -> bool:
    return (
        isinstance(value, list)
        and len(value) == size
        and all(_number(v) for v in value)
    )


def _validate_assembly(row: dict, recipes: dict) -> None:
    """Validate a layer against every legal base without executing any supplied code."""
    key = row["id"]
    defaults = row["defaults"]
    required = {
        "technique.normal",
        "technique.rough",
        "technique.palette",
    }
    if required - set(row["links"]) or not row["bases"]:
        raise ValueError(f"Incomplete assembly dependencies: {key}")
    if not (
        _vector(defaults["color"], 3)
        and _number(defaults["metallic"])
        and _vector(defaults["roughness"], 2)
        and _number(defaults["normal"], 0, 64)
    ):
        raise ValueError(f"Invalid base defaults: {key}")
    common = set.intersection(*(set(recipes[base]["outputs"]) for base in row["bases"]))
    if "height" not in common:
        raise ValueError(f"Missing body height: {key}")
    boundaries = row.get("face_masks", {})
    if not isinstance(boundaries, dict):
        raise ValueError(f"Invalid coating boundaries: {key}")
    for base, role in boundaries.items():
        if (
            base not in row["bases"]
            or not isinstance(role, str)
            or role not in recipes[base]["outputs"]
        ):
            raise ValueError(f"Invalid coating boundary: {key}/{base}")
    available = {"body." + p for p in common}
    targets = set()
    for alias, recipe_id in row["layers"].items():
        if (
            not re.fullmatch("[a-z][a-z0-9_]*", alias)
            or alias == "body"
            or recipe_id not in recipes
        ):
            raise ValueError(f"Invalid recipe alias: {key}/{alias}")
        recipe = recipes[recipe_id]
        for role, port in recipe.get("inputs", {}).items():
            target = f"{alias}.{role}"
            targets.add(target)
            if target in row["wiring"]:
                source = row["wiring"][target]
                if source not in available or source.split(".")[-1] != role:
                    raise ValueError(f"Invalid upstream source: {key}/{target}")
            elif port.get("required"):
                raise ValueError(f"Missing source for {key}/{target}")
        available.update(alias + "." + p for p in recipe["outputs"])
    if row["wiring"].keys() - targets:
        raise ValueError(f"Unknown wiring target: {key}")
    signals = set()
    for operation in row["signals"]:
        name = operation["name"]
        if (
            not re.fullmatch("[a-z][a-z0-9_]*", name)
            or name in signals
            or operation.keys()
            - {"name", "source", "warp", "blur", "multiply", "range", "add"}
            or operation["source"] not in available
            or ("multiply" in operation and operation["multiply"] not in available)
            or ("add" in operation and operation["add"] not in available)
            or ("blur" in operation and not _number(operation["blur"], 0, 128))
            or (
                "warp" in operation
                and (
                    operation["warp"]["guide"] not in available
                    or not _number(operation["warp"]["angle"])
                    or not _number(operation["warp"]["intensity"], 0, 128)
                )
            )
            or (
                "range" in operation
                and (
                    not _vector(operation["range"], 4)
                    or operation["range"][0] >= operation["range"][1]
                )
            )
        ):
            raise ValueError(f"Invalid mask source or transform: {key}/{name}")
        signals.add(name)
        available.add(name)
    # A coverage signal may be supplied by a substrate port, without a second recipe.
    if (row["layers"] and not row["coats"]) or bool(signals) != bool(row["coats"]):
        raise ValueError(f"Missing layer or coverage: {key}")
    extra = {k for coat in row["coats"] for k in COAT_CHANNELS if k in coat}
    if set(row["channels"]) != PBR | extra or any(
        COAT_CHANNELS[k] not in row["links"] for k in extra
    ):
        raise ValueError(f"Incomplete coverage channels: {key}")
    for coat in row["coats"]:
        if (
            coat["mask"] not in signals
            or len(coat) < 2
            or coat.keys()
            - {"mask", "height", "basecolor", "darken", "metallic", "roughness"}
            - COAT_CHANNELS.keys()
            or ("emissive" in coat and not _vector(coat["emissive"], 3))
            or (
                "basecolor" in coat
                and ("darken" in coat or not _vector(coat["basecolor"], 3))
            )
            or any(
                not _number(coat[k])
                for k in ("darken", "metallic", "roughness", "translucency")
                if k in coat
            )
        ):
            raise ValueError(f"Invalid material coverage: {key}")
        if "height" in coat:
            height = coat["height"]
            if (
                not isinstance(height, dict)
                or height.keys() - {"source", "mode", "depth"}
                or not isinstance(height.get("source"), str)
                or height["source"] not in available
                or height.get("mode", "add") not in ("add", "replace")
                or not _number(
                    height.get("depth"), 0 if height.get("mode") == "replace" else -1, 1
                )
            ):
                raise ValueError(f"Invalid local relief: {key}")


def unique(rows):
    result = {}
    for row in rows:
        key = row["id"]
        if key in result:
            raise ValueError(f"Duplicate ID: {key}")
        result[key] = row
    return result


def inferred(recipe, entries):
    nodes = {re.split("#|::", n["type"])[-1] for n in recipe["batch_dsl"]["nodes"]}
    return {
        k
        for k, e in entries.items()
        if k.startswith("technique.")
        and (
            nodes.intersection(e["nodes"]) or recipe["outputs"].keys() & set(e["ports"])
        )
    }


def references(row):
    targets = set(row["links"])
    if "assembly" in row:
        targets.update([row["assembly"], row["base"]])
    if "bases" in row:
        targets.update(row["bases"])
        targets.update(row["layers"].values())
    return targets


def normalize(s):
    return " ".join(unicodedata.normalize("NFKC", s).casefold().split())


def matches(q, term):
    if term.isascii():
        return re.search(r"(?<![a-z0-9_])" + re.escape(term) + r"s?(?![a-z0-9_])", q)
    return term in q


NEGATION = (
    r"(?:不要|不带|不用|不加|去掉|排除|没有|无(?!缝)|不含|\bwithout\s+|\bno\s+)\s*"
)
# Output constraints are independent of the search terms on individual presets.
# Bloom can be turned off without removing the light source.
SIGNAL_CHANNELS = {
    "emissive": "emissive",
    "emission": "emissive",
    "自发光": "emissive",
    "发光": "emissive",
    "glow": "glow",
    "bloom": "glow",
    "光晕": "glow",
    "辉光": "glow",
    "translucency": "translucency",
    "translucent": "translucency",
    "sss": "translucency",
    "subsurface": "translucency",
    "subsurface scattering": "translucency",
    "半透明": "translucency",
    "透光": "translucency",
    "次表面": "translucency",
    "次表面散射": "translucency",
}


class Index:
    def __init__(self, data, recipes):
        if data["schema_version"] != 1:
            raise ValueError("Unsupported knowledge schema")
        recipes = unique(recipes)
        self.recipes = recipes
        entries = unique(data["entries"])
        if entries.keys() & recipes.keys():
            raise ValueError("Recipe ID collides with another knowledge entry")
        self.rows = deepcopy(entries)
        self.parents = defaultdict(set)
        self.terms = {}
        self.specific = {}
        base_terms = defaultdict(list)
        for key, row in entries.items():
            if key.startswith("material."):
                parent = entries.get(row.get("assembly"))
                color = row.get("color", [])
                if (
                    not parent
                    or row.get("base") not in parent.get("bases", [])
                    or not isinstance(color, list)
                    or len(color) != 3
                    or any(
                        type(x) not in (int, float) or not 0 <= x <= 1 for x in color
                    )
                ):
                    raise ValueError(f"Invalid material preset: {key}")
                parts = {"body": row["base"], **parent["layers"]}
                overrides = row.get("overrides", {})
                if not isinstance(overrides, dict):
                    raise ValueError(f"Invalid preset overrides: {key}")
                for alias, controls in overrides.items():
                    if (
                        alias not in parts
                        or not isinstance(controls, dict)
                        or not all(isinstance(k, str) for k in controls)
                    ):
                        raise ValueError(f"Invalid preset part: {key}/{alias}")
                    try:
                        apply_overrides(deepcopy(recipes[parts[alias]]), controls)
                    except BridgeRPCError as exc:
                        raise ValueError(
                            f"Invalid preset controls: {key}/{alias}"
                        ) from exc
                if not parent["coats"]:
                    base_terms[row["base"]].extend(row["terms"])
        self.edges = {}
        for key, recipe in recipes.items():
            missing = inferred(recipe, entries) - set(recipe.get("links", ()))
            if missing or not recipe.get("links"):
                raise ValueError(f"{key}: missing DSL links {sorted(missing)}")
            self.rows[key] = {
                "id": key,
                "revision": recipe.get("revision"),
                "links": list(recipe["links"]),
                "title": recipe["title"],
                "category": recipe["category"],
                "channels": list(recipe["outputs"]),
                "terms": [*recipe["aliases"], *recipe["tags"]],
            }
        for key, row in self.rows.items():
            kind = "recipe" if key in recipes else key.split(".")[0]
            row["kind"] = kind
            if (
                kind not in KINDS
                or not re.fullmatch(r"[a-z][a-z0-9_]*(\.[a-z0-9_]+)?", key)
                or type(row["revision"]) is not int
                or row["revision"] < 1
                or not row["title"]
                or not row["terms"]
                or not row["channels"]
            ):
                raise ValueError(f"Invalid entry: {key}")
            if kind in ("technique", "diagnostic", "assembly") and not (
                row.get("method") and row.get("check")
            ):
                raise ValueError(f"Missing guidance: {key}")
            if kind == "material" and set(row["channels"]) != set(
                entries[row["assembly"]]["channels"]
            ):
                raise ValueError(f"Incomplete output contract: {key}")
            self.edges[key] = references(row)
            for target in self.edges[key]:
                if target not in self.rows:
                    raise ValueError(f"Missing reference {key} -> {target}")
                self.parents[target].add(key)
            if kind == "assembly":
                _validate_assembly(row, recipes)
            if kind == "material":
                parent = entries[row["assembly"]]
                self.specific[key] = row["terms"].copy()
                row["category"] = recipes[row["base"]]["category"]
                row["terms"].extend(
                    entries[row["assembly"]]["terms"] if parent["coats"] else []
                )
                row["terms"].extend(recipes[row["base"]]["aliases"])
                row["terms"].extend(base_terms[row["base"]])
            self.terms[key] = {
                normalize(t) for t in [key, row["title"], *row["terms"]] if t
            }
        tuple(TopologicalSorter(self.edges).static_order())
        # Remove only a known excluded concept, never the rest of an unspaced query.
        vocabulary = sorted(
            set(SIGNAL_CHANNELS).union(*self.terms.values()), key=lambda t: (-len(t), t)
        )
        self.exclude = re.compile(
            NEGATION
            + "("
            + "|".join(
                re.escape(term) + (r"(?![a-z0-9_])" if term.isascii() else "")
                for term in vocabulary
            )
            + ")"
        )

    def ancestors(self, keys):
        seen = set(keys)
        todo = list(seen)
        while todo:
            for key in self.parents.get(todo.pop(), ()):
                if key not in seen:
                    seen.add(key)
                    todo.append(key)
        return seen

    def search(
        self,
        query="",
        kind="",
        channel="",
        category="",
        limit=6,
        offset=0,
        *,
        ranker=None,
    ):
        if kind and kind not in KINDS:
            raise ValueError("Unknown knowledge kind")
        if not 1 <= limit <= 12 or offset < 0 or len(query) > 512:
            raise ValueError("Use limit 1..12, offset >= 0 and at most 512 characters.")
        q = normalize(query)
        # "No SSS" can describe a missing result. "Tiles without rain"
        # constrains the design. Never activate an effect from a missing signal.
        symptoms, exclusions = [], []

        def classify(match):
            before, after = q[: match.start()].strip(), q[match.end() :].strip()
            absent = match[0].startswith(("没有", "无", "no "))
            if absent and (
                kind == "diagnostic"
                or (
                    (not before or not match[0].startswith("no "))
                    and re.fullmatch(
                        r"(?:效果|感|响应|变化|怎么办|为什么|怎么回事|effect)?[？?!.。]*",
                        after,
                    )
                )
            ):
                symptoms.append(match[1])
            else:
                exclusions.append(match[1])
            return " "

        positive = self.exclude.sub(classify, q)
        blocked = {SIGNAL_CHANNELS[t] for t in exclusions if t in SIGNAL_CHANNELS}
        # A shared finish (e.g. hand painting) is not a match for the substrate.
        # Keep techniques, diagnostics and explicit multi-surface requests available.
        wood = any(matches(positive, term) for term in (
            "木板", "木材", "木纹", "wood", "wooden", "timber", "plank",
        ))
        hits = []
        eligible = set()
        for key, row in self.rows.items():
            if (
                not blocked.isdisjoint(row["channels"])
                or kind
                and row["kind"] != kind
                or channel
                and channel.lower() not in row["channels"]
                or category
                and row.get("category") != category
            ):
                continue
            diagnostic = row["kind"] == "diagnostic"
            terms = self.terms[key]
            if any(matches(ex, t) for ex in exclusions for t in terms):
                continue
            if wood and row["kind"] == "material":
                finish = self.rows[row["assembly"]]
                named = any(matches(positive, normalize(t)) for t in (*self.specific[key], row["title"], key))
                if not named and (row["category"] != "wood" or (
                    finish["coats"] and not any(matches(positive, normalize(t)) for t in finish["terms"])
                )):
                    continue
            matched = {
                t
                for t in terms
                if matches(q if diagnostic and symptoms else positive, t)
            }
            if diagnostic and symptoms:
                matched.update(
                    t for t in symptoms if SIGNAL_CHANNELS.get(t) in row["channels"]
                )
            if q and not matched:
                eligible.add(key)
                continue
            matched = sorted(
                t for t in matched if not any(t != u and t in u for u in matched)
            )
            score = 200 if q and q == key else 60 if q and q in matched else 0
            score += sum(10 + min(20, len(t)) for t in matched)
            if q and row["kind"] == "material":
                parent = self.rows[row["assembly"]]
                # Do not promote optional treatments on the strength of a base alone.
                if parent["coats"] and not (
                    q == key
                    or matches(positive, row["title"])
                    or any(matches(positive, normalize(t)) for t in parent["terms"])
                    or any(matches(positive, normalize(t)) for t in self.specific[key])
                ):
                    continue
                score += 3
            if q and diagnostic:
                score += 8
            eligible.add(key)
            hits.append(
                (
                    -score,
                    key,
                    {
                        "id": key,
                        "title": row["title"],
                        "kind": row["kind"],
                        "revision": row["revision"],
                        "matched": matched,
                    },
                )
            )
        hits.sort()
        lexical = [item[1] for item in hits]
        results = {item[1]: item[2] for item in hits}
        order = lexical
        retrieval = {"mode": "keyword"}
        if not q:
            retrieval["reason"] = "browse"
        elif q in self.rows:
            retrieval["reason"] = "exact_id"
        elif re.fullmatch(r"(?:assembly|material|technique|diagnostic)\.[a-z0-9_]+", q):
            # An obsolete or mistyped ID must not silently select a different graph.
            order = []
            retrieval["reason"] = "unknown_id"
        elif exclusions or symptoms:
            retrieval["reason"] = "constraint"
        elif ranker is not None and eligible:
            order, similarities, retrieval = ranker(
                self, query.strip(), eligible, lexical
            )
            for key in order:
                if key not in results:
                    row = self.rows[key]
                    results[key] = {
                        k: row[k] for k in ("id", "title", "kind", "revision")
                    }
                    results[key]["matched"] = []
                if key in similarities:
                    results[key]["similarity"] = round(similarities[key], 4)
        end = offset + limit
        return {
            "total": len(order),
            "results": [results[key] for key in order[offset:end]],
            "retrieval": retrieval,
            "excluded": exclusions,
            "missing_signals": symptoms,
            "next_offset": end if end < len(order) else None,
            "next_tool": "sd_get_material_guide" if order[offset:end] else None,
        }

    def guides(self, ids):
        if (
            not 1 <= len(ids) <= 6
            or len(set(ids)) != len(ids)
            or set(ids) - self.rows.keys()
        ):
            raise ValueError("Use 1..6 distinct IDs from sd_search_knowledge.")
        guides = []
        for key in ids:
            row = self.rows[key]
            guide = deepcopy(
                {k: v for k, v in row.items() if k not in {"terms", "nodes", "ports"}}
            )
            guide.update(
                used_by=sorted(self.parents.get(key, ())),
                references=sorted(self.edges[key]),
            )
            if row["kind"] == "recipe":
                guide.update(recipe_detail(key, "summary"))
                guide["example_call"] = {
                    "tool": "sd_get_recipe",
                    "arguments": {"recipe_id": key, "detail": "summary"},
                }
            if row["kind"] in {"assembly", "material"}:
                guide["example_call"] = {
                    "tool": "sd_plan_material",
                    "arguments": {"id": key},
                }
                if row["kind"] == "material":
                    assembly = self.rows[row["assembly"]]
                    guide.update(
                        method=assembly["method"],
                        check=assembly["check"],
                        layers=assembly["layers"],
                    )
            guides.append(guide)
        return {"guides": guides, "offline": True}


@lru_cache(maxsize=1)
def _load_index(signatures: tuple) -> Index:
    return Index(
        json.loads(DATA.read_text(encoding="utf8")), load_recipe_catalog()["recipes"]
    )


def index() -> Index:
    """Invalidate navigation and plans together when either catalog changes."""
    stats = (path.stat() for path in (DATA, _resolve_recipes_file()))
    return _load_index(tuple((s.st_mtime_ns, s.st_size) for s in stats))
