from __future__ import annotations

import math
from typing import Any, Optional

from .protocol import BridgeRPCError, ErrorCode
from .sd_env import SDEnv
from .sdk_errors import SDK_ERRORS, APIException

MAX_OUTPUT_RESOLUTION = 4096

INHERITANCE_NAME_TO_INT = {
    "relative_to_input": 0,
    "relativetoinput": 0,
    "relative_to_parent": 1,
    "relativetoparent": 1,
    "absolute": 2,
}

INHERITANCE_INT_TO_NAME = {
    0: "relative_to_input",
    1: "relative_to_parent",
    2: "absolute",
}


def parse_hex_color(hex_str: str) -> tuple[float, float, float, float]:
    s = hex_str.strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) == 6:
        r = int(s[0:2], 16) / 255.0
        g = int(s[2:4], 16) / 255.0
        b = int(s[4:6], 16) / 255.0
        return (r, g, b, 1.0)
    if len(s) == 8:
        r = int(s[0:2], 16) / 255.0
        g = int(s[2:4], 16) / 255.0
        b = int(s[4:6], 16) / 255.0
        a = int(s[6:8], 16) / 255.0
        return (r, g, b, a)
    raise BridgeRPCError(
        ErrorCode.TYPE_CONVERSION_ERROR,
        "TYPE_CONVERSION_ERROR",
        f"Invalid hex color string: {hex_str!r}. Expected #RRGGBB or #RRGGBBAA.",
    )


