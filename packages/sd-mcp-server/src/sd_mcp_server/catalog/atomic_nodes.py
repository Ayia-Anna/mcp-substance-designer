from __future__ import annotations

from typing import Any


def _pin(pin_id: str, label: str, channel: str = "any") -> dict[str, Any]:
    return {
        "id": pin_id,
        "label": label,
        "type": f"image_{channel}",
        "channel": channel,
        "connectable": True,
    }


def _param(pin_id: str, label: str, ptype: str, default: Any = None) -> dict[str, Any]:
    return {
        "id": pin_id,
        "label": label,
        "type": ptype,
        "connectable": False,
        "default": default,
    }


NORMAL_URI = "sbs::compositing::normal"
PREFIX = "sbs::compositing::"
URI_ALIASES = {PREFIX + "directionalblur": PREFIX + "dirmotionblur"}
PARAM_ALIASES = {
    NORMAL_URI: {"normalformat": "inversedy"},
    PREFIX + "blend": {"opacity_value": "opacitymult"},
    PREFIX + "dirmotionblur": {"angle": "mblurangle"},
    PREFIX + "hsl": {"lightness": "luminosity"},
    PREFIX + "emboss": {"angle": "lightangle"},
}
PIN_ALIASES = {
    PREFIX + "warp": {"input": "input1"},
    PREFIX + "directionalwarp": {"input": "input1", "intensityinput": "inputintensity"},
    PREFIX + "pixelprocessor": {"input0": "input"},
}
LEVEL_DEFAULTS = {
    "levelinlow": 0.0,
    "levelinmid": 0.5,
    "levelinhigh": 1.0,
    "leveloutlow": 0.0,
    "levelouthigh": 1.0,
}


def canonical_uri(uri: str) -> str:
    return URI_ALIASES.get(uri, uri)


def canonical_pin(uri: str, pin: str, *, output: bool = False) -> str:
    if output:
        return "output" if uri == PREFIX + "output" and pin == "unique_filter_output" else pin
    return PIN_ALIASES.get(uri, {}).get(pin, pin)


def canonical_keys(uri: str, values: dict[str, Any]) -> dict[str, Any]:
    aliases = PARAM_ALIASES.get(canonical_uri(uri), {})
    result = {}
    for key, value in values.items():
        name = aliases.get(key, key)
        if name in result:
            raise ValueError(f"Conflicting aliases for {uri}.{name}. Use one spelling.")
        result[name] = value
    return result


def atomic_params(uri: str, params: dict[str, Any]) -> dict[str, Any]:
    """Produce actual SD input values for both bridge calls and native SAT fixtures."""
    if uri == NORMAL_URI:
        return normal_params(params)
    result = canonical_keys(uri, params)
    if uri == PREFIX + "levels":
        for key in LEVEL_DEFAULTS.keys() & result.keys():
            value = result[key]
            if type(value) in (float, int):
                # Grayscale convenience control applies to RGB. Preserve identity alpha.
                result[key] = [float(value)] * 3 + [LEVEL_DEFAULTS[key]]
            elif not (isinstance(value, list) and len(value) == 4 and all(type(x) in (int,float) for x in value)):
                raise ValueError(f"Use a scalar or four numbers for Levels.{key}.")
    return result


def normal_params(params: dict[str, Any]) -> dict[str, Any]:
    """Translate the legacy catalog field only for the atomic Normal node."""
    result = dict(params)
    if "normalformat" in result:
        value = result.pop("normalformat")
        if "inversedy" in result or type(value) is not int or value not in (0, 1):
            raise ValueError("Use inversedy (boolean) or legacy normalformat (0 or 1), never both.")
        result["inversedy"] = bool(value)
    if "inversedy" in result and type(result["inversedy"]) is not bool:
        raise ValueError("Normal inversedy must be boolean (false=DirectX, true=OpenGL).")
    return result


