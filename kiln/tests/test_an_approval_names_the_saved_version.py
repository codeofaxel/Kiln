"""An approval names a saved part by its design's name and version.

When Kiln's own records hold exactly the bytes being approved as a saved
version (the model that version keeps, a copy Kiln only moved onto the bed,
or a print file this computer sliced from that model), every door a person
reads names the part that way: ``Start printing KILN tag v3 on Bambu Lab
A1?``.  Nothing a caller passes on the start (a design, a version, a name)
is read for it, and bytes no record holds keep the label Kiln reads from
the file.  The versions here are saved through the public version tool, as
an install without kiln-pro saves them.
"""

from __future__ import annotations

import asyncio
import contextvars
import pathlib
import sys

import pytest

from kiln import print_consent, screen_code, server
from kiln.print_consent import describe_print_request, display_name
from tests.test_plate_placement_doors import _cube

DESIGN = "KILN tag"
PRINTER = "Bambu Lab A1"
LABEL = "a part Kiln made today, 20 × 20 × 20 mm"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """This computer's records, empty, on a plain install, signed out."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".kiln").mkdir(parents=True)
    monkeypatch.delenv("KILN_DESIGNS_DIR", raising=False)
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    for name in [n for n in sys.modules if n == "kiln_pro" or n.startswith("kiln_pro.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    # The save's word about the account is not what is tested here.
    monkeypatch.setattr("kiln.history_courier._after_change", lambda *a, **k: {})
    screen_code._reset_for_tests()
    yield tmp_path
    screen_code._reset_for_tests()


def _save(stl: str, design_id: str = DESIGN) -> dict:
    """A version saved through the public version tool."""
    from kiln.plugins import version_tools

    tools = {}

    class _MCP:
        def tool(self, *_a, **_k):
            def deco(fn):
                tools[fn.__name__] = fn
                return fn
            return deco

    version_tools.plugin.register(_MCP())
    out = tools["save_design_version"](design_id=design_id, scad_source="cube(20);", stl_path=stl)
    assert out.get("ok"), out
    return out["version"]


def _saved_tag(tmp_path, *, name: str = "openscad-daa4aaa3ed0b") -> str:
    """Three versions of KILN tag; the path holds version 3's model."""
    for size in (18.0, 19.0):
        _save(_cube(tmp_path / f"{name}-{int(size)}.stl", size=size))
    v3 = _cube(tmp_path / f"{name}.stl", size=20.0)
    _save(v3)
    return v3


def _sliced(model: str, gcode_path) -> str:
    """What this computer's slicer leaves: the print file, and its record."""
    from kiln.print_lineage import record_slice

    gcode_path.write_text("; sliced by the bench\nG28\nG1 X10 Y10 E1\n")
    record_slice(model, str(gcode_path))
    return str(gcode_path)


def _first_line(tool: str, arguments: dict, monkeypatch) -> str:
    """The first line of the question the real gate puts to a host that
    draws a dialog, the person saying no."""
    asked: list[str] = []

    async def _person(ctx, message, **_kw):
        asked.append(message)
        return print_consent.DialogAnswer("decline")

    async def _no_account(*_a, **_k):
        return None

    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
    monkeypatch.setattr(server, "ask_user_to_confirm", _person)
    monkeypatch.setattr(server, "_consent_from_account", _no_account)
    monkeypatch.setattr(server, "_printer_label_for_a_person", lambda aimed: PRINTER)
    with pytest.raises(RuntimeError, match="declined"):
        asyncio.run(server._obtain_print_consent(tool, {**arguments, "printer_name": "workshop"}, object()))
    return asked[-1].splitlines()[0]


# ---------------------------------------------------------------------------
# The name
# ---------------------------------------------------------------------------


def test_a_saved_version_is_named_by_its_design_and_number(tmp_path):
    v3 = _saved_tag(tmp_path)
    assert display_name(v3) == "KILN tag v3"
    first = describe_print_request("slice_and_print", file_name=v3, printer_name=PRINTER).splitlines()[0]
    assert first == "Start printing KILN tag v3 on Bambu Lab A1?"


