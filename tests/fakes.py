from __future__ import annotations

import copy
import ctypes
import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional

import numpy as np
from PIL import Image

from sd_mcp_bridge.sd_env import SDEnv


class FakePropertyCategory(Enum):
    Annotation = 0
    Input = 1
    Output = 2


class FakeInheritanceMethod(Enum):
    RelativeToInput = 0
    RelativeToParent = 1
    Absolute = 2


class FakePixelFormat(Enum):
    RGBA8 = 5
    LUM16 = 7
    RGBA32F = 18


@dataclass
class FakeFloat2:
    x: float
    y: float


@dataclass
class FakeFloat4:
    x: float
    y: float
    z: float
    w: float


@dataclass
class FakeColorRGBA:
    r: float
    g: float
    b: float
    a: float


@dataclass
class FakeInt2:
    x: int
    y: int


class FakeSDValue:
    def __init__(self, value: Any) -> None:
        self._value = value

    def get(self) -> Any:
        return self._value


class FakeSDType:
    def __init__(self, type_id: str) -> None:
        self._id = type_id

    def getId(self) -> str:
        return self._id


class FakeTexture:
    def __init__(
        self,
        width: int = 256,
        height: int = 256,
        color: tuple[int, int, int, int] = (180, 90, 60, 255),
        *,
        pixel_format: FakePixelFormat = FakePixelFormat.RGBA8,
        raw_array: Optional[np.ndarray] = None,
        negative_pitch: bool = False,
        row_padding: int = 0,
    ) -> None:
        self._w = width
        self._h = height
        self._color = color
        self._fmt = pixel_format
        if raw_array is not None:
            arr = np.ascontiguousarray(raw_array)
            self._h, self._w = arr.shape[0], arr.shape[1]
        else:
            arr = np.full((height, width, 4), color, dtype=np.uint8)
        self._row_bytes = arr.shape[1] * arr.shape[2] * arr.dtype.itemsize
        stride = self._row_bytes + row_padding
        buf = bytearray(stride * self._h)
        for y in range(self._h):
            row = arr[y].tobytes()
            if negative_pitch:
                dst_y = self._h - 1 - y
            else:
                dst_y = y
            off = dst_y * stride
            buf[off : off + self._row_bytes] = row
        self._c_buf = (ctypes.c_ubyte * len(buf)).from_buffer(buf)
        base = ctypes.addressof(self._c_buf)
        if negative_pitch:
            self._addr = base + (self._h - 1) * stride
            self._row_pitch = -stride
        else:
            self._addr = base
            self._row_pitch = stride

    def getSize(self) -> FakeInt2:
        return FakeInt2(self._w, self._h)

    def getPixelFormat(self) -> FakePixelFormat:
        return self._fmt

    def getPixelBufferAddress(self) -> int:
        return self._addr

    def getRowPitch(self) -> int:
        return self._row_pitch

    def save(self, filename: str, outputColorSpace: str = "") -> None:
        img = Image.new("RGBA", (self._w, self._h), self._color)
        img.save(filename, format="PNG")


class FakeProperty:
    def __init__(
        self,
        prop_id: str,
        category: FakePropertyCategory,
        type_id: str = "float",
        *,
        default: Any = None,
        connectable: bool = False,
        read_only: bool = False,
        function_only: bool = False,
        label: Optional[str] = None,
    ) -> None:
        self._id = prop_id
        self._cat = category
        self._type = FakeSDType(type_id)
        self._default = default
        self._connectable = connectable
        self._read_only = read_only
        self._function_only = function_only
        self._label = label or prop_id

    def getId(self) -> str:
        return self._id

    def getLabel(self) -> str:
        return self._label

    def getCategory(self) -> FakePropertyCategory:
        return self._cat

    def getType(self) -> FakeSDType:
        return self._type

    def getDefaultValue(self) -> Optional[FakeSDValue]:
        return FakeSDValue(self._default) if self._default is not None else None

    def isConnectable(self) -> bool:
        return self._connectable

    def isReadOnly(self) -> bool:
        return self._read_only

    def isFunctionOnly(self) -> bool:
        return self._function_only


class FakeConnection:
    def __init__(
        self,
        out_node: "FakeNode",
        out_prop: FakeProperty,
        in_node: "FakeNode",
        in_prop: FakeProperty,
    ) -> None:
        self._out_node = out_node
        self._out_prop = out_prop
        self._in_node = in_node
        self._in_prop = in_prop
        self._disconnected = False

    def getOutputPropertyNode(self) -> "FakeNode":
        return self._out_node

    def getOutputProperty(self) -> FakeProperty:
        return self._out_prop

    def getInputPropertyNode(self) -> "FakeNode":
        return self._in_node

    def getInputProperty(self) -> FakeProperty:
        return self._in_prop

    def disconnect(self) -> None:
        if self._disconnected:
            return
        self._disconnected = True
        self._out_node._remove_connection(self._out_prop.getId(), self)
        self._in_node._remove_connection(self._in_prop.getId(), self)


