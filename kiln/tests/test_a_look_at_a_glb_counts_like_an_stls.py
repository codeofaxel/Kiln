"""A look at a glTF or a PLY counts toward a print exactly as a look at an STL.

The same part as an STL, a GLB, a PLY and a ``.gltf`` with its points in a
file beside it goes through the same doors: the tools that show it, the fetch
an app's panel makes, the token, the person's yes and the start.  What each
door answers for the STL is what it answers for the others: no look is no
token, a look counts for the bytes that were shown and no others, and a file
that could not be drawn was never seen.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import pytest

trimesh = pytest.importorskip("trimesh")

from kiln import local_stage, preview_evidence, stage_link  # noqa: E402
from tests._approval_bench import FILE, PRINTER, open_shop, refusal_code, reset  # noqa: E402

KINDS = ("stl", "glb", "ply", "gltf")


@pytest.fixture
def shop(monkeypatch, tmp_path):
    local_stage._reset_for_tests()
    preview_evidence._reset_for_tests()
    yield open_shop(monkeypatch, tmp_path)
    reset()
    local_stage._reset_for_tests()


def _part(folder: Path, kind: str, name: str = "part", height: float = 20.0) -> Path:
    """The part as a *kind* file, its companions beside it."""
    box = trimesh.creation.box(extents=(20.0, 20.0, height))
    path = folder / f"{name}.{kind}"
    if kind == "gltf":
        for written, data in trimesh.Scene([box]).export(file_type="gltf").items():
            (folder / (path.name if written.endswith(".gltf") else written)).write_bytes(data)
    else:
        box.export(str(path))
    return path


class _Block:
    def __init__(self, text):
        self.text = text


class _Result:
    isError = False
    structuredContent = None

    def __init__(self, body):
        self.content = [_Block(json.dumps(body))]


def _panel_shows(path: Path) -> bool:
    """An app's panel opens on *path* and asks for its geometry."""
    from kiln.mcp_compat import FastMCP

    app = FastMCP("app")
    local_stage._register_payload_verb(app)
    token = local_stage.token_for_call_result(_Result({"success": True, "mesh_path": str(path)}))
    return bool(token) and app._tool_manager._tools["kiln_viewer_payload"].fn(token).get("success") is not False


def _said(out: dict) -> str:
    return "yes" if out.get("success") is True else refusal_code(out)


def _token(shop, path: Path, door: str = "stage") -> tuple[str, str]:
    out = shop.call("issue_preview_token", file_path=str(path), door=door)
    return _said(out), out.get("token") or "none"


def _change(path: Path) -> None:
    """Make the part another shape: the ``.gltf`` through its points alone."""
    if path.suffix != ".gltf":
        path.write_bytes(_part(path.parent, path.suffix[1:], "taller", 40.0).read_bytes())
        return
    taller = path.parent / "taller"
    taller.mkdir(exist_ok=True)
    _part(taller, "gltf", height=40.0)
    for points in taller.glob("*.bin"):
        shutil.copy(points, path.parent)


def _walk(shop, kind: str) -> dict[str, str]:
    """Every answer the doors give for one part, from before it is shown."""
    path = _part(shop.folder, kind)
    said = {f"{door}, not shown": _token(shop, path, door)[0] for door in ("stage", "url", "png")}
    # Asking for the 3D view opens no app's panel by itself.
    shop.call("show_on_stage", file_path=str(path))
    said["stage, asked for but not fetched"] = _token(shop, path)[0]
    said["the panel fetches it"] = str(_panel_shows(path))
    said["stage, shown"], token = _token(shop, path)
    said["url, only the panel showed it"] = _token(shop, path, "url")[0]

    # The token is for this part, and not for a print file nobody was shown.
    other = shop.file()
    shop.upload(other)
    said["another file, on this look"] = _token(shop, Path(other))[0]
    said["another file, on this token"] = _said(
        shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
    )
    said["starts sent"] = str(len(shop.printer.started))

    _change(path)
    said["changed since"] = _token(shop, path)[0]
    said["the panel fetches the change"] = str(_panel_shows(path))
    said["shown again"] = _token(shop, path)[0]
    return said


