"""Make the video of one print exactly as Kiln's servers planned it, and save it.

Runs as a program of its own, ``python -m kiln.print_video_maker <picture
folder>``, started by :mod:`kiln.print_videos` when a print ends.

Contract
--------
* :func:`make` sends the readings in the picture folder's record to Kiln's
  servers (:func:`kiln._pro_print_video_bridge.plan`: numbers, words and ids,
  never a picture or a name), with two numbers for each picture, made here,
  for how clear a look it is.  It carries out the plan that comes back, frame
  by frame, for each size named in ``make``, the file written with the plan's
  encode settings.
* Every word and mark in a video is a picture the plan served.  Pillow lays
  those pictures over the frames where and when the plan says, and writes no
  text of its own; the one picture made here is the part's own preview, which
  stays on this computer.  FFmpeg only encodes the finished pictures it is
  handed into an H.264 file.  Every program is started through
  :mod:`kiln.run_program`.
* The placeholders ``{design}``, ``{version}``, ``{date}``, ``{time}``,
  ``{folder}``, ``{path}`` and ``{n}`` in served names and sentences are filled on this
  computer in one pass of plain replacement; any other braces stay as
  written.  Nothing filled in is sent anywhere.
* A video is saved only inside :func:`kiln.print_videos.videos_root`, in the
  folder the plan names, under a name no file has: a name part that is empty,
  ``.``, ``..``, names a drive or holds a separator or a control character is
  refused, and an existing file is never replaced.
* The pictures are deleted, and only Kiln's own files in this print's folder,
  once every video asked for is saved and the plan says to.  With no plan, a
  plan that keeps them, or a video that could not be made, they stay, and the
  next print's start hands the folder back here.
* Nothing is made, written or asked on Kiln's shared server.  :func:`main`
  never raises.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: The H.264 encoders a video is written with, the first one the program has.
H264_ENCODERS = ("libx264", "libopenh264", "h264_videotoolbox", "h264_mf")
#: How long one encode may run, in seconds.
ENCODE_WAIT_S = 30 * 60.0
#: A served picture is at most this many times the frame's width or height.
MOST_PICTURE_SCALE = 4
#: The part's preview is drawn this many times its box, then made smaller.
PART_DRAWN_SCALE = 2
_COLOR = re.compile(r"#[0-9A-F]{6}")
_PLACEHOLDER = re.compile(r"\{(design|version|date|time|folder|path|n)\}")
_DATE_TOKENS = ("YYYY", "MMM", "mm", "D", "h", "A")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
#: The most names tried for one video when the plan counts upward.
MOST_NAMES_TRIED = 500

_LEARNED: dict[tuple[str, int, int], str | None] = {}

__all__ = ["H264_ENCODERS", "encoder", "fill", "main", "make", "when_words"]


# ---------------------------------------------------------------------------
# The program that writes the video
# ---------------------------------------------------------------------------


def encoder() -> tuple[str, str] | None:
    """``(program, encoder)`` that can write an H.264 video on this computer,
    or ``None``.  The program is Kiln's camera add-on's
    (:func:`kiln.camera_addon.ffmpeg_path`); what it can write is asked once
    per program file."""
    try:
        from kiln import camera_addon

        program = camera_addon.ffmpeg_path()
        if not program:
            return None
        stat = os.stat(program)
    except Exception:  # noqa: BLE001 -- no program found is no program
        return None
    key = (os.path.realpath(program), stat.st_mtime_ns, stat.st_size)
    if key not in _LEARNED:
        _LEARNED[key] = _h264_in(program)
    name = _LEARNED[key]
    return (program, name) if name else None


def _h264_in(program: str) -> str | None:
    from kiln import run_program

    try:
        listed = run_program.run(
            [program, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30,
        )
    except Exception:  # noqa: BLE001 -- a program that cannot say writes nothing
        logger.debug("print video maker: encoders not read", exc_info=True)
        return None
    names = set()
    for line in (listed.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0][:1] == "V" and parts[1] != "=":
            names.add(parts[1])
    return next((name for name in H264_ENCODERS if name in names), None)


# ---------------------------------------------------------------------------
# Filling served text
# ---------------------------------------------------------------------------


def fill(text: str, values: dict[str, str | None]) -> str:
    """*text* with each placeholder that has a value replaced, in one pass:
    a value is never read again for placeholders, and a placeholder with no
    value, or any other brace, stays as written."""

    def one(match: re.Match[str]) -> str:
        value = values.get(match.group(1))
        return match.group(0) if value is None else str(value)

    return _PLACEHOLDER.sub(one, text)


def when_words(pattern: str, when: datetime) -> str:
    """*when* written by a served date or time *pattern*: ``YYYY`` the year,
    ``MMM`` the month's first three letters in English, ``D`` the day with no
    leading zero, ``h`` the hour 1-12, ``mm`` the minutes with two digits,
    ``A`` ``AM`` or ``PM``; every other character as written."""
    values = {
        "YYYY": f"{when.year:04d}", "MMM": _MONTHS[when.month - 1], "mm": f"{when.minute:02d}",
        "D": str(when.day), "h": str(when.hour % 12 or 12), "A": "AM" if when.hour < 12 else "PM",
    }
    out, i = [], 0
    while i < len(pattern):
        token = next((t for t in _DATE_TOKENS if pattern.startswith(t, i)), None)
        if token is None:
            out.append(pattern[i])
            i += 1
        else:
            out.append(values[token])
            i += len(token)
    return "".join(out)


class Refused(ValueError):
    """A name the plan asks for that a video may not be saved under."""


def _name(pattern: str, values: dict[str, str | None], names: dict[str, Any]) -> str:
    """One folder or file name: filled, each served character replaced,
    trimmed, and checked."""
    text = fill(pattern, values)
    swap = names.get("replace_with", "")
    for ch in names.get("replace", ""):
        text = text.replace(ch, swap)
    text = text.strip(names.get("trim", ""))
    if (
        not text or text in (".", "..") or "/" in text or "\\" in text or os.sep in text
        or (os.altsep and os.altsep in text) or re.search(r"[\x00-\x1f\x7f]", text)
        or os.path.splitdrive(text)[0] or os.path.isabs(text)
    ):
        raise Refused("a name the plan asks for is not one a file can have")
    return text


def _name_values(record: dict[str, Any], names: dict[str, Any], *, cut: bool) -> dict[str, str | None]:
    when = datetime.fromtimestamp(float(record.get("ended_at") or record.get("started_at") or time.time()))
    design = str(record.get("design") or "Print")
    if cut:
        longest = int(names.get("longest") or len(design))
        design = design[:longest]
    version = record.get("version")
    return {
        "design": design,
        "version": str(version) if isinstance(version, int) and not isinstance(version, bool) else None,
        "date": when_words(names["date"]["pattern"], when),
        "time": when_words(names["time"]["pattern"], when),
    }


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------


def _pil() -> Any:
    from PIL import Image, ImageChops, ImageFilter

    return Image, ImageChops, ImageFilter


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _cut(picture: Any, size: dict[str, Any]) -> float:
    """How much of the picture's height or width a center crop to the
    frame's shape leaves out, from 0 to 1."""
    picture_shape, frame_shape = picture.width / picture.height, size["width"] / size["height"]
    return 1 - min(picture_shape, frame_shape) / max(picture_shape, frame_shape)


