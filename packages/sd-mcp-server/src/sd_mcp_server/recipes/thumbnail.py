"""Read only explicitly requested, matching offline SAT renders."""

import base64
import hashlib
import json
from pathlib import Path

from ..protocol import BridgeRPCError, ErrorCode
from .library import recipe_detail
from .compose import compose_recipes

DIRECTORY = Path(__file__).with_name("thumbnails")


def fingerprint(recipe):
    # Ignore documentation-only edits.
    dsl = recipe["batch_dsl"]
    fields = [dsl["nodes"], dsl["connections"], recipe["outputs"]]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def sample_fixture(recipe):
    rid = recipe["id"]
    port = {"pbr_height_to_maps": "roughness", "pbr_height_to_ao_curvature": "ao"}.get(
        rid, next(iter(recipe["outputs"]))
    )
    sample = None
    if rid in {"pbr_height_to_maps", "pbr_height_to_ao_curvature", "surface_dirt_cavity_mask"}:
        sample = "hull_access_panels"
        recipe = compose_recipes([sample, rid])
    pin = recipe["outputs"][("r2." if sample else "") + port]
    return {"id": rid, "batch_dsl": recipe["batch_dsl"], "outputs": {port: pin}, "sample": sample}


def read_thumbnail(recipe_id):
    recipe = recipe_detail(recipe_id)
    rid = recipe["id"]
    try:
        entry = json.loads((DIRECTORY / "index.json").read_text("utf8"))[rid]
        recipe = sample_fixture(recipe)
        if entry["fingerprint"] != fingerprint(recipe):
            raise ValueError("Outdated recipe")
        png = (DIRECTORY / f"{rid}.png").read_bytes()
        if hashlib.sha256(png).hexdigest() != entry["sha256"]:
            raise ValueError("Corrupt preview")
        return base64.b64encode(png).decode("ascii"), {
            "port": next(iter(recipe["outputs"])),
            "sample_height": recipe["sample"],
            "size": 160,
            "source": "offline_sat",
        }
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise BridgeRPCError(
            ErrorCode.PREVIEW_UNAVAILABLE,
            "PREVIEW_UNAVAILABLE",
            f"Missing or outdated thumbnail for {rid}. Retry without thumbnail or rebuild previews.",
        ) from exc
