"""Making a print's video on this computer, exactly as the plan says.

Pins :mod:`kiln.print_video_maker`: a real H.264 file comes out with the
planned frame count and size; the plan is asked with readings and ids only;
only the named placeholders are filled, in one pass; a name part with a
separator or dots and a folder outside the print videos folder are refused;
an existing file is never replaced; the pictures are deleted only once every
video is saved, and only Kiln's own files; no plan, a plan that keeps them
and a failed encode leave them; the plan serves pictures and the maker lays
them over the frames where and when the plan says, writing no text of its
own; replies out of the contract's shape are no answer; nothing happens on
Kiln's shared server.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from kiln import _pro_print_video_bridge as bridge
from kiln import print_video_maker as maker
from kiln import print_videos as pv

UNIT = "0123456789abcdef0123456789abcdef"
ENDED_AT = datetime(2026, 12, 14, 15, 42).timestamp()
COLORS = [(220, 60, 40), (40, 200, 60), (40, 60, 220), (220, 220, 40), (40, 220, 220), (220, 40, 220)]


def _png(color, size=(4, 4), mode="RGBA") -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new(mode, size, color).save(out, format="PNG")
    return out.getvalue()


def _served(color, size=(4, 4), mode="RGBA") -> str:
    """A picture as the plan serves it: PNG bytes as base64 text."""
    return base64.b64encode(_png(color, size, mode)).decode("ascii")


def _jpeg(color, size=(160, 120)) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="JPEG", quality=95)
    return out.getvalue()


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".kiln").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("KILN_HOME", str(home / ".kiln"))
    monkeypatch.setenv(pv.TEST_OPT_IN_ENV, "1")
    bridge._reset_for_tests()
    return home


@pytest.fixture
def folder(home):
    """A print's picture folder, its print ended, six pictures in it."""
    folder = pv.work_root() / "c0ffee"
    folder.mkdir(parents=True)
    pictures = []
    for i, color in enumerate(COLORS, start=1):
        name = f"{i:05d}.jpg"
        (folder / name).write_bytes(_jpeg(color))
        pictures.append({"index": i, "layer": i, "seconds": float(i * 60), "file": name})
    pv.write_record(folder, {
        "schema": 1, "state": "ended", "stopped_by": "ended", "ended": "finished", "ended_at": ENDED_AT,
        "started_at": ENDED_AT - 600, "printer_name": "desk-a1", "unit": UNIT, "camera": "built_in",
        "printer_model": "bambu_a1", "file_name": "secret-file.3mf", "design": "Desk hook", "design_id": "desk-hook",
        "send_design_id": True, "version_id": "v-3", "version": 3, "row_id": None, "total_layers": 6,
        "print_seconds": 7200, "pictures": pictures, "capture": {}, "next_index": 7,
    })
    return folder


ENCODE = {"codec": "h264", "profile": "main", "level": "4.0", "pixel_format": "yuv420p", "crf": 23,
          "preset": "medium", "max_rate_kbps": 8000, "buffer_kbits": 16000, "keyframe_seconds": 1,
          "faststart": True, "audio": False}
FRAMES = [i for i in range(1, 7) for _ in range(16)]
#: The frame count the plan below asks for.
PLANNED_FRAMES = 96 + 12 + 3
WHITE = (255, 255, 255, 255)
#: A box in the plans below, as shares of the frame.
PART_BOX = {"x": 0.05, "y": 0.1, "width": 0.4, "height": 0.8}
#: The one placed picture in the plans below, and the plan's other number for it.
DOT_AT, SHIFT = (200, 100), 40


def _ending(**over):
    ending = {
        "frames": 3, "background": "#1A1A1A", "grain": "grain",
        "sweep": {"picture": "line", "y": [60.0]},
        "layers": [{"picture": "dot", "x": DOT_AT[0], "y": DOT_AT[1], "opacity": [0.0, 1.0]}],
        "shift_without_part": SHIFT,
    }
    ending.update(over)
    return ending


def _raw_plan(*, drop=(), **over):
    plan = {
        "success": True, "status": "ok", "step": "plan", "make_video": True,
        "frames": list(FRAMES), "file_frame_rate": 24, "build_seconds": 4.0, "hold_seconds": 0.5,
        "sizes": [{
            "name": "wide", "width": 320, "height": 240, "fit": "whole_picture", "fill": "#202020",
            "file_name": "{design} v{version}, {date}.mp4",
            "file_name_if_taken": "{design} v{version}, {date}, {time}.mp4",
            "file_name_if_both_taken": "{design} v{version}, {date}, {time} ({n}).mp4",
        }],
        "make": ["wide"],
        "corner": {"wide": {"picture": "corner", "x": 300, "y": 220, "opacity": [0.0, 1.0]}},
        "ending": {"wide": _ending()},
        "pictures": {
            "corner": _served(WHITE), "dot": _served(WHITE), "line": _served(WHITE, (4, 2)),
            "grain": _served(128, mode="L"),
        },
        "encode": dict(ENCODE),
        "folder": ["Kiln", "Print videos", "{design}"],
        "names": {"date": {"pattern": "MMM D YYYY"}, "time": {"pattern": "h.mm A"}, "count_from": 2,
                  "replace": '<>:"/\\|?*', "replace_with": "-", "trim": " .", "longest": 80},
        "ready": "Your print video is saved: {path}",
        "pictures_after": "delete",
    }
    plan.update(over)
    for key in drop:
        plan.pop(key, None)
    return plan


def _plan(**over):
    kept = bridge.checked_plan(_raw_plan(**over), set(range(1, 7)))
    assert kept is not None, "the test's plan is not in the contract's shape"
    return kept


@pytest.fixture
def planned(monkeypatch):
    """Kiln's servers answering the plan step with *plan*, each ask recorded."""
    asks: list[dict] = []
    state = SimpleNamespace(plan=_plan(), asks=asks)

    def plan(**kwargs):
        asks.append(kwargs)
        return (state.plan, None) if state.plan is not None else (None, SimpleNamespace(cause="offline"))

    monkeypatch.setattr(bridge, "plan", plan)
    return state


@pytest.fixture
def fake_encode(monkeypatch):
    """FFmpeg stood in for: the frames handed over are counted and a file is written."""
    handed: list[tuple[int, int, int]] = []

    def encode(found, size, plan, frames, out, log):
        count = 0
        for data, repeat in frames:
            assert len(data) == size["width"] * size["height"] * 3
            count += repeat
        handed.append((size["width"], size["height"], count))
        out.write_bytes(b"video")

    monkeypatch.setattr(maker, "_encode", encode)
    monkeypatch.setattr(maker, "encoder", lambda: ("ffmpeg", "libx264"))
    return handed


def _pending_blocks():
    from kiln import bench

    return [p["served"] for p in bench._read_pending() if "served" in p]


def _videos(home: Path) -> list[Path]:
    root = home / "Kiln" / "Print videos"
    return sorted(root.rglob("*.mp4")) if root.exists() else []


# ---------------------------------------------------------------------------
# A real video
# ---------------------------------------------------------------------------


def _ffprobe(path: Path) -> dict:
    from kiln import run_program

    probe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    out = run_program.run(
        [probe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
         "stream=codec_name,profile,level,width,height,pix_fmt,nb_read_frames,r_frame_rate", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=60, check=True,
    )
    return json.loads(out.stdout)["streams"][0]


@pytest.mark.skipif(
    maker.encoder() is None or not (shutil.which("ffprobe") or os.path.exists("/opt/homebrew/bin/ffprobe")),
    reason="no FFmpeg that writes H.264, or no ffprobe, on this computer",
)
def test_a_real_video_comes_out_with_the_planned_frames_and_size(home, folder, planned):
    done = maker.make(folder)
    assert done["done"] == "made"
    (video,) = _videos(home)
    assert video == home / "Kiln" / "Print videos" / "Desk hook" / "Desk hook v3, Dec 14 2026.mp4"
    stream = _ffprobe(video)
    assert stream["codec_name"] == "h264" and stream["pix_fmt"] == "yuv420p"
    assert stream["profile"] == "Main" and int(stream["level"]) == 40 and stream["r_frame_rate"] == "24/1"
    assert (stream["width"], stream["height"]) == (320, 240)
    assert int(stream["nb_read_frames"]) == PLANNED_FRAMES
    assert not folder.exists()
    (block,) = _pending_blocks()
    assert block["print_video"] == "saved" and block["say"] == f"Your print video is saved: {video}"
    kept = json.loads((home / ".kiln" / pv.STORE_NAME).read_text())["videos"]
    assert kept[0]["path"] == str(video) and kept[0]["sha256"] == hashlib.sha256(video.read_bytes()).hexdigest()


@pytest.mark.skipif(
    maker.encoder() is None or not (shutil.which("ffprobe") or os.path.exists("/opt/homebrew/bin/ffprobe")),
    reason="no FFmpeg that writes H.264, or no ffprobe, on this computer",
)
def test_a_video_is_written_and_tagged_as_bt709_so_its_colors_play_back_as_drawn(tmp_path):
    from PIL import Image

    # The orange of a PLA spool.
    orange = (255, 106, 19)
    frame = Image.new("RGB", (64, 64), orange).tobytes()
    out = tmp_path / "orange.mp4"
    maker.encode_frames(maker.encoder(), 64, 64, 24, ENCODE, iter([(frame, 24)]), out)
    probe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    tags = json.loads(subprocess.run(
        [probe, "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=color_space,color_primaries,color_transfer", "-of", "json", str(out)],
        capture_output=True, text=True, timeout=60, check=True,
    ).stdout)["streams"][0]
    assert tags == {"color_space": "bt709", "color_primaries": "bt709", "color_transfer": "bt709"}
    ffmpeg = maker.encoder()[0]
    # Decoded as the file says, the color comes back as drawn.
    raw = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(out), "-frames:v", "1", "-vf", "scale=in_color_matrix=bt709:in_range=tv",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, timeout=60, check=True,
    ).stdout
    middle = (32 * 64 + 32) * 3
    assert all(abs(raw[middle + i] - orange[i]) <= 8 for i in range(3)), tuple(raw[middle:middle + 3])