def test_an_earlier_version_is_named_by_its_own_number(tmp_path):
    _saved_tag(tmp_path)
    assert display_name(str(tmp_path / "openscad-daa4aaa3ed0b-18.stl")) == "KILN tag v1"


def test_a_file_with_a_name_of_its_own_is_called_by_the_version_it_is(tmp_path):
    v3 = _saved_tag(tmp_path, name="tag")
    assert display_name(v3) == "KILN tag v3"


def test_a_file_no_record_holds_keeps_the_label_kiln_reads_from_it(tmp_path):
    _saved_tag(tmp_path)
    unsaved = _cube(tmp_path / "openscad-0123456789ab.stl", size=20.5)
    assert display_name(unsaved) == "a part Kiln made today, 20.5 × 20.5 × 20.5 mm"
    assert display_name(_cube(tmp_path / "bracket.stl", size=21.0)) == "bracket"


def test_the_same_bytes_in_two_versions_name_the_design_alone(tmp_path):
    """A version saved again with an earlier version's model: the bytes are
    both, so no one number is claimed."""
    for size in (20.0, 21.0, 20.0):
        _save(_cube(tmp_path / f"openscad-daa4aaa3ed0b-{size}.stl", size=size))
    same = str(tmp_path / "openscad-daa4aaa3ed0b-20.0.stl")
    assert display_name(same) == "KILN tag"
    first = describe_print_request("slice_and_print", file_name=same, printer_name=PRINTER).splitlines()[0]
    assert first == "Start printing KILN tag on Bambu Lab A1?"


def test_the_same_bytes_in_two_designs_name_neither(tmp_path):
    _save(_cube(tmp_path / "openscad-daa4aaa3ed0b.stl"), design_id="KILN tag")
    _save(_cube(tmp_path / "openscad-daa4aaa3ed0b.stl"), design_id="desk tag")
    assert display_name(str(tmp_path / "openscad-daa4aaa3ed0b.stl")) == LABEL


def test_a_design_renamed_later_is_called_by_its_name_now(tmp_path):
    """The name a design goes by is the one its newest version holds, the
    name its library and its page on kiln3d.com show; the number stays the
    version's own.  Here the account's rename arrives with a pull."""
    from kiln.history_vault import HistoryVault

    v3 = _saved_tag(tmp_path)
    vault = HistoryVault()
    try:
        branch = vault.branch_named(DESIGN, "main")
        head = branch["head_version_id"]
        newest = "f" * 32
        vault.apply_remote({
            "design_id": DESIGN,
            "branches": [{**branch, "head_version_id": newest}],
            "versions": [{"version_id": newest, "parent_version_id": head, "created_at": 4.1e9, "version_number": 4}],
            "memberships": [{"branch_id": branch["branch_id"], "version_id": newest, "position": 3}],
            "provenance_sidecars": [{"version_id": newest, "recipe_dict": {"name": "Desk tag", "version": 4}}],
        })
    finally:
        vault.close()
    assert display_name(v3) == "Desk tag v3"


