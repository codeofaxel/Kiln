"""Ask Kiln's servers about the video of one print made on this computer.

Two asks, each made by Kiln on its own and never by the person:

* :func:`ask` as a print starts: whether to show the person a question,
  whether to take pictures of this print, and how;
* :func:`plan` once the print has ended: how to make its video from the
  pictures this computer took, with the finished pictures laid over them.

Contract
--------
* What is sent is numbers and words read on this computer, every value
  through the outbound guard (an ask the person never made).  No picture, no
  video, no file or design name and no path is ever sent.
* A reply is kept only when it has the shape this module states
  (:func:`checked_ask`, :func:`checked_plan`), and only the fields named
  there are kept.  A reply in any other shape is no answer.
* Each ask returns ``(reply, None)`` or ``(None, miss)``, the miss being a
  :class:`kiln.served_answer.Miss`.  After the servers fail to answer, asks
  are left alone for :data:`SERVICE_BACKOFF_S` seconds.  Never raises.
"""

from __future__ import annotations

import base64
import binascii
import logging
import math
import re
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

#: The served door.
WIRE_TOOL = "print_video_plan"
#: How long each ask waits for an answer, in seconds.
ASK_WAIT_S = 10.0
PLAN_WAIT_S = 60.0
#: After the servers fail to answer, how long asks are left alone.
SERVICE_BACKOFF_S = 300.0
_service_down_until = 0.0
_service_down_miss: Any = None

__all__ = [
    "ANSWERS",
    "ASK_WAIT_S",
    "CAMERAS",
    "LOOK_KEYS",
    "ENDINGS",
    "PLAN_WAIT_S",
    "SAID",
    "SERVICE_BACKOFF_S",
    "WIRE_TOOL",
    "ask",
    "checked_ask",
    "checked_plan",
    "plan",
]


# ---------------------------------------------------------------------------
# The contract's words and shapes.  Every check of a reply lives here.
# ---------------------------------------------------------------------------

#: Which camera Kiln can get pictures from for a printer right now.
CAMERAS = ("built_in", "own", "unreachable", "none")
#: The cameras a video is made from.
FILMING = ("built_in", "own")
#: When the courier asks: a print is starting, or the person just answered.
MOMENTS = ("start", "answered")
#: Whether this computer has the program that writes a video.
HELPER = ("ready", "missing")
#: The answer Kiln's servers last gave for one printer.
ANSWERS = ("", "asked", "yes", "not_now", "never", "applied")
#: The answers a person picks from.
CHOICES = ("yes", "not_now", "never")
#: The once-only lines this computer keeps as said, per printer.
SAID = ("unreachable", "helper")
#: How a print ended.
ENDINGS = ("finished", "failed", "canceled", "not_seen")
#: What happens to a print's pictures once its plan is carried out.
AFTERWARDS = ("delete", "keep")
#: A printer, as :func:`kiln.bench.unit_of` names it.
UNIT = re.compile(r"[0-9a-f]{32}")

