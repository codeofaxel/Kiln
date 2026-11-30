"""The printer's own macros a print file's start calls, read from the printer.

A Klipper print file often starts by calling a macro of the printer's own
(``PRINT_START``, or any name the owner gave one) whose body homes the
printer.  The homing check in :mod:`kiln.printers.bed_fit` counts such a call
as homing when the printer's own configuration shows the macro homes: a
``G28`` line in its body, or a call to another of its macros that homes,
followed at most :data:`MAX_DEPTH` calls deep and never twice round a loop.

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
_TEMPLATE_RE = re.compile(r"\{%.*?%\}|\{#.*?#\}", re.DOTALL)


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


def _body_lines(body: str) -> Iterator[str]:
    for raw in _TEMPLATE_RE.sub("\n", body).splitlines():
        line = raw.split(";", 1)[0].split("#", 1)[0].strip()
        if line and not line.startswith("{"):
            yield line


def macro_homes(name: str, bodies: Mapping[str, str]) -> bool:
    """Whether macro *name* homes: a ``G28`` line in its body, or a call to
    another macro in *bodies* that homes."""

    def homes(word: str, depth: int, seen: frozenset[str]) -> bool:
        body = bodies.get(word)
        if body is None or depth > MAX_DEPTH or word in seen:
            return False
        for line in _body_lines(body):
            if _HOME_RE.match(line):
                return True
            called = called_word(line)
            if called and homes(called, depth + 1, seen | {word}):
                return True
        return False

    return homes(name.upper(), 0, frozenset())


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