def test_a_piece_of_a_split_keeps_its_own_name_and_never_renames_the_design(tmp_path):
    """The newest version is one piece of a split of the design: the design
    is still called by its own name, and the piece by the piece's."""
    from kiln.bridge_client import _sha256_of
    from kiln.history_vault import HistoryVault

    v3 = _saved_tag(tmp_path)
    piece = _cube(tmp_path / "openscad-daa4aaa3ed0b-left.stl", size=10.0)
    vault = HistoryVault()
    try:
        branch = vault.branch_named(DESIGN, "main")
        newest = "e" * 32
        kept = vault.keep_mesh(pathlib.Path(piece).read_bytes(), {"stl_path": piece})
        vault.apply_remote(
            {
                "design_id": DESIGN,
                "branches": [{**branch, "head_version_id": newest}],
                "versions": [{
                    "version_id": newest, "parent_version_id": branch["head_version_id"],
                    "created_at": 4.1e9, "version_number": 4,
                }],
                "memberships": [{"branch_id": branch["branch_id"], "version_id": newest, "position": 3}],
                "provenance_sidecars": [{"version_id": newest, "recipe_dict": {
                    "name": "left half", "version": 4, "stl_path": piece, "mesh_sha256": kept,
                    "provenance": {"piece_of": {"version_id": branch["head_version_id"]}},
                }}],
            },
            kept_models={newest: kept},
        )
    finally:
        vault.close()
    assert kept == _sha256_of(piece)
    assert display_name(v3) == "KILN tag v3"
    assert display_name(piece) == "left half v4"


@pytest.mark.parametrize(("name", "number", "shown"), [
    ("KILN tag", 3, "KILN tag v3"),
    ("KILN tag", None, "KILN tag"),
    ("KILN tag", 0, "KILN tag"),
    ("KILN tag", True, "KILN tag"),
    ("  KILN\n\ttag  ", 2, "KILN tag v2"),
    ("KILN‮tag", 2, "KILNtag v2"),
    ("openscad-daa4aaa3ed0b", 3, ""),
    ("", 3, ""),
    (None, 3, ""),
    ("a bracket for the long shelf in the garage that holds the paint cans", 12,
     "a bracket for the long shelf in the garage that holds the… v12"),
])
def test_the_words_for_a_saved_version(name, number, shown):
    from kiln.print_consent import saved_version_words

    assert saved_version_words(name, number) == shown


def test_on_kilns_shared_servers_no_computers_records_are_read(tmp_path, monkeypatch):
    v3 = _saved_tag(tmp_path)
    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
    assert display_name(v3) == LABEL


# ---------------------------------------------------------------------------
# A sliced file, and a copy Kiln moved onto the bed
# ---------------------------------------------------------------------------


def test_a_print_file_sliced_here_from_a_saved_version_is_named_by_it(tmp_path):
    v3 = _saved_tag(tmp_path)
    gcode = _sliced(v3, tmp_path / "openscad-daa4aaa3ed0b.gcode")
    assert display_name(gcode) == "KILN tag v3"
    # The record keeps the model's bytes as they were sliced: the model's
    # file changing afterwards does not change what the print file is.
    _cube(tmp_path / "openscad-daa4aaa3ed0b.stl", size=33.0)
    assert display_name(gcode) == "KILN tag v3"


def test_a_print_file_is_named_by_its_bytes_never_its_stamp_or_its_name(tmp_path):
    v3 = _saved_tag(tmp_path, name="tag")
    gcode = _sliced(v3, tmp_path / "tag.gcode")
    # Another print file under the same name, carrying the same stamp line.
    other = tmp_path / "elsewhere"
    other.mkdir()
    copied = other / "tag.gcode"
    copied.write_text(pathlib.Path(gcode).read_text() + "G1 X20 Y20 E2\n")
    assert display_name(str(copied)) == "tag"


def test_a_copy_moved_onto_the_bed_is_named_as_the_part(tmp_path):
    from kiln.print_signoff import COPY_MOVED, note_copy

    v3 = _saved_tag(tmp_path)
    moved = _cube(tmp_path / "openscad-daa4aaa3ed0b_bedcentered.stl", off=(100.0, 100.0, 0.0))
    note_copy(v3, moved, how=COPY_MOVED)
    assert display_name(moved) == "KILN tag v3"