def _fitted(picture: Any, size: dict[str, Any]) -> Any:
    """The picture in the frame as the size's ``fit`` says: ``whole_picture``,
    all of it inside the frame, centered, the rest in the fill color;
    ``center_crop``, the largest centered window of it in the frame's shape,
    scaled to fill the frame; ``fill``, a center crop when it leaves out no
    more than the size's ``most_cut`` of the picture, else the whole picture."""
    Image, _, _ = _pil()
    width, height = size["width"], size["height"]
    crop = size["fit"] == "center_crop" or (
        size["fit"] == "fill" and _cut(picture, size) <= float(size.get("most_cut") or 0.0)
    )
    if crop:
        if picture.width * height > picture.height * width:
            window = (picture.height * width / height, float(picture.height))
        else:
            window = (float(picture.width), picture.width * height / width)
        left, top = (picture.width - window[0]) / 2, (picture.height - window[1]) / 2
        return picture.resize(
            (width, height), Image.Resampling.LANCZOS, box=(left, top, left + window[0], top + window[1]),
        )
    canvas = Image.new("RGB", (width, height), _rgb(size["fill"]))
    scale = min(width / picture.width, height / picture.height)
    shown = picture.resize(
        (max(1, int(round(picture.width * scale))), max(1, int(round(picture.height * scale)))),
        Image.Resampling.LANCZOS,
    )
    canvas.paste(shown, ((width - shown.width) // 2, (height - shown.height) // 2))
    return canvas


def _at(values: list[float], i: int) -> float:
    """A per-frame list's value at frame *i*; past its end, its last value."""
    return values[min(i, len(values) - 1)]


def _read_at(table: list[list[float]], value: float) -> float:
    """A table's answer at *value*: its end rows outside them, a straight
    line between two rows inside."""
    if value <= table[0][0]:
        return table[0][1]
    for (x0, y0), (x1, y1) in zip(table, table[1:], strict=False):
        if value <= x1:
            return y0 + (y1 - y0) * (value - x0) / (x1 - x0)
    return table[-1][1]


def _faded(picture: Any, opacity: float) -> Any:
    """*picture* shown *opacity* of the way."""
    if opacity >= 1:
        return picture
    out = picture.copy()
    out.putalpha(out.getchannel("A").point(lambda v: int(v * opacity)))
    return out


def _over(frame: Any, picture: Any, x: int, y: int) -> None:
    """Lay *picture* over *frame* (both with see-through) at ``(x, y)``;
    whatever falls outside the frame is left off."""
    Image, _, _ = _pil()
    layer = Image.new("RGBA", frame.size, (0, 0, 0, 0))
    layer.paste(picture, (int(x), int(y)))
    frame.alpha_composite(layer)


def served_pictures(pictures: dict[str, bytes], size: dict[str, Any]) -> dict[str, Any]:
    """The plan's pictures, opened.  A picture that does not open, or is more
    than :data:`MOST_PICTURE_SCALE` times the frame, makes the plan one that
    cannot be carried out."""
    Image, _, _ = _pil()
    opened = {}
    for name, data in pictures.items():
        picture = Image.open(io.BytesIO(data))
        if picture.width > MOST_PICTURE_SCALE * size["width"] or picture.height > MOST_PICTURE_SCALE * size["height"]:
            raise ValueError(f"the served picture {name} is too large")
        opened[name] = picture.convert("L" if picture.mode == "L" else "RGBA")
    return opened


def cut_out(still: Any, color: str) -> Any:
    """The part alone, from a preview drawn on the flat *color*: every pixel
    of exactly that color see-through, the rest kept, trimmed to the part.
    A preview that already stands alone (see-through around the part) is only
    trimmed.  ``None`` for a preview drawn on anything else."""
    Image, ImageChops, ImageFilter = _pil()
    if still.mode == "RGBA":
        box = still.getchannel("A").getbbox()
        return still.crop(box) if box else None
    still = still.convert("RGB")
    right, bottom = still.width - 1, still.height - 1
    if {still.getpixel(at) for at in ((0, 0), (right, 0), (0, bottom), (right, bottom))} != {_rgb(color)}:
        return None
    red, green, blue = ImageChops.difference(still, Image.new("RGB", still.size, _rgb(color))).split()
    differs = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    alpha = differs.point(lambda v: 255 if v else 0).filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(0.6))
    part = still.convert("RGBA")
    part.putalpha(alpha)
    box = alpha.getbbox()
    return part.crop(box) if box else None


def brightness(part: Any) -> float:
    """The middle brightness (0 to 255) of the part's own pixels."""
    counts = part.convert("RGB").convert("L").histogram(part.getchannel("A").point(lambda v: 255 if v > 128 else 0))
    half, seen = sum(counts) / 2, 0
    for level, count in enumerate(counts):
        seen += count
        if seen >= half:
            return float(level)
    return 255.0


class _Ending:
    """One size's ending, as the plan gives it.  *still* is the part's
    preview, when there is one; without it the card sits over *last*, the
    video's last picture with no mark on it, as faintly as the plan's
    ``last_picture`` says, under the picture it names as ``over`` stretched
    to the frame.  With no part, a layer sits at its ``x_without_part`` when
    it has one, else ``shift_without_part`` to the left of its ``x``."""

    def __init__(self, ending: dict[str, Any], pictures: dict[str, Any], size: dict[str, Any], still: Any,
                 last: Any = None) -> None:
        Image, ImageChops, ImageFilter = _pil()
        self.ending, self.pictures = ending, pictures
        self.width, self.height = size["width"], size["height"]
        frame = (self.width, self.height)
        base = Image.new("RGBA", frame, (*_rgb(ending["background"]), 255))
        self.part, self.part_at = None, (0, 0)
        self.shift = int(ending.get("shift_without_part") or 0)
        spec = ending.get("part")
        part = cut_out(still, spec["cut_color"]) if spec and still is not None else None
        if part is not None:
            bx, by, bw, bh = _share_box(spec["box"], size)
            ratio = min(bw / part.width, bh / part.height)
            part = part.resize(
                (max(1, int(part.width * ratio)), max(1, int(part.height * ratio))), Image.Resampling.LANCZOS,
            )
            bright = brightness(part)
            gamma = _read_at(spec["gamma_by_brightness"], bright) if spec.get("gamma_by_brightness") else 1.0
            if gamma != 1.0:
                curve = [round(255 * (v / 255) ** gamma) for v in range(256)]
                red, green, blue, alpha = part.split()
                part = Image.merge("RGBA", (red.point(curve), green.point(curve), blue.point(curve), alpha))
            px, py = bx + (bw - part.width) // 2, by + (bh - part.height) // 2
            for layer in spec.get("behind") or []:
                wide, tall, x, y = _behind_place(layer, part.width, part.height)
                picture = pictures[layer["picture"]].resize((wide, tall), Image.Resampling.BICUBIC)
                table = layer.get("opacity_by_brightness")
                _over(base, _faded(picture, _read_at(table, bright) if table else 1.0), px + x, py + y)
            self.part, self.part_at, self.shift = part, (px, py), 0
        base = base.convert("RGB")
        behind = ending.get("last_picture")
        if part is None and behind and last is not None:
            picture = last.convert("RGB")
            if picture.size != frame:
                picture = picture.resize(frame, Image.Resampling.LANCZOS)
            if behind.get("blur"):
                picture = picture.filter(ImageFilter.GaussianBlur(behind["blur"]))
            base = Image.blend(base, picture, behind["shown"])
            over = pictures.get(behind.get("over") or "")
            if over is not None:
                base = base.convert("RGBA")
                base.alpha_composite(over.convert("RGBA").resize(frame, Image.Resampling.BICUBIC))
                base = base.convert("RGB")
        grain = pictures.get(ending.get("grain") or "")
        if grain is not None:
            grain = grain.convert("L")
            tiled = Image.new("L", frame)
            for x in range(0, self.width, grain.width):
                for y in range(0, self.height, grain.height):
                    tiled.paste(grain, (x, y))
            base = ImageChops.add(base, Image.merge("RGB", (tiled, tiled, tiled)), 1, -128)
        self.base = base

    def frame(self, i: int) -> Any:
        """Frame *i* of the ending."""
        Image, _, _ = _pil()
        out = self.base.convert("RGBA")
        if self.part is not None:
            part, (x, y) = self.part, self.part_at
            scale = _at(self.ending["part"]["scale"], i)
            if abs(scale - 1) > 1e-3:
                grown = part.resize(
                    (max(1, round(part.width * scale)), max(1, round(part.height * scale))), Image.Resampling.BICUBIC,
                )
                x, y = round(x + (part.width - grown.width) / 2), round(y + (part.height - grown.height) / 2)
                part = grown
            _over(out, part, x, y)
        for layer in self.ending["layers"]:
            opacity = _at(layer["opacity"], i)
            if opacity <= 0:
                continue
            picture = self.pictures[layer["picture"]]
            shown = layer.get("shown_from_left")
            if shown is not None:
                wide = int(picture.width * _at(shown, i))
                if wide < 1:
                    continue
                picture = picture.crop((0, 0, wide, picture.height))
            x = layer["x"] - self.shift
            if self.part is None and layer.get("x_without_part") is not None:
                x = layer["x_without_part"]
            _over(out, _faded(picture, opacity), x,
                  layer["y"] + round((1 - opacity) * int(layer.get("rise") or 0)))
        return out.convert("RGB")

    def swept(self, last: Any, i: int) -> Any:
        """Frame *i* of the ending while *last*, the video's last picture, is
        still in it."""
        Image, _, _ = _pil()
        sweep = self.ending["sweep"]
        at = round(_at(sweep["y"], i))
        out = last.copy()
        if at < self.height:
            top = max(0, at)
            out.paste(self.frame(i).crop((0, top, self.width, self.height)), (0, top))
        line = self.pictures[sweep["picture"]]
        line = line.resize((self.width, line.height), Image.Resampling.NEAREST)
        out = out.convert("RGBA")
        _over(out, line, 0, at - line.height // 2)
        return out.convert("RGB")


def _behind_place(layer: dict[str, Any], width: int, height: int) -> tuple[int, int, int, int]:
    """``(width, height, x, y)`` of a picture under a part *width* x *height*,
    from the part's top left: as the layer's ``placed`` says (measured from a
    point of the part, in the part's width or its longer side both ways), or
    without one as its ``box`` says (in the part's own width and height)."""
    placed = layer.get("placed")
    if placed:
        unit = max(width, height) if placed["unit"] == "longer" else width
        return (
            max(1, int(placed["width"] * unit)), max(1, int(placed["height"] * unit)),
            int(placed["anchor_x"] * width + placed["x"] * unit), int(placed["anchor_y"] * height + placed["y"] * unit),
        )
    box = layer["box"]
    return (
        max(1, int(box["width"] * width)), max(1, int(box["height"] * height)),
        int(box["x"] * width), int(box["y"] * height),
    )


def _share_box(box: dict[str, Any], size: dict[str, Any]) -> tuple[int, int, int, int]:
    """A box given as fractions of the frame, in the frame's pixels:
    ``(x, y, width, height)``, inside the frame."""
    width, height = size["width"], size["height"]
    x = max(0, min(width - 1, int(round(box["x"] * width))))
    y = max(0, min(height - 1, int(round(box["y"] * height))))
    return (
        x, y,
        max(1, min(width - x, int(round(box["width"] * width)))),
        max(1, min(height - y, int(round(box["height"] * height)))),
    )


# ---------------------------------------------------------------------------
# The frames, in order, and the encode
# ---------------------------------------------------------------------------


def _frames_for(
    plan: dict[str, Any], size: dict[str, Any], folder: Path, files: dict[int, str],
    pictures: dict[str, Any], still: Any = None,
) -> Iterator[tuple[bytes, int]]:
    """``(raw RGB picture, how many frames it fills)``, in the plan's order.
    A picture that cannot be read shows the one before it."""
    Image, _, _ = _pil()
    frames = list(plan["frames"])
    corner = (plan.get("corner") or {}).get(size["name"])
    mark = pictures[corner["picture"]] if corner else None
    fitted: dict[int, Any] = {}
    shown, shown_as, run = None, None, 0
    clean = None  # the picture shown, with no mark over it
    for n, index in enumerate(frames):
        opacity = _at(corner["opacity"], n) if corner else 0.0
        if (index, opacity) == shown_as:
            run += 1
            continue
        if shown is not None:
            yield shown.tobytes(), run
            run = 0
        if index not in fitted:
            fitted.clear()
            try:
                with Image.open(folder / files[index]) as picture:
                    fitted[index] = _fitted(picture.convert("RGB"), size)
            except Exception:  # noqa: BLE001 -- an unreadable picture shows the one before it
                logger.debug("print video maker: picture %s unreadable", index, exc_info=True)
                if shown is None:
                    raise ValueError("the first picture of the video could not be read") from None
                run += 1
                continue
        frame = clean = fitted[index]
        if mark is not None and opacity > 0:
            frame = frame.convert("RGBA")
            _over(frame, _faded(mark, opacity), corner["x"], corner["y"])
            frame = frame.convert("RGB")
        shown, shown_as, run = frame, (index, opacity), 1
    if shown is None:
        raise ValueError("the first picture of the video could not be read")
    hold = int(round(plan["hold_seconds"] * plan["file_frame_rate"]))
    yield shown.tobytes(), run + hold
    ending = (plan.get("ending") or {}).get(size["name"])
    if not ending:
        return
    card = _Ending(ending, pictures, size, still, clean)
    crossing = len(ending["sweep"]["y"]) if ending.get("sweep") else 0
    last_card, held = None, 0
    for i in range(ending["frames"]):
        if i < crossing:
            yield card.swept(shown, i).tobytes(), 1
            continue
        drawn = card.frame(i).tobytes()
        if drawn == last_card:
            held += 1
            continue
        if last_card is not None:
            yield last_card, held
        last_card, held = drawn, 1
    if last_card is not None:
        yield last_card, held


#: How FFmpeg turns the frames' RGB into the file's YUV, and what the file
#: says it holds: BT.709, the standard for HD video, written and tagged, so
#: every player shows the colors the frames had.  Untagged, a player guesses,
#: and FFmpeg's own default (BT.601) shifts reds and greens on most of them.
COLOR_FILTER = (
    "scale=out_color_matrix=bt709:out_range=tv,"
    "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
)


def encode_frames(found: tuple[str, str], width: int, height: int, rate: Fraction | int, encode: dict[str, Any],
                  frames: Iterator[tuple[bytes, int]], out: Path, log: Path | None = None) -> None:
    """Hand ``(raw RGB frame, how many frames it fills)`` to FFmpeg through a
    pipe; it writes them at *out* as *encode* says: H.264 in an MP4, its pixel
    format, keyframes and fast start, colors as :data:`COLOR_FILTER`, and with
    libx264 its profile, level, quality, preset and rate limits.  Another
    H.264 encoder is given the maximum rate as its rate.  Every print video,
    Kiln's own and one made from another app's timelapse, is written here."""
    from kiln import run_program

    program, name = found
    rate = Fraction(rate)
    command = [
        program, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", f"{width}x{height}",
        "-framerate", str(rate), "-i", "pipe:0",
        "-vf", COLOR_FILTER,
        "-c:v", name, "-pix_fmt", encode["pixel_format"],
        "-g", str(max(1, int(round(encode["keyframe_seconds"] * float(rate))))),
    ]
    if name == "libx264":
        command += [
            "-profile:v", encode["profile"], "-level:v", encode["level"], "-crf", str(encode["crf"]),
            "-preset", encode["preset"], "-maxrate", f"{encode['max_rate_kbps']}k",
            "-bufsize", f"{encode['buffer_kbits']}k",
        ]
    else:
        command += ["-b:v", f"{encode['max_rate_kbps']}k"]
    if encode["faststart"]:
        command += ["-movflags", "+faststart"]
    command += ["-an", "-f", "mp4", str(out)]
    with open(log, "ab") if log is not None else open(os.devnull, "wb") as errors:
        proc = run_program.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errors)
        try:
            for data, repeat in frames:
                for _ in range(repeat):
                    proc.stdin.write(data)
            proc.stdin.close()
            code = proc.wait(timeout=ENCODE_WAIT_S)
        except BaseException:
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=10)
            raise
    if code != 0 or not out.is_file() or out.stat().st_size == 0:
        raise RuntimeError(f"the video was not written (FFmpeg answered {code})")