class FakeDefinition:
    def __init__(self, def_id: str, label: str, props: list[FakeProperty]) -> None:
        self._id = def_id
        self._label = label
        self._props = props

    def getId(self) -> str:
        return self._id

    def getLabel(self) -> str:
        return self._label

    def getProperties(self, category: FakePropertyCategory) -> list[FakeProperty]:
        return [p for p in self._props if p.getCategory() == category]


def _default_props_for_def(def_id: str) -> tuple[str, list[FakeProperty]]:
    common_inputs = [
        FakeProperty("$outputsize", FakePropertyCategory.Input, "int2", default=[0, 0]),
        FakeProperty("$randomseed", FakePropertyCategory.Input, "int", default=0),
    ]
    if def_id == "sbs::compositing::output":
        return "Output", [
            *common_inputs,
            FakeProperty("inputNodeOutput", FakePropertyCategory.Input, "texture", connectable=True),
            FakeProperty("output", FakePropertyCategory.Output, "texture", connectable=True),
            FakeProperty("identifier", FakePropertyCategory.Annotation, "string", default="output"),
            FakeProperty("label", FakePropertyCategory.Annotation, "string", default="Output"),
            FakeProperty("group", FakePropertyCategory.Annotation, "string", default=""),
            FakeProperty("usages", FakePropertyCategory.Annotation, "usage", default=[]),
        ]
    if def_id == "sbs::compositing::uniform":
        return "Uniform Color", [
            *common_inputs,
            FakeProperty("outputcolor", FakePropertyCategory.Input, "colorrgba", default=[0.5, 0.5, 0.5, 1.0]),
            FakeProperty("colorswitch", FakePropertyCategory.Input, "bool", default=True),
            FakeProperty("fn_only_param", FakePropertyCategory.Input, "float", default=0.0, function_only=True),
            FakeProperty("unique_filter_output", FakePropertyCategory.Output, "texture", connectable=True),
        ]
    if def_id == "sbs::compositing::blend":
        return "Blend", [
            *common_inputs,
            FakeProperty("source", FakePropertyCategory.Input, "texture", connectable=True),
            FakeProperty("destination", FakePropertyCategory.Input, "texture", connectable=True),
            FakeProperty("opacity", FakePropertyCategory.Input, "texture", connectable=True),
            FakeProperty("blendingmode", FakePropertyCategory.Input, "int", default=0),
            FakeProperty("opacitymult", FakePropertyCategory.Input, "float", default=1.0),
            FakeProperty("unique_filter_output", FakePropertyCategory.Output, "texture", connectable=True),
        ]
    if def_id == "sbs::compositing::levels":
        return "Levels", [
            *common_inputs,
            FakeProperty("input1", FakePropertyCategory.Input, "texture", connectable=True),
            FakeProperty("levelinlow", FakePropertyCategory.Input, "float4", default=[0.0]*4),
            FakeProperty("levelinmid", FakePropertyCategory.Input, "float4", default=[0.5]*4),
            FakeProperty("levelinhigh", FakePropertyCategory.Input, "float4", default=[1.0]*4),
            FakeProperty("leveloutlow", FakePropertyCategory.Input, "float4", default=[0.0]*4),
            FakeProperty("levelouthigh", FakePropertyCategory.Input, "float4", default=[1.0]*4),
            FakeProperty("unique_filter_output", FakePropertyCategory.Output, "texture", connectable=True),
        ]
    if def_id == "sbs::compositing::normal":
        return "Normal", [
            *common_inputs,
            FakeProperty("input1", FakePropertyCategory.Input, "texture", connectable=True),
            FakeProperty("intensity", FakePropertyCategory.Input, "float", default=1.0),
            FakeProperty("inversedy", FakePropertyCategory.Input, "bool", default=False),
            FakeProperty("input2alpha", FakePropertyCategory.Input, "bool", default=True),
            FakeProperty("unique_filter_output", FakePropertyCategory.Output, "texture", connectable=True),
        ]
    if def_id == "sbs::compositing::grayscaleconversion":
        return "Grayscale Conversion", [
            *common_inputs,
            FakeProperty("input1", FakePropertyCategory.Input, "texture", connectable=True),
            FakeProperty("unique_filter_output", FakePropertyCategory.Output, "texture", connectable=True),
        ]
    if def_id == "sbs::compositing::gradient":
        return "Gradient Map", [
            *common_inputs,
            FakeProperty("input1", FakePropertyCategory.Input, "texture", connectable=True),
            FakeProperty("gradientrgba", FakePropertyCategory.Input, "struct_array", default=[]),
            FakeProperty("unique_filter_output", FakePropertyCategory.Output, "texture", connectable=True),
        ]
    raise KeyError(f"Unknown fake node definition: {def_id}")