# ---------------------------------------------------------------------------
# What is asked
# ---------------------------------------------------------------------------


def test_the_plan_is_asked_with_readings_and_ids_only(home, folder, monkeypatch, fake_encode):
    from kiln import server

    calls: list[dict] = []

    def served(tool, /, _timeout=None, _asked_by_user=True, **kwargs):
        calls.append({"asked_by_user": _asked_by_user, "timeout": _timeout, **kwargs})
        return _raw_plan()

    monkeypatch.setattr(server, "_pro_api_call", served)
    assert maker.make(folder)["done"] == "made"
    (call,) = calls
    assert call["asked_by_user"] is False and call["timeout"] and call["step"] == "plan"
    sent = {k: v for k, v in call.items() if k not in ("asked_by_user", "timeout")}
    assert set(sent) == {"step", "pictures", "ended", "camera", "printer_unit", "printer_model", "cached_answer",
                         "helper", "total_layers", "design_id", "version", "print_seconds", "version_id"}
    # Each picture is its place in the print and, when measured, its two
    # numbers for how clear a look it is: nothing else.
    place = {"index", "layer", "seconds"}
    assert len(sent["pictures"]) == 6
    assert all(set(p) in (place, place | set(bridge.LOOK_KEYS)) for p in sent["pictures"])
    assert all(0.0 <= p[key] <= most for p in sent["pictures"] for key, most in bridge.LOOK_KEYS.items() if key in p)
    text = json.dumps(sent).lower()
    for private in ("Desk hook", "secret-file", "desk-a1", ".jpg", str(home)):
        assert private.lower() not in text, private
    assert sent["design_id"] == "desk-hook" and sent["version"] == 3 and sent["ended"] == "finished"
    assert sent["version_id"] == "v-3"


def test_a_design_locked_to_this_computer_sends_no_id(home, folder, planned, fake_encode):
    record = pv.read_record(folder)
    record["send_design_id"] = False
    pv.write_record(folder, record)
    maker.make(folder)
    assert planned.asks[0]["design_id"] is None and planned.asks[0]["version_id"] is None


def test_a_versions_id_is_never_sent_without_its_designs_id(home, monkeypatch):
    from kiln import server

    calls: list[dict] = []
    monkeypatch.setattr(server, "_pro_api_call", lambda tool, /, **kwargs: calls.append(kwargs) or {"success": False})
    pictures = [{"index": 1, "layer": 1, "seconds": 0.0}, {"index": 2, "layer": 2, "seconds": 5.0}]
    for design_id in (None, "", "  "):
        bridge.plan(pictures=pictures, ended="finished", camera="built_in", printer_unit="0" * 32,
                    design_id=design_id, version_id="v-3")
    bridge.plan(pictures=pictures, ended="finished", camera="built_in", printer_unit="0" * 32,
                design_id="desk-hook", version_id=" v-3 ")
    assert [c["version_id"] for c in calls] == [None, None, None, "v-3"]


def test_an_ending_nobody_saw_is_sent_as_not_seen(home, folder, planned, fake_encode):
    record = pv.read_record(folder)
    record.update(stopped_by="taker_gone", ended=None)
    pv.write_record(folder, record)
    maker.make(folder)
    assert planned.asks[0]["ended"] == "not_seen"


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def test_only_the_named_placeholders_are_filled_in_one_pass():
    values = {"design": "My {date} {nope} hook", "date": "Dec 14 2026", "version": None}
    assert maker.fill("{design}, {date} v{version} {other}", values) == (
        "My {date} {nope} hook, Dec 14 2026 v{version} {other}"
    )


@pytest.mark.parametrize(("pattern", "when", "said"), [
    ("MMM D YYYY", datetime(2026, 12, 14, 15, 42), "Dec 14 2026"),
    ("h.mm A", datetime(2026, 12, 14, 15, 42), "3.42 PM"),
    ("h.mm A", datetime(2026, 1, 3, 0, 5), "12.05 AM"),
    ("MMM D YYYY", datetime(2026, 5, 1, 9, 0), "May 1 2026"),
])
def test_dates_and_times_follow_the_served_patterns(pattern, when, said):
    assert maker.when_words(pattern, when) == said


@pytest.mark.parametrize("folder_parts", [
    ["Kiln", "Print videos", ".."],
    ["Kiln", "Print videos", "..", "..", "elsewhere"],
    ["Documents", "{design}"],
])
def test_a_folder_outside_the_print_videos_folder_is_refused_and_the_pictures_stay(
        home, folder, planned, fake_encode, folder_parts):
    planned.plan = _plan(folder=folder_parts)
    before = sorted(p.name for p in folder.iterdir())
    assert maker.make(folder)["done"] == "not_made"
    assert sorted(p.name for p in folder.iterdir() if not p.name.startswith(".")) == before
    assert pv.read_record(folder)["state"] == "waiting"
    assert not (home / "Documents").exists() and not (home / "elsewhere").exists() and _videos(home) == []


@pytest.mark.parametrize("design", ["Hook/inner", "Hook/../../escape", "Hook\\inner", "tab\there"])
def test_a_name_holding_a_separator_the_plan_does_not_replace_is_refused(home, folder, planned, fake_encode, design):
    record = pv.read_record(folder)
    record["design"] = design
    pv.write_record(folder, record)
    planned.plan = _plan(names={**_raw_plan()["names"], "replace": ":"})
    assert maker.make(folder)["done"] == "not_made"
    assert _videos(home) == [] and not (home / "escape").exists()


def test_a_name_the_plan_replaces_characters_in_is_saved_under_the_cleaned_name(home, folder, planned, fake_encode):
    record = pv.read_record(folder)
    record["design"] = "Hook: v2/left?"
    pv.write_record(folder, record)
    assert maker.make(folder)["done"] == "made"
    (video,) = _videos(home)
    assert video.parent.name == "Hook- v2-left-"


def test_a_video_is_saved_beside_kilns_source_code_never_inside_it(home, folder, planned, fake_encode):
    (home / "Kiln" / ".git").mkdir(parents=True)
    (path,) = maker.make(folder)["paths"]
    assert Path(path).parent == home / "Kiln print videos" / "Desk hook"
    assert [p.name for p in (home / "Kiln").iterdir()] == [".git"]


def test_an_existing_video_is_never_replaced(home, folder, planned, fake_encode):
    target = home / "Kiln" / "Print videos" / "Desk hook"
    target.mkdir(parents=True)
    first = target / "Desk hook v3, Dec 14 2026.mp4"
    second = target / "Desk hook v3, Dec 14 2026, 3.42 PM.mp4"
    first.write_bytes(b"mine")
    second.write_bytes(b"also mine")
    assert maker.make(folder)["done"] == "made"
    assert first.read_bytes() == b"mine" and second.read_bytes() == b"also mine"
    assert (target / "Desk hook v3, Dec 14 2026, 3.42 PM (2).mp4").read_bytes() == b"video"


# ---------------------------------------------------------------------------
# The pictures afterwards
# ---------------------------------------------------------------------------