def test_the_print_file_of_a_moved_copy_keeps_the_name_after_the_call(tmp_path):
    """The copy is moved and sliced in one call; the print file is approved
    in a later one, when that call's copies are gone."""
    from kiln.print_signoff import COPY_MOVED, note_copy

    v3 = _saved_tag(tmp_path)
    moved = _cube(tmp_path / "openscad-daa4aaa3ed0b_bedcentered.stl", off=(100.0, 100.0, 0.0))
    gcode = tmp_path / "openscad-daa4aaa3ed0b_bedcentered.gcode"

    def _the_call() -> None:
        note_copy(v3, moved, how=COPY_MOVED)
        _sliced(moved, gcode)

    contextvars.copy_context().run(_the_call)
    assert display_name(str(gcode)) == "KILN tag v3"


def test_a_print_file_kiln_finished_for_the_printers_screen_keeps_the_name(tmp_path, monkeypatch):
    """Comment lines Kiln added for the printer's own screen leave the print
    what it was."""
    from kiln import monitor_twin
    from kiln.bridge_client import _sha256_of

    monkeypatch.setattr(monitor_twin, "_FINISHED_FILE", tmp_path / "finished.json")
    v3 = _saved_tag(tmp_path)
    gcode = _sliced(v3, tmp_path / "openscad-daa4aaa3ed0b.gcode")
    finished = tmp_path / "finished" / "openscad-daa4aaa3ed0b.gcode"
    finished.parent.mkdir()
    finished.write_text(pathlib.Path(gcode).read_text() + "; thumbnail begin\n; thumbnail end\n")
    monitor_twin.note_finished(_sha256_of(gcode), _sha256_of(str(finished)))
    assert display_name(str(finished)) == "KILN tag v3"


from tests.test_the_user_is_actually_asked import TestARetryBesideTheFailedPart as _Bench  # noqa: E402


class TestAPrintOfASavedVersionMovedOntoTheBed:
    """Through the real tool wrapper, the real gate and the real start step
    (the slicer and the printer are stood in): an off-bed saved version is
    asked about by its version, printed as a copy moved onto the bed, and
    that copy's print file is asked about by the same version in a later
    call."""

    _bench = _Bench._bench
    _token = staticmethod(_Bench._token)

    @pytest.fixture(autouse=True)
    def _a_person_at_a_dialog(self, _bench, monkeypatch):
        self.asked_now: list[str] = []

        async def _person(ctx, message, **_kw):
            self.asked_now.append(message)
            return print_consent.DialogAnswer("accept", "", choice=print_consent.CHOICE_THIS_PRINT)

        async def _no_account(*_a, **_k):
            return None

        monkeypatch.setattr(server, "_terms_gate_blocks", lambda *_a, **_k: False)
        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr(server, "ask_user_to_confirm", _person)
        monkeypatch.setattr(server, "_consent_from_account", _no_account)
        monkeypatch.setattr(server, "_offer_account_ask", _no_account, raising=False)
        monkeypatch.setattr(server, "_printer_label_for_a_person", lambda aimed: PRINTER)
        monkeypatch.setattr(server, "preflight_check", lambda *a, **k: {"ready": True, "summary": "ready"})

    def _slicer(self, monkeypatch, tmp_path) -> None:
        """The slicer stood in, ending the way every slice ends: the real
        tail that notes the slice and keeps its record."""
        import os

        from kiln.slicer import SliceResult, _record_slice
        from tests.test_quiet_start import _body

        self.sliced: list[str] = []

        def _slice(path, **kw):
            self.sliced.append(path)
            gcode = tmp_path / (os.path.splitext(os.path.basename(path))[0] + ".gcode")
            gcode.write_text(_body())
            _record_slice(None, path, str(gcode))
            return SliceResult(success=True, output_path=str(gcode), slicer="bench", message="sliced")

        monkeypatch.setattr("kiln.slicer.slice_file", _slice)
        monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *a, **k: None)
        monkeypatch.setattr(server, "_map_printer_hint_to_profile_id", lambda *a, **k: None)
        monkeypatch.setattr(server, "_PRINTER_MODEL", None)

    def test_the_part_and_its_moved_copy_are_asked_about_by_the_version(self, monkeypatch, tmp_path):
        import os

        self._slicer(monkeypatch, tmp_path)
        for size in (18.0, 19.0):
            _save(_cube(tmp_path / f"tag-{int(size)}.stl", size=size))
        # Centered on the origin, as a CAD export leaves it: half of it hangs
        # off the corner of the bed.
        model = _cube(tmp_path / "tag.stl", off=(-10.0, -10.0, 0.0))
        _save(model)
        args = {
            "input_path": model, "printer_name": "workshop", "printer_id": "bambu_a1",
            "skip_validation": True, "preview_token": self._token(model),
        }
        out = asyncio.run(server.mcp._tool_manager.call_tool("slice_and_print", args, context=object()))

        assert out.get("success") is True, out
        assert self.asked_now[0].splitlines()[0] == "Start printing KILN tag v3 on Bambu Lab A1?"
        assert [os.path.basename(p) for p in self.sliced] == ["tag_bedcentered.stl"]
        assert self.printer.started == ["tag_bedcentered.gcode.3mf"]

        # Later, the print file on the printer is started on its own.
        server._remember_upload("tag_bedcentered.gcode.3mf", self.printer.uploaded[-1])
        assert _first_line("start_print", {"file_name": "tag_bedcentered.gcode.3mf"}, monkeypatch) == (
            "Start printing KILN tag v3 on Bambu Lab A1?"
        )


