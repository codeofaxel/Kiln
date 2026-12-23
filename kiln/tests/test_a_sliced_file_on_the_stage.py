"""A sliced file that carries no model can be shown, and so approved.

A print file sliced on another computer has no model inside it and no mesh
on record here.  The stage draws such a file from its own printed lines,
layer by layer, and the panel's fetch of those lines is the evidence the
print gate reads, the same as for a model.

Pinned here:

* the stage door opens on the file and the panel is handed its lines;
* the file is signed off when the panel says it drew it, never when its
  lines were only handed over: a panel can be handed lines and end on a
  card that draws nothing;
* a file that lays down no plastic, or is not G-code at all, is refused
  before any door opens;
* a computer whose stage cannot draw a sliced file and say so is never
  told the file was shown: the door refuses in words.
"""

from __future__ import annotations

import base64
import gzip

import pytest

from kiln import local_stage, preview_evidence, stage_cache
from tests.test_an_existing_file_on_the_stage import (  # noqa: F401 — the fixture isolates every test here
    _LAYERS,
    _UI,
    _block,
    _Caps,
    _door,
    _Host,
    _isolated,
    _panel_fetches,
    _placeholder_archive,
    _served,
    _through_the_hook,
)


def _stage_that_draws_sliced_files() -> None:
    """The cached stage document says it can draw a sliced file's lines."""
    path = stage_cache.cache_dir() / "mesh_viewer.html"
    path.write_text(
        path.read_text(encoding="utf-8")
        + f"\n<!-- {preview_evidence.TOOLPATH_PAYLOAD_KIND} {preview_evidence._STAGE_SAYS_DRAWN} -->",
        encoding="utf-8",
    )
    stage_cache._reset_for_tests()


def _panel_says_drawn(sc: dict, layers: int) -> dict:
    """The panel, once the print is on screen, says how many layers it drew."""
    from kiln.mcp_compat import FastMCP

    verb = FastMCP("panel")
    local_stage._register_payload_verb(verb)
    return verb._tool_manager._tools["kiln_viewer_payload"].fn(sc["artifact"]["artifact_token"], drawn_layers=layers)


def _shown(file_path: str) -> tuple[dict, dict]:
    """The door's own answer, and what a host with a panel receives."""
    mcp = _served()
    _stage_that_draws_sliced_files()
    body = _door(mcp).fn(file_path=file_path)
    return body, _through_the_hook(mcp, _Host(_Caps(extensions={_UI: {}})), body)


@pytest.fixture()
def found(tmp_path):
    path = tmp_path / "found.gcode"
    path.write_text(_LAYERS)
    return str(path)


class TestTheStageDrawsTheFileItself:
    def test_the_door_opens_on_the_sliced_file(self, found):
        body, sc = _shown(found)
        assert body.get("success") is True, body
        assert body["stage_mesh_path"] == found
        assert "sliced file" in body["shows"]
        assert sc["artifact"]["artifact_token"]

    def test_the_panel_is_handed_the_files_own_lines(self, found):
        _, sc = _shown(found)
        payload = _panel_fetches(sc)
        assert payload["kind"] == preview_evidence.TOOLPATH_PAYLOAD_KIND
        assert payload["file_name"] == "found.gcode"
        assert gzip.decompress(base64.b64decode(payload["gcode_gz_base64"])).decode() == _LAYERS
        assert payload["plate"]["x_mm"] > 0 and payload["plate"]["y_mm"] > 0

    def test_the_file_is_signed_off_when_the_panel_says_it_drew_it(self, found):
        _, sc = _shown(found)
        _panel_fetches(sc)
        refusal, _ = preview_evidence.judge(found, "stage", host_renders=True, panel_proven=True)
        assert refusal is not None, "lines handed over are not a look: the panel may have drawn nothing"
        assert _panel_says_drawn(sc, 2) == {"success": True}
        refusal, verdict = preview_evidence.judge(found, "stage", host_renders=True, panel_proven=True)
        assert refusal is None, refusal
        assert verdict["evidence"]["stage"]

    @pytest.mark.parametrize("layers", [0, -1, True, "3", None])
    def test_a_panel_that_drew_no_layers_signs_nothing_off(self, found, layers):
        _, sc = _shown(found)
        _panel_fetches(sc)
        if layers is not None:
            assert _panel_says_drawn(sc, layers).get("success") is False
        refusal, _ = preview_evidence.judge(found, "stage", host_renders=True, panel_proven=True)
        assert refusal is not None

    def test_a_panel_never_handed_the_lines_is_not_believed(self, found):
        _, sc = _shown(found)
        assert _panel_says_drawn(sc, 2).get("success") is False, "it says it drew what it was never given"
        refusal, _ = preview_evidence.judge(found, "stage", host_renders=True, panel_proven=True)
        assert refusal is not None

    def test_lines_that_ride_the_result_are_not_a_look_either(self, found, monkeypatch):
        monkeypatch.setenv("KILN_STAGE_INLINE_GEOMETRY", "1")
        _shown(found)
        refusal, _ = preview_evidence.judge(found, "stage", host_renders=True, panel_proven=True)
        assert refusal is not None

    def test_saying_drawn_for_a_model_changes_nothing(self, tmp_path):
        mesh = _block(tmp_path / "block.stl")
        body, sc = _shown(mesh)
        assert body.get("success") is True, body
        assert _panel_says_drawn(sc, 5).get("success") is False
        refusal, _ = preview_evidence.judge(mesh, "stage", host_renders=True, panel_proven=True)
        assert refusal is not None, "a model is shown by its fetch, never by this"

    def test_a_file_too_large_to_hand_over_is_not_called_shown(self, found, monkeypatch):
        from kiln import local_monitor

        monkeypatch.setattr(local_monitor, "MAX_TWIN_TOOLPATH_GZ_BYTES", 4)
        _, sc = _shown(found)
        payload = _panel_fetches(sc)
        assert "gcode_gz_base64" not in payload and payload["toolpath_note"]
        assert _panel_says_drawn(sc, 2).get("success") is False, "no lines went over, so nothing was drawn"
        refusal, _ = preview_evidence.judge(found, "stage", host_renders=True, panel_proven=True)
        assert refusal is not None


