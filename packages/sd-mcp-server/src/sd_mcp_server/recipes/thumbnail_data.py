"""Validate the preview inventory with only the standard library, including in Hatch."""

from __future__ import annotations

import hashlib
import json
import re
import struct
import zlib
from pathlib import Path


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate thumbnail manifest key")
    return fields


def _check_png(data: bytes, name: str) -> None:
    # recipe_previews.py writes a single, non-interlaced 8-bit grayscale image.
    # Accept only image chunks, so metadata, animations and trailing files stay out.
    header = struct.pack(">IIBBBBB", 160, 160, 8, 0, 0, 0, 0)
    invalid = ValueError(f"Unexpected thumbnail PNG: {name}")
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise invalid
    offset = 8
    stream = bytearray()
    while offset + 12 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + length
        if end + 4 > len(data) or zlib.crc32(data[offset + 4:end]) != struct.unpack_from(">I", data, end)[0]:
            raise invalid
        block = data[offset + 8:end]
        if offset == 8:
            if kind != b"IHDR" or block != header:
                raise invalid
        elif kind == b"IDAT":
            stream.extend(block)
        elif kind == b"IEND" and length == 0 and end + 4 == len(data):
            break
        else:
            raise invalid
        offset = end + 4
    else:
        raise invalid
    # Each scanline has one filter byte followed by 160 grayscale samples.
    decoder = zlib.decompressobj()
    try:
        pixels = decoder.decompress(stream, 160 * 161 + 1)
    except zlib.error as exc:
        raise invalid from exc
    if not decoder.eof or decoder.unused_data or len(pixels) != 160 * 161 or max(pixels[::161]) > 4:
        raise invalid


def validate_thumbnails(directory: Path, catalogs: Path) -> list[Path]:
    """Return only the files authorized by both the recipe catalog and its manifest."""
    recipes = json.loads((catalogs / "recipes.json").read_bytes())["recipes"]
    ids = {row["id"] for row in recipes}
    if (
        not ids
        or len({rid.casefold() for rid in ids}) != len(recipes)
        or not all(re.fullmatch(r"[\w-]+", rid) for rid in ids)
    ):
        raise ValueError("Invalid recipe IDs for thumbnails")
    files = list(directory.iterdir())
    if {p.name for p in files} != {"index.json", *(f"{rid}.png" for rid in ids)}:
        raise ValueError("Missing or unexpected thumbnail files")
    if any(not p.is_file() or p.resolve() != p.absolute() for p in files):
        raise ValueError("Unexpected linked thumbnail files")
    entries = json.loads((directory / "index.json").read_bytes(), object_pairs_hook=_unique)
    if not isinstance(entries, dict) or set(entries) != ids:
        raise ValueError("Thumbnail manifest does not match the recipe catalog")
    for recipe in recipes:
        rid = recipe["id"]
        item = entries[rid]
        data = (directory / f"{rid}.png").read_bytes()
        if (
            not isinstance(item, dict)
            or set(item) != {"port", "sample_height", "fingerprint", "sha256"}
            or item["port"] not in recipe["outputs"]
            or (item["sample_height"] is not None and item["sample_height"] not in ids)
            or not re.fullmatch(r"[0-9a-f]{64}", item["fingerprint"])
            or item["sha256"] != hashlib.sha256(data).hexdigest()
        ):
            raise ValueError(f"Mismatched thumbnail entry: {rid}")
        _check_png(data, rid)
    return files