def test_the_pictures_stay_when_the_video_is_not_made(home, folder, planned, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("the encoder stopped")

    monkeypatch.setattr(maker, "_encode", broken)
    monkeypatch.setattr(maker, "encoder", lambda: ("ffmpeg", "libx264"))
    assert maker.make(folder)["done"] == "not_made"
    assert sorted(p.name for p in folder.glob("0*.jpg")) == [f"{i:05d}.jpg" for i in range(1, 7)]
    assert pv.read_record(folder)["state"] == "waiting" and _videos(home) == []


def test_only_kilns_own_files_are_deleted(home, folder, planned, fake_encode):
    (folder / "notes.txt").write_text("the person's own")
    assert maker.make(folder)["done"] == "made"
    assert [p.name for p in folder.iterdir()] == ["notes.txt"]


def test_a_plan_with_no_video_deletes_or_keeps_as_it_says(home, folder, planned, fake_encode):
    planned.plan = bridge.checked_plan(
        {"success": True, "status": "ok", "step": "plan", "make_video": False, "pictures_after": "keep",
         "say": "Waiting for the helper.", "then": 'upgrade_kiln(addon="camera", confirm=true)'}, set())
    assert maker.make(folder)["done"] == "kept_for_later"
    assert pv.read_record(folder)["state"] == "waiting" and len(list(folder.glob("0*.jpg"))) == 6
    (block,) = _pending_blocks()
    assert block["say"] == "Waiting for the helper." and block["then"].startswith("upgrade_kiln(")
    planned.plan = bridge.checked_plan(
        {"success": True, "status": "ok", "step": "plan", "make_video": False, "pictures_after": "delete"}, set())
    assert maker.make(folder)["done"] == "no_video"
    assert not folder.exists()


@pytest.mark.parametrize(("answer", "made"), [("yes", True), ("never", False)])
def test_a_missing_helper_is_added_for_a_yes_and_the_video_is_made(
    home, folder, planned, fake_encode, monkeypatch, answer, made,
):
    from kiln import camera_addon

    here: list[tuple[str, str]] = []
    monkeypatch.setattr(maker, "encoder", lambda: here[0] if here else None)
    monkeypatch.setattr(camera_addon, "add_and_wait", lambda: here.append(("ffmpeg", "libx264")) is None)
    pv._keep_for_printer(UNIT, answer=answer)
    assert maker.make(folder)["done"] == ("made" if made else "no_program")


def test_no_plan_keeps_the_pictures_and_says_so_once(home, folder, planned, fake_encode):
    pv._keep_for_printer(UNIT, if_missed={"record": True, "at_start": None, "at_end": "Kept for later."})
    planned.plan = None
    assert maker.make(folder)["done"] == "no_plan"
    assert [b["say"] for b in _pending_blocks()] == ["Kept for later."]
    from kiln import bench

    bench.take_news()
    assert maker.make(folder)["done"] == "no_plan"
    assert _pending_blocks() == []
    assert len(list(folder.glob("0*.jpg"))) == 6


def test_a_folder_outside_the_working_folder_is_not_made(home, tmp_path, planned, fake_encode):
    stray = tmp_path / "stray"
    stray.mkdir()
    pv.write_record(stray, {"state": "ended", "pictures": []})
    assert maker.make(stray) == {"done": "not_a_picture_folder"} and planned.asks == []


@pytest.mark.parametrize("needs_part", [True, False, None])
def test_a_card_served_only_with_its_part_is_left_off_when_the_part_is_not_here(
    home, folder, planned, fake_encode, monkeypatch, needs_part,
):
    """The servers can say a card is shown only with the part's picture.  With
    no model of the part on this computer the video then ends on its own last
    picture, held for the card's time too, and no card follows."""
    part = {"box": PART_BOX, "cut_color": CUT, "scale": [1.0]}
    ending = _ending(part=part) if needs_part is None else _ending(part=part, card_needs_part=needs_part)
    planned.plan = _plan(ending={"wide": ending})
    drawn = []
    frames_for = maker._frames_for

    def watched(plan, *args, **kwargs):
        drawn.append(plan)
        return frames_for(plan, *args, **kwargs)

    monkeypatch.setattr(maker, "_frames_for", watched)
    assert maker.make(folder)["done"] == "made"
    (plan,) = drawn
    if needs_part is True:
        assert "wide" not in plan["ending"] and plan["hold_seconds"] == 0.5 + 3 / 24
    else:
        assert plan["ending"]["wide"]["frames"] == 3 and plan["hold_seconds"] == 0.5
    # The video is as long either way.
    assert fake_encode == [(320, 240, PLANNED_FRAMES)]


def test_the_planned_frames_are_handed_over_in_full(home, folder, planned, fake_encode):
    assert maker.make(folder)["done"] == "made"
    assert fake_encode == [(320, 240, PLANNED_FRAMES)]


# ---------------------------------------------------------------------------
# Laying the served pictures over the frames
# ---------------------------------------------------------------------------

#: A small frame for measuring pixels, and the color of each picture the camera took.
SMALL = {"name": "wide", "width": 64, "height": 36, "fit": "whole_picture", "fill": "#000000"}
SHADES = {1: (200, 0, 0), 2: (0, 200, 0), 3: (0, 0, 200)}
CUT = "#333333"
BLACK = (0, 0, 0)


@pytest.fixture
def shots(tmp_path):
    """A folder with one camera picture per shade, each the small frame's size."""
    files = {}
    for index, color in SHADES.items():
        name = f"{index:05d}.png"
        (tmp_path / name).write_bytes(_png(color, (64, 36), "RGB"))
        files[index] = name
    return tmp_path, files


def _small_plan(**over):
    plan = {"frames": [1, 2, 3], "file_frame_rate": 8, "hold_seconds": 0.0, "corner": None, "ending": None}
    plan.update(over)
    return plan


def _opened(**pictures):
    return maker.served_pictures(pictures, SMALL)


def _decoded(plan, shots, pictures=None, still=None):
    """Every frame the maker hands over, as pictures, repeats spelled out."""
    from PIL import Image

    folder, files = shots
    out = []
    for data, repeat in maker._frames_for(plan, SMALL, folder, files, pictures or {}, still):
        assert len(data) == SMALL["width"] * SMALL["height"] * 3
        out += [Image.frombytes("RGB", (SMALL["width"], SMALL["height"]), data)] * repeat
    return out


def _colors(picture):
    """Every color in *picture*."""
    return {color for _, color in picture.getcolors(maxcolors=1 << 16)}


def _bare(index):
    from PIL import Image

    return Image.new("RGB", (SMALL["width"], SMALL["height"]), SHADES[index])


def test_the_corner_picture_shows_at_its_place_as_much_as_each_frames_opacity_says(shots):
    corner = {"wide": {"picture": "corner", "x": 10, "y": 5, "opacity": [0.0, 1.0, 0.5]}}
    frames = _decoded(_small_plan(frames=[1, 2, 3, 3], corner=corner), shots, _opened(corner=_png(WHITE)))
    assert len(frames) == 4
    assert frames[0].tobytes() == _bare(1).tobytes()
    assert frames[1].getpixel((11, 6)) == (255, 255, 255)
    assert frames[1].getpixel((9, 6)) == SHADES[2] and frames[1].getpixel((14, 6)) == SHADES[2]
    half = frames[2].getpixel((11, 6))
    assert 100 < half[0] < 160 and 100 < half[1] < 160 and 200 < half[2] < 255
    assert frames[3].getpixel((11, 6)) == half, "a per-frame list that ends early holds its last value"


@pytest.mark.parametrize("corner", [None, {"square": {"picture": "corner", "x": 10, "y": 5, "opacity": [1.0]}}])
def test_with_no_corner_for_the_size_every_frame_is_the_bare_picture(shots, corner):
    frames = _decoded(_small_plan(corner=corner), shots, _opened(corner=_png(WHITE)))
    assert [f.tobytes() for f in frames] == [_bare(i).tobytes() for i in (1, 2, 3)]


@pytest.mark.parametrize(("hold_seconds", "held"), [(0.25, 2), (0.3, 2), (0.32, 3), (0.0, 0)])
def test_the_last_picture_stays_as_long_as_the_plan_says_and_nothing_follows_with_no_ending(shots, hold_seconds, held):
    frames = _decoded(_small_plan(hold_seconds=hold_seconds), shots)
    assert len(frames) == 3 + held
    assert all(f.tobytes() == _bare(3).tobytes() for f in frames[2:])


def _sweeping(**over):
    ending = {"frames": 3, "background": "#102030", "sweep": {"picture": "line", "y": [30.0, 10.0]}, "layers": []}
    ending.update(over)
    return ending


def test_the_ending_plays_frame_by_frame_as_the_plan_gives_it(shots):
    card_color = (0x10, 0x20, 0x30)
    frames = _decoded(_small_plan(hold_seconds=0.25, ending={"wide": _sweeping()}), shots,
                      _opened(line=_png(WHITE, (4, 2))))
    assert len(frames) == 3 + 2 + 3
    first, second, after = frames[5], frames[6], frames[7]
    for x in (0, 31, 63):
        assert first.getpixel((x, 20)) == SHADES[3] and first.getpixel((x, 28)) == SHADES[3]
        assert first.getpixel((x, 30)) == (255, 255, 255)
        assert first.getpixel((x, 32)) == card_color and first.getpixel((x, 35)) == card_color
        assert second.getpixel((x, 7)) == SHADES[3] and second.getpixel((x, 12)) == card_color
        assert second.getpixel((x, 20)) == card_color
    assert after.tobytes() == maker._Ending(_sweeping(), {}, SMALL, None).frame(2).tobytes()
    assert _colors(after) == {card_color}


def _card(layers, pictures, *, still=None, **over):
    ending = {"frames": 3, "background": "#000000", "layers": layers}
    ending.update(over)
    return maker._Ending(ending, pictures, SMALL, still)


def _gray(pixel):
    assert pixel[0] == pixel[1] == pixel[2], pixel
    return pixel[0]


def test_a_placed_picture_moves_and_shows_as_the_plan_says():
    card = _card([{"picture": "dot", "x": 20, "y": 10, "rise": 8, "opacity": [1.0, 0.5, 0.0]}],
                 _opened(dot=_png(WHITE)))
    full, half, gone = card.frame(0), card.frame(1), card.frame(2)
    assert full.getpixel((21, 11)) == (255, 255, 255) and full.getpixel((21, 15)) == BLACK
    assert half.getpixel((21, 11)) == BLACK and half.getpixel((21, 18)) == BLACK
    assert 100 < _gray(half.getpixel((21, 15))) < 160
    assert _colors(gone) == {BLACK}


def test_a_placed_picture_shows_only_the_share_the_plan_gives():
    card = _card([{"picture": "bar", "x": 20, "y": 10, "opacity": [1.0], "shown_from_left": [0.5, 1.0]}],
                 _opened(bar=_png(WHITE, (8, 4))))
    part, whole = card.frame(0), card.frame(1)
    assert part.getpixel((23, 11)) == (255, 255, 255)
    assert part.getpixel((24, 11)) == BLACK and part.getpixel((27, 11)) == BLACK
    assert whole.getpixel((27, 11)) == (255, 255, 255) and whole.getpixel((28, 11)) == BLACK


def _still(square, size=(32, 32)):
    """A part's preview: the part as a square of one color, on the flat cut color."""
    from PIL import Image

    still = Image.new("RGB", size, maker._rgb(CUT))
    still.paste(square, (size[0] // 4, size[1] // 4, 3 * size[0] // 4, 3 * size[1] // 4))
    return still


RIGHT_HALF = {"x": 0.5, "y": 0.0, "width": 0.5, "height": 1.0}


@pytest.mark.parametrize(("still", "at"), [(None, 15), ("part", 20)])
def test_placed_pictures_sit_where_the_plan_says_with_and_without_a_part_picture(still, at):
    part = {"box": RIGHT_HALF, "cut_color": CUT, "scale": [1.0]}
    card = _card([{"picture": "dot", "x": 20, "y": 10, "opacity": [1.0]}], _opened(dot=_png(WHITE)),
                 still=_still((200, 200, 200)) if still else None, part=part, shift_without_part=5)
    frame = card.frame(0)
    assert frame.getpixel((at, 11)) == (255, 255, 255) and frame.getpixel((at + 3, 11)) == (255, 255, 255)
    assert frame.getpixel((at - 1, 11)) == BLACK and frame.getpixel((at + 4, 11)) == BLACK


def test_cut_out_makes_only_the_exact_cut_color_see_through():
    near = (0x33, 0x35, 0x33)
    part = maker.cut_out(_still(near, (20, 20)), CUT)
    assert part.mode == "RGBA" and 8 <= part.width <= 12 and 8 <= part.height <= 12
    assert part.getpixel((part.width // 2, part.height // 2)) == (*near, 255)
    assert part.getpixel((0, 0))[3] < 128
    from PIL import Image

    assert maker.cut_out(Image.new("RGB", (20, 20), maker._rgb(CUT)), CUT) is None


def test_a_preview_on_any_other_background_is_not_cut_out():
    from PIL import Image

    assert maker.cut_out(_still(RED, (20, 20)), CUT) is not None
    boxed = Image.new("RGB", (20, 20), (10, 10, 10))
    boxed.paste(RED, (5, 5, 15, 15))
    assert maker.cut_out(boxed, CUT) is None


def test_brightness_is_the_middle_of_the_kept_pixels_only():
    from PIL import Image

    part = Image.new("RGBA", (10, 1))
    part.putdata([(40, 40, 40, 255)] * 3 + [(100, 100, 100, 255)] * 2 + [(250, 250, 250, 0)] * 5)
    assert maker.brightness(part) == 40.0


GAMMA = [[30.0, 0.5], [80.0, 1.0]]


@pytest.mark.parametrize(("shade", "table", "low", "high"), [
    (40, GAMMA, 70, 100),
    (40, None, 38, 42),
    (200, GAMMA, 198, 202),
])
def test_the_parts_tones_follow_the_served_table(shade, table, low, high):
    part = {"box": {"x": 0.0, "y": 0.0, "width": 0.5, "height": 1.0}, "cut_color": CUT, "scale": [1.0]}
    if table:
        part["gamma_by_brightness"] = table
    card = _card([], {}, still=_still((shade, shade, shade)), part=part)
    assert low <= _gray(card.frame(0).getpixel((16, 18))) <= high


@pytest.mark.parametrize(("table", "low", "high"), [([[0.0, 0.5], [255.0, 0.5]], 100, 160), (None, 250, 255)])
def test_a_picture_under_the_part_is_placed_and_shown_as_served(table, low, high):
    behind = {"picture": "glow", "box": {"x": -1.0, "y": 0.0, "width": 0.5, "height": 0.5}}
    if table:
        behind["opacity_by_brightness"] = table
    part = {"box": RIGHT_HALF, "cut_color": CUT, "scale": [1.0], "behind": [behind]}
    card = _card([], _opened(glow=_png((0, 255, 0, 255))), still=_still((200, 200, 200)), part=part)
    (px, py), shown = card.part_at, card.part
    red, green, blue = card.frame(0).getpixel((px - shown.width + shown.width // 4, py + shown.height // 4))
    assert red == 0 and blue == 0 and low <= green <= high
    assert card.frame(0).getpixel((px - shown.width - 2, py + shown.height // 4)) == BLACK


@pytest.mark.parametrize(("grain", "shade"), [(140, 0x40 + 12), (116, 0x40 - 12), (128, 0x40)])
def test_the_background_takes_the_served_tile(grain, shade):
    card = _card([], _opened(grain=_png(grain, mode="L")), background="#404040", grain="grain")
    assert _colors(card.frame(0)) == {(shade, shade, shade)}


def test_a_served_picture_larger_than_the_frame_allows_or_not_a_picture_is_refused():
    most = maker.MOST_PICTURE_SCALE
    assert maker.served_pictures({"wide": _png(WHITE, (64 * most, 1))}, SMALL)["wide"].size == (64 * most, 1)
    with pytest.raises(ValueError, match="too large"):
        maker.served_pictures({"wide": _png(WHITE, (64 * most + 1, 1))}, SMALL)
    with pytest.raises(ValueError, match="too large"):
        maker.served_pictures({"tall": _png(WHITE, (1, 36 * most + 1))}, SMALL)
    with pytest.raises(OSError):
        maker.served_pictures({"junk": b"not a picture"}, SMALL)


def test_the_maker_writes_no_text_of_its_own():
    source = Path(maker.__file__).read_text(encoding="utf-8")
    assert "ImageDraw" not in source and "ImageFont" not in source


# ---------------------------------------------------------------------------
# The part's own picture
# ---------------------------------------------------------------------------


_CUBE_STL = """solid cube
facet normal 0 0 -1
 outer loop
  vertex 0 0 0
  vertex 10 10 0
  vertex 10 0 0
 endloop
endfacet
facet normal 0 0 -1
 outer loop
  vertex 0 0 0
  vertex 0 10 0
  vertex 10 10 0
 endloop
endfacet
facet normal 0 0 1
 outer loop
  vertex 0 0 10
  vertex 10 0 10
  vertex 10 10 10
 endloop
endfacet
facet normal 0 0 1
 outer loop
  vertex 0 0 10
  vertex 10 10 10
  vertex 0 10 10
 endloop
endfacet
facet normal 0 -1 0
 outer loop
  vertex 0 0 0
  vertex 10 0 0
  vertex 10 0 10
 endloop
endfacet
facet normal 0 -1 0
 outer loop
  vertex 0 0 0
  vertex 10 0 10
  vertex 0 0 10
 endloop
endfacet
facet normal 1 0 0
 outer loop
  vertex 10 0 0
  vertex 10 10 0
  vertex 10 10 10
 endloop
endfacet
facet normal 1 0 0
 outer loop
  vertex 10 0 0
  vertex 10 10 10
  vertex 10 0 10
 endloop
endfacet
facet normal 0 1 0
 outer loop
  vertex 0 10 0
  vertex 0 10 10
  vertex 10 10 10
 endloop
endfacet
facet normal 0 1 0
 outer loop
  vertex 0 10 0
  vertex 10 10 10
  vertex 10 10 0
 endloop
endfacet
facet normal -1 0 0
 outer loop
  vertex 0 0 0
  vertex 0 0 10
  vertex 0 10 10
 endloop
endfacet
facet normal -1 0 0
 outer loop
  vertex 0 0 0
  vertex 0 10 10
  vertex 0 10 0
 endloop
endfacet
endsolid cube
"""


def _keep_version(home: Path, version_id: str, *, mesh: bytes | None, recipe: dict | None = None) -> None:
    from kiln.history_vault import HistoryVault

    vault = HistoryVault()
    try:
        sha = hashlib.sha256(mesh).hexdigest() if mesh is not None else None
        if mesh is not None:
            vault._mesh_dir.mkdir(parents=True, exist_ok=True)
            (vault._mesh_dir / f"{sha}.stl").write_bytes(mesh)
        vault._conn.execute(
            "INSERT INTO versions (version_id, design_id, parent_version_id, created_at, recipe, mesh_sha256) "
            "VALUES (?, ?, NULL, 0, ?, ?)",
            (version_id, "desk-hook", json.dumps(recipe or {"name": "Desk hook", "version": 3}), sha),
        )
        vault._conn.commit()
    finally:
        vault.close()


def test_the_printed_versions_kept_model_is_found_and_a_print_with_no_design_has_none(home):
    _keep_version(home, "v-3", mesh=_CUBE_STL.encode())
    (found,) = maker.part_models({"version_id": "v-3"})
    assert found.read_bytes() == _CUBE_STL.encode()
    assert maker.part_models({"version_id": None, "design_id": "desk-hook"}) == []
    assert maker.part_models({"version_id": "v-unknown"}) == []


def _keep_in_library(home: Path, monkeypatch, versions: dict[str, tuple[int, bytes]], *, named_at: str = "") -> Path:
    """A design in the library folder, one recipe file per version, as a full
    install keeps it: nothing in the history store."""
    from kiln.plugins import version_tools

    root = home / ".kiln" / "designs"
    folder = root / "desk-hook"
    folder.mkdir(parents=True)
    monkeypatch.setattr(version_tools, "_DESIGNS_ROOT", str(root))
    for version_id, (number, mesh) in versions.items():
        (folder / f"mesh.{version_id}.stl").write_bytes(mesh)
        recipe = {"name": "Desk hook", "version": number, "version_id": version_id,
                  "stl_path": f"{named_at or folder}/mesh.{version_id}.stl"}
        for name in (f".kiln_recipe.v{number}.json", ".kiln_recipe.json"):
            (folder / name).write_text(json.dumps(recipe))
    return folder


def test_a_design_kept_only_in_the_library_gives_its_own_versions_model(home, monkeypatch):
    folder = _keep_in_library(home, monkeypatch, {"v-1": (1, b"one"), "v-2": (2, b"two")})
    for version_id in ("v-1", "v-2"):
        assert maker.part_models({"design_id": "desk-hook", "version_id": version_id}) == [folder / f"mesh.{version_id}.stl"]
    assert maker.part_models({"design_id": "desk-hook", "version_id": "v-9"}) == []
    assert maker.part_models({"design_id": "../desk-hook", "version_id": "v-1"}) == []


def test_a_library_moved_from_another_computer_still_gives_the_model(home, monkeypatch):
    folder = _keep_in_library(home, monkeypatch, {"v-1": (1, b"one")}, named_at="/Users/someone-else/.kiln/designs/desk-hook")
    assert maker.part_models({"design_id": "desk-hook", "version_id": "v-1"}) == [folder / "mesh.v-1.stl"]


def test_a_reprint_of_an_older_version_keeps_its_own_number(home, monkeypatch):
    _keep_in_library(home, monkeypatch, {"v-1": (1, b"one"), "v-2": (2, b"two")})
    assert pv._recipe("desk-hook", "v-1")["version"] == 1
    # A version this computer does not hold gives the design's name and no number.
    assert pv._recipe("desk-hook", "v-9") == {"name": "Desk hook"}
    assert pv._recipe("desk-hook", None) == {"name": "Desk hook"}


@pytest.mark.parametrize("sliced, sent", [
    ("the version itself", ("v-2", 2)),
    ("a copy moved onto the bed", ("v-2", 2)),
    ("a change never saved", (None, None)),
    ("nothing on record", ("v-2", 2)),
])
def test_a_print_of_a_change_never_saved_claims_no_version(home, folder, planned, fake_encode, monkeypatch, sliced, sent):
    """The print's record names the version the part started from.  When the
    file that was sliced is not that version's, the video says neither its
    number nor its page, and keeps the design's name."""
    from kiln import persistence, print_lineage

    _keep_in_library(home, monkeypatch, {"v-2": (2, b"saved shape")})
    saved, changed = (hashlib.sha256(b).hexdigest() for b in (b"saved shape", b"changed shape"))
    model = {
        "the version itself": {"sha256": saved},
        "a copy moved onto the bed": {"sha256": changed, "part_sha256": saved},
        "a change never saved": {"sha256": changed},
    }.get(sliced)
    monkeypatch.setattr(print_lineage, "_load", lambda: {"records": [{"id": "slice-1", "model": model}] if model else []})
    monkeypatch.setattr(persistence, "get_db", lambda: SimpleNamespace(
        print_outcome_row=lambda row_id: {"outcome": "completed", "lineage_id": "slice-1"} if row_id == 7 else None))
    record = pv.read_record(folder)
    pv.write_record(folder, {**record, "design_id": "desk-hook", "version_id": "v-2", "version": 2, "row_id": 7})
    maker.make(folder)
    (asked,) = planned.asks
    assert (asked["version_id"], asked["version"]) == sent
    assert asked["design_id"] == "desk-hook"


def _card_base(last, still=None, **over):
    from PIL import Image

    spec = {**_ending(sweep=None, grain="none"), "last_picture": {"shown": 0.25, "blur": 0}, **over}
    size = {"width": 320, "height": 240}
    dot = Image.new("RGBA", (4, 4), (255, 255, 255, 255))
    return maker._Ending(spec, {"dot": dot}, size, still, last).base


def test_a_card_with_no_part_sits_over_the_last_picture_as_faintly_as_the_plan_says():
    from PIL import Image

    last = Image.new("RGB", (640, 480), (226, 26, 26))
    assert _card_base(last).getpixel((10, 10)) == (76, 26, 26)  # 26 + (226 - 26) / 4
    assert _card_base(None).getpixel((10, 10)) == (26, 26, 26)
    assert _card_base(last, last_picture=None).getpixel((10, 10)) == (26, 26, 26)


def test_a_picture_that_cannot_be_read_never_lengthens_the_video(home, folder):
    """The picture before it is shown once more, not its whole run again."""
    plan = _plan(frames=[1, 1, 1, 2, 3, 3], corner=None, ending=None)
    size = plan["sizes"][0]
    files = {i: f"{i:05d}.jpg" for i in range(1, 7)}
    (folder / files[1]).is_file()
    broken = {**files, 2: "not-there.jpg"}
    whole = sum(run for _, run in maker._frames_for(plan, size, folder, files, {}))
    assert sum(run for _, run in maker._frames_for(plan, size, folder, broken, {})) == whole


def test_a_version_with_no_kept_model_falls_back_to_its_recipes_model(home, tmp_path):
    stl = tmp_path / "hook.stl"
    stl.write_text(_CUBE_STL)
    _keep_version(home, "v-4", mesh=None, recipe={"name": "Desk hook", "version": 4, "stl_path": str(stl)})
    assert maker.part_models({"version_id": "v-4"}) == [stl]


def test_a_print_of_a_loose_file_has_the_model_kiln_sliced_it_from(home, tmp_path, monkeypatch):
    from kiln import monitor_twin

    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", tmp_path / "slices.json")
    monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", tmp_path / "active.json")
    stl, gcode = tmp_path / "gear.stl", tmp_path / "gear.gcode"
    stl.write_text(_CUBE_STL)
    gcode.write_text("G28\n")
    monitor_twin.note_sliced(str(stl), str(gcode))
    assert maker.part_models({"version_id": None, "file_name": "0:/gcodes/gear.gcode"}) == [stl]
    assert maker.part_models({"version_id": None, "file_name": "someone-elses.gcode"}) == []


def test_the_printed_versions_own_model_comes_before_the_files(home, tmp_path, monkeypatch):
    from kiln import monitor_twin

    other = tmp_path / "gear.stl"
    other.write_text(_CUBE_STL)
    monkeypatch.setattr(monitor_twin, "printed_files_for", lambda name: {"gcode": "g", "models": [str(other)]})
    _keep_version(home, "v-5", mesh=_CUBE_STL.encode())
    own, files = maker.part_models({"version_id": "v-5", "file_name": "gear.gcode"})
    assert own.name.startswith(hashlib.sha256(_CUBE_STL.encode()).hexdigest()) and files == other


def test_the_part_picture_is_drawn_here_with_no_share_link(home, folder, monkeypatch, tmp_path):
    from PIL import Image

    from kiln import model_visualizer

    calls: list[dict] = []

    def visualize(path, **kwargs):
        calls.append(kwargs)
        out = Path(kwargs["output_dir"]) / "isometric.png"
        Image.new("RGB", (kwargs["width"], kwargs["height"]), (90, 90, 90)).save(out)
        return {"success": True, "views": [{"angle": "isometric", "path": str(out)}]}

    monkeypatch.setattr(model_visualizer, "visualize_model", visualize)
    model = tmp_path / "hook.stl"
    model.write_text(_CUBE_STL)
    picture = maker.part_picture(model, 200, 120, folder)
    assert picture is not None and picture.size == (200, 120)
    (call,) = calls
    assert call["share_link"] is False and call["allow_stage"] is False and call["angles"] == ["isometric"]
    assert Path(call["output_dir"]) == folder / pv.PART_VIEW
    assert not (folder / pv.PART_VIEW).exists()


@pytest.mark.skipif(not shutil.which("openscad") and not os.path.exists("/opt/homebrew/bin/openscad"),
                    reason="no OpenSCAD on this computer")
def test_a_real_part_picture_comes_out_of_kilns_standard_preview(home, folder, tmp_path):
    model = tmp_path / "hook.stl"
    model.write_text(_CUBE_STL)
    picture = maker.part_picture(model, 240, 180, folder)
    assert picture is not None and picture.size == (240, 180)
    assert len(picture.getcolors(maxcolors=1 << 16) or []) > 2


def test_the_part_picture_is_deleted_with_the_pictures(home, folder):
    view = folder / pv.PART_VIEW
    view.mkdir()
    (view / "cube_isometric.png").write_bytes(b"png")
    (view / "drawn.scad").write_text("cube(1);")
    maker._delete_pictures(folder, pv.read_record(folder))
    assert not folder.exists()


RED = (255, 0, 0)


def _made_last_frame(monkeypatch, folder, *, ending, model, draws=lambda path: True, colors=None):
    """The last frame the make hands the encoder, with the part's models and
    picture stood in for; and the sizes the picture was asked for."""
    from PIL import Image

    asked: list[tuple[int, int]] = []
    models = model if isinstance(model, list) else [model] if model else []
    monkeypatch.setattr(maker, "part_models", lambda record: models)

    def drawn(path, width, height, where, color=""):
        asked.append((width, height))
        if colors is not None:
            colors.append(color)
        if not draws(path):
            return None
        picture = Image.new("RGB", (width, height), maker._rgb(CUT))
        picture.paste(RED, (width // 4, height // 4, 3 * width // 4, 3 * height // 4))
        return picture

    monkeypatch.setattr(maker, "part_picture", drawn)
    last: list[bytes] = []

    def encode(found, size, plan, frames, out, log):
        for data, _repeat in frames:
            last[:] = [data]
        out.write_bytes(b"video")

    monkeypatch.setattr(maker, "_encode", encode)
    plan = _plan(ending={"wide": ending})
    maker._carry_out(folder, pv.read_record(folder), plan, ("ffmpeg", "libx264"))
    return Image.frombytes("RGB", (320, 240), last[0]), asked


def _dot_at(frame, x, y):
    return frame.getpixel((x + 1, y + 1)) == (255, 255, 255)


def test_a_make_puts_the_parts_picture_on_the_ending_when_its_model_is_here(home, folder, monkeypatch, tmp_path):
    ending = _ending(part={"box": PART_BOX, "cut_color": CUT, "scale": [1.0]})
    card, asked = _made_last_frame(monkeypatch, folder, ending=ending, model=tmp_path / "hook.stl")
    assert asked == [(maker.PART_DRAWN_SCALE * 128, maker.PART_DRAWN_SCALE * 192)]
    assert card.getpixel((80, 120)) == RED
    assert _dot_at(card, *DOT_AT) and not _dot_at(card, DOT_AT[0] - SHIFT, DOT_AT[1])


def test_a_model_that_cannot_be_drawn_leaves_the_next_one_to_be(home, folder, monkeypatch, tmp_path):
    ending = _ending(part={"box": PART_BOX, "cut_color": CUT, "scale": [1.0]})
    card, asked = _made_last_frame(
        monkeypatch, folder, ending=ending, model=[tmp_path / "plate.3mf", tmp_path / "hook.stl"],
        draws=lambda path: path.suffix == ".stl",
    )
    assert len(asked) == 2 and card.getpixel((80, 120)) == RED


@pytest.mark.parametrize(("read", "drawn_in"), [
    (["#FF6A13"], "#FF6A13"),
    (["#FF6A13", "#FFFFFF"], ""),
    (["red); cube(9"], ""),
    (None, ""),
])
def test_the_part_is_drawn_in_the_spools_color_only_when_one_was_used(home, folder, monkeypatch, tmp_path,
                                                                      read, drawn_in):
    record = pv.read_record(folder)
    if read is not None:
        record["colors"] = read
    pv.write_record(folder, record)
    ending = _ending(part={"box": PART_BOX, "cut_color": CUT, "scale": [1.0]})
    colors: list[str] = []
    _made_last_frame(monkeypatch, folder, ending=ending, model=tmp_path / "hook.stl", colors=colors)
    assert colors == [drawn_in]


@pytest.mark.parametrize("case", ["no_model_here", "no_part_in_the_ending"])
def test_with_no_model_here_or_no_part_in_the_ending_no_part_picture_is_drawn(home, folder, monkeypatch,
                                                                              tmp_path, case):
    part = {"box": PART_BOX, "cut_color": CUT, "scale": [1.0]}
    ending = _ending(part=part) if case == "no_model_here" else _ending()
    model = None if case == "no_model_here" else tmp_path / "hook.stl"
    card, asked = _made_last_frame(monkeypatch, folder, ending=ending, model=model)
    assert asked == []
    assert card.getpixel((80, 120)) != RED
    assert _dot_at(card, DOT_AT[0] - SHIFT, DOT_AT[1]) and not _dot_at(card, *DOT_AT)


# ---------------------------------------------------------------------------
# The program, the reply's shape, and the shared server
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("listed", "found"), [
    (" V....D libx264 libx264 H.264\n V....D h264_videotoolbox VideoToolbox H.264\n", "libx264"),
    (" V....D h264_videotoolbox VideoToolbox H.264\n", "h264_videotoolbox"),
    (" V..... = Video\n V....D mpeg4 MPEG-4 part 2\n", None),
])
def test_the_program_is_asked_once_which_h264_encoder_it_has(monkeypatch, tmp_path, listed, found):
    from kiln import camera_addon, run_program

    program = tmp_path / "ffmpeg"
    program.write_text(listed)
    asked: list[list[str]] = []
    monkeypatch.setattr(camera_addon, "ffmpeg_path", lambda: str(program))
    monkeypatch.setattr(run_program, "run", lambda argv, **k: asked.append(argv) or SimpleNamespace(stdout=listed))
    monkeypatch.setattr(maker, "_LEARNED", {})
    assert maker.encoder() == ((str(program), found) if found else None)
    maker.encoder()
    assert len(asked) == 1 and asked[0][1:] == ["-hide_banner", "-encoders"]


@pytest.mark.parametrize("broken", [
    {"frames": FRAMES[:-1] + [99]},
    {"frames": FRAMES[:1]},
    {"frames": [1] * (bridge._MOST_FRAMES + 1)},
    {"encode": {**ENCODE, "codec": "h265"}},
    {"encode": {**ENCODE, "audio": True}},
    {"encode": {**ENCODE, "preset": "slow -y"}},
    {"sizes": [{**_raw_plan()["sizes"][0], "fit": "stretch"}]},
    {"make": ["vertical"]},
    {"sizes": [{**_raw_plan()["sizes"][0], "width": 321}]},
    {"sizes": [{**_raw_plan()["sizes"][0], "file_name": "{design}.exe"}]},
    {"pictures_after": "shred"},
    {"names": {**_raw_plan()["names"], "replace": "\n"}},
    {"corner": {"wide": {"picture": "nope", "x": 0, "y": 0, "opacity": [1.0]}}},
    {"ending": {"wide": _ending(sweep={"picture": "nope", "y": [1.0]})}},
    {"ending": {"wide": _ending(grain="nope")}},
    {"ending": {"wide": _ending(layers=[{"picture": "nope", "x": 0, "y": 0, "opacity": [1.0]}])}},
    {"corner": {"square": {"picture": "corner", "x": 0, "y": 0, "opacity": [1.0]}}},
    {"ending": {"square": _ending()}},
    {"corner": {"wide": {"picture": "corner", "x": 0, "y": 0, "opacity": [1.5]}}},
    {"corner": {"wide": {"picture": "corner", "x": 0, "y": 0, "opacity": [-0.1]}}},
    {"ending": {"wide": _ending(layers=[{"picture": "dot", "x": 0, "y": 0, "opacity": [2.0]}])}},
    {"ending": {"wide": _ending(part={"box": PART_BOX, "cut_color": "#333333", "scale": [1.0],
                                      "gamma_by_brightness": [[80.0, 1.0], [30.0, 0.5]]})}},
    {"ending": {"wide": _ending(part={"box": {**PART_BOX, "x": 1.5}, "cut_color": "#333333", "scale": [1.0]})}},
    {"pictures": {**_raw_plan()["pictures"], "dot": "not base64 at all!"}},
    {"pictures": {**_raw_plan()["pictures"], "dot": base64.b64encode(b"GIF89a not a png").decode("ascii")}},
    {"corner": "everywhere"},
])
def test_a_plan_out_of_the_contracts_shape_is_no_answer(broken):
    assert bridge.checked_plan(_raw_plan(**broken), set(range(1, 7))) is None


def test_a_plan_in_the_contracts_shape_keeps_its_pictures_as_png_bytes():
    kept = bridge.checked_plan(_raw_plan(), set(range(1, 7)))
    assert kept is not None and kept["make_video"] is True
    assert kept["pictures"]["dot"] == _png(WHITE) and kept["pictures"]["grain"].startswith(b"\x89PNG")
    assert kept["corner"]["wide"]["opacity"] == [0.0, 1.0] and kept["ending"]["wide"]["frames"] == 3


def test_a_plan_with_no_corner_and_no_ending_is_in_the_contracts_shape():
    kept = bridge.checked_plan(_raw_plan(corner=None, ending=None, pictures={}), set(range(1, 7)))
    assert kept is not None and kept["corner"] is None and kept["ending"] is None


@pytest.mark.parametrize("key", ["corner", "ending", "pictures"])
def test_a_plan_that_leaves_out_its_corner_its_ending_or_its_pictures_is_no_answer(key):
    assert bridge.checked_plan(_raw_plan(drop=(key,)), set(range(1, 7))) is None


def test_a_plan_with_no_encode_is_no_answer():
    assert bridge.checked_plan(_raw_plan(drop=("encode",)), set(range(1, 7))) is None


def _scene(folder, record, looks):
    """Nine pictures of one steady view (a lit plate under a dark frame), each
    changed as *looks* says for its index: ``"blocked"`` puts something dark
    over a third of it, ``"bright"`` lights the whole picture up."""
    from PIL import Image, ImageDraw, ImageEnhance

    pictures = []
    for i in range(1, 10):
        view = Image.new("RGB", (240, 135), (40, 40, 44))
        draw = ImageDraw.Draw(view)
        draw.rectangle((20, 60, 220, 130), fill=(150, 150, 140))
        draw.rectangle((100, 70 - i, 140, 80), fill=(230, 120, 40))  # the part, a little taller each layer
        if looks.get(i) == "blocked":
            draw.rectangle((60, 0, 140, 135), fill=(8, 8, 8))
        if looks.get(i) == "bright":
            view = ImageEnhance.Brightness(view).enhance(1.4)
        name = f"{i:05d}.jpg"
        view.save(folder / name, quality=95)
        pictures.append({"index": i, "layer": i, "seconds": float(i * 60), "file": name})
    record["pictures"] = pictures
    return pictures


def test_each_picture_carries_how_clear_a_look_it_is(folder):
    record = pv.read_record(folder)
    before = json.dumps(_scene(folder, record, {4: "blocked", 7: "bright"}))
    looks = {p["index"]: p for p in maker._measured(folder, record["pictures"])}
    assert all(set(bridge.LOOK_KEYS) <= set(p) for p in looks.values())
    steady = [looks[i] for i in (1, 2, 3, 5, 6, 8, 9)]
    assert all(p["covered"] < 0.02 and abs(p["light"] - 1.0) < 0.05 for p in steady)
    assert looks[4]["covered"] > 0.2 and abs(looks[4]["light"] - 1.0) < 0.1
    assert looks[7]["light"] > 1.25 and looks[7]["covered"] < 0.05
    assert json.dumps(record["pictures"]) == before, "the record itself is not changed"


def test_an_unreadable_picture_is_measured_past(folder):
    record = pv.read_record(folder)
    _scene(folder, record, {})
    (folder / "00003.jpg").write_bytes(b"not a picture")
    looks = {p["index"]: p for p in maker._measured(folder, record["pictures"])}
    assert not set(bridge.LOOK_KEYS) & set(looks[3])
    assert set(bridge.LOOK_KEYS) <= set(looks[2]) and set(bridge.LOOK_KEYS) <= set(looks[4])


def test_too_few_pictures_to_measure_by_carry_no_look(folder):
    record = pv.read_record(folder)
    few = _scene(folder, record, {})[:4]
    assert maker._measured(folder, few) == few


def test_a_look_is_sent_only_when_both_numbers_are_in_range():
    sent = bridge.readings([
        {"index": 1, "layer": 1, "seconds": 0.0, "covered": 0.1, "light": 1.2},
        {"index": 2, "layer": 2, "seconds": 1.0, "covered": 1.5, "light": 1.0},
        {"index": 3, "layer": 3, "seconds": 2.0, "covered": 0.1},
        {"index": 4, "layer": 4, "seconds": 3.0, "covered": 0.1, "light": True},
        {"index": 5, "layer": 5, "seconds": 4.0, "covered": 0.1, "light": 10.5},
    ])
    assert sent[0] == {"index": 1, "layer": 1, "seconds": 0.0, "covered": 0.1, "light": 1.2}
    assert all(set(p) == {"index", "layer", "seconds"} for p in sent[1:])


def test_a_fill_size_crops_a_nearly_matching_picture_and_bars_a_far_one():
    from PIL import Image

    fill = {**_raw_plan()["sizes"][0], "width": 192, "height": 108, "fit": "fill", "most_cut": 0.15}
    # A picture the plan's fit lets fill the frame is cropped to fill it.
    near = Image.new("RGB", (168, 108), (200, 30, 30))
    shown = maker._fitted(near, fill)
    assert shown.size == (192, 108)
    assert shown.getpixel((1, 54)) == (200, 30, 30) and shown.getpixel((190, 54)) == (200, 30, 30)
    # Any other picture is shown whole, in bars of the fill color.
    far = Image.new("RGB", (144, 108), (200, 30, 30))
    barred = maker._fitted(far, fill)
    assert barred.getpixel((1, 54)) == (0x20, 0x20, 0x20) and barred.getpixel((96, 54)) == (200, 30, 30)


def test_a_plan_whose_size_fills_its_frame_is_kept():
    plan = _raw_plan()
    plan["sizes"][0].update(fit="fill", most_cut=0.15)
    assert bridge.checked_plan(plan, set(range(1, 7))) is not None
    plan["sizes"][0]["most_cut"] = 0.9
    assert bridge.checked_plan(plan, set(range(1, 7))) is None


def test_a_square_size_is_the_largest_centered_window_of_the_picture():
    from PIL import Image

    picture = Image.new("RGB", (160, 120), (220, 40, 40))
    picture.paste((40, 40, 220), (80, 0, 160, 120))
    picture.paste((40, 200, 40), (0, 0, 12, 120))  # a stripe at the left edge, outside the centered window
    square = {**_raw_plan()["sizes"][0], "width": 100, "height": 100, "fit": "center_crop"}
    shown = maker._fitted(picture, square)
    assert shown.size == (100, 100)
    assert shown.getpixel((10, 50)) == (220, 40, 40) and shown.getpixel((90, 50)) == (40, 40, 220)
    assert shown.getpixel((2, 50)) == (220, 40, 40), "the edge stripe is cut away"
    assert shown.getpixel((50, 2)) != (0x20, 0x20, 0x20), "the crop fills the frame"
    whole = maker._fitted(picture, {**square, "fit": "whole_picture"})
    assert whole.getpixel((50, 2)) == (0x20, 0x20, 0x20) and whole.getpixel((2, 50)) == (40, 200, 40)


def test_a_make_hands_over_every_frame_in_the_plans_order(home, folder, planned, monkeypatch):
    seen: list[tuple[bytes, int]] = []

    def encode(found, size, plan, frames, out, log):
        seen.extend(frames)
        out.write_bytes(b"video")

    monkeypatch.setattr(maker, "_encode", encode)
    monkeypatch.setattr(maker, "encoder", lambda: ("ffmpeg", "libx264"))
    assert maker.make(folder)["done"] == "made"
    (last, held), (swept, once), (card, twice) = seen[-3:]
    assert held > 12 and once == 1 and twice == 2
    assert len({last, swept, card}) == 3


def test_the_encode_follows_the_plan(home, folder, planned, monkeypatch, tmp_path):
    from kiln import run_program

    commands: list[list[str]] = []

    class Proc:
        def __init__(self, command, **kwargs):
            commands.append(command)
            self.stdin = io.BytesIO()
            self._out = Path(command[-1])

        def wait(self, timeout=None):
            self._out.write_bytes(b"video")
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(run_program, "Popen", Proc)
    monkeypatch.setattr(maker, "encoder", lambda: ("/bin/ffmpeg", "libx264"))
    assert maker.make(folder)["done"] == "made"
    (command,) = commands
    for pair in (["-c:v", "libx264"], ["-pix_fmt", "yuv420p"], ["-profile:v", "main"], ["-level:v", "4.0"],
                 ["-crf", "23"], ["-preset", "medium"], ["-maxrate", "8000k"], ["-bufsize", "16000k"], ["-g", "24"],
                 ["-movflags", "+faststart"], ["-framerate", "24"], ["-video_size", "320x240"]):
        at = command.index(pair[0])
        assert command[at:at + 2] == pair, pair
    assert "-an" in command and command[command.index("-i") + 1] == "pipe:0"


def test_nothing_is_made_asked_or_written_on_the_shared_server(home, folder, planned, fake_encode):
    from kiln.errors import HostedUnavailableError
    from kiln.runtime_env import hosted_multitenant

    before = sorted(str(p) for p in home.rglob("*"))
    with hosted_multitenant():
        with pytest.raises(HostedUnavailableError):
            maker.make(folder)
        assert maker.main([str(folder)]) == 0
    assert planned.asks == [] and sorted(str(p) for p in home.rglob("*")) == before


# ---------------------------------------------------------------------------
# Served placings a plan may add: a line's place with no part, a picture over
# the last picture, a picture under the part measured from a point of it
# ---------------------------------------------------------------------------


def test_with_no_part_a_layer_sits_at_its_own_served_place_when_it_has_one():
    part = {"box": RIGHT_HALF, "cut_color": CUT, "scale": [1.0]}
    layers = [{"picture": "dot", "x": 20, "y": 10, "x_without_part": 2, "opacity": [1.0]}]
    alone = _card(layers, _opened(dot=_png(WHITE)), part=part, shift_without_part=5).frame(0)
    assert alone.getpixel((3, 11)) == (255, 255, 255) and alone.getpixel((16, 11)) == BLACK
    beside = _card(layers, _opened(dot=_png(WHITE)), still=_still((200, 200, 200)), part=part,
                   shift_without_part=5).frame(0)
    assert beside.getpixel((21, 11)) == (255, 255, 255) and beside.getpixel((3, 11)) == BLACK


def test_the_picture_named_over_the_last_picture_is_stretched_across_it():
    from PIL import Image

    last = Image.new("RGB", (640, 480), (226, 26, 26))
    veil = Image.new("RGBA", (2, 1))
    veil.putdata([(0, 0, 0, 255), (0, 0, 0, 0)])
    spec = {**_ending(sweep=None, grain="none"), "last_picture": {"shown": 0.25, "blur": 0, "over": "veil"}}
    base = maker._Ending(spec, {"dot": veil, "veil": veil}, {"width": 320, "height": 240}, None, last).base
    assert base.getpixel((4, 120)) == BLACK and base.getpixel((315, 120)) == (76, 26, 26)
    # A plan that names no such picture, or one that was not served, shows the last picture as before.
    spec["last_picture"]["over"] = "missing"
    assert maker._Ending(spec, {"dot": veil}, {"width": 320, "height": 240}, None, last).base.getpixel((4, 120)) == (76, 26, 26)


@pytest.mark.parametrize(("placed", "wanted"), [
    (None, (10, 40, 5, 20)),
    ({"anchor_x": 0.5, "anchor_y": 1.0, "unit": "width", "x": -0.5, "y": -0.25, "width": 1.0, "height": 0.5},
     (20, 10, 0, 35)),
    ({"anchor_x": 0.5, "anchor_y": 0.5, "unit": "longer", "x": -1.0, "y": -1.0, "width": 2.0, "height": 2.0},
     (80, 80, -30, -20)),
])
def test_a_picture_under_the_part_is_measured_as_its_placing_says(placed, wanted):
    layer = {"picture": "glow", "box": {"x": 0.25, "y": 0.5, "width": 0.5, "height": 1.0}}
    if placed:
        layer["placed"] = placed
    assert maker._behind_place(layer, 20, 40) == wanted


def test_a_plan_may_carry_the_served_placings_and_the_parts_shading():
    part = {
        "box": PART_BOX, "cut_color": "#333333", "scale": [1.0], "shading": [[0.0, 0.3], [166.0, 1.0]],
        "behind": [{"picture": "dot", "box": {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0},
                    "placed": {"anchor_x": 0.5, "anchor_y": 1.0, "unit": "width", "x": -0.5, "y": -0.2,
                               "width": 1.0, "height": 0.4}}],
    }
    layers = [{"picture": "dot", "x": 0, "y": 0, "x_without_part": 9, "opacity": [1.0]}]
    ending = _ending(part=part, layers=layers, last_picture={"shown": 0.3, "blur": 4, "over": "dot"})
    kept = bridge.checked_plan(_raw_plan(ending={"wide": ending}), set(range(1, 7)))
    assert kept is not None
    made = kept["ending"]["wide"]
    assert made["part"]["shading"] == [[0.0, 0.3], [166.0, 1.0]] and made["part"]["behind"][0]["placed"]["unit"] == "width"
    assert made["layers"][0]["x_without_part"] == 9 and made["last_picture"]["over"] == "dot"
    unserved = _ending(last_picture={"shown": 0.3, "over": "nope"})
    assert bridge.checked_plan(_raw_plan(ending={"wide": unserved}), set(range(1, 7))) is None
    sideways = {**part, "behind": [{**part["behind"][0], "placed": {**part["behind"][0]["placed"], "unit": "depth"}}]}
    assert bridge.checked_plan(_raw_plan(ending={"wide": _ending(part=sideways)}), set(range(1, 7))) is None


def test_the_part_is_drawn_twice_and_shaded_when_the_plan_gives_a_table(home, folder, monkeypatch, tmp_path):
    from PIL import Image

    from kiln import model_visualizer
    from kiln import print_video_colors as colors

    asked: list[str] = []

    def visualize(path, **kwargs):
        asked.append(kwargs["color"])
        out = Path(kwargs["output_dir"]) / f"{len(asked)}.png"
        shown = Image.new("RGB", (40, 40), (0x33, 0x33, 0x33))
        lit = kwargs["color"] == colors.LIT
        shown.paste((100, 25, 100) if lit else (50, 25, 0), (10, 10, 30, 30))
        shown.save(out)
        return {"success": True, "views": [{"angle": "isometric", "path": str(out)}]}

    monkeypatch.setattr(model_visualizer, "visualize_model", visualize)
    model = tmp_path / "hook.stl"
    model.write_text(_CUBE_STL)
    shaded = maker.part_picture(model, 40, 40, folder, "#FF8000", shading=[[0.0, 0.5], [200.0, 0.5]])
    assert asked == ["#7F4000", colors.LIT]
    assert shaded.getpixel((0, 0))[3] == 0
    red, green, blue, seen = shaded.getpixel((20, 20))  # the part's own color (128, 64, 0), half shown
    assert abs(red - 64) <= 3 and abs(green - 32) <= 3 and blue <= 2 and seen == 255
    asked.clear()
    plain = maker.part_picture(model, 40, 40, folder, "#FF8000")
    assert asked == ["#FF8000"] and plain.getpixel((20, 20)) == (50, 25, 0)