class TestAFileWithNoPrintIsRefusedBeforeAnyDoorOpens:
    @pytest.mark.parametrize(
        "body",
        [
            "M104 S250\nM140 S100\nG28\nG1 Z5 F3000\nG1 X10 Y10 F9000\n",
            "G1 X10 Y10 E1\n",
            "\x00\x01\x02 not a sliced file at all \xff\xfe",
            "",
        ],
        ids=["heats and moves only", "one line of plastic", "not g-code", "empty"],
    )
    def test_the_door_says_there_is_no_print_to_show(self, tmp_path, body):
        path = tmp_path / "odd.gcode"
        path.write_bytes(body.encode("latin-1"))
        mcp = _served()
        _stage_that_draws_sliced_files()
        out = _door(mcp).fn(file_path=str(path))
        assert out["error"]["code"] == "NOT_STAGEABLE"
        assert "no print to show" in out["error"]["message"] or "empty" in out["error"]["message"].lower()

    def test_a_file_with_a_mesh_on_record_is_still_drawn_as_that_mesh(self, tmp_path):
        mesh = _block(tmp_path / "block.stl")
        _placeholder_archive(tmp_path, sliced_from=mesh)
        body, _ = _shown(str(tmp_path / "block.gcode"))
        assert body["stage_mesh_path"].endswith("block.stl")


class TestAStageThatCannotDrawItNeverCountsAsALook:
    def test_the_door_still_refuses_in_words(self, found):
        out = _door(_served()).fn(file_path=found)
        assert out["error"]["code"] == "NOT_STAGEABLE"
        assert preview_evidence.NO_MODEL_REMEDY in out["error"]["message"]

    def test_the_gate_still_refuses(self, found):
        _served()
        refusal, _ = preview_evidence.judge(found, "stage", host_renders=True)
        assert refusal is not None and refusal["code"] == preview_evidence.CODE_NOT_STAGEABLE

    def test_a_stage_that_draws_but_cannot_say_so_is_not_trusted(self, found):
        _served()
        path = stage_cache.cache_dir() / "mesh_viewer.html"
        path.write_text(
            path.read_text(encoding="utf-8") + f"\n<!-- {preview_evidence.TOOLPATH_PAYLOAD_KIND} -->",
            encoding="utf-8",
        )
        stage_cache._reset_for_tests()
        assert preview_evidence.stage_file_for(found)[0] is None

    def test_a_switched_off_stage_draws_nothing(self, found, monkeypatch):
        _served()
        _stage_that_draws_sliced_files()
        monkeypatch.setenv(local_stage._OPT_OUT_ENV, "1")
        assert preview_evidence.stage_file_for(found)[0] is None


class TestABinarySlicedFile:
    def test_its_lines_are_handed_over_as_text(self, tmp_path):
        import shutil
        from pathlib import Path

        source = Path(__file__).parent / "data" / "binary_gcode" / "cube_20mm.bgcode"
        found = tmp_path / "cube.bgcode"
        shutil.copy(source, found)
        _, sc = _shown(str(found))
        payload = _panel_fetches(sc)
        text = gzip.decompress(base64.b64decode(payload["gcode_gz_base64"])).decode()
        moves = [line for line in text.splitlines() if line.startswith("G1 ")]
        assert len(moves) > 100, "the file's own moves, as text the stage reads"
        assert _panel_says_drawn(sc, 100) == {"success": True}
        refusal, _ = preview_evidence.judge(str(found), "stage", host_renders=True, panel_proven=True)
        assert refusal is None, refusal


