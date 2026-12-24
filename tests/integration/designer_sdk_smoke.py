"""Run with Designer's bundled Python outside the GUI. No project is opened."""

import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def main():
    root = Path(sys.argv[1]).resolve()
    if sys.platform == "win32":
        _dlls = os.add_dll_directory(str(root))  # Retain the DLL search path until exit.
    sys.path[:0] = [
        str(root / "resources/python"),
        str(Path(__file__).resolve().parents[2] / "packages/sd-mcp-plugin/sd_mcp_bridge"),
    ]

    from PySide6.QtCore import QCoreApplication, QTimer
    from sd.api.apiexception import APIException
    from sd.api.sbs.sdsbsarexporter import SDSBSARExporter
    from sd.api.sbs.sdsbscompgraph import SDSBSCompGraph
    from sd.api.sbs.sdsbsgraphthumbnailgenerator import SDSBSGraphThumbnailGenerator
    from sd.api.sdresource import EmbedMethod
    from sd.api.sdresourcebitmap import SDResourceBitmap
    from sd.api.sdresourcesvg import SDResourceSVG
    from sd_mcp_bridge.handlers.phase3 import FUNCTION_TYPE_MAP, _make_embed_method
    from sd.api.sdgraphobjectcomment import SDGraphObjectComment
    from sd.api.sdgraphobjectframe import SDGraphObjectFrame
    from sd.api.sdtexture import SBSPixelFormat, SDTexture
    from sd.api.sdtypearray import SDTypeArray
    from sd.api.sduimgr import SDUIMgr
    from sd.api.sdvaluearray import SDValueArray
    from sd.api.sdvalueenum import SDValueEnum
    from sd.api.sdvaluestruct import SDValueStruct
    from sd_mcp_bridge.main_dispatcher import MainThreadDispatcher
    from sd_mcp_bridge.sd_env import SDEnv
    from sd_mcp_bridge.sd_value_codec import SDValueCodec
    from sd_mcp_bridge.texture_io import PIXEL_FORMAT_MAP

    # Exercise actual imports and generated base types without a live application context.
    codec = SDValueCodec(SDEnv())
    assert codec._base_to_json(codec.env.make_float2(1.5, 2)) == [1.5, 2]
    assert hasattr(SDValueArray, "getItem") and hasattr(SDValueEnum, "sFromValue")
    assert PIXEL_FORMAT_MAP.keys() <= SBSPixelFormat.__members__.keys()
    from importlib import import_module
    for _, _, factory in FUNCTION_TYPE_MAP.values():
        assert callable(getattr(import_module("sd.api." + factory.lower()), factory).sNew)
    assert _make_embed_method(codec.env, "binary_embedded") == EmbedMethod.BinaryEmbedded
    for method in (
        SDSBSARExporter.exportPackageToSBSAR,
        SDSBSCompGraph.newPreset,
        SDSBSGraphThumbnailGenerator.generateThumbnail,
        SDResourceBitmap.sNewFromFile,
        SDResourceSVG.sNewFromFile,
        SDTexture.save,
        SDTexture.getRowPitch,
        SDTexture.getPixelBufferAddress,
        SDGraphObjectComment.sNewAsChild,
        SDGraphObjectFrame.setColor,
        SDUIMgr.getGraphNodeBBox,
        SDTypeArray.getItemType,
        SDValueStruct.setPropertyValueFromId,
        SDValueEnum.sFromValueId,
    ):
        assert callable(method)
    app = QCoreApplication([])
    owner = threading.get_ident()

    def fail(_):
        raise APIException("ItemNotFound")

    dispatcher = MainThreadDispatcher(
        {"probe": lambda _: {"thread": threading.get_ident()}, "fail": fail},
        use_qt=True,
    )

    def exercise():
        try:
            dispatcher.invoke_sync("fail", {}, timeout_sec=3)
        except RuntimeError as error:
            assert "ItemNotFound" in str(error)
        else:
            raise AssertionError("Expected SDK error to reach the caller")
        return dispatcher.invoke_sync("probe", {}, timeout_sec=3)

    try:
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(exercise)
            timer = QTimer()
            timer.timeout.connect(lambda: app.quit() if result.done() else None)
            timer.start(10)
            QTimer.singleShot(5000, app.quit)
            app.exec()
            assert result.result(timeout=1)["thread"] == owner
    finally:
        dispatcher.shutdown()
    print("Designer SDK imports and queued Qt main-thread dispatch passed")


if __name__ == "__main__":
    main()
