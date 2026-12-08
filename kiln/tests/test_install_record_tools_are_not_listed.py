"""Tools that are not part of this package are not listed by it.

Seven tool names work on an install's own records and are not carried by
this package.  A plain install registers none of them, as a tool of its own
or as a stand-in for a served one, so an assistant is never shown a tool
that cannot run here.

What every plan relies on stays: a locked safety profile refuses changes
(``tests/test_lockable_profiles.py``) and the fleet view groups printers by
site (``tests/test_fleet_view_by_site.py``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kiln import server

NAMES = (
    "export_audit_trail",
    "lock_safety_profile",
    "unlock_safety_profile",
    "encryption_status",
    "database_status",
    "list_fleet_sites",
    "update_printer_site",
)


class _Catcher:
    def __init__(self) -> None:
        self.names: set[str] = set()

    def tool(self, *_a: Any, **_k: Any):
        def keep(fn):
            self.names.add(fn.__name__)
            return fn

        return keep


def test_no_plugin_of_this_package_registers_them() -> None:
    from kiln.plugins.enterprise_tools import _EnterpriseToolsPlugin
    from kiln.plugins.fleet_tools import _FleetToolsPlugin

    catcher = _Catcher()
    _EnterpriseToolsPlugin().register(catcher)
    _FleetToolsPlugin().register(catcher)
    assert "printer_usage_summary" in catcher.names and "fleet_analytics" in catcher.names
    assert not catcher.names & set(NAMES)
    assert not [name for name in NAMES if hasattr(server, name)]


def test_no_stand_in_is_registered_for_them() -> None:
    catcher = _Catcher()
    server._register_pro_tool_stubs(catcher)
    assert catcher.names, "no served tool was registered; the check would prove nothing"
    assert not catcher.names & set(NAMES)


@pytest.mark.parametrize("name", NAMES)
def test_the_catalogue_marks_each_as_never_served(name: str) -> None:
    manifest = json.loads(
        (Path(server.__file__).parent / "pro_tool_manifest.json").read_text(encoding="utf-8")
    )
    entry = {tool["name"]: tool for tool in manifest["tools"]}[name]
    assert entry.get("served") is False, entry