_SENTENCE_MAX = 600
_LABEL_MAX = 120
_CALL_MAX = 900
_MOST_CHOICES = 6
_MOST_SIZES = 8
_MOST_FOLDER_PARTS = 8
#: The most pictures this computer keeps and sends for one print.
_MOST_PICTURES = 12_000
#: A video needs two frames; the ceiling only keeps an unreadable plan from
#: running for hours.
_FEWEST_FRAMES = 2
_MOST_FRAMES = 100_000
_LONGEST_SIDE = 7680
_SHORTEST_SIDE = 16
#: Served pictures: how many, how large each is as sent, and how many frames
#: or layers an ending may name.
_MOST_SERVED_PICTURES = 48
_MOST_PICTURE_CHARS = 3 * 1024 * 1024
_MOST_ENDING_FRAMES = 1800
_MOST_LAYERS = 24
_PNG = b"\x89PNG\r\n\x1a\n"
_HEX_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")
_NAME_WORD = re.compile(r"[a-z][a-z0-9_]{0,31}")
_CALL = re.compile(r"[a-z_]{3,64}\(")
_LEVEL = re.compile(r"[1-6](?:\.[0-9])?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class _Bad(ValueError):
    """A reply field not in the contract's shape."""


Reader = Callable[[Any], Any]


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise _Bad("not a yes or no")


def _no(value: Any) -> bool:
    if value is False:
        return value
    raise _Bad("not a no")


def _sentence(limit: int = _SENTENCE_MAX) -> Reader:
    """Words for a person: a string, its spacing made single, 1..*limit* long."""

    def read(value: Any) -> str:
        if not isinstance(value, str):
            raise _Bad("not words")
        text = " ".join(value.split())
        if not 0 < len(text) <= limit:
            raise _Bad("words of the wrong length")
        return text

    return read


def _line(limit: int) -> Reader:
    """A one-line text kept exactly as sent (a pattern, a mark), 1..*limit* long."""

    def read(value: Any) -> str:
        if not isinstance(value, str) or not 0 < len(value) <= limit or _CONTROL.search(value):
            raise _Bad("not one line of text")
        return value

    return read


def _text(limit: int) -> Reader:
    """Any text up to *limit* characters, kept as sent."""

    def read(value: Any) -> str:
        if not isinstance(value, str) or not 0 < len(value) <= limit:
            raise _Bad("not text")
        return value

    return read


def _chars(limit: int) -> Reader:
    """A set of characters, possibly empty, as one string."""

    def read(value: Any) -> str:
        if not isinstance(value, str) or len(value) > limit or _CONTROL.search(value):
            raise _Bad("not a set of characters")
        return value

    return read


def _word(*allowed: str) -> Reader:
    def read(value: Any) -> str:
        if isinstance(value, str) and value in allowed:
            return value
        raise _Bad("not one of the contract's words")

    return read


def _pattern(regex: re.Pattern[str]) -> Reader:
    def read(value: Any) -> str:
        if isinstance(value, str) and regex.fullmatch(value):
            return value
        raise _Bad("not in the expected form")

    return read


_name_word = _pattern(_NAME_WORD)


def _call(value: Any) -> str:
    """A call an agent makes, written ``tool(name=value, ...)``."""
    text = _line(_CALL_MAX)(value)
    if not _CALL.match(text) or not text.endswith(")"):
        raise _Bad("not a call")
    return text


def _whole(low: int, high: int) -> Reader:
    def read(value: Any) -> int:
        if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
            return int(value)
        raise _Bad("not a whole number in range")

    return read


def _even(value: Any) -> int:
    side = _whole(_SHORTEST_SIDE, _LONGEST_SIDE)(value)
    if side % 2:
        raise _Bad("not an even number of pixels")
    return side


def _number(low: float, high: float) -> Reader:
    def read(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _Bad("not a number")
        number = float(value)
        if not math.isfinite(number) or not low <= number <= high:
            raise _Bad("a number out of range")
        return number

    return read


def _color(value: Any) -> str:
    if isinstance(value, str) and _HEX_COLOR.fullmatch(value):
        return value.upper()
    raise _Bad("not a color")


def _link(value: Any) -> str:
    if isinstance(value, str) and value.startswith("https://") and len(value) <= 300 and not _CONTROL.search(value):
        return value
    raise _Bad("not a link")


def _list_of(reader: Reader, low: int, high: int) -> Reader:
    def read(value: Any) -> list[Any]:
        if not isinstance(value, list) or not low <= len(value) <= high:
            raise _Bad("a list of the wrong length")
        return [reader(item) for item in value]

    return read


def _mapping_of(key: Reader, item: Reader, low: int, high: int) -> Reader:
    def read(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict) or not low <= len(value) <= high:
            raise _Bad("a mapping of the wrong size")
        return {key(k): item(v) for k, v in value.items()}

    return read


def _maybe(reader: Reader) -> Reader:
    """*reader*, or ``None`` sent as it is."""

    def read(value: Any) -> Any:
        return None if value is None else reader(value)

    return read


def _record(fields: dict[str, tuple[Reader, bool]]) -> Reader:
    """A dict holding exactly the named fields that came, each read by its
    reader; a required field missing makes the whole record unreadable."""

    def read(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise _Bad("not a record")
        out: dict[str, Any] = {}
        for name, (reader, required) in fields.items():
            if name in value:
                out[name] = reader(value[name])
            elif required:
                raise _Bad(f"no {name}")
        return out

    return read


def _file_pattern(value: Any) -> str:
    """A file name pattern for a video: one line, ending in ``.mp4``."""
    text = _line(255)(value)
    if not text.lower().endswith(".mp4"):
        raise _Bad("not a video file name")
    return text


_CHOICE = _record({
    "answer": (_word(*CHOICES), True),
    "label": (_sentence(_LABEL_MAX), True),
    "call": (_call, True),
    "then": (_call, False),
})
_QUESTION = _record({
    "text": (_sentence(), True),
    "detail": (_sentence(), True),
    "where": (_sentence(), True),
    "mark": (_sentence(), True),
    "rule": (_sentence(), True),
    "choices": (_list_of(_CHOICE, 1, _MOST_CHOICES), True),
})
_CAPTURE = _record({
    "each_layer": (_bool, True),
    "poll_seconds": (_number(0.5, 60.0), False),
    "every_seconds_without_layers": (_whole(1, 3600), True),
    "looks_each_layer": (_whole(1, 60), False),
    "seconds_between_looks": (_whole(1, 3600), False),
    "most_pictures": (_whole(2, _MOST_PICTURES), True),
    "keep_one_in": (_whole(2, 1000), True),
    "color_at": (_list_of(_whole(1, _MOST_PICTURES), 0, 64), False),
    "least_free_mb": (_whole(1, 10**7), True),
    "said_when_disk_low": (_sentence(), False),
})
_IF_MISSED = _record({
    "record": (_bool, True),
    "at_start": (_maybe(_sentence()), False),
    "at_end": (_maybe(_sentence()), False),
})


def _shot_name(value: Any) -> str:
    """The first picture's file name, without its extension: one plain name."""
    text = _line(80)(value)
    if text.startswith(".") or any(c in text for c in "/\\:"):
        raise _Bad("not a plain file name")
    return text


_FIRST_PICTURE = _record({
    "say": (_sentence(), True),
    "say_if_none": (_sentence(), True),
    "replaces": (_sentence(), True),
    "file_name": (_shot_name, True),
})

_ASK_REPLY = _record({
    "ask": (_bool, True),
    "record": (_bool, True),
    "answer": (_word(*ANSWERS), False),
    "if_missed": (_IF_MISSED, False),
    "question": (_QUESTION, False),
    "capture": (_CAPTURE, False),
    "say": (_sentence(), False),
    "keep": (_word(*SAID), False),
    "say_rule": (_sentence(), False),
    "then": (_call, False),
    "first_picture": (_FIRST_PICTURE, False),
    "own_recording": (_bool, False),
})

_SIZE = _record({
    "name": (_name_word, True),
    "width": (_even, True),
    "height": (_even, True),
    "fit": (_word("whole_picture", "center_crop", "fill"), True),
    "fill": (_color, True),
    "most_cut": (_number(0.0, 0.5), False),
    "file_name": (_file_pattern, True),
    "file_name_if_taken": (_file_pattern, True),
    "file_name_if_both_taken": (_file_pattern, False),
})
#: A part of the frame, as fractions of its width and height.
_SHARE_BOX = _record({
    "x": (_number(0.0, 1.0), True),
    "y": (_number(0.0, 1.0), True),
    "width": (_number(0.0, 1.0), True),
    "height": (_number(0.0, 1.0), True),
})


def _pair(value: Any) -> list[float]:
    """One row of a table: a brightness (0 to 255) and the value read at it."""
    if not isinstance(value, list) or len(value) != 2:
        raise _Bad("not a table row")
    return [_number(0.0, 255.0)(value[0]), _number(0.0, 10.0)(value[1])]


def _table(value: Any) -> list[list[float]]:
    """A table read against a brightness: its rows in rising order."""
    rows = _list_of(_pair, 2, 16)(value)
    if any(later[0] <= earlier[0] for earlier, later in zip(rows, rows[1:], strict=False)):
        raise _Bad("a table out of order")
    return rows


_PLACE = _whole(-_LONGEST_SIDE, 2 * _LONGEST_SIDE)
#: One value per frame; a list that ends early holds its last value.
_PER_FRAME = _list_of(_number(0.0, 1.0), 1, _MOST_ENDING_FRAMES)
#: A served picture laid over the frame at a place, shown as much as its
#: per-frame ``opacity`` says.
_PLACED = _record({
    "picture": (_name_word, True),
    "x": (_PLACE, True),
    "y": (_PLACE, True),
    "opacity": (_PER_FRAME, True),
    "rise": (_whole(0, 1000), False),
    "shown_from_left": (_PER_FRAME, False),
    "x_without_part": (_PLACE, False),
})
#: A box measured in the part's own width and height, from its top left.
_PART_RELATIVE = _record({
    "x": (_number(-20.0, 20.0), True),
    "y": (_number(-20.0, 20.0), True),
    "width": (_number(0.01, 40.0), True),
    "height": (_number(0.01, 40.0), True),
})
#: A box measured from a point of the part (``anchor_x`` and ``anchor_y``,
#: shares of its width and height) in one unit both ways: the part's width,
#: or its longer side.
_PART_ANCHORED = _record({
    "anchor_x": (_number(0.0, 1.0), True),
    "anchor_y": (_number(0.0, 1.0), True),
    "unit": (_word("width", "longer"), True),
    "x": (_number(-20.0, 20.0), True),
    "y": (_number(-20.0, 20.0), True),
    "width": (_number(0.01, 40.0), True),
    "height": (_number(0.01, 40.0), True),
})
_BEHIND = _record({
    "picture": (_name_word, True),
    "box": (_PART_RELATIVE, True),
    "placed": (_PART_ANCHORED, False),
    "opacity_by_brightness": (_table, False),
})
_PART = _record({
    "box": (_SHARE_BOX, True),
    "cut_color": (_color, True),
    "scale": (_list_of(_number(0.5, 2.0), 1, _MOST_ENDING_FRAMES), True),
    "gamma_by_brightness": (_table, False),
    "behind": (_list_of(_BEHIND, 0, 8), False),
    "shading": (_table, False),
})
_SWEEP = _record({
    "picture": (_name_word, True),
    "y": (_list_of(_number(-float(_LONGEST_SIDE), 2.0 * _LONGEST_SIDE), 1, _MOST_ENDING_FRAMES), True),
})
#: The video's own last picture behind a card that shows no part: how much of
#: it shows over the card's color, and how far it is blurred, in pixels.
_LAST_PICTURE = _record({
    "shown": (_number(0.0, 1.0), True),
    "blur": (_number(0.0, 200.0), False),
    "over": (_name_word, False),
})
_ENDING = _record({
    "frames": (_whole(1, _MOST_ENDING_FRAMES), True),
    "background": (_color, True),
    "grain": (_name_word, False),
    "sweep": (_SWEEP, False),
    "part": (_PART, False),
    "last_picture": (_LAST_PICTURE, False),
    "layers": (_list_of(_PLACED, 0, _MOST_LAYERS), True),
    "shift_without_part": (_PLACE, False),
    # True: the card is shown only with the part's picture; with no model of
    # the part on this computer the video ends on its own last picture.
    "card_needs_part": (_bool, False),
})


def _picture(value: Any) -> bytes:
    """A served picture: PNG bytes, sent as base64 text."""
    try:
        data = base64.b64decode(_text(_MOST_PICTURE_CHARS)(value), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise _Bad("not a picture") from exc
    if not data.startswith(_PNG):
        raise _Bad("not a PNG picture")
    return data


_ENCODE = _record({
    "codec": (_word("h264"), True),
    "profile": (_name_word, True),
    "level": (_pattern(_LEVEL), True),
    "pixel_format": (_name_word, True),
    "crf": (_whole(0, 51), True),
    "preset": (_name_word, True),
    "max_rate_kbps": (_whole(1, 1_000_000), True),
    "buffer_kbits": (_whole(1, 2_000_000), True),
    "keyframe_seconds": (_number(0.1, 60.0), True),
    "faststart": (_bool, True),
    "audio": (_no, True),
})
_WHEN = _record({"pattern": (_line(40), True), "example": (_line(40), False)})
_NAMES = _record({
    "date": (_WHEN, True),
    "time": (_WHEN, True),
    "count_from": (_whole(0, 10**6), False),
    "replace": (_chars(64), True),
    "replace_with": (_chars(4), True),
    "trim": (_chars(16), False),
    "longest": (_whole(1, 255), True),
})
_MADE_PLAN = _record({
    "frames": (_list_of(_whole(0, 10**9), _FEWEST_FRAMES, _MOST_FRAMES), True),
    "file_frame_rate": (_whole(1, 240), True),
    "build_seconds": (_number(0.0, 600.0), False),
    "hold_seconds": (_number(0.0, 60.0), True),
    "sizes": (_list_of(_SIZE, 1, _MOST_SIZES), True),
    "make": (_list_of(_name_word, 1, _MOST_SIZES), True),
    "corner": (_maybe(_mapping_of(_name_word, _PLACED, 1, _MOST_SIZES)), True),
    "ending": (_maybe(_mapping_of(_name_word, _ENDING, 1, _MOST_SIZES)), True),
    "pictures": (_mapping_of(_name_word, _picture, 0, _MOST_SERVED_PICTURES), True),
    "encode": (_ENCODE, True),
    "folder": (_list_of(_line(255), 1, _MOST_FOLDER_PARTS), True),
    "names": (_NAMES, True),
    "ready": (_sentence(), True),
    "pictures_after": (_word(*AFTERWARDS), True),
    "mark_note": (_sentence(), False),
    "required_tier": (_name_word, False),
    "upgrade_url": (_link, False),
    "owned": (_bool, False),
})
_NO_PLAN = _record({
    "pictures_after": (_word(*AFTERWARDS), True),
    "say": (_sentence(), False),
    "say_rule": (_sentence(), False),
    "then": (_call, False),
})

def _answered(reply: Any, step: str) -> bool:
    return (
        isinstance(reply, dict)
        and reply.get("success") is True
        and reply.get("status") == "ok"
        and reply.get("step") == step
    )


def checked_ask(reply: Any) -> dict[str, Any] | None:
    """The ``ask`` reply as this computer keeps it, or ``None`` when it is
    not in the contract's shape.  A reply that asks names its question, and
    one that records names how."""
    if not _answered(reply, "ask"):
        return None
    try:
        out = _ASK_REPLY(reply)
    except _Bad:
        logger.debug("print video: an ask reply not in the contract's shape", exc_info=True)
        return None
    if out["ask"] and "question" not in out:
        return None
    if out["record"] and "capture" not in out:
        return None
    missed = out.get("if_missed")
    if missed is not None and missed["record"] and "capture" not in out:
        return None
    return out


def checked_plan(reply: Any, sent_indices: set[int] | frozenset[int]) -> dict[str, Any] | None:
    """The ``plan`` reply as this computer keeps it, or ``None`` when it is
    not in the contract's shape: every frame one of *sent_indices*, every
    size to make one of the sizes named, the corner and the ending given only
    for sizes named, and every picture they name one that was served (kept
    as PNG bytes)."""
    if not _answered(reply, "plan") or not isinstance(reply.get("make_video"), bool):
        return None
    try:
        if not reply["make_video"]:
            return {"make_video": False, **_NO_PLAN(reply)}
        out = _MADE_PLAN(reply)
    except _Bad:
        logger.debug("print video: a plan reply not in the contract's shape", exc_info=True)
        return None
    named = {size["name"] for size in out["sizes"]}
    if len(named) != len(out["sizes"]) or not set(out["make"]) <= named:
        return None
    if not set(out["frames"]) <= set(sent_indices):
        return None
    wanted: set[str] = set()
    for placed in (out["corner"] or {}).values():
        wanted.add(placed["picture"])
    for ending in (out["ending"] or {}).values():
        wanted.update(layer["picture"] for layer in ending["layers"])
        wanted.update(ending[key] for key in ("grain",) if key in ending)
        if "sweep" in ending:
            wanted.add(ending["sweep"]["picture"])
        wanted.update(layer["picture"] for layer in ending.get("part", {}).get("behind", []))
        if (ending.get("last_picture") or {}).get("over"):
            wanted.add(ending["last_picture"]["over"])
    if not set(out["corner"] or {}) <= named or not set(out["ending"] or {}) <= named:
        return None
    if not wanted <= set(out["pictures"]):
        return None
    return {"make_video": True, **out}


def kept_capture(value: Any) -> dict[str, Any] | None:
    """A ``capture`` block kept on this computer, read again as a reply's is, or ``None``."""
    try:
        return _CAPTURE(value)
    except _Bad:
        return None


def kept_if_missed(value: Any) -> dict[str, Any] | None:
    """An ``if_missed`` block kept on this computer, read again as a reply's is, or ``None``."""
    try:
        return _IF_MISSED(value)
    except _Bad:
        return None


# ---------------------------------------------------------------------------
# The asks
# ---------------------------------------------------------------------------


def _served(step: str, wait: float, fields: dict[str, Any]) -> tuple[dict[str, Any] | None, Any]:
    """The raw answer to one step, or ``(None, miss)``."""
    global _service_down_until, _service_down_miss
    from kiln.served_answer import Miss, classify_answer, classify_transport_error

    if time.monotonic() < _service_down_until:
        return None, _service_down_miss or Miss("unanswered", detail="asked again later")
    try:
        from kiln.server import _pro_api_call
    except Exception:  # noqa: BLE001 -- an install that cannot open the served door asks nothing
        return None, Miss("unanswered", detail="the served door could not be opened on this install")
    try:
        answer = _pro_api_call(WIRE_TOOL, _timeout=wait, _asked_by_user=False, step=step, **fields)
    except Exception as exc:  # noqa: BLE001 -- the network is a miss, never a failure of the print
        logger.debug("print video: %s not served", step, exc_info=True)
        miss = classify_transport_error(exc)
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        _service_down_miss = miss
        return None, miss
    miss = classify_answer(answer)
    if miss is not None:
        if isinstance(answer, dict) and answer.get("code") == "SERVER_UNREACHABLE":
            _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
            _service_down_miss = miss
        return None, miss
    return answer, None


def _unshaped() -> Any:
    from kiln.served_answer import Miss

    return Miss("unanswered", detail="an answer not in the contract's shape")


def _not_asked() -> Any:
    from kiln.served_answer import Miss

    return Miss("unanswered", detail="not asked: a reading outside the contract's words")


def _model(value: Any) -> str:
    return value.strip().lower()[:80] if isinstance(value, str) else ""


def ask(
    *, printer_unit: str, camera: str, printer_model: str = "", helper: str = "ready",
    camera_needs_helper: bool = False, said: list[str] | None = None, cached_answer: str = "",
    moment: str = "start", own_recording: bool = False,
) -> tuple[dict[str, Any] | None, Any]:
    """Step ``ask``: ``(reply, None)`` with the reply as :func:`checked_ask`
    keeps it, or ``(None, miss)``.  *moment* is ``start`` (a print is
    starting) or ``answered`` (the person just answered the question while
    the print it was asked about still runs).  *own_recording*: a start can
    ask this printer to record its own video; the reply's field of that name
    says whether a yes to videos turns it on."""
    said_words = sorted({w for w in (said or []) if w in SAID})
    if (
        camera not in CAMERAS or helper not in HELPER or cached_answer not in ANSWERS
        or not (isinstance(printer_unit, str) and UNIT.fullmatch(printer_unit))
        or moment not in MOMENTS
    ):
        return None, _not_asked()
    sent = {
        "printer_unit": printer_unit, "printer_model": _model(printer_model), "camera": camera,
        "helper": helper, "camera_needs_helper": camera_needs_helper is True, "said": said_words,
        "cached_answer": cached_answer,
    }
    if moment != "start":
        sent["moment"] = moment
    if own_recording is True:
        sent["own_recording"] = True
    reply, miss = _served("ask", ASK_WAIT_S, sent)
    if reply is None:
        return None, miss
    kept = checked_ask(reply)
    return (kept, None) if kept is not None else (None, _unshaped())


#: The two numbers :mod:`kiln.print_video_maker` gives each picture, each with
#: the most it can be.
LOOK_KEYS = {"covered": 1.0, "light": 10.0}


def _looks(picture: dict[str, Any]) -> dict[str, float]:
    """A picture's two measures when both are numbers in range."""
    values = {key: picture.get(key) for key in LOOK_KEYS}
    if not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0.0 <= v <= LOOK_KEYS[key]
        for key, v in values.items()
    ):
        return {}
    return {key: round(float(v), 4) for key, v in values.items()}


def readings(pictures: list[Any]) -> list[dict[str, Any]]:
    """The pictures as they are sent: index, layer, seconds and, when
    measured, how clear a look at the print it is; numbers only."""
    out = []
    for picture in pictures[:_MOST_PICTURES]:
        if not isinstance(picture, dict):
            continue
        index, layer, seconds = picture.get("index"), picture.get("layer"), picture.get("seconds")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            continue
        if not (layer is None or (isinstance(layer, int) and not isinstance(layer, bool) and layer >= 0)):
            layer = None
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
            continue
        out.append({
            "index": index, "layer": layer, "seconds": round(max(0.0, float(seconds)), 3), **_looks(picture),
        })
    return out


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def plan(
    *, pictures: list[Any], ended: str, camera: str, printer_unit: str, printer_model: str = "",
    cached_answer: str = "", helper: str = "ready", total_layers: Any = None, design_id: Any = None,
    version: Any = None, print_seconds: Any = None, version_id: Any = None,
) -> tuple[dict[str, Any] | None, Any]:
    """Step ``plan`` for a print that has ended: ``(reply, None)`` with the
    reply as :func:`checked_plan` keeps it, or ``(None, miss)``.  A version's
    id is sent only beside its design's id."""
    sent = readings(pictures)
    if (
        ended not in ENDINGS or camera not in FILMING or helper not in HELPER or cached_answer not in ANSWERS
        or not (isinstance(printer_unit, str) and UNIT.fullmatch(printer_unit))
    ):
        return None, _not_asked()
    fields: dict[str, Any] = {
        "pictures": sent, "ended": ended, "camera": camera, "printer_unit": printer_unit,
        "printer_model": _model(printer_model), "cached_answer": cached_answer, "helper": helper,
        "total_layers": _count(total_layers),
        "design_id": design_id.strip() if isinstance(design_id, str) and design_id.strip() else None,
        "version": _count(version),
    }
    fields["version_id"] = (
        version_id.strip() if fields["design_id"] and isinstance(version_id, str) and version_id.strip() else None
    )
    if isinstance(print_seconds, (int, float)) and not isinstance(print_seconds, bool) and math.isfinite(print_seconds):
        fields["print_seconds"] = round(max(0.0, float(print_seconds)), 1)
    reply, miss = _served("plan", PLAN_WAIT_S, fields)
    if reply is None:
        return None, miss
    kept = checked_plan(reply, {r["index"] for r in sent})
    return (kept, None) if kept is not None else (None, _unshaped())


def _reset_for_tests() -> None:
    global _service_down_until, _service_down_miss
    _service_down_until = 0.0
    _service_down_miss = None