class FakeNode:
    def __init__(self, node_id: str, def_id: str) -> None:
        self._id = node_id
        label, props = _default_props_for_def(def_id)
        self._def = FakeDefinition(def_id, label, props)
        self._props_by_cat: dict[FakePropertyCategory, dict[str, FakeProperty]] = {
            FakePropertyCategory.Annotation: {},
            FakePropertyCategory.Input: {},
            FakePropertyCategory.Output: {},
        }
        self._values: dict[tuple[FakePropertyCategory, str], FakeSDValue] = {}
        self._inheritance: dict[str, FakeInheritanceMethod] = {}
        self._prop_graphs: dict[str, Any] = {}
        self._connections: dict[str, list[FakeConnection]] = {}
        self._pos = FakeFloat2(0.0, 0.0)
        self._output_textures: dict[str, Optional[FakeTexture]] = {}

        for p in props:
            self._props_by_cat[p.getCategory()][p.getId()] = p
            if p.getDefaultValue() is not None:
                self._values[(p.getCategory(), p.getId())] = copy.deepcopy(p.getDefaultValue())
            if p.getCategory() == FakePropertyCategory.Input and p.getId().startswith("$"):
                self._inheritance[p.getId()] = FakeInheritanceMethod.RelativeToParent

    def getIdentifier(self) -> str:
        return self._id

    def getDefinition(self) -> FakeDefinition:
        return self._def

    def getPosition(self) -> FakeFloat2:
        return self._pos

    def setPosition(self, pos: FakeFloat2) -> None:
        self._pos = pos

    def getProperties(self, category: FakePropertyCategory) -> list[FakeProperty]:
        return list(self._props_by_cat[category].values())

    def getPropertyFromId(self, prop_id: str, category: FakePropertyCategory) -> Optional[FakeProperty]:
        return self._props_by_cat[category].get(prop_id)

    def getPropertyValue(self, prop: FakeProperty) -> Optional[FakeSDValue]:
        if prop.isFunctionOnly():
            raise RuntimeError(f"Cannot read value of function-only property '{prop.getId()}'")
        if prop.getCategory() == FakePropertyCategory.Output:
            tex = self._output_textures.get(prop.getId())
            return FakeSDValue(tex) if tex is not None else None
        return self._values.get((prop.getCategory(), prop.getId()))

    def setInputPropertyValueFromId(self, prop_id: str, sd_val: FakeSDValue) -> None:
        prop = self._props_by_cat[FakePropertyCategory.Input].get(prop_id)
        if prop is None:
            raise KeyError(prop_id)
        if prop.isFunctionOnly():
            raise RuntimeError(f"Property '{prop_id}' is function-only")
        self._values[(FakePropertyCategory.Input, prop_id)] = sd_val

    def setAnnotationPropertyValueFromId(self, prop_id: str, sd_val: FakeSDValue) -> None:
        prop = self._props_by_cat[FakePropertyCategory.Annotation].get(prop_id)
        if prop is None:
            raise KeyError(prop_id)
        self._values[(FakePropertyCategory.Annotation, prop_id)] = sd_val

    def getPropertyInheritanceMethod(self, prop: FakeProperty) -> FakeInheritanceMethod:
        return self._inheritance.get(prop.getId(), FakeInheritanceMethod.RelativeToParent)

    def setInputPropertyInheritanceMethodFromId(self, prop_id: str, method: FakeInheritanceMethod) -> None:
        self._inheritance[prop_id] = method

    def getPropertyGraph(self, prop: FakeProperty) -> Optional[Any]:
        return self._prop_graphs.get(prop.getId())

    def attach_fake_function_graph(self, prop_id: str) -> None:
        self._prop_graphs[prop_id] = FakeFunctionGraph()

    def newPropertyGraph(self, prop: FakeProperty, graph_type_id: str) -> "FakeFunctionGraph":
        fg = FakeFunctionGraph()
        self._prop_graphs[prop.getId()] = fg
        return fg

    def deletePropertyGraph(self, prop: FakeProperty) -> None:
        self._prop_graphs.pop(prop.getId(), None)

    def getPropertyConnections(self, prop: FakeProperty) -> list[FakeConnection]:
        return list(self._connections.get(prop.getId(), []))

    def newPropertyConnectionFromId(
        self, out_pin_id: str, target_node: "FakeNode", in_pin_id: str
    ) -> FakeConnection:
        out_prop = self.getPropertyFromId(out_pin_id, FakePropertyCategory.Output)
        in_prop = target_node.getPropertyFromId(in_pin_id, FakePropertyCategory.Input)
        if out_prop is None or in_prop is None:
            raise KeyError(f"Invalid pin connection {out_pin_id} -> {in_pin_id}")
        conn = FakeConnection(self, out_prop, target_node, in_prop)
        self._connections.setdefault(out_pin_id, []).append(conn)
        target_node._connections.setdefault(in_pin_id, []).append(conn)
        return conn

    def deletePropertyConnections(self, prop: FakeProperty) -> None:
        for conn in list(self._connections.get(prop.getId(), [])):
            conn.disconnect()

    def _remove_connection(self, pin_id: str, conn: FakeConnection) -> None:
        conns = self._connections.get(pin_id, [])
        if conn in conns:
            conns.remove(conn)


