"""Kiln's look on a video of a print another app made.

Pins :mod:`kiln.print_video_outside` and its tool, ``add_kiln_look_to_video``: a
real file goes in through the tool and a new H.264 file comes out holding
every source frame, at the source's own size and rate, then the hold and the
card; the mark is laid where and when the plan says, and only there; the
person's file is never changed; only the video's shape and ids are sent;
replies out of the contract's shape are no answer; nothing happens on
Kiln's shared server.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
from pathlib import Path

import pytest

from kiln import _pro_print_video_bridge as bridge
from kiln import print_video_maker as maker
from kiln import print_video_outside as outside
from kiln import print_videos as pv

W, H, RATE, FRAMES = 320, 180, 24, 12
#: Where the plan puts the corner, on a canvas twice the video's size.
CANVAS = {"width": 2 * W, "height": 2 * H}
CORNER_AT = (500, 280)
#: A made-up timeline: its frames a second, and how many of them the card fills.
TIMELINE, CARD_FRAMES = 20, 20
HOLD_SECONDS = 0.5


def _png(color, size=(4, 4), mode="RGBA") -> str:
    from PIL import Image

    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _reply(**over):
    """A made-up plan in the contract's shape."""
    reply = {
        "success": True, "status": "ok", "step": "outside", "make_video": True,
        "frame_count": FRAMES, "file_frame_rate": float(RATE), "timeline_rate": TIMELINE, "hold_seconds": HOLD_SECONDS,
        "size": {"name": "example", "width": W, "height": H, "file_name": "first {design}.mp4",
                 "file_name_if_taken": "second {design}.mp4", "file_name_if_both_taken": "more {design} {n}.mp4"},
        "canvas": dict(CANVAS),
        # Hidden for the first five timeline frames (a quarter of a second), then shown.
        "corner": {"picture": "corner", "x": CORNER_AT[0], "y": CORNER_AT[1], "opacity": [0.0] * 5 + [1.0]},
        "ending": {
            "frames": CARD_FRAMES, "background": "#202020", "grain": "grain",
            "sweep": {"picture": "line", "y": [300.0, 200.0, 100.0]},
            "layers": [{"picture": "dot", "x": 300, "y": 150, "opacity": [1.0]}],
            "shift_without_part": 0,
        },
        "pictures": {
            "corner": _png((255, 255, 255, 255), (40, 20)), "dot": _png((255, 0, 0, 255), (20, 20)),
            "line": _png((0, 0, 255, 255), (4, 2)), "grain": _png(128, mode="L"),
        },
        "encode": {"codec": "h264", "profile": "main", "level": "3.0", "pixel_format": "yuv420p", "crf": 11,
                   "preset": "ultrafast", "max_rate_kbps": 3000, "buffer_kbits": 3000, "keyframe_seconds": 1,
                   "faststart": False, "audio": False},
        "folder": [*pv.SERVED_ROOT, "{design}"],
        "names": {"date": {"pattern": "YYYY"}, "time": {"pattern": "mm"}, "count_from": 5,
                  "replace": "/", "replace_with": "+", "trim": " ", "longest": 33},
        "ready": "Saved: {path}",
    }
    reply.update(over)
    return reply


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".kiln").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("KILN_HOME", str(home / ".kiln"))
    bridge._reset_for_tests()
    return home


@pytest.fixture
def served(monkeypatch):
    """Kiln's servers answering the outside step with ``reply``; each ask kept."""

    class _State:
        reply: dict | None = None
        asks: list[dict] = []

    state = _State()
    state.reply, state.asks = _reply(), []

    def ask(step, wait, fields):
        state.asks.append({"step": step, **fields})
        if state.reply is None:
            from kiln.served_answer import Miss

            return None, Miss("offline")
        return state.reply, None

    monkeypatch.setattr(bridge, "_served", ask)
    return state


