"""A sliced print file is shown the way Kiln shows everything, and the
terminal asks only for a yes that will count.

A slicer's archive keeps its part in ``3D/Objects/*.model`` and only an index
in ``3D/3dmodel.model``.  Whether that part is the print is read in the file
(its height against the height the plate's G-code prints to), never from the
size of one entry.  At a terminal the showing happens before the question:
the browser link to Kiln's 3D stage when one can be issued, pictures in the
stage's own look otherwise, and when neither can be had the job is described
and said to be.  Then exactly one question, and a yes starts the print.
"""

from __future__ import annotations

import io
import os
import time
import types
import zipfile

import pytest
from click.testing import CliRunner

from kiln import preview_evidence, print_consent, print_signoff, server, stage_link
from kiln.cli import print_gate
from kiln.cli.main import cli
from kiln.preview_gate import PreviewGate
from tests.test_cli_print_gate import _Printer

_INDEX = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" \
xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">
 <resources>
  <object id="2" type="model">
   <components>
    <component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>
   </components>
  </object>
 </resources>
 <build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 {lift}" printable="1"/></build>
</model>"""

_RELS = (
    '<?xml version="1.0" encoding="UTF-8"?><Relationships '
    'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship '
    'Target="/3D/Objects/object_1.model" Id="rel-1" '
    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>'
)


def _box_object(height: float) -> str:
    h = height / 2
    corners = [(x, y, z) for z in (-h, h) for y in (-6, 6) for x in (-20, 20)]
    faces = [(0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4), (1, 5, 4),
             (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5)]
    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in corners)
    triangles = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>'
        f'<object id="1" type="model"><mesh><vertices>{vertices}</vertices>'
        f"<triangles>{triangles}</triangles></mesh></object></resources></model>"
    )


def _plate_gcode(top: float) -> str:
    lines = ["; filament_colour = #00AE42", "G28", "G90", "M83"]
    z = 0.2
    while z <= top + 1e-6:
        lines += [f"G1 Z{z:.2f} F600", "G1 X108 Y122 F6000", "G1 X148 Y122 E1.5", "G1 X148 Y134 E0.5",
                  "G1 X108 Y134 E1.5", "G1 X108 Y122 E0.5"]
        z += 0.2
    lines += ["G1 Z20 F600", "M84"]
    return "\n".join(lines) + "\n"


def _green_png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (0, 174, 66)).save(buf, format="PNG")
    return buf.getvalue()


def sliced_archive(path, *, model_height: float = 2.4, printed_to: float = 2.4) -> str:
    """A slicer's ``.gcode.3mf``: the part in ``3D/Objects``, an index in
    ``3D/3dmodel.model``, the plate's G-code, and the slicer's small green
    plate pictures."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", _INDEX.format(lift=model_height / 2))
        zf.writestr("3D/_rels/3dmodel.model.rels", _RELS)
        zf.writestr("3D/Objects/object_1.model", _box_object(model_height))
        zf.writestr("Metadata/plate_1.gcode", _plate_gcode(printed_to))
        zf.writestr("Metadata/plate_1.png", _green_png())
        zf.writestr("Metadata/top_1.png", _green_png())
    return str(path)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    for reset in (preview_evidence._reset_for_tests, print_signoff._reset_for_tests, print_consent._reset_for_tests):
        reset()
    import kiln.preview_gate as pg

    monkeypatch.setattr(pg, "_gate", PreviewGate())
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
    monkeypatch.setattr("kiln.local_stage.host_renders_apps", lambda *a, **k: False)
    monkeypatch.setattr(stage_link, "_cache", {})
    monkeypatch.setattr(stage_link, "_inflight", {})
    monkeypatch.setattr(stage_link, "_REFUSED_BEARER", None)
    yield
    for reset in (preview_evidence._reset_for_tests, print_signoff._reset_for_tests, print_consent._reset_for_tests):
        reset()