class FakeFunctionNode:
    def __init__(self, node_id: str, def_id: str) -> None:
        self._id = node_id
        self._def_id = def_id
        self._values: dict[str, FakeSDValue] = {}
        self._incoming: dict[str, list[FakeConnection]] = {}
        self._props = {
            "__constant__": FakeProperty("__constant__", FakePropertyCategory.Input, "any"),
            "a": FakeProperty("a", FakePropertyCategory.Input, "any", connectable=True),
            "b": FakeProperty("b", FakePropertyCategory.Input, "any", connectable=True),
            "x": FakeProperty("x", FakePropertyCategory.Input, "any", connectable=True),
            "condition": FakeProperty("condition", FakePropertyCategory.Input, "any", connectable=True),
            "ifpath": FakeProperty("ifpath", FakePropertyCategory.Input, "any", connectable=True),
            "elsepath": FakeProperty("elsepath", FakePropertyCategory.Input, "any", connectable=True),
        }
        self._out = FakeProperty("unique_filter_output", FakePropertyCategory.Output, "any", connectable=True)

    def getIdentifier(self) -> str:
        return self._id

    def getProperties(self, category: FakePropertyCategory) -> list[FakeProperty]:
        if category == FakePropertyCategory.Output:
            return [self._out]
        if category == FakePropertyCategory.Input:
            return list(self._props.values())
        return []

    def getPropertyFromId(self, pid: str, category: FakePropertyCategory) -> Optional[FakeProperty]:
        if category == FakePropertyCategory.Input:
            return self._props.get(pid)
        if category == FakePropertyCategory.Output and pid == "unique_filter_output":
            return self._out
        return None

    def setInputPropertyValueFromId(self, pid: str, val: FakeSDValue) -> None:
        self._values[pid] = val

    def newPropertyConnectionFromId(self, out_pin: str, target: "FakeFunctionNode", in_pin: str) -> Any:
        conn = FakeConnection(self, self._out, target, target._props[in_pin])
        target._incoming.setdefault(in_pin, []).append(conn)
        return conn

    def getPropertyConnections(self, prop):
        return self._incoming.get(prop.getId(), [])

    def getDefinition(self):
        return FakeDefinition(self._def_id, self._def_id, [])

    def getPropertyValue(self, prop):
        return self._values.get(prop.getId())


class FakeFunctionGraph:
    def __init__(self) -> None:
        self._nodes: list[FakeFunctionNode] = []
        self._outputs: list[FakeFunctionNode] = []
        self._seq = 0

    def getNodes(self):
        return list(self._nodes)

    def newNode(self, def_id: str) -> FakeFunctionNode:
        self._seq += 1
        n = FakeFunctionNode(f"fn_{self._seq}", def_id)
        self._nodes.append(n)
        return n

    def setOutputNode(self, node: FakeFunctionNode, is_output: bool) -> None:
        if is_output and node not in self._outputs:
            self._outputs.append(node)
        elif not is_output and node in self._outputs:
            self._outputs.remove(node)

    def getOutputNodes(self) -> list[FakeFunctionNode]:
        return list(self._outputs)


class FakePresetInput:
    def __init__(self, identifier: str, value: FakeSDValue) -> None:
        self._id = identifier
        self._val = value

    def getIdentifier(self) -> str:
        return self._id

    def getValue(self) -> FakeSDValue:
        return self._val


class FakePreset:
    def __init__(self, label: str) -> None:
        self._label = label
        self._inputs: list[FakePresetInput] = []

    def getLabel(self) -> str:
        return self._label

    def getInputs(self) -> list[FakePresetInput]:
        return list(self._inputs)

    def addInput(self, input_id: str, sd_val: FakeSDValue) -> FakePresetInput:
        pi = FakePresetInput(input_id, sd_val)
        self._inputs.append(pi)
        return pi


class FakeSBSARExporter:
    def __init__(self) -> None:
        self.options: dict[str, Any] = {}

    def setCompressionMode(self, mode: Any) -> None:
        self.options["compression_mode"] = mode

    def setExposeOutputSize(self, v: bool) -> None:
        self.options["expose_output_size"] = v

    def setExposeRandomSeed(self, v: bool) -> None:
        self.options["expose_random_seed"] = v

    def setExposePixelSize(self, v: bool) -> None:
        self.options["expose_pixel_size"] = v

    def setIconEnabled(self, v: bool) -> None:
        self.options["icon_enabled"] = v

    def exportPackageToSBSAR(self, pkg: Any, output_path: str) -> None:
        Path(output_path).write_bytes(b"SBSAR_FAKE_" + json.dumps(self.options).encode("utf-8"))