ATOMIC_NODES: list[dict[str, Any]] = [
    {
        "type_uri": "sbs::compositing::output",
        "kind": "atomic",
        "identifier": "output",
        "label": "Output",
        "category": "Atomic/Outputs",
        "tags": ["output", "pbr", "export"],
        "description": "Graph output node. Set identifier, label, and usages via annotations.",
        "inputs": [_pin("inputNodeOutput", "Input", "any")],
        "outputs": [_pin("output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::uniform",
        "kind": "atomic",
        "identifier": "uniform",
        "label": "Uniform Color",
        "category": "Atomic/Generators",
        "tags": ["color", "solid", "uniform", "constant"],
        "description": "Generates a solid RGBA color or grayscale value.",
        "inputs": [
            _param("colorswitch", "Color Mode", "bool", True),
            _param("outputcolor", "Output Color", "colorrgba", [0.0, 0.0, 0.0, 1.0]),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::blend",
        "kind": "atomic",
        "identifier": "blend",
        "label": "Blend",
        "category": "Atomic/Filters",
        "tags": ["blend", "composite", "mask", "mix", "multiply", "add"],
        "description": "Blends foreground (source) over background (destination) with optional grayscale opacity mask.",
        "inputs": [
            _pin("source", "Foreground", "any"),
            _pin("destination", "Background", "any"),
            _pin("opacity", "Opacity Mask", "grayscale"),
            _param("blendingmode", "Blending Mode", "int", 0),
            _param("opacitymult", "Opacity", "float", 1.0),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::levels",
        "kind": "atomic",
        "identifier": "levels",
        "label": "Levels",
        "category": "Atomic/Adjustments",
        "tags": ["levels", "contrast", "histogram", "remap", "range"],
        "description": "Remaps input histogram levels (in low/mid/high, out low/high).",
        "inputs": [
            _pin("input1", "Input", "any"),
            _param("levelinlow", "Level In Low", "float4", [0.0]*4),
            _param("levelinmid", "Level In Mid", "float4", [0.5]*4),
            _param("levelinhigh", "Level In High", "float4", [1.0]*4),
            _param("leveloutlow", "Level Out Low", "float4", [0.0]*4),
            _param("levelouthigh", "Level Out High", "float4", [1.0]*4),
            _param("clampinterm", "Clamp intermediate", "bool", True),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::curve",
        "kind": "atomic",
        "identifier": "curve",
        "label": "Curve",
        "category": "Atomic/Adjustments",
        "tags": ["curve", "profile", "remap", "spline"],
        "description": "Remaps values through a customizable curve.",
        "inputs": [_pin("input1", "Input", "any")],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::gradient",
        "kind": "atomic",
        "identifier": "gradient",
        "label": "Gradient Map",
        "category": "Atomic/Adjustments",
        "tags": ["gradient", "colorize", "albedo", "basecolor", "ramp"],
        "description": "Maps a grayscale input onto a color or grayscale gradient ramp.",
        "inputs": [
            _pin("input1", "Grayscale Input", "grayscale"),
            _param("gradientrgba", "Gradient RGBA Keys", "struct_array", None),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "color")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::grayscaleconversion",
        "kind": "atomic",
        "identifier": "grayscaleconversion",
        "label": "Grayscale Conversion",
        "category": "Atomic/Conversions",
        "tags": ["grayscale", "convert", "desaturate", "channel"],
        "description": "Converts an RGBA color image to grayscale.",
        "inputs": [_pin("input1", "Color Input", "color")],
        "outputs": [_pin("unique_filter_output", "Grayscale Output", "grayscale")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::hsl",
        "kind": "atomic",
        "identifier": "hsl",
        "label": "HSL",
        "category": "Atomic/Adjustments",
        "tags": ["hsl", "hue", "saturation", "lightness", "color"],
        "description": "Adjusts hue, saturation, and lightness of a color image.",
        "inputs": [
            _pin("input1", "Color Input", "color"),
            _param("hue", "Hue", "float", 0.5),
            _param("saturation", "Saturation", "float", 0.5),
            _param("luminosity", "Lightness", "float", 0.5),
        ],
        "outputs": [_pin("unique_filter_output", "Color Output", "color")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::transformation",
        "kind": "atomic",
        "identifier": "transformation",
        "label": "Transformation 2D",
        "category": "Atomic/Transforms",
        "tags": ["transform", "scale", "rotate", "offset", "tile", "2d"],
        "description": "Applies 2D affine matrix transformation and offset with tiling.",
        "inputs": [
            _pin("input1", "Input", "any"),
            _param("matrix22", "Transform Matrix", "float4", [1.0, 0.0, 0.0, 1.0]),
            _param("offset", "Offset", "float2", [0.0, 0.0]),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::blur",
        "kind": "atomic",
        "identifier": "blur",
        "label": "Blur",
        "category": "Atomic/Filters",
        "tags": ["blur", "soften", "smooth"],
        "description": "Applies Gaussian blur to an input image.",
        "inputs": [
            _pin("input1", "Input", "any"),
            _param("intensity", "Intensity", "float", 10.0),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::dirmotionblur",
        "kind": "atomic",
        "identifier": "dirmotionblur",
        "label": "Directional Blur",
        "category": "Atomic/Filters",
        "tags": ["blur", "directional", "streak", "motion", "directionalblur"],
        "description": "Applies directional motion blur along a specified angle.",
        "inputs": [
            _pin("input1", "Input", "any"),
            _param("intensity", "Intensity", "float", 10.0),
            _param("mblurangle", "Angle", "float", 0.0),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::warp",
        "kind": "atomic",
        "identifier": "warp",
        "label": "Warp",
        "category": "Atomic/Filters",
        "tags": ["warp", "distort", "displace"],
        "description": "Distorts an input image using the gradient of a grayscale intensity input.",
        "inputs": [
            _pin("input1", "Input", "any"),
            _pin("inputgradient", "Gradient Input", "grayscale"),
            _param("intensity", "Intensity", "float", 1.0),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::directionalwarp",
        "kind": "atomic",
        "identifier": "directionalwarp",
        "label": "Directional Warp",
        "category": "Atomic/Filters",
        "tags": ["warp", "directional", "distort", "erode"],
        "description": "Warps an input along a fixed angle modulated by a grayscale intensity map.",
        "inputs": [
            _pin("input1", "Input", "any"),
            _pin("inputintensity", "Intensity Input", "grayscale"),
            _param("intensity", "Intensity", "float", 10.0),
            _param("warpangle", "Warp Angle", "float", 0.0),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::normal",
        "kind": "atomic",
        "identifier": "normal",
        "label": "Normal",
        "category": "Atomic/Normal",
        "tags": ["normal", "height", "bump", "tangent"],
        "description": "Converts a grayscale height map into a tangent-space normal map.",
        "inputs": [
            _pin("input1", "Height Input", "grayscale"),
            _param("intensity", "Intensity", "float", 1.0),
            _param("inversedy", "Normal Format (false=DirectX, true=OpenGL)", "bool", False),
            _param("input2alpha", "Alpha channel content", "bool", True),
        ],
        "outputs": [_pin("unique_filter_output", "Normal Output", "color")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::sharpen",
        "kind": "atomic",
        "identifier": "sharpen",
        "label": "Sharpen",
        "category": "Atomic/Filters",
        "tags": ["sharpen", "crisp", "detail"],
        "description": "Enhances high-frequency edge contrast.",
        "inputs": [
            _pin("input1", "Input", "any"),
            _param("intensity", "Intensity", "float", 1.0),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::distance",
        "kind": "atomic",
        "identifier": "distance",
        "label": "Distance",
        "category": "Atomic/Filters",
        "tags": ["distance", "sdf", "voronoi", "flood", "bevel"],
        "description": "Computes distance field or propagates source colors from a grayscale mask.",
        "inputs": [
            _pin("mask", "Mask Input", "grayscale"),
            _pin("source", "Source Input", "any"),
            _param("distance", "Max Distance", "float", 10.0),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::emboss",
        "kind": "atomic",
        "identifier": "emboss",
        "label": "Emboss",
        "category": "Atomic/Filters",
        "tags": ["emboss", "relief", "slope"],
        "description": "Embosses an image along a light angle.",
        "inputs": [
            _pin("input1", "Input", "any"),
            _pin("inputgradient", "Gradient Input", "grayscale"),
            _param("intensity", "Intensity", "float", 5.0),
            _param("lightangle", "Angle", "float", 0.0),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::shuffle",
        "kind": "atomic",
        "identifier": "shuffle",
        "label": "Channel Shuffle",
        "category": "Atomic/Conversions",
        "tags": ["shuffle", "channel", "rgba", "pack", "split"],
        "description": "Remaps RGBA channels from up to two input images.",
        "inputs": [
            _pin("input1", "Input 1", "any"),
            _pin("input2", "Input 2", "any"),
        ],
        "outputs": [_pin("unique_filter_output", "Output", "color")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::pixelprocessor",
        "kind": "atomic",
        "identifier": "pixelprocessor",
        "label": "Pixel Processor",
        "category": "Atomic/Processors",
        "tags": ["pixel", "processor", "function", "math", "custom"],
        "description": "Evaluates a per-pixel SDSBSFunctionGraph.",
        "inputs": [_pin("input", "Input", "any")],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
    {
        "type_uri": "sbs::compositing::fxmaps",
        "kind": "atomic",
        "identifier": "fxmaps",
        "label": "FX-Map",
        "category": "Atomic/Generators",
        "tags": ["fxmap", "scatter", "quadrant", "procedural"],
        "description": "Procedural pattern generator driven by quadrant/iterate nodes.",
        "inputs": [_pin("background", "Background", "any"), _pin("inputpattern", "Pattern", "any")],
        "outputs": [_pin("unique_filter_output", "Output", "any")],
        "hide_in_library": False,
    },
]

ATOMIC_NODES_BY_URI: dict[str, dict[str, Any]] = {
    entry["type_uri"]: entry for entry in ATOMIC_NODES
}
