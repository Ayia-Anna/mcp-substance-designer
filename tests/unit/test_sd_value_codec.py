"""Exercise the real conversion path without a running Designer process."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sd_mcp_bridge.protocol import BridgeRPCError, ErrorCode
from sd_mcp_bridge.sd_value_codec import SDValueCodec
from sd_mcp_bridge.sdk_errors import APIException


class SDTypeEnum:
    def __init__(self, name, members):
        self.getId = lambda: f"sbs::compositing::{name}"
        self.getEnumerators = Mock(return_value=members)


class SDValueInt:
    def __init__(self, value):
        self.get = lambda: value


class SDValueEnum:
    def __init__(self, value):
        self.get = lambda: value


def member(name, default):
    return SimpleNamespace(getId=lambda: name, getDefaultValue=lambda: default)


def property_for(name, members):
    enum = SDTypeEnum(name, members)
    return SimpleNamespace(getType=lambda: enum)


@pytest.fixture
def codec(monkeypatch):
    missing = APIException("ItemNotFound")
    missing.mErrorCode = "ItemNotFound"
    for key in ("sFromValue", "sFromValueId"):
        monkeypatch.setattr(SDValueEnum, key, Mock(side_effect=missing), raising=False)
    for module, cls in (
        (
            "sdapiobject",
            SimpleNamespace(SDApiError=SimpleNamespace(ItemNotFound="ItemNotFound")),
        ),
        ("sdvalueenum", SimpleNamespace(SDValueEnum=SDValueEnum)),
        ("sdvalueint", SimpleNamespace(SDValueInt=SDValueInt)),
    ):
        monkeypatch.setitem(sys.modules, f"sd.api.{module}", cls)
    return SDValueCodec(object())


@pytest.mark.parametrize(
    ("name", "number"),
    [("pattern", 8), ("size_mode", 1), ("blending_mode", 2), ("samples", 16)],
)
def test_unregistered_dropdown_uses_matching_property_member(codec, name, number):
    expected = SDValueInt(number)
    prop = property_for(
        name, [member("other", SDValueInt(0)), member("desired", expected)]
    )
    assert codec.json_to_sd_value(prop, number) is expected
    SDValueEnum.sFromValue.assert_called_once_with(prop.getType().getId(), number)
    assert codec.sd_value_to_json(codec.json_to_sd_value(prop, "desired")) == number


def test_empty_factory_result_uses_local_enum_value(codec):
    expected = SDValueEnum(0)
    prop = property_for("mode", [member("empty", None), member("zero", expected)])
    SDValueEnum.sFromValue.side_effect = None
    SDValueEnum.sFromValue.return_value = None
    assert codec.json_to_sd_value(prop, 0) is expected


@pytest.mark.parametrize("bad", [1, -1, True, 2.0, "2", "unknown"])
def test_unknown_dropdown_value_never_becomes_unchecked_integer(codec, bad):
    prop = property_for(
        "blending_mode",
        [
            member("add", SDValueInt(0)),
            member("max", SDValueInt(2)),
            member("untyped", SimpleNamespace(get=lambda: 1)),
        ],
    )
    with pytest.raises(BridgeRPCError) as error:
        codec.json_to_sd_value(prop, bad)
    assert error.value.code == ErrorCode.TYPE_CONVERSION_ERROR


def test_registered_enum_uses_sdk_constructor(codec):
    expected = SDValueEnum(2)
    prop = property_for("format", [])
    SDValueEnum.sFromValueId.side_effect = None
    SDValueEnum.sFromValueId.return_value = expected
    assert codec.json_to_sd_value(prop, "registered") is expected
    prop.getType().getEnumerators.assert_not_called()


def test_other_sdk_errors_do_not_trigger_local_fallback(codec):
    prop = property_for("mode", [member("zero", SDValueInt(0))])
    failure = APIException("DataIsReadOnly")
    failure.mErrorCode = "DataIsReadOnly"
    SDValueEnum.sFromValue.side_effect = failure
    with pytest.raises(BridgeRPCError) as error:
        codec.json_to_sd_value(prop, 0)
    assert error.value.__cause__ is failure
    prop.getType().getEnumerators.assert_not_called()