class FakeImportedResource:
    def __init__(self, identifier: str, url: str, file_path: str) -> None:
        self._id = identifier
        self._url = url
        self._fp = file_path

    def getIdentifier(self) -> str:
        return self._id

    def getUrl(self) -> str:
        return self._url

    def getFilePath(self) -> str:
        return self._fp


class FakeThumbnailGenerator:
    def __init__(self) -> None:
        self._finished = False

    def generateThumbnail(self, graph: Any) -> None:
        self._finished = True

    def isFinished(self) -> bool:
        return self._finished

    def getLastError(self) -> Optional[str]:
        return None


class FakePixmap:
    def __init__(self, width: int = 320, height: int = 240, color: tuple[int, int, int, int] = (40, 120, 200, 255)) -> None:
        self._w = width
        self._h = height
        self._color = color

    def width(self):
        return self._w

    def height(self):
        return self._h

    def pixelColor(self, x, y):
        from types import SimpleNamespace
        r, g, b, a = self._color
        return SimpleNamespace(red=lambda: r, green=lambda: g, blue=lambda: b, alpha=lambda: a)

    def isNull(self) -> bool:
        return False

    def save(self, path: str, fmt: str = "PNG") -> bool:
        Image.new("RGBA", (self._w, self._h), self._color).save(path, format="PNG")
        return True


class FakeViewportWidget:
    def __init__(self, name: str, visible: bool = True) -> None:
        self._name = name
        self._visible = visible

    def objectName(self) -> str:
        return self._name

    def isVisible(self) -> bool:
        return self._visible

    def grab(self) -> FakePixmap:
        return FakePixmap()


class FakeMainWindow:
    def __init__(self) -> None:
        self.view_3d = FakeViewportWidget("SD3DViewWidget", visible=True)
        self.view_2d = FakeViewportWidget("SD2DViewWidget", visible=True)
        self.view_graph = FakeViewportWidget("SDGraphViewWidget", visible=True)

    def isVisible(self) -> bool:
        return True

    def grab(self) -> FakePixmap:
        return FakePixmap(640, 480)

    def findChildren(self, cls: Any) -> list[Any]:
        return [self.view_3d, self.view_2d, self.view_graph]


class FakeGraphObjectFrame:
    def __init__(self) -> None:
        self._pos = FakeFloat2(0.0, 0.0)
        self._size = FakeFloat2(384.0, 256.0)
        self._title = "Frame"
        self._desc = ""
        self._color = FakeColorRGBA(0.2, 0.4, 0.6, 0.5)

    def getPosition(self) -> FakeFloat2:
        return self._pos

    def setPosition(self, pos: FakeFloat2) -> None:
        self._pos = pos

    def getSize(self) -> FakeFloat2:
        return self._size

    def setSize(self, sz: FakeFloat2) -> None:
        self._size = sz

    def getTitle(self) -> str:
        return self._title

    def setTitle(self, value: str) -> None:
        self._title = value

    def getDescription(self) -> str:
        return self._desc

    def setDescription(self, value: str) -> None:
        self._desc = value

    def getColor(self) -> FakeColorRGBA:
        return self._color

    def setColor(self, value: FakeColorRGBA) -> None:
        self._color = value


class FakeGraphObjectComment:
    def __init__(self, parent_node: Any = None) -> None:
        self._pos = FakeFloat2(0.0, 0.0)
        self._desc = ""
        self._parent = parent_node

    def getPosition(self) -> FakeFloat2:
        return self._pos

    def setPosition(self, pos: FakeFloat2) -> None:
        self._pos = pos

    def getDescription(self) -> str:
        return self._desc

    def setDescription(self, value: str) -> None:
        self._desc = value

    def getParent(self) -> Any:
        return self._parent