def _encode(found: tuple[str, str], size: dict[str, Any], plan: dict[str, Any],
            frames: Iterator[tuple[bytes, int]], out: Path, log: Path) -> None:
    """One print's video for one size, written by :func:`encode_frames`."""
    encode_frames(found, size["width"], size["height"], plan["file_frame_rate"], plan["encode"], frames, out, log)


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------


def _destination_folder(plan: dict[str, Any], values: dict[str, str | None]) -> Path:
    from kiln.print_videos import save_folder, videos_root

    folder = save_folder([_name(part, values, plan["names"]) for part in plan["folder"]])
    if not folder.resolve().is_relative_to(videos_root().resolve()):
        raise Refused("the plan names a folder outside the print videos folder")
    return folder


def _candidate_names(size: dict[str, Any], plan: dict[str, Any], values: dict[str, str | None]) -> Iterator[str]:
    names = plan["names"]
    yield _name(size["file_name"], values, names)
    yield _name(size["file_name_if_taken"], values, names)
    pattern = size.get("file_name_if_both_taken")
    if isinstance(pattern, str):
        first = int(names.get("count_from") or 2)
        for n in range(first, first + MOST_NAMES_TRIED):
            yield _name(pattern, {**values, "n": str(n)}, names)


def _place(made: Path, folder: Path, candidates: Iterator[str]) -> Path:
    """Move *made* into *folder* under the first candidate name no file has.
    The name is taken first, so nothing that is there is ever replaced."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in candidates:
        if not name.lower().endswith(".mp4"):
            raise Refused("the plan names a video file that is not an MP4")
        destination = folder / name
        try:
            handle = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        os.close(handle)
        try:
            os.replace(made, destination)
        except OSError:
            shutil.copyfile(made, destination)
            made.unlink()
        return destination
    raise Refused("every name the plan offers for this video is already taken")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _remember(saved: list[Path], record: dict[str, Any]) -> None:
    """Keep each saved video's place and fingerprint with the store."""
    from kiln.print_videos import _store

    with _store() as data:
        videos = data.setdefault("videos", [])
        for path in saved:
            videos.append({
                "path": str(path), "bytes": path.stat().st_size, "sha256": _sha256(path),
                "design_id": record.get("design_id"), "version_id": record.get("version_id"),
                "version": record.get("version"), "made_at": time.time(),
            })


