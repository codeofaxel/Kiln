"""The color a print file is shown in: the spool it will print from, when
Kiln can tell.

One answer for every look at a print before it starts (the still pictures,
the terminal's showing, the inline stage's ``tint``):

* a print of one filament is shown in the loaded spool the start feeds it
  from, read from the printer when it answers within a short wait;
* a print of several filaments shows each part in the spool that feeds it,
  when the feed is known;
* with no printer read, a part is shown in the color its make was asked
  for, or the colors its file states;
* otherwise in Kiln's neutral gray, never in a color the slicer filled in.

Each answer carries a few plain words saying which it is.  Never raises.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import logging
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

#: How long a showing waits for the printer to say what is loaded.
SPOOL_READ_WAIT_S = 2.0

#: Kiln's neutral preview gray, for a filament whose spool is not known.
NEUTRAL = "#AAAAAA"


@dataclass(frozen=True)
class ShownIn:
    """What the part is shown in, and the words that say so."""

    #: ``#rrggbb`` for a print of one filament; ``None`` to draw it in the
    #: stage's own gray, or in *recolor*'s colors.
    color: str | None = None
    #: Each color the file states (``#rrggbb``, upper case) to the one it is
    #: shown in.
    recolor: dict[str, str] = field(default_factory=dict)
    said: str = ""
    #: For several filaments, the color each is shown in, in the file's order.
    filaments: tuple[str, ...] = ()
    #: The print is all one filament, so the part is drawn in one color.
    one: bool = False


def _hex(value: str | None) -> str | None:
    text = str(value or "").strip().lstrip("#")
    return f"#{text.upper()}" if len(text) == 6 else None


def _spool_words(tray: Any) -> str:
    """``the orange PLA loaded in slot A1``."""
    from kiln.ams_routing import UNREAD_MATERIAL, _color_name

    material = "filament" if tray.material == UNREAD_MATERIAL else tray.material
    return f"the {_color_name(str(tray.hex6).lstrip('#').upper())} {material} loaded in {tray.where}"


@dataclass(frozen=True)
class Start:
    """The start a preview is for: the door that would make it, and the feed,
    trays and plate it names (``use_ams``, ``ams_mapping``,
    ``plate_number``)."""

    tool: str
    spools: dict[str, Any] = field(default_factory=dict)


def _feed(file_path: str, wanted: list[Any], printer_name: str | None, start: Start, *, chosen: bool) -> list[Any]:
    """The loaded spool each of *wanted* prints from in *start*, by the rule
    the approval names it by; ``None`` for one Kiln cannot tell.  *chosen*
    when someone asked for the color."""
    from kiln.server import _spools_for_the_start

    return _spools_for_the_start(
        start.tool, wanted, file_path, printer_name, start.spools, held_to_color=chosen,
    ).trays


def _asked_in_time(ask: Any, wait_s: float) -> list[Any]:
    """*ask*'s answer when it comes within *wait_s*, else ``[]``: a printer
    slow to answer never holds a preview."""
    answer: list[Any] = []

    def _run() -> None:
        try:
            answer.append(ask())
        except Exception:  # noqa: BLE001 -- a printer that cannot be asked is unread
            logger.debug("loaded spools not read", exc_info=True)

    worker = threading.Thread(target=_run, name="kiln-spool-read", daemon=True)
    worker.start()
    worker.join(wait_s)
    return answer[0] if answer else []


def _filaments_that_print(file_path: str, count: int) -> list[int]:
    """Which of the *count* filaments the file lists lay any plastic: a
    project's file lists every filament, printed or not.  All of them when
    the file never says which it is using."""
    if count <= 1:
        return list(range(count))
    from kiln import binary_gcode
    from kiln.gcode import extruded_mm_per_tool

    named = False

    def _lines(fh: Any) -> Iterator[str]:
        nonlocal named
        for line in fh:
            named = named or (line[:1] == "T" and line[1:2].isdigit())
            yield line

    with binary_gcode.text_file(file_path) as text_path:
        if not text_path:
            return list(range(count))
        with open(text_path, encoding="utf-8", errors="ignore") as fh:
            laid = extruded_mm_per_tool(_lines(fh))
    return [i for i, mm in enumerate(laid[:count]) if named and mm > 0] or list(range(count))


def for_print(
    file_path: str, printer_name: str | None = None, *, read_printer: bool = True,
    wait_s: float = SPOOL_READ_WAIT_S, plate: str | None = None, start: Start | None = None,
) -> ShownIn:
    """What the print at *file_path* is shown in (see the module): a print
    file, or a model about to be sliced for *start*.  *plate* is the G-code
    of the plate that prints, for an archive of several."""
    try:
        from kiln.ams_routing import Filament, read_file_filaments
        from kiln.declared_color import read as read_color

        wanted = list(read_file_filaments(plate or file_path).filaments)
        prints = _filaments_that_print(plate or file_path, len(wanted))
        stated = [_hex(f.hex6) for f in wanted]
        asked = read_color(file_path)
        chosen = asked is not None and bool(asked.hex6) and len(wanted) <= 1
        if chosen:
            wanted = [Filament(hex6=asked.hex6.lstrip("#"), material=wanted[0].material if wanted else None)]
        fed = _asked_in_time(
            lambda: _feed(file_path, wanted, printer_name, start or Start("kiln print"), chosen=chosen), wait_s,
        ) if read_printer else []
        unread = (
            "Kiln could not read the loaded spool" if read_printer
            else "no printer was asked which spool is loaded"
        )
        if len(prints) <= 1:
            i = prints[0] if prints else 0
            tray = fed[i] if i < len(fed) else None
            color, said = None, f"shown in gray: {unread}"
            if tray is not None and tray.hex6:
                color, said = _hex(tray.hex6), f"shown in {_spool_words(tray)}"
            elif asked is not None:
                color, said = _hex(asked.hex6), f"shown in {asked.shown}, the color it was asked for"
            elif fed:
                said = "shown in gray: Kiln could not tell which loaded spool this print feeds from"
            return ShownIn(color=color, said=said, one=True)
        shown = [
            _hex(fed[i].hex6) if i < len(fed) and fed[i] is not None else None for i in range(len(wanted))
        ]
        if any(shown[i] for i in prints):
            said = "each part shown in the loaded spool that feeds it"
            if not all(shown[i] for i in prints):
                said += ", and in gray where Kiln could not tell"
        elif all(stated[i] for i in prints):
            shown, said = stated, f"shown in the colors the file asks for: {unread}"
        else:
            said = f"shown in gray: {unread}"
        colors = tuple(c or NEUTRAL for c in shown)
        return ShownIn(
            recolor={src: dst for src, dst in zip(stated, colors, strict=True) if src and src != dst},
            said=said, filaments=colors,
        )
    except Exception:  # noqa: BLE001 -- the neutral look is always there
        logger.debug("shown color not worked out for %s", file_path, exc_info=True)
        return ShownIn(said="shown in gray")


_current: contextvars.ContextVar[ShownIn | None] = contextvars.ContextVar("kiln_shown_in", default=None)


@contextlib.contextmanager
def showing(shown: ShownIn | None) -> Iterator[None]:
    """Every stage payload built inside the block is drawn in *shown*."""
    token = _current.set(shown)
    try:
        yield
    finally:
        _current.reset(token)


def current() -> ShownIn | None:
    """The showing in force, if any."""
    return _current.get()


def one_color() -> bool:
    """Whether the showing in force is of a print of one filament."""
    shown = _current.get()
    return shown is not None and shown.one


def apply(payload: Any) -> Any:
    """Put the colors of the showing in force on a stage *payload*, in place:
    a print of one filament in its one color, as ``tint``, whatever the file
    paints; for several, each stated color turned into the color it is shown
    in.  Never raises."""
    shown = _current.get()
    if shown is None or not isinstance(payload, dict):
        return payload
    try:
        if shown.one:
            payload.pop("vertex_colors", None)
        packed = payload.get("vertex_colors")
        if isinstance(packed, str) and packed:
            if shown.recolor:
                payload["vertex_colors"] = _recolored(packed, shown.recolor)
        elif shown.color:
            payload["tint"] = shown.color
        else:
            payload.pop("tint", None)
    except Exception:  # noqa: BLE001 -- a color never costs the picture
        logger.debug("shown colors not applied", exc_info=True)
    return payload


def _recolored(packed: str, recolor: dict[str, str]) -> str:
    """The packed RGBA of a payload with each color of *recolor* swapped."""
    import numpy as np

    rgba = np.frombuffer(base64.b64decode(packed), dtype=np.uint8).reshape(-1, 4).copy()
    was = rgba[:, :3].copy()
    for src, dst in recolor.items():
        at = (was == np.frombuffer(bytes.fromhex(src.lstrip("#")), dtype=np.uint8)).all(axis=1)
        rgba[at, :3] = np.frombuffer(bytes.fromhex(dst.lstrip("#")), dtype=np.uint8)
    return base64.b64encode(rgba.tobytes()).decode("ascii")