def _is_power_of_two(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def parse_outputsize_spec(
    spec: Any,
    *,
    max_resolution: int = MAX_OUTPUT_RESOLUTION,
    parent_size: Optional[tuple[int, int]] = None,
) -> tuple[str, tuple[int, int]]:
    """Validate and normalize `$outputsize` input.

    Requires explicit `{"mode": "absolute" | "relative_to_parent" | "relative_to_input", "value": [w, h]}`.
    For `absolute`, validates positive integer power-of-two pixels <= max_resolution and converts to log2 int2.
    For `relative_*`, validates integer exponent offsets and checks budget if parent_size is known.
    """
    if not isinstance(spec, dict) or "mode" not in spec or "value" not in spec:
        raise BridgeRPCError(
            ErrorCode.TYPE_CONVERSION_ERROR,
            "TYPE_CONVERSION_ERROR",
            "$outputsize requires an explicit object {'mode': 'absolute'|'relative_to_parent'|'relative_to_input', 'value': [x, y]}.",
        )

    mode_raw = str(spec["mode"]).strip().lower()
    if mode_raw not in INHERITANCE_NAME_TO_INT:
        raise BridgeRPCError(
            ErrorCode.TYPE_CONVERSION_ERROR,
            "TYPE_CONVERSION_ERROR",
            f"Unsupported $outputsize inheritance mode: {spec['mode']!r}.",
        )
    mode = INHERITANCE_INT_TO_NAME[INHERITANCE_NAME_TO_INT[mode_raw]]
    val = spec["value"]
    if not isinstance(val, (list, tuple)) or len(val) != 2:
        raise BridgeRPCError(
            ErrorCode.TYPE_CONVERSION_ERROR,
            "TYPE_CONVERSION_ERROR",
            "$outputsize 'value' must be a 2-element integer list [x, y].",
        )

    x_raw, y_raw = val[0], val[1]
    if (
        isinstance(x_raw, bool)
        or isinstance(y_raw, bool)
        or not isinstance(x_raw, int)
        or not isinstance(y_raw, int)
    ):
        raise BridgeRPCError(
            ErrorCode.TYPE_CONVERSION_ERROR,
            "TYPE_CONVERSION_ERROR",
            "$outputsize axes must be exact integers.",
        )

    if mode == "absolute":
        for axis_name, axis_val in (("width", x_raw), ("height", y_raw)):
            if not _is_power_of_two(axis_val):
                raise BridgeRPCError(
                    ErrorCode.TYPE_CONVERSION_ERROR,
                    "TYPE_CONVERSION_ERROR",
                    f"$outputsize absolute {axis_name}={axis_val} must be a positive power of 2 (no truncation allowed).",
                )
            if axis_val > max_resolution:
                raise BridgeRPCError(
                    ErrorCode.TYPE_CONVERSION_ERROR,
                    "TYPE_CONVERSION_ERROR",
                    f"$outputsize absolute {axis_name}={axis_val} exceeds configured limit ({max_resolution}).",
                )
        return mode, (int(math.log2(x_raw)), int(math.log2(y_raw)))

    # Relative mode: integer exponent offsets.
    if x_raw < -8 or x_raw > 4 or y_raw < -8 or y_raw > 4:
        raise BridgeRPCError(
            ErrorCode.TYPE_CONVERSION_ERROR,
            "TYPE_CONVERSION_ERROR",
            f"$outputsize relative offset [{x_raw}, {y_raw}] out of safe bounds [-8, 4].",
        )
    if mode == "relative_to_input" and (x_raw > 0 or y_raw > 0):
        raise BridgeRPCError(
            ErrorCode.TYPE_CONVERSION_ERROR,
            "TYPE_CONVERSION_ERROR",
            "Cannot verify positive offsets without an upstream resolution.",
        )
    if parent_size is not None:
        est_w = parent_size[0] * (2**x_raw)
        est_h = parent_size[1] * (2**y_raw)
        if est_w > max_resolution or est_h > max_resolution:
            raise BridgeRPCError(
                ErrorCode.TYPE_CONVERSION_ERROR,
                "TYPE_CONVERSION_ERROR",
                f"$outputsize relative offset [{x_raw}, {y_raw}] resolves to {int(est_w)}x{int(est_h)}, exceeding limit {max_resolution}.",
            )
    elif x_raw > 0 or y_raw > 0:
        raise BridgeRPCError(
            ErrorCode.TYPE_CONVERSION_ERROR,
            "TYPE_CONVERSION_ERROR",
            "Positive relative $outputsize offset rejected because parent resolution could not be verified within budget.",
        )

    return mode, (x_raw, y_raw)


def normalize_inheritance_mode(env: SDEnv, mode_str: str) -> Any:
    key = str(mode_str).strip().lower()
    if key not in INHERITANCE_NAME_TO_INT:
        raise BridgeRPCError(
            ErrorCode.TYPE_CONVERSION_ERROR,
            "TYPE_CONVERSION_ERROR",
            f"Unknown inheritance mode {mode_str!r}. Expected 'relative_to_input', 'relative_to_parent', or 'absolute'.",
        )
    enum_cls = env.get_inheritance_enum()
    return enum_cls(INHERITANCE_NAME_TO_INT[key])


def inheritance_to_name(method: Any) -> str:
    val = getattr(method, "value", method)
    return INHERITANCE_INT_TO_NAME.get(int(val), str(method))


class SDValueCodec:
    """Bidirectional converter between JSON values and Designer `SDValue*` objects."""

    def __init__(self, env: SDEnv) -> None:
        self.env = env

    def sd_value_to_json(self, sd_value: Any) -> Any:
        if sd_value is None:
            return None

        cls_name = type(sd_value).__name__

        if cls_name == "SDValueTexture":
            tex = sd_value.get()
            if tex is None:
                return {"type": "texture", "available": False}
            sz = tex.getSize()
            fmt = tex.getPixelFormat()
            return {
                "type": "texture",
                "available": True,
                "size": [int(sz.x), int(sz.y)],
                "pixel_format": getattr(fmt, "name", str(fmt)),
            }

        if cls_name == "SDValueArray":
            return [self.sd_value_to_json(sd_value.getItem(i)) for i in range(sd_value.getSize())]

        if cls_name == "SDValueUsage":
            usage = sd_value.get()
            if usage is None:
                return None
            return {
                "name": usage.getName(),
                "components": usage.getComponents(),
                "color_space": usage.getColorSpace(),
            }

        if cls_name == "SDValueStruct":
            out_struct: dict[str, Any] = {}
            st = sd_value.getType() if hasattr(sd_value, "getType") else None
            if st is not None and hasattr(st, "getMembers"):
                members = st.getMembers()
                count = members.getSize() if hasattr(members, "getSize") else len(members)
                for i in range(count):
                    m = members.getItem(i) if hasattr(members, "getItem") else members[i]
                    mid = str(m.getId())
                    try:
                        out_struct[mid] = self.sd_value_to_json(sd_value.getPropertyValueFromId(mid))
                    except SDK_ERRORS:
                        pass
                return out_struct
            return str(sd_value)

        if hasattr(sd_value, "get"):
            raw = sd_value.get()
            return self._base_to_json(raw)

        return self._base_to_json(sd_value)

    def _base_to_json(self, raw: Any) -> Any:
        if raw is None or isinstance(raw, (bool, int, float, str)):
            return raw
        if isinstance(raw, (list, tuple)):
            return [self._base_to_json(x) for x in raw]
        # ColorRGBA / float4 / int4 / bool4
        if all(hasattr(raw, attr) for attr in ("r", "g", "b", "a")):
            return [float(raw.r), float(raw.g), float(raw.b), float(raw.a)]
        if all(hasattr(raw, attr) for attr in ("r", "g", "b")):
            return [float(raw.r), float(raw.g), float(raw.b)]
        if all(hasattr(raw, attr) for attr in ("x", "y", "z", "w")):
            return [self._num(raw.x), self._num(raw.y), self._num(raw.z), self._num(raw.w)]
        if all(hasattr(raw, attr) for attr in ("x", "y", "z")):
            return [self._num(raw.x), self._num(raw.y), self._num(raw.z)]
        if all(hasattr(raw, attr) for attr in ("x", "y")):
            return [self._num(raw.x), self._num(raw.y)]
        if isinstance(raw, dict):
            return {str(k): self._base_to_json(v) for k, v in raw.items()}
        if hasattr(raw, "mHandle"):
            from sd.api.sdvalueserializer import SDValueSerializer

            return SDValueSerializer.sToString(raw)
        return str(raw)

    @staticmethod
    def _num(v: Any) -> Any:
        if isinstance(v, bool):
            return bool(v)
        if isinstance(v, int):
            return int(v)
        if isinstance(v, float):
            return float(v)
        return v

    def json_to_sd_value(self, prop: Any, value: Any) -> Any:
        """Convert JSON value into an `SDValue*` matching `prop.getType()`."""
        # If running with fake/mock SD objects that accept native/wrapped values via hook:
        if hasattr(self.env, "make_sd_value"):
            return self.env.make_sd_value(prop, value)

        sd_type = prop.getType() if hasattr(prop, "getType") else None
        type_id = sd_type.getId() if sd_type is not None and hasattr(sd_type, "getId") else ""
        type_cls = type(sd_type).__name__ if sd_type is not None else ""

        try:
            if type_cls == "SDTypeEnum":
                return self._convert_enum(sd_type, type_id, value)
            if type_cls == "SDTypeArray":
                item_type = sd_type.getItemType()
                item_cls = type(item_type).__name__
                item_id = item_type.getId() if hasattr(item_type, "getId") else ""
                if item_cls == "SDTypeStruct":
                    return self._convert_struct_array(item_id, value)
                if item_cls != "SDTypeUsage":
                    raise ValueError(f"Unsupported array item type '{item_id or item_cls}'")
            return self._convert_real_sd_value(type_id, type_cls, value)
        except BridgeRPCError:
            raise
        except SDK_ERRORS as exc:
            raise BridgeRPCError(
                ErrorCode.TYPE_CONVERSION_ERROR,
                "TYPE_CONVERSION_ERROR",
                f"Failed to convert value {value!r} for property type '{type_id or type_cls}': {exc}",
            ) from exc

    @staticmethod
    def _convert_enum(sd_type: Any, type_id: str, value: Any) -> Any:
        from sd.api.sdapiobject import SDApiError
        from sd.api.sdvalueenum import SDValueEnum
        from sd.api.sdvalueint import SDValueInt

        if not isinstance(value, str) and type(value) is not int:
            raise ValueError("Expected enum ID or integer")
        by_id = isinstance(value, str)
        factory = SDValueEnum.sFromValueId if by_id else SDValueEnum.sFromValue
        try:
            result = factory(type_id, value)
            if result is not None:
                return result
        except APIException as exc:
            if exc.mErrorCode != SDApiError.ItemNotFound:
                raise

        # Instance dropdowns may exist only on this property. Their integer
        # values can have gaps, so never use an index or an unchecked integer.
        for member in sd_type.getEnumerators() or ():
            if by_id and member.getId() != value:
                continue
            candidate = member.getDefaultValue()
            if isinstance(candidate, (SDValueInt, SDValueEnum)):
                raw = candidate.get()
                if type(raw) is int and (by_id or raw == value):
                    return candidate
        raise ValueError(f"Unknown enum member {value!r} for {type_id!r}")

    def _convert_real_sd_value(self, type_id: str, type_cls: str, value: Any) -> Any:
        from sd.api import sdbasetypes
        from sd.api.sdtypeusage import SDTypeUsage
        from sd.api.sdusage import SDUsage
        from sd.api.sdvaluearray import SDValueArray
        from sd.api.sdvaluebool import SDValueBool
        from sd.api.sdvaluecolorrgb import SDValueColorRGB
        from sd.api.sdvaluecolorrgba import SDValueColorRGBA
        from sd.api.sdvaluedouble import SDValueDouble
        from sd.api.sdvaluefloat import SDValueFloat
        from sd.api.sdvaluefloat2 import SDValueFloat2
        from sd.api.sdvaluefloat3 import SDValueFloat3
        from sd.api.sdvaluefloat4 import SDValueFloat4
        from sd.api.sdvalueint import SDValueInt
        from sd.api.sdvalueint2 import SDValueInt2
        from sd.api.sdvalueint3 import SDValueInt3
        from sd.api.sdvalueint4 import SDValueInt4
        from sd.api.sdvaluestring import SDValueString
        from sd.api.sdvalueusage import SDValueUsage

        tid = type_id.lower()

        if tid == "bool" or type_cls == "SDTypeBool":
            if isinstance(value, bool):
                return SDValueBool.sNew(value)
            if isinstance(value, int) and value in (0, 1):
                return SDValueBool.sNew(bool(value))
            raise ValueError("Expected bool or 0/1")

        if tid in ("int", "int32") or type_cls == "SDTypeInt":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("Expected integer")
            return SDValueInt.sNew(int(value))

        if tid == "float" or type_cls == "SDTypeFloat":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("Expected float")
            return SDValueFloat.sNew(float(value))

        if tid == "double" or type_cls == "SDTypeDouble":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("Expected double")
            return SDValueDouble.sNew(float(value))

        if tid == "string" or type_cls == "SDTypeString":
            if not isinstance(value, str):
                raise ValueError("Expected string")
            return SDValueString.sNew(value)

        if tid == "int2" or type_cls == "SDTypeInt2":
            vec = self._expect_int_vec(value, 2)
            return SDValueInt2.sNew(sdbasetypes.int2(*vec))

        if tid == "int3" or type_cls == "SDTypeInt3":
            vec = self._expect_int_vec(value, 3)
            return SDValueInt3.sNew(sdbasetypes.int3(*vec))

        if tid == "int4" or type_cls == "SDTypeInt4":
            vec = self._expect_int_vec(value, 4)
            return SDValueInt4.sNew(sdbasetypes.int4(*vec))

        if tid == "float2" or type_cls == "SDTypeFloat2":
            vec = self._expect_float_vec(value, 2)
            return SDValueFloat2.sNew(sdbasetypes.float2(*vec))

        if tid == "float3" or type_cls == "SDTypeFloat3":
            vec = self._expect_float_vec(value, 3)
            return SDValueFloat3.sNew(sdbasetypes.float3(*vec))

        if tid == "float4" or type_cls == "SDTypeFloat4":
            if isinstance(value, str) and value.startswith("#"):
                rgba = parse_hex_color(value)
                return SDValueFloat4.sNew(sdbasetypes.float4(*rgba))
            vec = self._expect_float_vec(value, 4)
            return SDValueFloat4.sNew(sdbasetypes.float4(*vec))

        if tid == "colorrgba" or type_cls == "SDTypeColorRGBA":
            if isinstance(value, str):
                r, g, b, a = parse_hex_color(value)
                return SDValueColorRGBA.sNew(sdbasetypes.ColorRGBA(r, g, b, a))
            if isinstance(value, (list, tuple)) and len(value) == 3:
                vec = self._expect_float_vec(value, 3)
                return SDValueColorRGBA.sNew(sdbasetypes.ColorRGBA(vec[0], vec[1], vec[2], 1.0))
            vec = self._expect_float_vec(value, 4)
            return SDValueColorRGBA.sNew(sdbasetypes.ColorRGBA(*vec))

        if tid == "colorrgb" or type_cls == "SDTypeColorRGB":
            if isinstance(value, str):
                r, g, b, _ = parse_hex_color(value)
                return SDValueColorRGB.sNew(sdbasetypes.ColorRGB(r, g, b))
            vec = self._expect_float_vec(value, 3)
            return SDValueColorRGB.sNew(sdbasetypes.ColorRGB(*vec))

        if "usage" in tid or type_cls in ("SDTypeUsage", "SDTypeArray"):
            if isinstance(value, list):
                arr = SDValueArray.sNew(SDTypeUsage.sNew(), 0)
                for item in value:
                    if isinstance(item, dict):
                        name = str(item["name"])
                        components = str(item.get("components", "RGBA"))
                        color_space = str(item.get("color_space", "sRGB"))
                    elif isinstance(item, str):
                        name = item
                        components = "RGBA"
                        color_space = "sRGB" if item.lower() in ("basecolor", "diffuse", "emissive") else ""
                    else:
                        raise ValueError(f"Invalid usage item: {item!r}")
                    arr.pushBack(SDValueUsage.sNew(SDUsage.sNew(name, components, color_space)))
                return arr

        raise ValueError(f"Unsupported SDType '{type_id or type_cls}' in codec")

    def _convert_struct_array(self, struct_type_id: str, value: Any) -> Any:
        from sd.api import sdbasetypes
        from sd.api.sdtypestruct import SDTypeStruct
        from sd.api.sdvaluearray import SDValueArray
        from sd.api.sdvaluecolorrgba import SDValueColorRGBA
        from sd.api.sdvaluefloat import SDValueFloat
        from sd.api.sdvaluestruct import SDValueStruct

        if not isinstance(value, list):
            raise ValueError(f"Expected list of struct objects for '{struct_type_id}'")

        st = SDTypeStruct.sNew(struct_type_id)
        arr = SDValueArray.sNew(st, 0)
        sid = struct_type_id.lower()

        for item in value:
            if not isinstance(item, dict):
                raise ValueError(f"Struct array element must be an object, got {item!r}")
            elem = SDValueStruct.sNew(st)
            if "gradient_key_rgba" in sid:
                pos = float(item.get("position", item.get("pos", 0.0)))
                mid = float(item.get("midpoint", 0.5))
                col_raw = item.get("value", item.get("color"))
                if isinstance(col_raw, str):
                    rgba = parse_hex_color(col_raw)
                elif isinstance(col_raw, (list, tuple)) and len(col_raw) == 3:
                    v3 = self._expect_float_vec(col_raw, 3)
                    rgba = (v3[0], v3[1], v3[2], 1.0)
                else:
                    v4 = self._expect_float_vec(col_raw, 4)
                    rgba = (v4[0], v4[1], v4[2], v4[3])
                elem.setPropertyValueFromId("position", SDValueFloat.sNew(pos))
                elem.setPropertyValueFromId("midpoint", SDValueFloat.sNew(mid))
                elem.setPropertyValueFromId("value", SDValueColorRGBA.sNew(sdbasetypes.ColorRGBA(*rgba)))
            elif "gradient_key_grayscale" in sid:
                pos = float(item.get("position", item.get("pos", 0.0)))
                mid = float(item.get("midpoint", 0.5))
                val = float(item.get("value", 0.0))
                elem.setPropertyValueFromId("position", SDValueFloat.sNew(pos))
                elem.setPropertyValueFromId("midpoint", SDValueFloat.sNew(mid))
                elem.setPropertyValueFromId("value", SDValueFloat.sNew(val))
            else:
                for k, v in item.items():
                    if isinstance(v, bool):
                        from sd.api.sdvaluebool import SDValueBool

                        elem.setPropertyValueFromId(k, SDValueBool.sNew(v))
                    elif isinstance(v, int):
                        from sd.api.sdvalueint import SDValueInt

                        elem.setPropertyValueFromId(k, SDValueInt.sNew(v))
                    elif isinstance(v, float):
                        elem.setPropertyValueFromId(k, SDValueFloat.sNew(v))
                    else:
                        raise ValueError(f"Unsupported struct field '{k}' value {v!r}")
            arr.pushBack(elem)
        return arr

    @staticmethod
    def _expect_int_vec(value: Any, n: int) -> list[int]:
        if not isinstance(value, (list, tuple)) or len(value) != n:
            raise ValueError(f"Expected list of {n} integers")
        out: list[int] = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError(f"Expected integer element, got {item!r}")
            out.append(int(item))
        return out

    @staticmethod
    def _expect_float_vec(value: Any, n: int) -> list[float]:
        if not isinstance(value, (list, tuple)) or len(value) != n:
            raise ValueError(f"Expected list of {n} numbers")
        out: list[float] = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise ValueError(f"Expected numeric element, got {item!r}")
            out.append(float(item))
        return out