def _delete_pictures(folder: Path, record: dict[str, Any]) -> None:
    """Delete this print's pictures and Kiln's own files beside them, and the
    folder once it is empty.  Only files Kiln named, inside the working folder."""
    from kiln.print_keeping import remove_kilns_own
    from kiln.print_videos import OWN_FILES, PICTURE_NAME, work_root

    roots = (str(work_root()),)
    _clear_part_view(folder)
    for path in folder.iterdir():
        name = path.name
        if PICTURE_NAME.fullmatch(name) or name in OWN_FILES or (name.startswith(".") and name.endswith((".part", ".tmp"))):
            remove_kilns_own(str(path), roots)
    with contextlib.suppress(OSError):
        folder.rmdir()


# ---------------------------------------------------------------------------
# The part's own picture, for the end card
# ---------------------------------------------------------------------------


def part_models(record: dict[str, Any]) -> list[Path]:
    """The models this print came from, on this computer, the best first: the
    models kept for the version printed
    (:func:`kiln.print_video_version.kept_models`), then the models Kiln keeps
    for the file being printed.  Empty when there are none."""
    found: list[Any] = []
    try:
        from kiln.print_video_version import kept_models

        found.extend(kept_models(record.get("design_id"), record.get("version_id")))
    except Exception:  # noqa: BLE001 -- a version that cannot be read has no model
        logger.debug("print video maker: the design's model was not found", exc_info=True)
    try:
        from kiln.monitor_twin import printed_files_for

        found.extend((printed_files_for(record.get("file_name")) or {}).get("models") or [])
    except Exception:  # noqa: BLE001 -- a file with no model on record leaves the card as words
        logger.debug("print video maker: the printed file's model was not found", exc_info=True)
    models: list[Path] = []
    for one in found:
        if one and Path(one).suffix.lower() in (".stl", ".3mf", ".obj") and Path(one).is_file() and Path(one) not in models:
            models.append(Path(one))
    return models