class FakeCompGraph:
    def __init__(self, package: "FakePackage", identifier: str = "graph", uid: str = "g1") -> None:
        self._package = package
        self._identifier = identifier
        self._uid = uid
        self._nodes: dict[str, FakeNode] = {}
        self._next_node_seq = 100
        self._objects: list[Any] = []
        self._default_parent_size = FakeInt2(512, 512)  # 512x512
        self._graph_type = "standard"
        self._annotations: dict[str, FakeProperty] = {
            "label": FakeProperty("label", FakePropertyCategory.Annotation, "string", default=""),
            "category": FakeProperty("category", FakePropertyCategory.Annotation, "string", default=""),
            "author": FakeProperty("author", FakePropertyCategory.Annotation, "string", default=""),
            "description": FakeProperty("description", FakePropertyCategory.Annotation, "string", default=""),
        }
        self._ann_values: dict[str, FakeSDValue] = {}
        self._input_props: dict[str, FakeProperty] = {}
        self._input_prop_values: dict[str, FakeSDValue] = {}
        self._input_prop_annotations: dict[str, dict[str, FakeSDValue]] = {}
        self._presets: dict[str, FakePreset] = {}
        self.only_compute_connected_to_output = True

    def newProperty(self, prop_id: str, prop_type: FakeSDType, category: FakePropertyCategory) -> FakeProperty:
        p = FakeProperty(prop_id, category, prop_type.getId())
        self._input_props[prop_id] = p
        self._input_prop_annotations[prop_id] = {}
        return p

    def deleteProperty(self, prop: FakeProperty) -> None:
        self._input_props.pop(prop.getId(), None)
        self._input_prop_values.pop(prop.getId(), None)
        self._input_prop_annotations.pop(prop.getId(), None)

    def getPropertyAnnotations(self, prop: FakeProperty) -> list[FakeProperty]:
        return [
            FakeProperty("label", FakePropertyCategory.Annotation, "string"),
            FakeProperty("group", FakePropertyCategory.Annotation, "string"),
            FakeProperty("min", FakePropertyCategory.Annotation, "float"),
            FakeProperty("max", FakePropertyCategory.Annotation, "float"),
            FakeProperty("step", FakePropertyCategory.Annotation, "float"),
            FakeProperty("clamp", FakePropertyCategory.Annotation, "bool"),
        ]

    def setPropertyAnnotationValueFromId(self, prop: FakeProperty, ann_id: str, val: FakeSDValue) -> None:
        self._input_prop_annotations.setdefault(prop.getId(), {})[ann_id] = val

    def setInputPropertyValueFromId(self, prop_id: str, val: FakeSDValue) -> None:
        self._input_prop_values[prop_id] = val

    def getPresets(self) -> list[FakePreset]:
        return list(self._presets.values())

    def getPreset(self, label: str) -> Optional[FakePreset]:
        return self._presets.get(label)

    def newPreset(self, label: str) -> FakePreset:
        pr = FakePreset(label)
        self._presets[label] = pr
        return pr

    def deletePreset(self, label: str) -> None:
        self._presets.pop(label, None)

    def getGraphType(self) -> str:
        return self._graph_type

    def setGraphType(self, graph_type: str) -> None:
        self._graph_type = graph_type

    def getSupportedGraphTypeCount(self) -> int:
        return 3

    def getSupportedGraphTypeAt(self, idx: int) -> str:
        return ["standard", "material", "filter"][idx]

    def getPropertyFromId(self, prop_id: str, category: FakePropertyCategory) -> Optional[FakeProperty]:
        if category == FakePropertyCategory.Annotation:
            return self._annotations.get(prop_id)
        if category == FakePropertyCategory.Input:
            return self._input_props.get(prop_id)
        return None

    def getPropertyValue(self, prop: FakeProperty) -> Optional[FakeSDValue]:
        if prop.getCategory() == FakePropertyCategory.Input:
            return self._input_prop_values.get(prop.getId(), prop.getDefaultValue())
        return self._ann_values.get(prop.getId(), prop.getDefaultValue())

    def getPropertyAnnotationValueFromId(self, prop, ann_id):
        return self._input_prop_annotations[prop.getId()].get(ann_id)

    def setAnnotationPropertyValueFromId(self, prop_id: str, val: FakeSDValue) -> None:
        self._ann_values[prop_id] = val

    def deleteGraphObject(self, obj: Any) -> None:
        if obj in self._objects:
            self._objects.remove(obj)

    def getIdentifier(self) -> str:
        return self._identifier

    def setIdentifier(self, identifier: str) -> None:
        self._identifier = identifier

    def getUID(self) -> str:
        return self._uid

    def getUrl(self) -> str:
        return f"pkg:///{self._identifier}?dependency={self._package.getUID()}"

    def getPackage(self) -> "FakePackage":
        return self._package

    def getDefaultParentSize(self) -> FakeInt2:
        return self._default_parent_size

    def setDefaultParentSize(self, sz: FakeInt2) -> None:
        self._default_parent_size = sz

    def getProperties(self, category: FakePropertyCategory) -> list[FakeProperty]:
        if category == FakePropertyCategory.Annotation:
            return list(self._annotations.values())
        if category == FakePropertyCategory.Input:
            return list(self._input_props.values())
        return []

    def newNode(self, def_id: str) -> FakeNode:
        self._next_node_seq += 1
        nid = str(self._next_node_seq)
        node = FakeNode(nid, def_id)
        self._nodes[nid] = node
        self._package._modified = True
        return node

    def deleteNode(self, node: FakeNode) -> None:
        nid = node.getIdentifier()
        if nid in self._nodes:
            for cat in (FakePropertyCategory.Input, FakePropertyCategory.Output):
                for prop in node.getProperties(cat):
                    node.deletePropertyConnections(prop)
            del self._nodes[nid]

    def getNodes(self) -> list[FakeNode]:
        return list(self._nodes.values())

    def getNodeFromId(self, node_id: str) -> Optional[FakeNode]:
        return self._nodes.get(str(node_id))

    def getGraphObjects(self) -> list[Any]:
        return list(self._objects)

    def compute(self) -> None:
        size = self._default_parent_size.x
        # Determine which nodes feed an output node
        feeding_output: set[str] = set()
        stack: list[FakeNode] = [
            n for n in self._nodes.values() if n.getDefinition().getId() == "sbs::compositing::output"
        ]
        while stack:
            cur = stack.pop()
            if cur.getIdentifier() in feeding_output:
                continue
            feeding_output.add(cur.getIdentifier())
            for prop in cur.getProperties(FakePropertyCategory.Input):
                for conn in cur.getPropertyConnections(prop):
                    src = conn.getOutputPropertyNode()
                    if src is not None and src.getIdentifier() not in feeding_output:
                        stack.append(src)

        for node in self._nodes.values():
            if not self.only_compute_connected_to_output or node.getIdentifier() in feeding_output:
                for out_prop in node.getProperties(FakePropertyCategory.Output):
                    node._output_textures[out_prop.getId()] = FakeTexture(size, size)
            else:
                for out_prop in node.getProperties(FakePropertyCategory.Output):
                    node._output_textures[out_prop.getId()] = None


