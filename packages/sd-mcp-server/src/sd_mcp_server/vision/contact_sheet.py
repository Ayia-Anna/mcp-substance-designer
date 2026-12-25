from __future__ import annotations

import base64
import io
import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from ..protocol import BridgeRPCError, ErrorCode
from .preview import MAX_DECODED_PIXELS, MAX_PREVIEW_FILE_BYTES, _validate_private_preview_file


def load_preview_pil_and_cleanup(
    *,
    state_dir: Path,
    instance_id: str,
    relative_path: str,
) -> Image.Image:
    file_path, req_dir = _validate_private_preview_file(state_dir, instance_id, relative_path)
    try:
        file_bytes = file_path.stat().st_size
        if file_bytes <= 0 or file_bytes > MAX_PREVIEW_FILE_BYTES:
            raise BridgeRPCError(
                ErrorCode.PREVIEW_UNAVAILABLE,
                "PREVIEW_UNAVAILABLE",
                f"Preview file size ({file_bytes} bytes) outside allowed limit.",
            )
        with Image.open(file_path, formats=["PNG"]) as im:
            if im.width * im.height > MAX_DECODED_PIXELS:
                raise BridgeRPCError(
                    ErrorCode.PREVIEW_UNAVAILABLE,
                    "PREVIEW_UNAVAILABLE",
                    f"Preview image {im.width}x{im.height} exceeds decoded pixel budget.",
                )
            im.load()
            # Designer exports grayscale channels as unsigned 16-bit PNG. Pillow
            # clips values above 255 when converting these directly to RGBA.
            if im.mode in ("I;16", "I"):
                return im.point(lambda v: v / 257).convert("L").convert("RGBA")
            return im.convert("RGBA")
    finally:
        try:
            file_path.unlink(missing_ok=True)
            req_dir.rmdir()
        except OSError:
            pass


def build_contact_sheet_png(
    tiles: list[tuple[str, Image.Image]],
    *,
    tile_size: int = 384,
    captions: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Stitch labeled node preview tiles into a compact grid PNG."""
    if not tiles:
        raise ValueError("Contact sheet requires at least one tile.")

    t_size = max(128, min(768, int(tile_size)))
    header_h = 28
    pad = 12
    count = len(tiles)
    cols = 1 if count == 1 else (2 if count <= 4 else min(3, math.ceil(math.sqrt(count))))
    rows = math.ceil(count / cols)

    cell_w = t_size
    cell_h = t_size + header_h
    canvas_w = pad + cols * (cell_w + pad)
    canvas_h = pad + rows * (cell_h + pad)

    canvas = Image.new("RGBA", (canvas_w, canvas_h), (28, 30, 36, 255))
    draw = ImageDraw.Draw(canvas)

    tile_labels: list[str] = []
    for idx, (label, im) in enumerate(tiles):
        r = idx // cols
        c = idx % cols
        x = pad + c * (cell_w + pad)
        y = pad + r * (cell_h + pad)

        # Header bar
        draw.rectangle([x, y, x + cell_w - 1, y + header_h - 1], fill=(44, 48, 58, 255))
        caption = (captions or {}).get(label, label)
        draw.text((x + 8, y + 6), caption[:48], fill=(235, 240, 248, 255))

        # Fit tile image
        tile_im = im.copy()
        tile_im.thumbnail((t_size, t_size), Image.Resampling.LANCZOS)
        ox = x + (t_size - tile_im.width) // 2
        oy = y + header_h + (t_size - tile_im.height) // 2
        canvas.paste(tile_im, (ox, oy))
        draw.rectangle([x, y, x + cell_w - 1, y + cell_h - 1], outline=(76, 84, 100, 255), width=1)
        tile_labels.append(label)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    png_bytes = buf.getvalue()
    encoded = base64.b64encode(png_bytes).decode("ascii")
    return encoded, {
        "grid": [rows, cols],
        "tile_size": t_size,
        "canvas_size": [canvas_w, canvas_h],
        "tiles": tile_labels,
        "returned_bytes": len(png_bytes),
    }