@pytest.fixture
def stage_pictures(monkeypatch):
    """This computer photographs Kiln's 3D stage: stands in for the headless
    browser, writing one picture per angle and saying which file it drew."""
    drawn: list[str] = []

    def _shoot(file_path, selected, rotations, *, output_dir, width, height, color=None, **_how):
        from PIL import Image

        os.makedirs(output_dir, exist_ok=True)
        drawn.append(file_path)
        views = []
        for label, description in selected:
            out = os.path.join(output_dir, f"stage_{label}.png")
            picture = Image.new("RGB", (width, height), (33, 33, 33))
            picture.paste((200, 200, 200), (width // 4, height // 4, width // 2, height // 2))
            picture.save(out)
            views.append({"angle": label, "description": description, "path": out})
        return views

    monkeypatch.setattr("kiln.stage_still.try_render_stage_views", _shoot)
    return drawn


def _signed_in(monkeypatch, *, answer):
    """A sign-in on this computer, and Kiln's servers answering *answer*:
    a link, or the reason there is none."""
    monkeypatch.delenv("KILN_NO_STAGE_LINKS", raising=False)
    monkeypatch.setattr(
        "kiln.auth_session.resolve_api_bearer", lambda *a, **k: types.SimpleNamespace(token="tok", state="ok"),
    )
    monkeypatch.setattr(stage_link, "_upload", lambda *a, **k: answer)


def _signed_out(monkeypatch):
    monkeypatch.delenv("KILN_NO_STAGE_LINKS", raising=False)
    monkeypatch.setattr(
        "kiln.auth_session.resolve_api_bearer", lambda *a, **k: types.SimpleNamespace(token="", state="signed_out"),
    )


@pytest.fixture
def terminal(monkeypatch):
    printer = _Printer()
    monkeypatch.setattr("kiln.cli.main._make_adapter", lambda cfg: printer)
    monkeypatch.setattr(
        "kiln.cli.main.load_printer_config",
        lambda *_a, **_k: {"type": "moonraker", "host": "http://t.local", "timeout": 1, "retries": 0},
    )
    monkeypatch.setattr("kiln.cli.main.validate_printer_config", lambda cfg: (True, None))
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    opened: list[str] = []
    monkeypatch.setattr(print_gate.click, "launch", lambda target: opened.append(target) or 0)
    monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: False)  # a person's own run
    return CliRunner(), printer, opened


def _asked_once(output: str) -> None:
    assert output.count("Start printing") == 1, output
    assert "You have seen the preview" not in output


# ---------------------------------------------------------------------------
# The still door and the stage agree about the file
# ---------------------------------------------------------------------------


def test_the_still_door_draws_the_part_a_slicer_archive_carries(tmp_path, stage_pictures):
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")
    result = server.visualize_model(path)
    assert result["success"], result
    assert result["renderer"] != "slicer_thumbnails"
    assert stage_pictures == [os.path.abspath(path)]


def test_a_model_that_is_not_what_the_plate_prints_is_not_shown_as_the_print(tmp_path, stage_pictures):
    """The archive's model is 1 mm tall, its plate prints to 10 mm: the
    model is not the print, so it is the printed lines that are drawn."""
    from kiln.printers.bambu_3mf import model_is_not_the_print
    from kiln.stage_link import drawn_from_lines

    real = sliced_archive(tmp_path / "real.gcode.3mf")
    other = sliced_archive(tmp_path / "other.gcode.3mf", model_height=1.0, printed_to=10.0)
    assert model_is_not_the_print(real) is False
    assert model_is_not_the_print(other) is True
    assert drawn_from_lines(other) is True


def test_only_the_slicers_pictures_are_said_to_be_the_slicers(tmp_path, monkeypatch):
    """Nothing can draw the part: the slicer's small pictures are shown as
    what they are, and they are not a sign-off."""
    monkeypatch.setattr("kiln.preview_evidence.stage_draws_sliced_files", lambda: False)
    path = sliced_archive(tmp_path / "other.gcode.3mf", model_height=1.0, printed_to=10.0)
    result = server.visualize_model(path, angles=["top"])
    assert result["renderer"] == "slicer_thumbnails"
    assert "slicer's own small pictures of the plate, not a view of the part" in result["message"]
    assert "not a sign-off" in result["shown"]["reason"]
    refusal, _ = preview_evidence.judge(path, "png", host_renders=False)
    assert refusal is not None


# ---------------------------------------------------------------------------
# The terminal shows before it asks, and asks once
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("how", "answers", "starts"),
    [
        ("held_back", "n\n", False),
        ("failed", "n\n", False),
        ("held_back", "y\ny\n", True),
        ("opened", "y\n", True),
    ],
)
def test_the_preview_counts_as_seen_only_when_it_opened_or_they_say_they_looked(
    terminal, tmp_path, monkeypatch, stage_pictures, how, answers, starts,
):
    runner, printer, opened = terminal
    _signed_out(monkeypatch)
    monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: how == "held_back")
    monkeypatch.setattr(print_gate.click, "launch", lambda target: opened.append(target) or (1 if how == "failed" else 0))
    recorded: list = []
    real = print_gate.set_consent
    monkeypatch.setattr(print_gate, "set_consent", lambda consent: recorded.append(consent) or real(consent))
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")

    result = runner.invoke(cli, ["print", path], input=answers)

    asked = "Have you opened the preview of keychain.gcode.3mf and looked at it?" in result.output
    assert asked is (how != "opened"), result.output
    assert ("Kiln did not open the preview of keychain.gcode.3mf. It is here: " in result.output) is asked
    assert len(opened) == (0 if how == "held_back" else 1)
    if starts:
        assert result.exit_code == 0, result.output
        assert printer.started == ["keychain.gcode.3mf"] and len(recorded) == 1
    else:
        assert result.exit_code != 0
        assert printer.started == [] and recorded == []
        assert "Start printing" not in result.output