def part_still(models: list[Path], width: int, height: int, folder: Path, color: str = "",
               shading: list[list[float]] | None = None) -> Any:
    """The preview of the first of *models* that can be drawn, one whose file
    says more than one color before the rest: a part printed in four colors is
    shown in them even when another copy of its model is plain.  *shading*,
    the plan's table for the part, is handed to whichever draws it."""
    from kiln.print_video_colors import color_pieces, draw

    more = {"shading": shading} if shading else {}
    pieces = {model: color_pieces(model) for model in models}
    for model in sorted(models, key=lambda m: len({c for c, _ in pieces[m]}) < 2):
        if pieces[model]:
            still = _in_part_view(folder, lambda out, own=pieces[model]: draw(own, width, height, out, color, **more))
        else:
            still = part_picture(model, width, height, folder, color, **more)
        if still is not None:
            return still
    return None


def part_picture(model: Path, width: int, height: int, folder: Path, color: str = "",
                 shading: list[list[float]] | None = None) -> Any:
    """Kiln's standard preview of *model* at *width* x *height*, in *color*
    when one is given, drawn on this computer by :func:`kiln.model_visualizer.visualize_model` with no share
    link, in this print's picture folder and deleted there once read;
    ``None`` when none is drawn.  With *shading*, the plan's table, the part
    is drawn twice and shown as :func:`kiln.print_video_colors.relit` makes it,
    or plainly when that cannot be done."""
    from kiln.model_visualizer import visualize_model
    from kiln.print_video_colors import LIT, UNKNOWN, dimmed, relit

    def one(out: Path, shown: str) -> Any:
        Image, _, _ = _pil()
        said = visualize_model(
            str(model), output_dir=str(out), width=int(width), height=int(height), angles=["isometric"],
            color=shown, allow_stage=False, share_link=False,
        )
        for view in said.get("views") or []:
            path = view.get("path") if isinstance(view, dict) else None
            if path and Path(path).is_file():
                with Image.open(path) as picture:
                    return picture.convert("RGB").copy()
        return None

    def drawn(out: Path) -> Any:
        if shading:
            base = color if _COLOR.fullmatch(color.upper()) else UNKNOWN
            own, lit = one(out, dimmed(base)), one(out, LIT)
            shaded = relit(own, lit, shading) if own is not None and lit is not None else None
            if shaded is not None:
                return shaded
        return one(out, color)

    return _in_part_view(folder, drawn)


