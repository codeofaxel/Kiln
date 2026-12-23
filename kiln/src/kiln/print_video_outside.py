"""Put Kiln's look on a video of a print that another app made, and save it.

A printer maker's own app can save a timelapse of a print that Kiln never
watched.  The person hands that file to Kiln on their own computer and gets
back the same video with Kiln's corner mark and end card, saved beside their
print videos.

Contract
--------
* What is sent to Kiln's servers is the video's shape (width, height, frame
  rate, how many frames), whether this computer can write a video, and, when
  the person names one, their design and the version printed: numbers, words
  and ids through :func:`kiln._pro_print_video_bridge._served`.  Never a
  picture, the video, its name or its path.
* Every word and mark laid over the video is a picture the reply served; this
  module draws no text.  The one picture made here is the part's own preview,
  for a design the person named whose model is on this computer, and it stays
  here.
* The footage is left as it is: every frame, in order, at its own size and
  rate, nothing cut off and no bars (an odd side loses its last line of
  pixels, because an H.264 file's sides are even).  The mark is laid over it,
  then the last frame holds and the end card follows.  Colors are written as
  the source's (BT.709, the HD standard, tagged in the file).
* The video is saved only inside :func:`kiln.print_videos.videos_root`, under
  a name no file has; the person's own file is never written, moved or
  replaced.
* Nothing is made, written or asked on Kiln's shared server.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import re
import subprocess
import tempfile
from collections.abc import Iterator
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: The wire step.
STEP = "outside"
#: How long the ask waits for an answer, in seconds.
OUTSIDE_WAIT_S = 60.0
#: The kinds of video file a phone or printer app saves, each read as the
#: one container it names.  FFmpeg is never left to guess: a file named
#: ``.mp4`` that is really a playlist would otherwise be read as one and
#: could pull other files or addresses into the video.
CONTAINERS = {".mp4": "mov", ".mov": "mov", ".m4v": "mov", ".mkv": "matroska", ".webm": "matroska", ".avi": "avi"}
VIDEO_SUFFIXES = tuple(CONTAINERS)
#: The largest file read, in bytes.
MOST_BYTES = 4 * 1024**3
#: How long reading the file's shape may run, in seconds.
PROBE_WAIT_S = 120.0
#: How long one encode may run, in seconds.
ENCODE_WAIT_S = 60 * 60.0

_STREAM = re.compile(r"Stream #\d+:\d+.*?: Video: .*?(?<![0-9])(\d{2,5})x(\d{2,5})(?![0-9])")
_FPS = re.compile(r"(\d+(?:\.\d+)?)\s*(?:fps|tbr)\b")
_ROTATION = re.compile(r"rotation of (-?\d+(?:\.\d+)?) degrees|\brotate\s*:\s*(-?\d+)")
_FRAMES = re.compile(r"frame=\s*(\d+)")

__all__ = ["STEP", "CONTAINERS", "VIDEO_SUFFIXES", "Shape", "add_the_look", "checked_outside", "read_shape", "timeline_index"]


# ---------------------------------------------------------------------------
# The reply, read as the contract says it
# ---------------------------------------------------------------------------


def _readers() -> dict[str, Any]:
    from kiln import _pro_print_video_bridge as b

    size = b._record({
        "name": (b._name_word, True),
        "width": (b._even, True),
        "height": (b._even, True),
        "file_name": (b._file_pattern, True),
        "file_name_if_taken": (b._file_pattern, True),
        "file_name_if_both_taken": (b._file_pattern, False),
    })
    made = b._record({
        "frame_count": (b._whole(2, 10**7), True),
        "file_frame_rate": (b._number(1.0, 240.0), True),
        "timeline_rate": (b._whole(1, 240), True),
        "hold_seconds": (b._number(0.0, 60.0), True),
        "size": (size, True),
        "canvas": (b._record({"width": (b._even, True), "height": (b._even, True)}), True),
        "corner": (b._maybe(b._PLACED), True),
        "ending": (b._maybe(b._ENDING), True),
        "pictures": (b._mapping_of(b._name_word, b._picture, 0, b._MOST_SERVED_PICTURES), True),
        "encode": (b._ENCODE, True),
        "folder": (b._list_of(b._line(255), 1, b._MOST_FOLDER_PARTS), True),
        "names": (b._NAMES, True),
        "ready": (b._sentence(), True),
        "mark_note": (b._sentence(), False),
        "required_tier": (b._name_word, False),
        "upgrade_url": (b._link, False),
        "owned": (b._bool, False),
    })
    said = b._record({
        "say": (b._sentence(), True),
        "say_rule": (b._sentence(), False),
        "then": (b._call, False),
    })
    return {"made": made, "said": said, "bad": b._Bad}


def checked_outside(reply: Any) -> dict[str, Any] | None:
    """The ``outside`` reply as this computer keeps it, or ``None`` when it is
    not in the contract's shape: every picture the corner and the ending name
    one that was served."""
    if not (
        isinstance(reply, dict) and reply.get("success") is True and reply.get("status") == "ok"
        and reply.get("step") == STEP and isinstance(reply.get("make_video"), bool)
    ):
        return None
    read = _readers()
    try:
        if not reply["make_video"]:
            return {"make_video": False, **read["said"](reply)}
        out = read["made"](reply)
    except read["bad"]:
        logger.debug("print video: an outside reply not in the contract's shape", exc_info=True)
        return None
    wanted: set[str] = set()
    if out["corner"]:
        wanted.add(out["corner"]["picture"])
    ending = out["ending"]
    if ending:
        wanted.update(layer["picture"] for layer in ending["layers"])
        wanted.update(ending[key] for key in ("grain",) if key in ending)
        if "sweep" in ending:
            wanted.add(ending["sweep"]["picture"])
        wanted.update(layer["picture"] for layer in ending.get("part", {}).get("behind", []))
        if (ending.get("last_picture") or {}).get("over"):
            wanted.add(ending["last_picture"]["over"])
    if not wanted <= set(out["pictures"]):
        return None
    return {"make_video": True, **out}


# ---------------------------------------------------------------------------
# The video's shape, read on this computer
# ---------------------------------------------------------------------------


class Shape:
    """A video's shape as its frames come out of the decoder: ``width`` and
    ``height`` after any turn the file asks for, ``rate`` (frames a second,
    exact) and ``frames``."""

    def __init__(self, width: int, height: int, rate: Fraction, frames: int) -> None:
        self.width, self.height, self.rate, self.frames = width, height, rate, frames


def _input(path: Path) -> list[str]:
    """FFmpeg's input for *path*: this one local file, read as the container
    its name says, and nothing it might point at."""
    return ["-protocol_whitelist", "file", "-f", CONTAINERS[path.suffix.lower()], "-i", f"file:{path}"]


def read_shape(program: str, path: Path) -> Shape | None:
    """The first video stream's shape, read by *program* (FFmpeg); ``None``
    when it cannot be read."""
    from kiln import run_program

    try:
        heard = run_program.run(
            [program, "-hide_banner", "-nostdin", *_input(path), "-map", "0:v:0", "-c", "copy", "-f", "null", "-"],
            capture_output=True, text=True, timeout=PROBE_WAIT_S,
        )
    except Exception:  # noqa: BLE001 -- a file that cannot be read has no shape
        logger.debug("print video: the video's shape was not read", exc_info=True)
        return None
    said = heard.stderr or ""
    stream = next((line for line in said.splitlines() if _STREAM.search(line)), None)
    counted = _FRAMES.findall(said)
    if stream is None or not counted:
        return None
    match = _STREAM.search(stream)
    width, height = int(match.group(1)), int(match.group(2))
    fps = _FPS.search(stream)
    if fps is None:
        return None
    rate = Fraction(fps.group(1)).limit_denominator(1001)
    turned = _ROTATION.search(said)
    if turned:
        degrees = float(turned.group(1) or turned.group(2))
        if round(abs(degrees)) % 180 == 90:
            width, height = height, width
    frames = int(counted[-1])
    if rate <= 0 or frames < 1:
        return None
    return Shape(width, height, rate, frames)


# ---------------------------------------------------------------------------
# Laying the served pictures over the frames
# ---------------------------------------------------------------------------


def timeline_index(frame: int, rate: float, timeline_rate: int) -> int:
    """The entry of a per-frame list written at *timeline_rate* that a frame
    of the video, at *rate*, falls in."""
    return int(math.floor(frame / rate * timeline_rate + 1e-9))


def _scaled(picture: Any, scale: float) -> Any:
    from PIL import Image

    if abs(scale - 1.0) < 1e-6:
        return picture
    return picture.resize(
        (max(1, round(picture.width * scale)), max(1, round(picture.height * scale))), Image.Resampling.LANCZOS,
    )


class _Laid:
    """The served corner, scaled from the canvas to the video."""

    def __init__(self, plan: dict[str, Any], pictures: dict[str, Any]) -> None:
        self.corner = plan["corner"]
        self.scale = plan["size"]["height"] / plan["canvas"]["height"]
        self.mark = _scaled(pictures[self.corner["picture"]], self.scale) if self.corner else None
        self.rate, self.timeline = plan["file_frame_rate"], plan["timeline_rate"]

    def over(self, frame: Any, n: int) -> Any:
        """Frame *n* of the video with the corner over it, as much as it shows then."""
        from kiln.print_video_maker import _at, _faded, _over

        if self.mark is None:
            return frame
        opacity = _at(self.corner["opacity"], timeline_index(n, self.rate, self.timeline))
        if opacity <= 0:
            return frame
        out = frame.convert("RGBA")
        _over(out, _faded(self.mark, opacity), round(self.corner["x"] * self.scale), round(self.corner["y"] * self.scale))
        return out.convert("RGB")


def _decoded(program: str, path: Path, width: int, height: int, rate: float, frames: int) -> Iterator[bytes]:
    """The video's frames, one RGB picture each, as the file shows them
    (turned as it asks), cut to *width* x *height* from the top left.  Every
    frame comes out once: the *frames* the file has are stamped evenly at
    *rate* first, so FFmpeg neither repeats nor drops one when the file's own
    spacing is uneven."""
    from kiln import run_program

    size = width * height * 3
    command = [
        program, "-hide_banner", "-loglevel", "error", "-nostdin", *_input(path), "-map", "0:v:0",
        "-vf", f"crop={width}:{height}:0:0,setpts=N/({rate}*TB)", "-r", str(rate), "-frames:v", str(frames),
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    proc = run_program.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while True:
            data = proc.stdout.read(size)
            if len(data) < size:
                break
            yield data
    finally:
        with contextlib.suppress(Exception):
            proc.stdout.close()
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=10)


def _frames(plan: dict[str, Any], program: str, path: Path, pictures: dict[str, Any],
            still: Any) -> Iterator[tuple[bytes, int]]:
    """``(raw RGB picture, how many frames it fills)``: every frame of the
    video with the corner over it, the last one held, then the end card."""
    from PIL import Image

    from kiln.print_video_maker import _at, _Ending, _over

    out_w, out_h = plan["size"]["width"], plan["size"]["height"]
    laid = _Laid(plan, pictures)
    rate = plan["file_frame_rate"]
    last = clean = None
    for n, data in enumerate(_decoded(program, path, out_w, out_h, plan["file_frame_rate"], plan["frame_count"])):
        if last is not None:
            yield last.tobytes(), 1
        clean = Image.frombytes("RGB", (out_w, out_h), data)
        last = laid.over(clean, n)
    if last is None:
        raise ValueError("the video's first frame could not be read")
    hold = int(round(plan["hold_seconds"] * rate))
    yield last.tobytes(), 1 + hold
    ending = plan["ending"]
    if not ending:
        return
    canvas = {"width": plan["canvas"]["width"], "height": plan["canvas"]["height"]}
    card = _Ending(ending, pictures, canvas, still, clean)
    scale = out_h / canvas["height"]
    line = pictures[ending["sweep"]["picture"]] if ending.get("sweep") else None
    if line is not None:
        line = line.resize((out_w, max(1, round(line.height * scale))), Image.Resampling.BICUBIC)
    crossing = len(ending["sweep"]["y"]) if ending.get("sweep") else 0
    shown_frames = max(1, int(math.ceil(ending["frames"] * rate / plan["timeline_rate"])))
    previous, run = None, 0
    for j in range(shown_frames):
        i = min(ending["frames"] - 1, timeline_index(j, rate, plan["timeline_rate"]))
        drawn = card.frame(i).resize((out_w, out_h), Image.Resampling.LANCZOS)
        if i < crossing and line is not None:
            at = round(_at(ending["sweep"]["y"], i) * scale)
            frame = last.copy()
            if at < out_h:
                top = max(0, at)
                frame.paste(drawn.crop((0, top, out_w, out_h)), (0, top))
            frame = frame.convert("RGBA")
            _over(frame, line, 0, at - line.height // 2)
            drawn = frame.convert("RGB")
        data = drawn.tobytes()
        if data == previous:
            run += 1
            continue
        if previous is not None:
            yield previous, run
        previous, run = data, 1
    if previous is not None:
        yield previous, run


def _encode(program: str, encoder_name: str, plan: dict[str, Any], rate: Fraction,
            frames: Iterator[tuple[bytes, int]], out: Path) -> None:
    """The video, at its own exact rate, written by the one print-video
    encoder (:func:`kiln.print_video_maker.encode_frames`)."""
    from kiln.print_video_maker import encode_frames

    size = plan["size"]
    encode_frames((program, encoder_name), size["width"], size["height"], rate, plan["encode"], frames, out)


# ---------------------------------------------------------------------------
# The part's own picture, when the person named their design
# ---------------------------------------------------------------------------


def _part_still(plan: dict[str, Any], design_id: str | None, version_id: str | None) -> Any:
    """Kiln's preview of the printed version's model, drawn here for the
    card, or ``None``: no design named, no model on this computer, or no
    place for it on the card."""
    from kiln.print_video_maker import PART_DRAWN_SCALE, _share_box, part_models, part_still
    from kiln.print_videos import work_root

    place = (plan["ending"] or {}).get("part")
    if not place or not version_id:
        return None
    models = part_models({"design_id": design_id, "version_id": version_id})
    if not models:
        return None
    root = work_root()
    root.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="outside-", dir=root))
    try:
        _, _, width, height = _share_box(place["box"], plan["canvas"])
        return part_still(models, PART_DRAWN_SCALE * width, PART_DRAWN_SCALE * height, folder,
                          shading=place.get("shading"))
    finally:
        with contextlib.suppress(OSError):
            folder.rmdir()


# ---------------------------------------------------------------------------
# The door
# ---------------------------------------------------------------------------


#: What a person is told when the new video could not be made.
_NOT_MADE = (
    "Kiln could not make the new video. Your own video file is unchanged. "
    "Try again; if it keeps happening, report it to Kiln."
)


def _refused(code: str, error: str, **more: Any) -> dict[str, Any]:
    return {"success": False, "code": code, "error": error, **more}


def _source(video_path: Any) -> Path | dict[str, Any]:
    if not isinstance(video_path, str) or not video_path.strip():
        return _refused("INVALID_INPUT", "Name the video file to add Kiln's look to.")
    path = Path(os.path.expanduser(video_path.strip()))
    if not path.is_file():
        return _refused("NOT_FOUND", f"There is no video file at {path}.")
    if path.suffix.lower() not in VIDEO_SUFFIXES:
        return _refused(
            "INVALID_INPUT",
            f"{path.name} is not a video file Kiln reads. It reads {', '.join(VIDEO_SUFFIXES)}.",
        )
    if path.stat().st_size > MOST_BYTES:
        return _refused("INVALID_INPUT", f"{path.name} is larger than Kiln reads ({MOST_BYTES // 1024**3} GB).")
    return path.resolve()


def add_the_look(video_path: Any, design_id: Any = None, version_id: Any = None) -> dict[str, Any]:
    """Kiln's corner mark and end card on the video at *video_path*, saved as
    a new file among the person's print videos.  *design_id* and
    *version_id* name the person's own design printed, for the card's name,
    page and picture.  Returns ``{"success": True, "path", "said"}`` or a
    refusal ``{"success": False, "code", "error"}``; a refusal that Kiln's
    servers worded may carry ``say_rule`` and ``then``, and one for a video that
    could not be made carries the technical text in ``detail``.  Never raises."""
    from kiln import _pro_print_video_bridge as bridge
    from kiln import print_video_maker as maker
    from kiln.errors import HostedUnavailableError
    from kiln.plain_words import detail_of
    from kiln.print_videos import _refuse_on_the_shared_server

    try:
        _refuse_on_the_shared_server()
    except HostedUnavailableError as exc:
        return _refused("HOSTED_UNAVAILABLE", str(exc))
    source = _source(video_path)
    if isinstance(source, dict):
        return source
    found = maker.encoder()
    shape = read_shape(found[0], source) if found else None
    if found and shape is None:
        return _refused("UNREADABLE", f"Kiln could not read {source.name} as a video.")
    design = design_id.strip() if isinstance(design_id, str) and design_id.strip() else None
    version = version_id.strip() if design and isinstance(version_id, str) and version_id.strip() else None
    # The design named stays here: it chooses the part drawn on this computer.
    fields: dict[str, Any] = {"helper": "ready" if found else "missing"}
    if shape is not None:
        fields.update({
            "width": shape.width, "height": shape.height,
            "frame_rate": round(float(shape.rate), 4), "frame_count": shape.frames,
        })
    raw, miss = bridge._served(STEP, OUTSIDE_WAIT_S, fields)
    if raw is None or (plan := checked_outside(raw)) is None:
        from kiln import served_answer

        miss = miss if raw is None else bridge._unshaped()
        said = served_answer.sentence(
            miss, feature="Kiln's look for videos", on_the_line=f"{source.name} is left as it is",
            cannot="add Kiln's logo and end card to it", wont="saves nothing new",
            then=f"try again{served_answer.free_account_note(miss)}",
        )
        return _refused("NOT_SERVED", said, **served_answer.fields(miss))
    if not plan["make_video"]:
        return _refused("NOT_MADE", plan["say"], **{k: plan[k] for k in ("say_rule", "then") if k in plan})

    pictures = maker.served_pictures(plan["pictures"], plan["canvas"])
    names = plan["names"]
    now = datetime.now()
    values = {
        "design": source.stem[: int(names.get("longest") or 80)],
        "date": maker.when_words(names["date"]["pattern"], now),
        "time": maker.when_words(names["time"]["pattern"], now),
    }
    try:
        destination = maker._destination_folder(plan, values)
        destination.mkdir(parents=True, exist_ok=True)
        made = Path(tempfile.mkstemp(prefix=".kiln-look-", suffix=".part", dir=destination)[1])
        try:
            still = _part_still(plan, design, version)
            _encode(found[0], found[1], plan, shape.rate, _frames(plan, found[0], source, pictures, still), made)
            size = {**plan["size"]}
            saved = maker._place(made, destination, maker._candidate_names(size, plan, values))
        finally:
            with contextlib.suppress(OSError):
                made.unlink()
            with contextlib.suppress(OSError):
                destination.rmdir()  # only when nothing was saved in it
    except Exception as exc:  # noqa: BLE001 -- said, never raised
        logger.warning("print video: Kiln's look was not added", exc_info=True)
        code = "REFUSED" if isinstance(exc, maker.Refused) else "NOT_MADE"
        return _refused(code, _NOT_MADE, detail=detail_of(exc))
    out: dict[str, Any] = {
        "success": True, "path": str(saved),
        "said": maker.fill(plan["ready"], {"path": str(saved), "folder": str(saved.parent)}),
    }
    out.update({k: plan[k] for k in ("mark_note", "required_tier", "upgrade_url") if k in plan})
    return out
