"""The printer's own macros a print file's start calls, read from the printer.

A Klipper print file often starts by calling a macro of the printer's own
(``PRINT_START``, or any name the owner gave one) whose body homes the
printer.  The homing check in :mod:`kiln.printers.bed_fit` counts such a call
as homing when the printer's own configuration shows the macro homes every
axis each time it runs (:func:`macro_homing`), followed through the macros
it calls at most :data:`MAX_DEPTH` deep and never twice round a loop.

The configuration is read only for a check made on behalf of one printer
(:func:`judged_on`), only when the file's start calls a macro and holds no
``G28`` of its own, and at most once per check.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import re
from collections.abc import Callable, Iterator, Mapping
from typing import Any

logger = logging.getLogger(__name__)

#: How many macro calls deep a body is followed.
MAX_DEPTH = 8

#: Klipper's own commands that a slicer writes into a start and that never
#: home.  Named so a refusal does not call them macros Kiln could not read.
NEVER_HOME: frozenset[str] = frozenset({
    "EXCLUDE_OBJECT_DEFINE", "EXCLUDE_OBJECT_START", "EXCLUDE_OBJECT_END", "EXCLUDE_OBJECT",
    "SET_PRINT_STATS_INFO", "SET_PRESSURE_ADVANCE", "SET_VELOCITY_LIMIT", "SET_GCODE_OFFSET",
    "SET_FAN_SPEED", "SET_HEATER_TEMPERATURE", "TEMPERATURE_WAIT", "TURN_OFF_HEATERS",
    "SET_RETRACTION", "SET_IDLE_TIMEOUT", "SET_LED", "SET_DISPLAY_TEXT", "RESPOND",
    "SAVE_GCODE_STATE", "RESTORE_GCODE_STATE", "BED_MESH_CLEAR", "BED_MESH_PROFILE",
})

#: A command word Klipper runs as an extended command or macro.
_WORD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*")
#: A standard G, M or T code (``G28``, ``M104``, ``T0``).
_STANDARD_RE = re.compile(r"^[GMT]\d+$", re.IGNORECASE)
_HOME_RE = re.compile(r"^G28(?!\d)", re.IGNORECASE)
_HOME_WORD_RE = re.compile(r"(?<![A-Za-z0-9_])G28(?!\d)", re.IGNORECASE)
_TAG_RE = re.compile(r"\{%-?\s*(?P<keyword>[A-Za-z_]*)(?P<rest>.*?)-?%\}", re.DOTALL)
_TEMPLATE_COMMENT_RE = re.compile(r"\{#.*?#\}", re.DOTALL)


def macro_bodies(config: Mapping[str, Any] | None) -> dict[str, str]:
    """``{NAME: body}`` for every ``[gcode_macro NAME]`` in a Klipper
    configuration as Moonraker reports it, names in upper case."""
    bodies: dict[str, str] = {}
    for section, values in (config or {}).items():
        if not isinstance(section, str) or not isinstance(values, Mapping):
            continue
        kind, _, name = section.strip().partition(" ")
        body = values.get("gcode")
        if kind.lower() == "gcode_macro" and name.strip() and isinstance(body, str):
            bodies[name.strip().upper()] = body
    return bodies


def called_word(line: str) -> str | None:
    """The extended command or macro a G-code line calls, in upper case, or
    ``None`` for a comment, a blank line or a standard G, M or T code."""
    match = _WORD_RE.match(line.split(";", 1)[0].strip())
    if match is None:
        return None
    word = match.group(0).upper()
    return None if _STANDARD_RE.match(word) else word


#: What :func:`macro_homing` answers.
HOMES = "homes"
DOES_NOT_HOME = "does_not_home"
CANNOT_TELL = "cannot_tell"

_ALL_AXES = frozenset("XYZ")
_BLOCK_OPENERS = frozenset({"if", "for", "macro", "call", "filter", "with", "block", "raw"})
_BLOCK_MIDDLES = frozenset({"elif", "else"})


class _Unsure(Exception):
    """A body Kiln cannot read with confidence."""


def _body_lines(body: str) -> list[tuple[str, bool]]:
    """``(line, unconditional)`` for every line of a macro body.

    A line is unconditional when all of it sits at the top level of the
    body, outside every template block, and it holds no template tag.
    Raises :class:`_Unsure` for tags that do not balance or are not known."""
    lines: list[tuple[str, bool]] = []
    depth = 0
    pieces: list[str] = []
    tagged = False
    nested = False
    pos = 0
    text = _TEMPLATE_COMMENT_RE.sub("", body)

    def finish() -> None:
        nonlocal pieces, tagged, nested
        line = "".join(pieces).split(";", 1)[0].strip()
        if line:
            lines.append((line, not tagged and not nested))
        pieces, tagged, nested = [], False, False

    def add(segment: str) -> None:
        nonlocal nested
        parts = segment.split("\n")
        for i, part in enumerate(parts):
            if i:
                finish()
            if part.strip():
                pieces.append(part)
                nested = nested or depth > 0

    for match in _TAG_RE.finditer(text):
        add(text[pos:match.start()])
        pos = match.end()
        tagged = True
        keyword, rest = (match.group("keyword") or "").lower(), match.group("rest") or ""
        if keyword in _BLOCK_OPENERS or (keyword == "set" and "=" not in rest):
            depth += 1
        elif keyword.startswith("end"):
            depth -= 1
            if depth < 0:
                raise _Unsure
        elif keyword in _BLOCK_MIDDLES:
            if depth == 0:
                raise _Unsure
        elif keyword != "set":
            raise _Unsure
    rest = text[pos:]
    if "{%" in rest or "%}" in rest:
        raise _Unsure
    add(rest)
    finish()
    if depth != 0:
        raise _Unsure
    return lines


def _homed_axes(line: str) -> frozenset[str] | None:
    """The axes a ``G28`` line homes, or ``None`` when that is not plain."""
    words = line[3:]
    if "{" in words or "}" in words:
        return None
    letters = {ch.upper() for ch in words if ch.isalpha()}
    if not letters:
        return _ALL_AXES
    return frozenset(letters) if letters <= _ALL_AXES else None


def macro_homing(name: str, bodies: Mapping[str, str]) -> str:
    """Whether macro *name* homes every axis each time it runs: :data:`HOMES`,
    :data:`DOES_NOT_HOME`, or :data:`CANNOT_TELL`.

    It homes when its body homes X, Y and Z with ``G28`` lines (or calls to
    other macros in *bodies* that do) that run whenever the macro runs: at
    the top level of the body, outside every template block, on a line that
    holds no template tag or value.  A ``G28`` or a call inside a block, a
    ``G28`` whose axes are set by the template, and a body whose tags do not
    balance are :data:`CANNOT_TELL`."""

    def judge(word: str, depth: int, seen: frozenset[str]) -> tuple[frozenset[str], bool]:
        body = bodies.get(word)
        if body is None or word in seen:
            return frozenset(), False
        if depth > MAX_DEPTH:
            return frozenset(), True
        try:
            lines = _body_lines(body)
        except _Unsure:
            return frozenset(), True
        axes: set[str] = set()
        unsure = False
        for line, unconditional in lines:
            if _HOME_WORD_RE.search(line):
                homed = _homed_axes(line) if unconditional and _HOME_RE.match(line) else None
                if homed is None:
                    unsure = True
                else:
                    axes |= homed
                continue
            called = called_word(line) if not line.startswith("{") else None
            if called is None or called not in bodies:
                continue
            got, unsure_below = judge(called, depth + 1, seen | {word})
            if unconditional:
                axes |= got
                unsure = unsure or unsure_below
            elif got or unsure_below:
                unsure = True
        return frozenset(axes), unsure

    axes, unsure = judge(name.upper(), 0, frozenset())
    if axes >= _ALL_AXES:
        return HOMES
    return CANNOT_TELL if unsure else DOES_NOT_HOME


def macro_homes(name: str, bodies: Mapping[str, str]) -> bool:
    """Whether macro *name* homes every axis each time it runs (:func:`macro_homing`)."""
    return macro_homing(name, bodies) == HOMES


_READER: contextvars.ContextVar[Callable[[], dict[str, str] | None] | None] = contextvars.ContextVar(
    "kiln_start_macros_reader", default=None,
)


@contextlib.contextmanager
def judged_on(adapter: Any) -> Iterator[None]:
    """Hold *adapter*'s own macros for the block: read from the printer the
    first time a check asks, and kept for the rest of the block."""
    held: list[dict[str, str] | None] = []

    def read() -> dict[str, str] | None:
        if not held:
            held.append(_read_macros(adapter))
        return held[0]

    token = _READER.set(read)
    try:
        yield
    finally:
        _READER.reset(token)


def _read_macros(adapter: Any) -> dict[str, str] | None:
    reader = getattr(adapter, "get_printer_config", None)
    if not callable(reader):
        return None
    try:
        from kiln.printers.engagement import internal_read

        with internal_read():
            config = reader()
    except Exception:  # noqa: BLE001 -- a configuration Kiln cannot read is one it does not have
        logger.debug("start macros: the printer's configuration was not read", exc_info=True)
        return None
    return macro_bodies(config) if isinstance(config, Mapping) else None


def printer_macros() -> dict[str, str] | None:
    """The macros of the printer the current check is made for, or ``None``
    when no printer is held or its configuration could not be read."""
    read = _READER.get()
    return read() if read is not None else None