def _in_part_view(folder: Path, paint: Any) -> Any:
    """What *paint* draws in the part's own picture folder, which is emptied
    and gone afterwards; ``None`` when it draws nothing."""
    from kiln.print_videos import PART_VIEW

    out = folder / PART_VIEW
    if out.is_symlink():
        return None
    try:
        out.mkdir(exist_ok=True)
        return paint(out)
    except Exception:  # noqa: BLE001 -- no picture leaves the card as words
        logger.debug("print video maker: the part's picture was not drawn", exc_info=True)
        return None
    finally:
        _clear_part_view(folder)


def _clear_part_view(folder: Path) -> None:
    """Delete what was drawn in the part's picture folder, and the folder."""
    from kiln.print_keeping import remove_kilns_own
    from kiln.print_videos import PART_VIEW, work_root

    view = folder / PART_VIEW
    if not view.is_dir() or view.is_symlink():
        return
    for path in view.iterdir():
        if not path.is_symlink():
            remove_kilns_own(str(path), (str(work_root()),))
    with contextlib.suppress(OSError):
        view.rmdir()


# ---------------------------------------------------------------------------
# Making one print's video
# ---------------------------------------------------------------------------


def _say_next(record: dict[str, Any], block: dict[str, Any]) -> None:
    from kiln.print_videos import keep_for_next_reply

    unit = record.get("unit")
    if isinstance(unit, str) and unit:
        keep_for_next_reply(unit, "end", {"print_video": block.pop("kind"), "printer_name": record.get("printer_name"), **block})