_HAS_FFMPEG = maker.encoder() is not None and bool(shutil.which("ffprobe") or os.path.exists("/opt/homebrew/bin/ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not _HAS_FFMPEG, reason="no FFmpeg that writes H.264, or no ffprobe, on this computer")


@pytest.fixture
def source(tmp_path) -> Path:
    """A small real timelapse: a dark gray picture, the size and rate above."""
    from kiln import run_program

    out = tmp_path / "from the app" / "IMG_0001.mov"
    out.parent.mkdir()
    run_program.run(
        [maker.encoder()[0], "-v", "error", "-f", "lavfi", "-i", f"color=c=0x404040:s={W}x{H}:r={RATE}",
         "-frames:v", str(FRAMES), "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)],
        check=True, timeout=60,
    )
    return out


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _frames_of(path: Path) -> list[bytes]:
    from kiln import run_program

    raw = run_program.run(
        [maker.encoder()[0], "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        capture_output=True, timeout=60, check=True,
    ).stdout
    size = W * H * 3
    return [raw[i:i + size] for i in range(0, len(raw), size)]


def _pixel(frame: bytes, x: int, y: int) -> tuple[int, int, int]:
    at = (y * W + x) * 3
    return frame[at], frame[at + 1], frame[at + 2]


def _tool():
    from kiln.plugins.print_video_outside_tools import plugin

    found = {}

    class _MCP:
        def tool(self, **_kw):
            def deco(fn):
                found[fn.__name__] = fn
                return fn

            return deco

    plugin.register(_MCP())
    return found["add_kiln_look_to_video"]


@needs_ffmpeg
def test_a_real_video_comes_out_with_every_frame_then_the_card(home, served, source):
    before = _sha(source)
    out = _tool()(video_path=str(source))
    assert out["success"] is True, out
    made = Path(out["path"])
    assert made == home.joinpath(*pv.SERVED_ROOT, "IMG_0001", "first IMG_0001.mp4")
    assert out["said"] == f"Saved: {made}"
    frames = _frames_of(made)
    hold = round(HOLD_SECONDS * RATE)
    card = -(-CARD_FRAMES * RATE // TIMELINE)
    assert len(frames) == FRAMES + hold + card
    # The person's file is untouched, and stays where it was.
    assert _sha(source) == before
    # The corner lands at the canvas place scaled to the video, only once shown.
    x, y = CORNER_AT[0] // 2 + 5, CORNER_AT[1] // 2 + 4
    assert max(_pixel(frames[0], x, y)) < 0x60, "the mark showed while the plan hides it"
    assert min(_pixel(frames[FRAMES - 1], x, y)) > 0xE0, "the mark is not where the plan puts it"
    # Away from the mark the footage is the footage.
    assert all(abs(c - 0x40) <= 4 for c in _pixel(frames[FRAMES - 1], 20, 20))
    # The card ends the video: its red dot at its canvas place, scaled.
    red = _pixel(frames[-1], 300 // 2 + 5, 150 // 2 + 5)
    assert red[0] > 200 and red[1] < 60


@needs_ffmpeg
def test_only_the_videos_shape_is_sent_never_the_design_named(home, served, source):
    """A design's id is usually its name.  The person names the design so the
    card made on this computer can show its part; neither id is sent."""
    _tool()(video_path=str(source), design_id="dragon-egg-holder", version_id="v-1")
    (asked,) = served.asks
    assert asked == {
        "step": "outside", "helper": "ready",
        "width": W, "height": H, "frame_rate": float(RATE), "frame_count": FRAMES,
    }
    said = json.dumps(asked)
    assert "dragon-egg-holder" not in said and "v-1" not in said
    for private in ("IMG_0001", "from the app", str(home), ".mov"):
        assert private not in said


@needs_ffmpeg
def test_an_existing_video_of_the_same_name_is_never_replaced(home, served, source):
    first = Path(_tool()(video_path=str(source))["path"])
    kept = _sha(first)
    second = Path(_tool()(video_path=str(source))["path"])
    third = Path(_tool()(video_path=str(source))["path"])
    assert [p.name for p in (first, second, third)] == [
        "first IMG_0001.mp4", "second IMG_0001.mp4", "more IMG_0001 5.mp4",
    ]
    assert _sha(first) == kept


@needs_ffmpeg
def test_a_servers_no_is_said_and_nothing_is_written(home, served, source):
    served.reply = {"success": True, "status": "ok", "step": "outside", "make_video": False,
                    "say": "Nothing to add.", "say_rule": "Say it once.", "then": 'upgrade_kiln(addon="camera")'}
    out = _tool()(video_path=str(source))
    assert out == {"success": False, "code": "NOT_MADE", "error": "Nothing to add.",
                   "say_rule": "Say it once.", "then": 'upgrade_kiln(addon="camera")'}
    assert not (home / "Kiln").exists()


@needs_ffmpeg
def test_no_answer_is_said_in_kilns_one_voice(home, served, source):
    served.reply = None
    out = _tool()(video_path=str(source))
    assert out["success"] is False and out["code"] == "NOT_SERVED"
    assert "Kiln can't add Kiln's logo and end card to it right now because" in out["error"]
    assert not (home / "Kiln").exists()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("failure", "code"),
    [(maker.Refused("the plan names a folder outside"), "REFUSED"), (ValueError("bad index_map"), "NOT_MADE")],
)
def test_a_video_that_could_not_be_made_is_said_in_plain_words(home, served, source, monkeypatch, failure, code):
    from kiln.plain_words import technical_words

    def fail(*_a, **_k):
        raise failure

    monkeypatch.setattr(maker, "_destination_folder", fail)
    before = _sha(source)
    out = _tool()(video_path=str(source))
    assert out["success"] is False and out["code"] == code
    assert technical_words(out["error"]) == []
    assert str(failure) not in out["error"] and type(failure).__name__ not in out["error"]
    assert "unchanged" in out["error"] and "Try again" in out["error"]
    assert str(failure) in out["detail"]
    assert _sha(source) == before


def test_a_reply_naming_a_picture_it_did_not_serve_is_no_answer():
    reply = _reply()
    del reply["pictures"]["dot"]
    assert outside.checked_outside(reply) is None
    assert outside.checked_outside(_reply()) is not None


def test_nothing_happens_on_the_shared_server(home, served, monkeypatch, tmp_path):
    monkeypatch.setattr(pv, "_hosted", lambda: True)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"not read")
    out = _tool()(video_path=str(clip))
    assert out["success"] is False and out["code"] == "HOSTED_UNAVAILABLE"
    assert served.asks == []


def test_a_file_that_is_not_there_or_not_a_video_is_refused(home, served, tmp_path):
    assert _tool()(video_path=str(tmp_path / "missing.mp4"))["code"] == "NOT_FOUND"
    text = tmp_path / "notes.txt"
    text.write_text("x")
    assert _tool()(video_path=str(text))["code"] == "INVALID_INPUT"
    assert served.asks == []


@pytest.mark.parametrize(("frame", "rate", "index"), [(0, 24, 0), (23, 24, 19), (24, 24, 20), (12, 20, 12), (59, 60, 19)])
def test_a_frame_reads_the_timeline_by_time(frame, rate, index):
    assert outside.timeline_index(frame, rate, TIMELINE) == index


@needs_ffmpeg
def test_a_list_named_like_a_video_reads_nothing_it_points_at(home, served, tmp_path):
    """A text file named ``.mp4`` that lists another video on this computer
    (FFmpeg's concat list, which it recognizes by its first line) must not be
    read as that video: the door reads the one file it was handed, as the
    container its name says."""
    from kiln import run_program

    folder = tmp_path / "downloads"
    (folder / "elsewhere").mkdir(parents=True)
    run_program.run(
        [maker.encoder()[0], "-v", "error", "-f", "lavfi", "-i", f"color=c=red:s={W}x{H}:r={RATE}",
         "-frames:v", str(FRAMES), "-c:v", "libx264", str(folder / "elsewhere" / "private.mp4")],
        check=True, timeout=60,
    )
    disguised = folder / "IMG_0003.mp4"
    disguised.write_text("ffconcat version 1.0\nfile elsewhere/private.mp4\n")
    out = _tool()(video_path=str(disguised))
    assert out["success"] is False and out["code"] == "UNREADABLE"
    assert served.asks == [] and not (home / "Kiln").exists()


@needs_ffmpeg
def test_uneven_frame_spacing_never_repeats_or_drops_a_frame(home, served, tmp_path):
    """A file with unevenly spaced frames gives every frame exactly once."""
    from kiln import run_program

    uneven = tmp_path / "uneven.mp4"
    run_program.run(
        [maker.encoder()[0], "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={W}x{H}:r=30:d=2",
         "-vf", "select='not(mod(n,3))+lt(n,10)'", "-vsync", "0", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(uneven)],
        check=True, timeout=60,
    )
    shape = outside.read_shape(maker.encoder()[0], uneven)
    size = W * H * 3
    frames = list(outside._decoded(maker.encoder()[0], uneven, W, H, float(shape.rate), shape.frames))
    assert len(frames) == shape.frames and all(len(f) == size for f in frames)
    assert all(a != b for a, b in zip(frames, frames[1:], strict=False)), "a frame was shown twice"


@needs_ffmpeg
def test_a_video_the_phone_marked_as_turned_is_read_the_way_it_shows(home, tmp_path):
    from kiln import run_program

    ffmpeg = maker.encoder()[0]
    flat, turned = tmp_path / "flat.mp4", tmp_path / "turned.mov"
    run_program.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s={W}x{H}:r=24:d=0.5", "-c:v", "libx264",
                     "-pix_fmt", "yuv420p", str(flat)], check=True, timeout=60)
    made = run_program.run([ffmpeg, "-v", "error", "-display_rotation", "90", "-i", str(flat), "-c", "copy", str(turned)],
                           timeout=60)
    if made.returncode:
        pytest.skip("this FFmpeg cannot mark a file as turned")
    shape = outside.read_shape(ffmpeg, turned)
    assert (shape.width, shape.height) == (H, W)


def test_the_card_may_carry_the_last_picture_and_nothing_odd():
    reply = _reply()
    reply["ending"]["last_picture"] = {"shown": 0.3, "blur": 6}
    assert outside.checked_outside(reply)["ending"]["last_picture"] == {"shown": 0.3, "blur": 6}
    reply["ending"]["last_picture"] = {"shown": 3}
    assert outside.checked_outside(reply) is None


@needs_ffmpeg
def test_the_card_sits_over_the_videos_own_last_frame_without_the_mark(home, served, source):
    served.reply["ending"].update(last_picture={"shown": 0.5, "blur": 0})
    made = Path(_tool()(video_path=str(source))["path"])
    last = _frames_of(made)[-1]
    # Halfway between the card's #202020 and the footage's #404040.
    assert all(abs(c - 0x30) <= 4 for c in _pixel(last, 20, 20))
    x, y = CORNER_AT[0] // 2 + 5, CORNER_AT[1] // 2 + 4
    assert max(_pixel(last, x, y)) < 0x40, "the corner mark shows through the card"