# ---------------------------------------------------------------------------
# Every door a person reads
# ---------------------------------------------------------------------------


#: Every tool the gate asks about one file for, and the argument naming it.
FILE_DOORS = sorted((tool, arg) for tool, arg in server._CONSENT_FILE_ARG.items() if tool not in server._RUN_TOOLS)


@pytest.mark.parametrize(("tool", "arg"), FILE_DOORS)
def test_every_print_door_asks_about_the_saved_version(tool, arg, tmp_path, monkeypatch):
    v3 = _saved_tag(tmp_path)
    assert _first_line(tool, {arg: v3}, monkeypatch) == "Start printing KILN tag v3 on Bambu Lab A1?"


def test_a_print_file_on_the_printer_is_asked_about_as_its_version(tmp_path, monkeypatch):
    v3 = _saved_tag(tmp_path)
    gcode = _sliced(v3, tmp_path / "openscad-daa4aaa3ed0b.gcode")
    assert _first_line("start_print", {"file_name": gcode}, monkeypatch) == (
        "Start printing KILN tag v3 on Bambu Lab A1?"
    )


@pytest.mark.parametrize("said", [
    {"design_id": "harmless keychain", "version_id": "0" * 32, "branch_id": "main"},
    {"name": "harmless keychain", "title": "harmless keychain", "idea": "harmless keychain", "version": 9},
])
def test_what_a_caller_names_on_the_start_is_never_the_name(said, tmp_path, monkeypatch):
    v3 = _saved_tag(tmp_path)
    assert _first_line("slice_and_print", {"input_path": v3, **said}, monkeypatch) == (
        "Start printing KILN tag v3 on Bambu Lab A1?"
    )


def test_a_caller_naming_a_real_version_for_other_bytes_is_not_believed(tmp_path, monkeypatch):
    from kiln.history_vault import HistoryVault

    _saved_tag(tmp_path)
    vault = HistoryVault()
    try:
        branch = vault.branch_named(DESIGN, "main")
    finally:
        vault.close()
    # The same size as version 3, other bytes.
    unsaved = _cube(tmp_path / "openscad-0123456789ab.stl", size=20.0, off=(5.0, 0.0, 0.0))
    named = {"design_id": DESIGN, "version_id": branch["head_version_id"], "branch_id": branch["branch_id"]}
    assert _first_line("slice_and_print", {"input_path": unsaved, **named}, monkeypatch) == (
        f"Start printing {LABEL} on Bambu Lab A1?"
    )