def _ended(record: dict[str, Any]) -> str:
    """How the print ended: the print's settled record first, then what the
    printer said as the capture saw it end, else ``not_seen``."""
    from kiln.print_videos import ending_on_record

    on_record = ending_on_record(record.get("row_id"))
    if on_record:
        return on_record
    if record.get("stopped_by") in ("ended", "too_long") and record.get("ended") in ("finished", "failed", "canceled"):
        return str(record["ended"])
    return "not_seen"


#: The size of the small gray copy of each picture, in pixels.
_COMPARED_SIZE = (240, 135)
_NEARBY = 4
_STAYS_WITHIN, _DIFFERS_BY = 9, 22
_FEWEST_MEASURED, _LEAST_THAT_STAYS = 5, 0.05
_LIT = 30


def _measured(folder: Path, pictures: list[Any]) -> list[Any]:
    """*pictures*, each a copy with two numbers for how clear a look it is,
    ``covered`` and ``light``.  A picture that cannot be read carries neither,
    and neither does any when there is too little to go by."""
    import numpy as np

    Image, _, _ = _pil()

    def small(picture: Any) -> Any:
        try:
            with Image.open(folder / picture["file"]) as image:
                return np.asarray(image.convert("L").resize(_COMPARED_SIZE, Image.Resampling.BILINEAR), dtype=np.int16)
        except Exception:  # noqa: BLE001 -- an unreadable picture is measured past
            return None

    ordered = [p for p in pictures if isinstance(p, dict) and isinstance(p.get("file"), str)]
    ordered.sort(key=lambda p: (float(p.get("seconds") or 0.0), int(p.get("index") or 0)))
    read = [(p, gray) for p in ordered if (gray := small(p)) is not None]
    if len(read) < _FEWEST_MEASURED:
        return pictures
    grays = np.stack([gray for _, gray in read])
    usual, spread = [], []
    for i in range(len(grays)):
        start = max(0, min(i - _NEARBY, len(grays) - 2 * _NEARBY - 1))
        near = grays[start:start + 2 * _NEARBY + 1]
        middle = np.median(near, axis=0).astype(np.int16)
        usual.append(middle)
        spread.append(np.median(np.abs(near - middle), axis=0).astype(np.int16))
    stays = np.median(np.stack(spread), axis=0) < _STAYS_WITHIN
    if stays.mean() < _LEAST_THAT_STAYS:
        return pictures
    measured: dict[int, dict[str, float]] = {}
    for (picture, gray), middle in zip(read, usual, strict=True):
        lit = stays & (middle > _LIT)
        light = float(np.median((gray[lit] + 1.0) / (middle[lit] + 1.0))) if lit.any() else 1.0
        covered = float((np.abs(gray / light - middle) > _DIFFERS_BY)[stays].mean())
        measured[id(picture)] = {"covered": covered, "light": light}
    return [{**p, **measured.get(id(p), {})} if isinstance(p, dict) else p for p in pictures]


