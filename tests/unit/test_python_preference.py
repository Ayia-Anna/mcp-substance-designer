from types import SimpleNamespace

from sd_mcp_bridge.handlers.python_exec import PermissionController
from sd_mcp_bridge.ui_panel import _bind_python_toggle


def test_only_request_preference_is_remembered():
    prefs = {}
    emitted = []
    seen = []
    toggle = SimpleNamespace(
        setChecked=seen.append, toggled=SimpleNamespace(connect=emitted.append)
    )
    settings = SimpleNamespace(value=prefs.get, setValue=prefs.__setitem__)
    perms = PermissionController()
    assert not perms.allow_execute_python
    _bind_python_toggle(toggle, perms, settings)
    assert seen == [True] and not prefs
    emitted[-1](False)
    assert not perms.allow_execute_python
    _bind_python_toggle(toggle, perms, settings)
    assert seen[-1] is False and not perms.allow_execute_python
    emitted[-1](True)
    assert prefs == {"allowPythonPrompts": True}
