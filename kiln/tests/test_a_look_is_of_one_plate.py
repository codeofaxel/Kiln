"""A sliced project can hold several plates, and each is a print of its own.

What a person looked at, the token that says so, the yes and the question are
about one plate.  A look at plate 1 never starts plate 2, at any door; a look
nobody named a plate for counts for the plate a start prints when it names
none, and for no other.  The question names the filaments the plate lays
down, and those are the spools the start feeds it.

Everything here goes through the registered tools or the command line; stood
in are the printer, the photograph, the notification and the network.
"""

from __future__ import annotations

import os
import zipfile

import pytest

from kiln import print_plate, server
from tests._approval_bench import PRINTER, gcode, open_shop, refusal_code, reset, tray

ORANGE, WHITE, BLACK = "FF6A13", "FFFFFF", "101010"
NAME = "project.gcode.3mf"


def _plate(tools: tuple[int, ...], size: float) -> str:
    """One plate as a slicer writes it: every filament of the project in its
    header, and only *tools* laying plastic."""
    text = gcode(color=f"{ORANGE};{WHITE};{BLACK}", size=size).replace(
        "; filament_type = PLA;PLA;PLA", "; filament_type = PLA;PLA;PETG",
    )
    layers = text.split(";LAYER_CHANGE\n")
    assert len(layers) == 4
    out = [layers[0]]
    for i, layer in enumerate(layers[1:]):
        out.append(f";LAYER_CHANGE\nT{tools[i % len(tools)]}\n;TYPE:External perimeter\n" + layer)
    return "".join(out)


def _project(folder, name: str = NAME) -> str:
    """Plate 1 prints in orange and white PLA, plate 2 in black PETG."""
    path = folder / name
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model><resources></resources></model>")
        zf.writestr("Metadata/plate_1.gcode", _plate((0, 1), 20))
        zf.writestr("Metadata/plate_2.gcode", _plate((2,), 40))
    return str(path)