def make(folder: Path) -> dict[str, Any]:
    """Ask for this print's plan and carry it out.  Returns what was done."""
    from kiln import _pro_print_video_bridge as bridge
    from kiln.print_video_version import printed_another_shape
    from kiln.print_videos import printer_kept, read_record, work_root, write_record

    folder = Path(folder)
    root = work_root()
    if folder.resolve().parent != root.resolve():
        return {"done": "not_a_picture_folder"}
    record = read_record(folder)
    if record.get("state") not in ("ended", "waiting") or not isinstance(record.get("pictures"), list):
        return {"done": "not_ready"}
    unit = str(record.get("unit") or "")
    kept = printer_kept(unit) if unit else {}
    found = encoder()
    record["ended"] = _ended(record)
    if printed_another_shape(record):
        # The part was changed after that version was saved.  The video keeps
        # the design's name and shows what printed, with no version's number,
        # page or picture.
        record.update(version_id=None, version=None)
    plan, _miss = bridge.plan(
        pictures=_measured(folder, record["pictures"]), ended=record["ended"], camera=str(record.get("camera") or ""),
        printer_unit=unit, printer_model=str(record.get("printer_model") or ""),
        cached_answer=kept.get("answer") if kept.get("answer") in bridge.ANSWERS else "",
        helper="ready" if found else "missing", total_layers=record.get("total_layers"),
        print_seconds=record.get("print_seconds"),
        design_id=record.get("design_id") if record.get("send_design_id") else None,
        version_id=record.get("version_id") if record.get("send_design_id") else None,
        version=record.get("version"),
    )
    if plan is None:
        record["state"] = "waiting"
        missed = bridge.kept_if_missed(kept.get("if_missed")) or {}
        if missed.get("at_end") and not record.get("said_waiting"):
            record["said_waiting"] = True
            _say_next(record, {"kind": "said", "say": missed["at_end"]})
        write_record(folder, record)
        return {"done": "no_plan"}
    if not plan["make_video"]:
        if plan.get("say"):
            block = {"kind": "said", "say": plan["say"]}
            block.update({k: plan[k] for k in ("say_rule", "then") if plan.get(k)})
            _say_next(record, block)
        if plan["pictures_after"] == "delete":
            _delete_pictures(folder, record)
            return {"done": "no_video"}
        record["state"] = "waiting"
        write_record(folder, record)
        return {"done": "kept_for_later"}
    if found is None:
        record["state"] = "waiting"
        write_record(folder, record)
        return {"done": "no_program"}
    try:
        saved = _carry_out(folder, record, plan, found)
    except Exception:  # noqa: BLE001 -- the pictures stay for the next try
        logger.warning("print video maker: the video was not made", exc_info=True)
        record["state"] = "waiting"
        write_record(folder, record)
        return {"done": "not_made"}
    _remember(saved, record)
    values = {"path": str(saved[0]), "folder": str(saved[0].parent)}
    block: dict[str, Any] = {"kind": "saved", "say": fill(plan["ready"], values), "paths": [str(p) for p in saved]}
    block.update({k: plan[k] for k in ("mark_note", "required_tier", "upgrade_url") if plan.get(k)})
    _say_next(record, block)
    if plan["pictures_after"] == "delete":
        _delete_pictures(folder, record)
    else:
        record["state"] = "made"
        write_record(folder, record)
    return {"done": "made", "paths": [str(p) for p in saved]}


def _carry_out(folder: Path, record: dict[str, Any], plan: dict[str, Any], found: tuple[str, str]) -> list[Path]:
    """Every video the plan asks for, saved.  Raises when one cannot be."""
    from kiln.print_videos import PICTURE_NAME

    files = {
        p["index"]: p["file"] for p in record["pictures"]
        if isinstance(p, dict) and isinstance(p.get("file"), str) and PICTURE_NAME.fullmatch(p["file"])
    }
    if not all(index in files for index in plan["frames"]):
        raise ValueError("the plan names a picture this folder does not hold")
    named_values = _name_values(record, plan["names"], cut=True)
    destination = _destination_folder(plan, named_values)
    sizes = {size["name"]: size for size in plan["sizes"]}
    endings = plan.get("ending") or {}
    models = part_models(record) if any(ending.get("part") for ending in endings.values()) else []
    colors = record.get("colors") or []
    color = colors[0] if len(colors) == 1 and _COLOR.fullmatch(str(colors[0])) else ""
    saved: list[Path] = []
    for name in plan["make"]:
        size = sizes[name]
        place = (endings.get(name) or {}).get("part")
        still = None
        if place and models:
            _, _, width, height = _share_box(place["box"], size)
            still = part_still(models, PART_DRAWN_SCALE * width, PART_DRAWN_SCALE * height, folder, color,
                               place.get("shading"))
        shown = plan
        if still is None and (endings.get(name) or {}).get("card_needs_part") is True:
            # A card that is shown only with its part, and no part to show:
            # the video ends on its own last picture, held for the time the
            # card would have played too.
            card_seconds = endings[name]["frames"] / plan["file_frame_rate"]
            shown = {
                **plan, "hold_seconds": plan["hold_seconds"] + card_seconds,
                "ending": {key: value for key, value in endings.items() if key != name},
            }
        made = folder / f".video-{name}.part"
        _encode(found, size, shown,
                _frames_for(shown, size, folder, files, served_pictures(plan["pictures"], size), still), made,
                folder / "maker.log")
        saved.append(_place(made, destination, _candidate_names(size, plan, named_values)))
    return saved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kiln.print_video_maker")
    parser.add_argument("folder")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    folder = Path(args.folder)
    pid_file = folder / "maker.pid"
    try:
        from kiln.print_videos import _enabled

        if not _enabled():
            return 0
        with contextlib.suppress(OSError, AttributeError):
            os.nice(10)
        with contextlib.suppress(OSError):
            pid_file.write_text(str(os.getpid()), encoding="utf-8")
        done = make(folder)
        logger.info("print video for %s: %s", folder.name, done.get("done"))
        return 0
    except Exception:  # noqa: BLE001 -- the pictures stay for the next try
        logger.warning("print video maker stopped", exc_info=True)
        return 0
    finally:
        with contextlib.suppress(OSError):
            if pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()


if __name__ == "__main__":
    sys.exit(main())