@pytest.mark.parametrize("stop", ["interrupt", "eof"])
def test_stopping_at_the_preview_look_question_is_no_look(terminal, tmp_path, monkeypatch, stage_pictures, stop):
    runner, printer, _opened = terminal
    _signed_out(monkeypatch)
    monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: True)
    if stop == "interrupt":
        real_confirm = print_gate.click.confirm

        def confirm(question, *a, **k):
            if question.startswith("Have you"):
                raise print_gate.click.Abort  # click says Ctrl-C as Abort
            return real_confirm(question, *a, **k)

        monkeypatch.setattr(print_gate.click, "confirm", confirm)
    recorded: list = []
    monkeypatch.setattr(print_gate, "set_consent", recorded.append)
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")

    result = runner.invoke(cli, ["print", path], input="" if stop == "eof" else "y\n")

    assert result.exit_code != 0
    assert "Have you opened the preview of keychain.gcode.3mf" in result.output or stop == "interrupt"
    assert printer.started == [] and recorded == []
    assert "Start printing" not in result.output


def test_signed_out_the_stage_pictures_are_shown_and_a_yes_starts(terminal, tmp_path, monkeypatch, stage_pictures):
    runner, printer, opened = terminal
    _signed_out(monkeypatch)
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")

    result = runner.invoke(cli, ["print", path], input="y\n")

    assert result.exit_code == 0, result.output
    _asked_once(result.output)
    assert printer.started == ["keychain.gcode.3mf"]
    assert "as Kiln's 3D stage draws it" in result.output
    assert "No 3D view in your browser" in result.output
    assert opened and opened[0].endswith(".png")
    assert "issue_preview_token" not in result.output and "door=" not in result.output


def test_signed_in_the_browser_link_is_opened_and_a_yes_starts(terminal, tmp_path, monkeypatch, stage_pictures):
    runner, printer, opened = terminal
    url = "https://kiln3d.com/view/abc"
    _signed_in(monkeypatch, answer=({"viewer_url": url, "expires_at": time.time() + 1800, "cached": False}, ""))
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")

    result = runner.invoke(cli, ["print", path], input="y\n")

    assert result.exit_code == 0, result.output
    _asked_once(result.output)
    assert printer.started == ["keychain.gcode.3mf"]
    assert opened == [url]
    assert url in result.output


def test_offline_the_stage_pictures_are_shown_and_a_yes_starts(terminal, tmp_path, monkeypatch, stage_pictures):
    runner, printer, opened = terminal
    _signed_in(monkeypatch, answer=(None, "offline"))
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")

    result = runner.invoke(cli, ["print", path], input="y\n")

    assert result.exit_code == 0, result.output
    _asked_once(result.output)
    assert printer.started == ["keychain.gcode.3mf"]
    assert opened and opened[0].endswith(".png")


def test_with_nothing_that_can_draw_it_the_job_is_described_and_a_yes_starts(terminal, tmp_path, monkeypatch):
    """No stage on this computer, no link: the person is told the job is
    described, not shown, and still has one question to answer."""
    runner, printer, _opened = terminal
    _signed_out(monkeypatch)
    monkeypatch.setattr("kiln.preview_evidence.stage_draws_sliced_files", lambda: False)
    path = sliced_archive(tmp_path / "other.gcode.3mf", model_height=1.0, printed_to=10.0)

    result = runner.invoke(cli, ["print", path], input="y\n")

    assert result.exit_code == 0, result.output
    _asked_once(result.output)
    assert "slicer's own small pictures of the plate" in result.output
    assert "so they do not count as its preview" in result.output
    assert "Have you opened" not in result.output and "not showing it" not in result.output
    assert printer.started == ["other.gcode.3mf"]


def test_a_token_another_kiln_program_issued_is_said_and_the_terminal_shows_it(
    terminal, tmp_path, monkeypatch, stage_pictures,
):
    """A token an AI app's Kiln issued lives in that program: the terminal
    says it can't use it, shows the part itself, and asks once."""
    runner, printer, _opened = terminal
    _signed_out(monkeypatch)
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")
    elsewhere = PreviewGate().issue(path, door="stage").token

    result = runner.invoke(cli, ["print", path, "--preview-token", elsewhere], input="y\n")

    assert result.exit_code == 0, result.output
    _asked_once(result.output)
    assert "can't be used at this terminal" in result.output
    assert "on record" not in result.output
    assert printer.started == ["keychain.gcode.3mf"]