def test_every_door_answers_as_it_does_for_an_stl(shop, monkeypatch, tmp_path):
    answers = {}
    for kind in KINDS:
        folder = tmp_path / kind
        folder.mkdir()
        at = open_shop(monkeypatch, folder)
        local_stage._reset_for_tests()
        preview_evidence._reset_for_tests()
        answers[kind] = _walk(at, kind)
    stl = answers["stl"]
    assert stl["stage, not shown"] != "yes" and stl["stage, asked for but not fetched"] != "yes", stl
    assert stl["stage, shown"] == "yes", stl
    assert stl["changed since"] != "yes" and stl["shown again"] == "yes", stl
    assert stl["another file, on this look"] != "yes" and stl["starts sent"] == "0", stl
    for kind in KINDS[1:]:
        assert answers[kind] == stl, f"a .{kind} is not judged as an STL is"


@pytest.mark.parametrize("kind", KINDS)
def test_a_part_changed_after_its_link_was_made_gets_its_own_link(kind, shop, monkeypatch):
    """A link is remembered for the shape it shows: a part whose points
    changed is sent again, never signed off on the old link."""
    monkeypatch.delenv("KILN_NO_STAGE_LINKS", raising=False)
    stage_link._cache.clear()
    sent: list[bytes] = []

    def _post(sending, *_a, **_k):
        sent.append(Path(sending[0]).read_bytes())
        return {"viewer_url": f"https://viewer.test/{len(sent)}", "expires_at": time.time() + 1800}, ""

    monkeypatch.setattr(stage_link, "_post_upload", _post)
    path = _part(shop.folder, kind)
    first = stage_link.stage_link_for(str(path), bearer="b", wait_s=30)
    again = stage_link.stage_link_for(str(path), bearer="b", wait_s=30)
    assert first["viewer_url"] == again["viewer_url"] and len(sent) == 1
    assert _token(shop, path, "url")[0] == "yes"
    _change(path)
    assert _token(shop, path, "url")[0] != "yes"
    changed = stage_link.stage_link_for(str(path), bearer="b", wait_s=30)
    assert changed["viewer_url"] != first["viewer_url"]
    assert len(sent) == 2 and sent[0] != sent[1]
    stage_link._cache.clear()


@pytest.mark.parametrize("kind", ["glb", "gltf", "ply"])
def test_a_file_that_cannot_be_drawn_was_never_seen(kind, shop, monkeypatch):
    monkeypatch.delenv("KILN_NO_STAGE_LINKS", raising=False)
    stage_link._cache.clear()
    path = _part(shop.folder, kind)
    path.write_bytes(path.read_bytes()[: path.stat().st_size // 2])
    shop.call("show_on_stage", file_path=str(path))
    assert _panel_shows(path) is False
    assert stage_link.stage_link_for(str(path), bearer="b", wait_s=30) is None
    shop.call("visualize_model", file_path=str(path))
    for door in ("stage", "url", "png"):
        assert _token(shop, path, door)[0] != "yes", door


def test_a_look_at_a_glb_is_no_look_at_a_print_sliced_from_an_stl(shop):
    """The slice record joins a print file to the file the slicer read.  A
    GLB of the same part is another file."""
    from kiln import monitor_twin

    stl, glb = _part(shop.folder, "stl"), _part(shop.folder, "glb")
    printed = shop.file()
    monitor_twin.note_sliced(str(stl), printed)
    assert _panel_shows(glb)
    assert _token(shop, Path(printed))[0] != "yes"
    assert _panel_shows(stl)
    assert _token(shop, Path(printed))[0] == "yes"


def test_a_gltf_is_known_by_its_shape_too(shop):
    """hash_file, which every sign-off is filed under, covers the files a
    .gltf names."""
    from kiln.preview_gate import hash_file

    path = _part(shop.folder, "gltf")
    before = hash_file(str(path))
    assert hash_file(str(path)) == before
    copy = shop.folder / "copy"
    copy.mkdir()
    for held in list(shop.folder.iterdir()):
        if held.is_file():
            shutil.copy(held, copy)
    assert hash_file(str(copy / path.name)) == before
    _change(path)
    assert hash_file(str(path)) != before