class TestAPrintArchiveWithNoModelOfItsOwn:
    """A ``.gcode.3mf`` whose model is only a placeholder, with no mesh on
    record here, is drawn from the G-code inside it, and approved the same
    way a G-code file is."""

    def test_its_plates_lines_are_drawn_and_signed_off(self, tmp_path):
        archive = _placeholder_archive(tmp_path)
        body, sc = _shown(archive)
        assert body.get("success") is True, body
        assert body["stage_mesh_path"] == archive
        assert "drawn from the G-code inside it" in body["shows"]
        payload = _panel_fetches(sc)
        assert payload["kind"] == preview_evidence.TOOLPATH_PAYLOAD_KIND
        text = gzip.decompress(base64.b64decode(payload["gcode_gz_base64"])).decode()
        printed = [line for line in _LAYERS.splitlines() if line.startswith("G1 ") and " E" in line]
        assert printed and all(line in text.splitlines() for line in printed)
        assert _panel_says_drawn(sc, 2) == {"success": True}
        refusal, _ = preview_evidence.judge(archive, "stage", host_renders=True, panel_proven=True)
        assert refusal is None, refusal

    def test_an_archive_of_two_plates_and_no_model_draws_the_plate_that_prints(self, tmp_path, monkeypatch):
        """Two plates and no model: a start that names no plate prints plate
        1, so plate 1 is drawn from its printed lines, and a named plate is
        that plate; neither is said to lay down no plastic."""
        import zipfile

        two = tmp_path / "two.gcode.3mf"
        with zipfile.ZipFile(two, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("Metadata/plate_1.gcode", _LAYERS)
            zf.writestr("Metadata/plate_2.gcode", _LAYERS)
        monkeypatch.setattr(preview_evidence, "stage_draws_sliced_files", lambda: True)
        for named, plate in ((None, 1), (2, 2)):
            staged, why = preview_evidence.stage_file_for(str(two), named)
            assert staged is not None and staged.endswith(f"two_plate{plate}.gcode"), (staged, why)
            assert why.startswith(f"plate {plate} of the 2 plates") and "lays down no plastic" not in why, why

    def test_a_stage_that_cannot_draw_lines_still_refuses_it_in_words(self, tmp_path):
        archive = _placeholder_archive(tmp_path)
        staged, why = preview_evidence.stage_file_for(archive)
        assert staged is None and "placeholder" in why


class TestAnAppWithNoPanel:
    """Where no panel is drawn, a sliced file has the browser link and no
    still picture.  The result never points at a door that cannot open, and
    when the link is refused too the gate says so once, with what works."""

    def _shown_with_no_panel(self, found: str) -> dict:
        mcp = _served()
        _stage_that_draws_sliced_files()
        body = _door(mcp).fn(file_path=found)
        return _through_the_hook(mcp, _Host(_Caps(extensions={})), body)

    def test_the_result_names_no_still_picture_door(self, found):
        sc = self._shown_with_no_panel(found)
        assert "pose" not in sc, "a sliced file stands the way its slicer placed it"
        reason = sc["shown"]["reason"]
        assert "visualize_model" not in reason
        assert "still pictures where this computer can photograph the stage" in reason

    def test_the_gate_says_once_what_works(self, found):
        self._shown_with_no_panel(found)
        for door in ("stage", "url", "png"):
            refusal, _ = preview_evidence.judge(found, door, host_renders=False)
            assert refusal is not None
            assert refusal["code"] == preview_evidence.CODE_NOT_STAGEABLE, (door, refusal)
            assert "show_on_stage(" not in refusal["message"] and "visualize_model" not in refusal["message"]
            assert "give Kiln the model it came from" in refusal["message"]

    def test_a_host_with_a_panel_is_still_sent_to_the_stage(self, found):
        _shown(found)
        refusal, _ = preview_evidence.judge(found, "stage", host_renders=True, panel_proven=True)
        assert refusal is not None and "show_on_stage(" in refusal["message"]

    def test_a_models_result_still_names_the_still_picture(self, tmp_path):
        mesh = _block(tmp_path / "block.stl")
        mcp = _served()
        sc = _through_the_hook(mcp, _Host(_Caps(extensions={})), _door(mcp).fn(file_path=mesh))
        assert "visualize_model" in sc["shown"]["reason"]