def test_the_code_banner_names_the_saved_version(tmp_path, monkeypatch):
    shown: list = []
    monkeypatch.setenv("KILN_SCREEN_CODE", "1")
    monkeypatch.setattr(screen_code, "_show_hook", lambda issued: shown.append(issued) or True)
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: False)
    monkeypatch.setattr(server, "_printer_label_for_a_person", lambda aimed: PRINTER)

    async def _no_account(*_a, **_k):
        return None

    monkeypatch.setattr(server, "_consent_from_account", _no_account)
    v3 = _saved_tag(tmp_path)
    asyncio.run(server._obtain_print_consent("slice_and_print", {"input_path": v3, "printer_name": "workshop"}, object()))
    _title, subtitle, _message = screen_code.banner_text(shown[-1])
    assert subtitle == "KILN tag v3 on Bambu Lab A1"


def test_the_code_banner_names_the_bytes_it_was_shown_for(tmp_path, monkeypatch):
    """A banner shown for a print file only on the printer names it by the
    bytes the approval is bound to."""
    from kiln.bridge_client import _sha256_of

    shown: list = []
    monkeypatch.setenv("KILN_SCREEN_CODE", "1")
    monkeypatch.setattr(screen_code, "_show_hook", lambda issued: shown.append(issued) or True)
    v3 = _saved_tag(tmp_path)
    gcode = _sliced(v3, tmp_path / "openscad-daa4aaa3ed0b.gcode")
    out = screen_code.issue(
        tool="start_print", file_name="openscad-daa4aaa3ed0b.gcode", file_sha256=_sha256_of(gcode),
        printer_name="bambu_a1", printer_label=PRINTER,
    )
    assert out["outcome"] == screen_code.SHOWN
    assert screen_code.banner_text(shown[-1])[1] == "KILN tag v3 on Bambu Lab A1"


def test_the_account_card_and_its_alert_name_the_saved_version(tmp_path, monkeypatch):
    from kiln import bridge_client
    from kiln.bridge_client import _sha256_of

    sent: dict = {}

    def _call(method, path, bearer, json=None, **_kw):
        sent.update(json or {})
        return 200, {"pending": {"id": "p1"}}

    monkeypatch.setattr(bridge_client, "_account_call", _call)
    monkeypatch.setattr(bridge_client, "account_bearer", lambda: "bearer")
    monkeypatch.setattr(bridge_client, "live_ask", lambda *a, **k: None)
    monkeypatch.setattr("kiln.device.get_device_fingerprint", lambda: "machine-1")
    v3 = _saved_tag(tmp_path)
    gcode = _sliced(v3, tmp_path / "openscad-daa4aaa3ed0b.gcode")
    bridge_client.ask_the_account(
        file_sha256=_sha256_of(gcode), file_name="openscad-daa4aaa3ed0b.gcode", printer_name="bambu_a1",
        picture_path=None, shown_door="stage",
    )
    assert sent.get("display_name") == "KILN tag v3"
    assert sent.get("file_name") == "openscad-daa4aaa3ed0b.gcode", "the record keeps the file; the card shows the version"


def test_the_sentence_the_agent_relays_names_the_saved_version(tmp_path):
    v3 = _saved_tag(tmp_path)
    message = server._no_yes_message("slice_and_print", v3, "bambu_a1")
    assert "Tell them KILN tag v3 is ready for bambu_a1" in message
    assert "never by its file name" in message


def test_the_terminal_asks_about_the_saved_version(tmp_path, monkeypatch):
    from kiln.cli import print_gate

    asked: list[str] = []
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    monkeypatch.setattr(print_gate, "render_for_terminal", lambda path: ([], None))
    monkeypatch.setattr(print_gate, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(print_gate.click, "confirm", lambda question, default=False: asked.append(question) or False)
    v3 = _saved_tag(tmp_path)
    with pytest.raises(SystemExit):
        print_gate.confirm_print_at_terminal(tool="kiln print", file_path=v3, printer_name=PRINTER)
    assert asked == ["Start printing KILN tag v3 on Bambu Lab A1?"]