class FakePackage:
    def __init__(self, uid: str = "p1", file_path: str = "") -> None:
        self._uid = uid
        self._file_path = file_path
        self._graphs: list[FakeCompGraph] = []
        self._modified = False

    def getUID(self) -> str:
        return self._uid

    def getFilePath(self) -> str:
        return self._file_path

    def isModified(self) -> bool:
        return self._modified

    def getChildrenResources(self, recursive: bool = True) -> list[FakeCompGraph]:
        return list(self._graphs)

    def findResourceFromUrl(self, url: str) -> Optional[FakeCompGraph]:
        for g in self._graphs:
            if g.getUrl().partition("?")[0] == url or g.getUrl() == url or g.getIdentifier() == url:
                return g
        return None


class FakePackageMgr:
    def __init__(self) -> None:
        self._packages: list[FakePackage] = []
        self._saved_copies: dict[str, FakePackage] = {}
        self._seq = 0

    def newUserPackage(self) -> FakePackage:
        self._seq += 1
        pkg = FakePackage(uid=f"pkg{self._seq}")
        self._packages.append(pkg)
        return pkg

    def getUserPackages(self) -> list[FakePackage]:
        return list(self._packages)

    def getPackages(self) -> list[FakePackage]:
        return list(self._packages)

    def savePackage(self, pkg: FakePackage) -> None:
        if not pkg._file_path:
            raise RuntimeError("Cannot save unsaved package without path")
        Path(pkg._file_path).write_text(json.dumps({"uid": pkg._uid}), encoding="utf-8")
        pkg._modified = False

    def savePackageAs(self, pkg: FakePackage, file_abs_path: str) -> None:
        Path(file_abs_path).write_text(json.dumps({"uid": pkg._uid}), encoding="utf-8")
        pkg._file_path = file_abs_path
        pkg._modified = False

    def saveCopyOfPackageAs(self, pkg: FakePackage, file_abs_path: str) -> None:
        Path(file_abs_path).write_text(json.dumps({"uid": pkg._uid, "copy": True}), encoding="utf-8")
        cloned = copy.deepcopy(pkg)
        cloned._uid = str(id(cloned))
        cloned._file_path = file_abs_path
        self._saved_copies[str(Path(file_abs_path).resolve())] = cloned

    def loadUserPackage(self, path: str, updatePackages: bool = True, reloadIfModified: bool = True) -> Optional[FakePackage]:
        key = str(Path(path).resolve())
        if key in self._saved_copies:
            cloned = self._saved_copies[key]
            self._packages.append(cloned)
            return cloned
        p = Path(path)
        if p.is_file():
            self._seq += 1
            pkg = FakePackage(uid=f"loaded_{self._seq}", file_path=str(p.resolve()))
            self._packages.append(pkg)
            return pkg
        return None

    def unloadUserPackage(self, pkg: FakePackage) -> None:
        if pkg in self._packages:
            self._packages.remove(pkg)


class FakeUIMgr:
    def __init__(self) -> None:
        self.active_graph: Optional[FakeCompGraph] = None
        self.selected_nodes: list[FakeNode] = []
        self.selected_objects: list[Any] = []
        self.opened_resources: list[Any] = []
        self.focused_nodes: list[Any] = []
        self.main_window: Optional[FakeMainWindow] = FakeMainWindow()

    def getMainWindow(self) -> Optional[FakeMainWindow]:
        return self.main_window

    def getCurrentGraph(self) -> Optional[FakeCompGraph]:
        return self.active_graph

    def getCurrentGraphSelectedNodes(self) -> list[FakeNode]:
        return list(self.selected_nodes)

    def getCurrentGraphSelectedObjects(self) -> list[Any]:
        return list(self.selected_objects)

    def openResourceInEditor(self, resource: Any) -> None:
        self.opened_resources.append(resource)
        if isinstance(resource, FakeCompGraph):
            self.active_graph = resource

    def getGraphViewIDCount(self) -> int:
        return 1 if self.active_graph is not None else 0

    def getGraphViewIDAt(self, idx: int) -> int:
        return 1001

    def getGraphFromGraphViewID(self, vid: int) -> Optional[FakeCompGraph]:
        return self.active_graph if vid == 1001 else None

    def focusGraphNode(self, vid: int, node: Any) -> None:
        self.focused_nodes.append((vid, node))

    def getGraphNodeBBox(self, vid: int, node: FakeNode) -> FakeFloat4:
        pos = node.getPosition()
        return FakeFloat4(pos.x, pos.y, 144.0, 160.0)


