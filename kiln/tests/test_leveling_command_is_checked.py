"""The owner's saved leveling command is held to what any sent command is.

It is saved once and sent later with nobody reading it, so a command that
starts a print, or does anything else Kiln refuses to send, is refused when
it is saved and again when it would be sent.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from kiln import print_doors
from kiln.bed_leveling import BedLevelManager, LevelingPolicy, leveling_command_refusal
from kiln.printers.base import PrinterState, PrinterStatus

REFUSED = [
    "M24",
    "m24",
    "G29 M24",
    "M23 part.gcode",
    "M32 part.gcode",
    'M98 P"0:/gcodes/part.gcode"',
    "SDCARD_PRINT_FILE FILENAME=part.gcode",
    "#M24",
    "M500",
    "M112",
    "M104 S999",
    "G29\nM24",
    "hello world!",
    "RESUME",
    "SAVE_CONFIG",
    "FIRMWARE_RESTART",
    "PRINT_START",
    "MY_OWN_MACRO",
    "G1 Z-5",
    "M190 S60",
    "BED_MESH_CALIBRATE PROFILE=a;M24",
    "BED_MESH_CALIBRATE M24",
    "",
    "   ",
    None,
]
TAKEN = [
    "G29",
    "G29 P1 T",
    "G28",
    "BED_MESH_CALIBRATE",
    "BED_MESH_CALIBRATE PROFILE=default METHOD=automatic",
    "Z_TILT_ADJUST",
    "QUAD_GANTRY_LEVEL",
    "G80",
    "M420 S1",
]


@pytest.fixture
def manager(tmp_path):
    from kiln.persistence import KilnDB

    return BedLevelManager(db=KilnDB(db_path=str(tmp_path / "level.db")), event_bus=MagicMock())


def _adapter():
    """A printer that reports it is connected and free."""
    adapter = MagicMock()
    adapter.get_bed_mesh.return_value = None
    adapter.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.IDLE)
    return adapter


@pytest.mark.parametrize("command", REFUSED)
def test_a_command_that_is_not_leveling_is_refused(command):
    assert leveling_command_refusal(command) is not None


@pytest.mark.parametrize("command", TAKEN)
def test_a_leveling_command_is_taken(command):
    assert leveling_command_refusal(command) is None


@pytest.mark.parametrize("command", [c for c in REFUSED if isinstance(c, str)])
def test_a_refused_command_is_never_saved(command, manager):
    from kiln.server import set_leveling_policy

    with patch("kiln.server._get_bed_level_mgr", return_value=manager), \
         patch("kiln.server._check_auth", return_value=None):
        result = set_leveling_policy(gcode_command=command)

    assert result["success"] is False
    assert manager.get_policy("default").gcode_command == "G29"


@pytest.mark.parametrize("command", [c for c in REFUSED if isinstance(c, str)])
def test_a_refused_command_saved_earlier_is_never_sent(command, manager):
    """One saved before the check existed is still read when leveling runs."""
    adapter = _adapter()
    manager._prints_since["p1"] = 4
    manager.set_policy("p1", LevelingPolicy(gcode_command=command))

    result = manager.trigger_level("p1", adapter)

    adapter.send_gcode.assert_not_called()
    assert result["success"] is False
    assert "Nothing was sent" in result["message"]
    assert manager._prints_since["p1"] == 4
    assert manager._db.last_leveling("p1") is None


@pytest.mark.parametrize("command", TAKEN)
def test_a_leveling_command_is_saved_and_sent_as_written(command, manager):
    from kiln.server import set_leveling_policy

    adapter = _adapter()
    with patch("kiln.server._get_bed_level_mgr", return_value=manager), \
         patch("kiln.server._check_auth", return_value=None):
        assert set_leveling_policy(gcode_command=command)["success"] is True

    manager.trigger_level("default", adapter)

    adapter.send_gcode.assert_called_once_with([command])


def test_the_leveling_send_is_checked_not_excused():
    """The print-start walk sees every leveling send as checked, with no exemption."""
    modules = {"bed_leveling.py", "level_bed.py"}
    doors = [d for d in print_doors.enumerate_print_doors() if d.module in modules]
    assert doors, "the walk no longer sees the leveling send"
    assert all(d.gated_by == "leveling_command_refusal" for d in doors)
    assert not any(module in modules for module, _fn in print_doors.EXEMPT)


def test_the_printers_own_rules_are_applied(manager):
    """Each door reads the command against the model it is for."""
    from kiln import gcode
    from kiln.server import set_leveling_policy, trigger_bed_level

    seen: list[str | None] = []
    real = gcode.validate_commands

    def spy(commands, printer_id=None, *args, **kwargs):
        seen.append(printer_id)
        return real(commands, printer_id, *args, **kwargs)

    with patch("kiln.gcode.validate_commands", side_effect=spy), \
         patch("kiln.server._resolve_printer_model_live", return_value="ender3"), \
         patch("kiln.server._get_bed_level_mgr", return_value=manager), \
         patch("kiln.server._get_adapter", return_value=_adapter()), \
         patch("kiln.server._check_auth", return_value=None):
        set_leveling_policy(gcode_command="G29")
        trigger_bed_level()

    assert seen and set(seen) == {"ender3"}