@pytest.fixture
def pictured(monkeypatch) -> list[str]:
    """The files the stage was asked to photograph, by name."""
    seen: list[str] = []

    def _shoot(file_path, selected, rotations, *, output_dir, width, height, color=None, **_how):
        from PIL import Image

        seen.append(os.path.basename(file_path))
        views = []
        for label, description in selected:
            out = os.path.join(output_dir, f"s_{label}.png")
            picture = Image.new("RGB", (width, height), (33, 33, 33))
            picture.paste((200, 200, 200), (9, 9, width // 2, height // 2))
            picture.save(out)
            views.append({"angle": label, "description": description, "path": out})
        return views

    monkeypatch.setattr("kiln.stage_still.try_render_stage_views", _shoot)
    return seen


@pytest.fixture
def shop(monkeypatch, tmp_path, pictured):
    from kiln import preview_evidence, stage_link

    monkeypatch.delenv("KILN_NO_STAGE_LINKS", raising=False)
    monkeypatch.setattr(
        "kiln.auth_session.resolve_api_bearer", lambda *a, **k: type("B", (), {"token": "", "state": "signed_out"})(),
    )
    monkeypatch.setattr(stage_link, "_cache", {})
    monkeypatch.setattr(stage_link, "_inflight", {})
    monkeypatch.setattr(stage_link, "_REFUSED_BEARER", None)
    monkeypatch.setattr("kiln.preview_evidence.stage_draws_sliced_files", lambda: True)
    preview_evidence._reset_for_tests()
    shop = open_shop(monkeypatch, tmp_path)
    shop.printer.trays = [tray(0, ORANGE), tray(1, WHITE), tray(2, BLACK, "PETG")]
    yield shop
    preview_evidence._reset_for_tests()
    reset()


def _pictures(shop, path: str, **plate) -> dict:
    """A look through the still pictures, and the token asked for on it."""
    seen = shop.call("visualize_model", file_path=path, **plate)
    assert seen.get("success") is True, seen
    return shop.call("issue_preview_token", file_path=path, door="png", **plate)


def _panel(shop, path: str, monkeypatch, **plate) -> dict:
    """A look through the 3D stage in an app: the panel fetches the file the
    door named and says it drew it."""
    from kiln import local_stage
    from kiln.mcp_compat import FastMCP

    monkeypatch.setattr(local_stage, "host_renders_apps", lambda *_a, **_k: True)
    monkeypatch.setattr(local_stage, "panel_proven", lambda: True)
    opened = shop.call("show_on_stage", file_path=path, **plate)
    assert opened.get("success") is True, opened
    verb = FastMCP("panel")
    local_stage._register_payload_verb(verb)
    fetch = verb._tool_manager._tools["kiln_viewer_payload"].fn
    token = local_stage._mint(opened["stage_mesh_path"])
    fetch(token)
    assert fetch(token, drawn_layers=3) == {"success": True}
    return shop.call("issue_preview_token", file_path=path, door="stage", **plate)


def _link(shop, path: str, monkeypatch, **plate) -> dict:
    """A look through the browser page."""
    from kiln import stage_link

    monkeypatch.setattr(
        "kiln.auth_session.resolve_api_bearer", lambda *a, **k: type("B", (), {"token": "t", "state": "ok"})(),
    )
    import time

    monkeypatch.setattr(stage_link, "_upload", lambda *a, **k: (
        {"viewer_url": "https://api.kiln3d.com/s/x", "expires_at": time.time() + 1800, "cached": False}, "",
    ))
    opened = shop.call("show_on_stage", file_path=path, **plate)
    link = stage_link.stage_link_for(opened["stage_mesh_path"])
    assert link, stage_link.last_refusal(opened["stage_mesh_path"])
    return shop.call("issue_preview_token", file_path=path, door="url", **plate)


LOOKS = {
    "pictures": lambda shop, path, _mp, **plate: _pictures(shop, path, **plate),
    "stage": _panel,
    "link": _link,
}


def _start(shop, token: str, **plate) -> dict:
    """The start, asked about when it has to be, and tried again on the yes."""
    asked = len(shop.codes)
    out = shop.call("start_print", file_name=NAME, printer_name=PRINTER, preview_token=token, **plate)
    if refusal_code(out) == "PREVIEW_NOT_CONFIRMED" and len(shop.codes) > asked:
        shop.type_the_code()
        out = shop.call("start_print", file_name=NAME, printer_name=PRINTER, preview_token=token, **plate)
    return out


@pytest.mark.parametrize("door", LOOKS)
class TestALookAtOnePlate:
    def test_does_not_start_another(self, shop, tmp_path, monkeypatch, door):
        path = _project(tmp_path)
        shop.upload(path)
        issued = LOOKS[door](shop, path, monkeypatch)
        assert issued.get("success") is True, issued
        out = _start(shop, issued["token"], plate_number=2)
        assert out.get("success") is False, out
        assert refusal_code(out) == "PREVIEW_TOKEN_INVALID", out
        assert "another plate" in out["error"]["message"]
        assert shop.printer.started == []

    def test_vouches_for_no_other_when_the_token_is_asked_for(self, shop, tmp_path, monkeypatch, door):
        path = _project(tmp_path)
        assert LOOKS[door](shop, path, monkeypatch).get("success") is True
        for other in ("png", "stage", "url"):
            asked = shop.call("issue_preview_token", file_path=path, door=other, plate_number=2)
            assert asked.get("success") is False, (other, asked)

    def test_starts_the_plate_it_showed(self, shop, tmp_path, monkeypatch, door):
        path = _project(tmp_path)
        shop.upload(path)
        issued = LOOKS[door](shop, path, monkeypatch, plate_number=2)
        assert issued.get("success") is True, issued
        assert issued["plate_number"] == 2
        refused = _start(shop, issued["token"])
        assert refusal_code(refused) == "PREVIEW_TOKEN_INVALID", refused
        out = _start(shop, issued["token"], plate_number=2)
        assert out.get("success") is True, out
        assert [kw["plate_number"] for _name, kw in shop.printer.started] == [2]


def test_a_look_with_no_plate_named_is_a_look_at_the_plate_that_prints(shop, tmp_path, pictured):
    path = _project(tmp_path)
    shop.upload(path)
    issued = _pictures(shop, path)
    assert pictured == ["project_plate1.3mf"] and issued["plate_number"] == 1
    out = _start(shop, issued["token"])
    assert out.get("success") is True, out
    assert "plate_number" not in shop.printer.started[0][1]


def test_a_plate_the_file_does_not_hold_is_said_at_every_door(shop, tmp_path):
    path = _project(tmp_path)
    for tool, args in (
        ("visualize_model", {}), ("show_on_stage", {}), ("issue_preview_token", {"door": "stage"}),
    ):
        out = shop.call(tool, file_path=path, plate_number=3, **args)
        assert out.get("success") is False, out
        assert "no plate 3" in str(out), out


def test_a_token_from_a_door_that_said_no_plate_is_for_the_first(tmp_path):
    from kiln.preview_gate import PreviewGate

    gate = PreviewGate()
    by_name = gate.issue(NAME).token
    assert gate.validate(by_name, NAME, consume=False) == (True, None)
    ok, reason, _token = gate.validate_detail(by_name, NAME, consume=False, plate_number=2)
    assert (ok, reason) == (False, "token_plate_mismatch")
    one = tmp_path / "one.gcode.3mf"
    with zipfile.ZipFile(one, "w") as zf:
        zf.writestr("Metadata/plate_2.gcode", _plate((0,), 20))
    whole = gate.issue(str(one)).token
    assert gate.validate_detail(whole, str(one), consume=False, plate_number=2)[0], "the file is that one plate"


def test_an_object_cut_from_a_plate_needs_a_look_at_that_plate(shop, tmp_path):
    path = _project(tmp_path)
    token = _pictures(shop, path)["token"]
    args = {"file_path": path, "object_name": "cap", "preview_token": token, "printer_name": PRINTER, "plate_number": 2}
    shop.call("print_plate_object", **args)
    shop.type_the_code()
    out = shop.call("print_plate_object", **args)
    assert refusal_code(out) == "PREVIEW_TOKEN_INVALID", out


def test_the_start_step_itself_holds_a_start_to_the_plate_that_was_cleared(shop, tmp_path):
    """Whatever door forgets to say which plate, the step every start ends at
    compares what was cleared with what would print."""
    from kiln import print_signoff

    path = _project(tmp_path)
    shop.upload(path)
    print_signoff.require_signoff(shop.printer)
    print_signoff.grant("a_door", NAME, PRINTER, source=print_signoff.SOURCE_PREVIEW_TOKEN, door="png")
    held = print_signoff.adapter_verdict(shop.printer, NAME, {"plate_number": 2})
    assert held is not None and "plate 1 is the one that was shown" in held["reason"]
    print_signoff.grant(
        "a_door", NAME, PRINTER, source=print_signoff.SOURCE_PREVIEW_TOKEN, door="png", plate_number=2,
    )
    assert print_signoff.adapter_verdict(shop.printer, NAME, {"plate_number": 2}) is None


def test_the_accounts_yes_to_one_plate_starts_no_other(shop, tmp_path, monkeypatch):
    """The account answers by what it was asked about: the file, or for
    another plate a print of its own."""
    from kiln import bridge_client

    path = _project(tmp_path)
    shop.upload(path)
    approved = {server._sha256_if_local(path)}
    asked: list[str] = []

    def _read(*, file_sha256, printer_name):
        return bridge_client.AccountAnswer(
            allowed=file_sha256 in approved, kind="approval", id="apr_1", grantor="account:acct_1",
        )

    async def _ask(_tool, _file, _aimed, file_sha256, **_card):
        asked.append(file_sha256)
        return ""

    monkeypatch.setattr(bridge_client, "account_bearer", lambda: "bearer")
    monkeypatch.setattr(bridge_client, "read_the_account", _read)
    monkeypatch.setattr(bridge_client, "record_start", lambda **_k: "evt")
    monkeypatch.setattr(server, "_ask_the_account", _ask)

    token = _pictures(shop, path, plate_number=2)["token"]
    out = shop.call("start_print", file_name=NAME, printer_name=PRINTER, preview_token=token, plate_number=2)
    assert out.get("success") is False and shop.printer.started == [], out
    assert len(asked) == 1 and not set(asked) & approved, "plate 2 is put to the account as a print of its own"

    approved.add(asked[0])
    out = shop.call("start_print", file_name=NAME, printer_name=PRINTER, preview_token=token, plate_number=2)
    assert out.get("success") is True, out


def test_the_picture_sent_with_an_ask_is_of_the_plate(shop, tmp_path):
    path = _project(tmp_path)
    _pictures(shop, path)
    assert server._what_was_shown(path, 1)[0]
    assert server._what_was_shown(path, 2) == (None, "")


# ---------------------------------------------------------------------------
# What the question says, and what the start feeds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("plate", "said", "unsaid", "trays"),
    [
        ({}, ("orange", "white", "PLA"), ("black", "PETG"), {0: 0, 1: 1}),
        ({"plate_number": 2}, ("black", "PETG"), ("orange", "white", "PLA"), {2: 2}),
    ],
    ids=["plate_1", "plate_2"],
)
def test_the_question_names_the_filaments_of_the_plate_and_they_are_the_ones_fed(shop, tmp_path, plate, said, unsaid, trays):
    """The project lists three filaments in every plate's header.  The person
    is told the ones this plate lays down, and the start feeds it those."""
    path = _project(tmp_path)
    shop.upload(path)
    out = _start(shop, _pictures(shop, path, **plate)["token"], **plate)
    banner = shop.banners[-1].split("Bed:")[0].lower()
    assert all(word.lower() in banner for word in said), banner
    assert not any(word.lower() in banner for word in unsaid), banner
    assert out.get("success") is True, out
    mapping = shop.printer.started[0][1]["ams_mapping"]
    assert len(mapping) == 3, "a tray for every filament the file lists, the order the printer reads them in"
    assert {i: mapping[i] for i in trays} == trays


def test_a_filament_the_plate_does_not_use_is_not_missed(shop, tmp_path):
    """Plate 2 prints in black PETG alone, so an orange spool nobody loaded is
    neither asked for nor waited for."""
    shop.printer.trays = [tray(0, BLACK, "PETG")]
    path = _project(tmp_path)
    shop.upload(path)
    out = _start(shop, _pictures(shop, path, plate_number=2)["token"], plate_number=2)
    assert "needs" not in shop.banners[-1], shop.banners[-1]
    assert out.get("success") is True, out
    assert shop.printer.started[0][1]["ams_mapping"] == [0, 0, 0]


def test_trays_named_for_what_prints_are_laid_out_as_the_file_lists_them(shop, tmp_path):
    path = _project(tmp_path)
    shop.upload(path)
    token = _pictures(shop, path, plate_number=2)["token"]
    out = _start(shop, token, plate_number=2, ams_mapping=[2])
    assert out.get("success") is True, out
    assert "black PETG" in shop.banners[-1], shop.banners[-1]
    assert shop.printer.started[0][1]["ams_mapping"] == [2, 2, 2]


def test_which_filaments_print_is_read_from_what_the_plate_lays_down(tmp_path):
    path = _project(tmp_path)
    assert print_plate.filaments_that_print(path, 1).at == (0, 1)
    assert print_plate.filaments_that_print(path, 2).at == (2,)
    # A filament the start routine picks and never lays down is not on the part.
    picked = tmp_path / "picked.gcode"
    picked.write_text(_plate((2,), 20).replace("G28\n", "G28\nT0\n", 1))
    assert print_plate.filaments_that_print(str(picked)).at == (2,)
    # A file that never says which filament it uses keeps every one it lists.
    silent = tmp_path / "silent.gcode"
    silent.write_text("\n".join(x for x in _plate((2,), 20).splitlines() if not x.startswith("T")) + "\n")
    assert print_plate.filaments_that_print(str(silent)).at == (0, 1, 2)


def test_a_plates_copy_stays_while_a_stage_may_ask_for_it(tmp_path, monkeypatch):
    from kiln.output_paths import REQUEST_OUTPUT_ROOT

    held = REQUEST_OUTPUT_ROOT.set(str(tmp_path / "out"))
    (tmp_path / "out").mkdir()
    try:
        monkeypatch.setattr(print_plate, "_COPIES_KEPT", 1)
        first = print_plate.plate_file(_project(tmp_path, "a.gcode.3mf"), 1)
        print_plate.plate_file(_project(tmp_path, "b.gcode.3mf"), 1)
        assert os.path.isfile(first)
        os.utime(os.path.dirname(first), (0, 0))
        print_plate.plate_file(_project(tmp_path, "c.gcode.3mf"), 1)
        assert not os.path.exists(first)
    finally:
        REQUEST_OUTPUT_ROOT.reset(held)