class FakeApp:
    def __init__(self, ui_mgr: FakeUIMgr) -> None:
        self._ui_mgr = ui_mgr

    def getUIMgr(self) -> FakeUIMgr:
        return self._ui_mgr


class FakeSDEnv(SDEnv):
    def __init__(
        self,
        allowed_roots: Optional[list[Path]] = None,
        resources_dir: Optional[Path] = None,
    ) -> None:
        super().__init__(sd_module=None, allowed_roots=allowed_roots)
        self.pkg_mgr = FakePackageMgr()
        self.ui_mgr = FakeUIMgr()
        self._app = FakeApp(self.ui_mgr)
        self._resources_dir = resources_dir
        self._graph_seq = 0

    def get_app(self) -> FakeApp:
        return self._app

    def get_default_resources_dir(self) -> Optional[Path]:
        return self._resources_dir

    def new_frame(self, graph: FakeCompGraph) -> FakeGraphObjectFrame:
        f = FakeGraphObjectFrame()
        graph._objects.append(f)
        return f

    def new_comment(self, graph: FakeCompGraph, parent_node: Any = None) -> FakeGraphObjectComment:
        c = FakeGraphObjectComment(parent_node=parent_node)
        graph._objects.append(c)
        return c

    def make_color_rgba(self, r: float, g: float, b: float, a: float) -> FakeColorRGBA:
        return FakeColorRGBA(r, g, b, a)

    def make_sd_type(self, type_name: str) -> FakeSDType:
        return FakeSDType(type_name)

    def make_string_value(self, text: str) -> FakeSDValue:
        return FakeSDValue(text)

    def make_embed_method(self, key: str) -> str:
        return key

    def new_sbsar_exporter(self, compression_mode: str) -> tuple[FakeSBSARExporter, str]:
        return FakeSBSARExporter(), compression_mode

    def new_thumbnail_generator(self) -> FakeThumbnailGenerator:
        return FakeThumbnailGenerator()

    def import_resource_from_file(self, pkg: FakePackage, file_path: str, kind: str, embed: Any) -> FakeImportedResource:
        stem = Path(file_path).stem
        res = FakeImportedResource(stem, f"pkg:///{stem}", file_path)
        pkg._graphs.append(res)  # type: ignore[arg-type]
        return res

    def get_package_mgr(self) -> FakePackageMgr:
        return self.pkg_mgr

    def get_ui_mgr(self) -> FakeUIMgr:
        return self.ui_mgr

    def get_designer_version(self) -> str:
        return "15.1.3-fake"

    def get_qt_binding(self) -> str:
        return "PySide6-fake"

    def probe_capabilities(self) -> dict[str, str]:
        return {
            "open_resource_in_editor": "supported",
            "focus_graph_node": "supported",
            "graph_node_bbox": "supported",
            "selection_query": "supported",
            "save_copy_of_package": "supported",
            "sbsar_export": "supported",
            "preset_management": "supported",
            "texture_pixel_buffer": "supported",
            "isolated_node_preview": "unverified",
            "viewport_capture": "unverified",
            "undo_redo_action": "unsupported",
        }

    def get_property_category(self) -> Any:
        return FakePropertyCategory

    def get_inheritance_enum(self) -> Any:
        return FakeInheritanceMethod

    def new_comp_graph(self, package: FakePackage) -> FakeCompGraph:
        self._graph_seq += 1
        g = FakeCompGraph(package, identifier=f"graph_{self._graph_seq}", uid=f"g{self._graph_seq}")
        package._graphs.append(g)
        self.ui_mgr.active_graph = g
        return g

    def is_comp_graph(self, resource: Any) -> bool:
        return isinstance(resource, FakeCompGraph)

    def make_float2(self, x: float, y: float) -> FakeFloat2:
        return FakeFloat2(float(x), float(y))

    def make_int2(self, x: int, y: int) -> FakeInt2:
        return FakeInt2(int(x), int(y))

    def make_sd_value(self, prop: FakeProperty, value: Any) -> FakeSDValue:
        tid = prop.getType().getId()
        if tid == "int" and (isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError("Expected int")
        if tid == "float" and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise ValueError("Expected float")
        if tid == "string" and not isinstance(value, str):
            raise ValueError("Expected string")
        return FakeSDValue(value)
