"""G-code safety validator for the Kiln project.

Validates G-code commands before they are sent to a printer, catching
dangerous operations that could cause physical damage, overheating, or
fire risk.  This is critical safety infrastructure -- AI agents sending
raw G-code must pass through this validator first.

Safety categories
-----------------
**BLOCKING** errors prevent the command from being sent at all:
    - Temperature values above safe maximums
    - Commands that modify firmware settings, network config, or trigger
      emergency stop (which should go through dedicated tools instead)

**WARNING** issues are logged but do not prevent the command:
    - Movement below the bed plane (Z < 0)
    - Unusually high feedrates
    - Disabling stepper motors (risk of part shifting)
    - Homing commands (allowed, but caller should be aware)

Usage::

    from kiln.gcode import validate_gcode

    result = validate_gcode("G28\\nM104 S200\\nG1 X10 Y10 Z0.2 F1200")
    if not result.valid:
        print("Blocked:", result.errors)
    else:
        for cmd in result.commands:
            send_to_printer(cmd)
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import re
import weakref
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass
class GCodeValidationResult:
    """Result of validating one or more G-code commands.

    Attributes:
        valid: ``True`` if every command passed validation (no blocking
            errors).  Commands that only generated warnings are still
            considered valid.
        commands: The parsed, cleaned list of commands that passed
            validation and are safe to send.
        warnings: Human-readable descriptions of non-blocking issues
            detected during validation.
        errors: Human-readable descriptions of blocking issues that
            caused one or more commands to be rejected.
        blocked_commands: The raw command strings that were rejected.
        generic_limits: ``True`` when a file scan judged temperatures
            against the generic limits because Kiln does not hold this
            printer's own (:func:`scan_gcode_file`, ``generic_when_unread``).
        code: The refusal code a door answers with when ``valid`` is ``False``.
    """

    valid: bool = True
    commands: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    blocked_commands: list[str] = field(default_factory=list)
    generic_limits: bool = False
    code: str = "GCODE_BLOCKED"


# ---------------------------------------------------------------------------
# G-code dialect awareness
# ---------------------------------------------------------------------------


class GCodeDialect(Enum):
    """Firmware dialect for dialect-specific command validation."""

    GENERIC = "generic"
    MARLIN = "marlin"
    KLIPPER = "klipper"
    BAMBU = "bambu"


# Additional commands blocked per dialect.  GENERIC and MARLIN have no
# extra blocks -- they use only the global ``_BLOCKED_COMMANDS`` table.
_DIALECT_BLOCKED: dict[GCodeDialect, dict[str, str]] = {
    GCodeDialect.GENERIC: {},
    GCodeDialect.MARLIN: {},
    GCodeDialect.KLIPPER: {
        "M500": "M500 is not supported on Klipper -- use SAVE_CONFIG instead",
        "M501": "M501 is not supported on Klipper -- use SAVE_CONFIG instead",
        "M502": "M502 is not supported on Klipper -- use SAVE_CONFIG instead",
    },
    GCodeDialect.BAMBU: {
        "M600": "M600 (filament change) is not supported on Bambu Lab printers during a print",
    },
}

# Commands that are globally blocked but ALLOWED for specific dialects.
# These override ``_BLOCKED_COMMANDS`` when the dialect matches.
# Use this for commands that are dangerous in general but are standard
# slicer output for a particular firmware (e.g. Bambu Studio emits M500
# to save bed-leveling calibration after G29 -- safe and expected).
_DIALECT_ALLOWED: dict[GCodeDialect, set[str]] = {
    GCodeDialect.BAMBU: {"M500"},
}

#: Lines a dialect's own slicer writes that are not a G/M/T command word and
#: are passed through unjudged rather than refused as unrecognised text.
#: Every other dialect refuses a line it cannot read as a command.
_DIALECT_PLAIN_LINES: dict[GCodeDialect, re.Pattern[str]] = {
    GCodeDialect.BAMBU: re.compile(r"^(?:SYNC\b.*|=+\s.*\s=+)$"),
}


#: Dialects whose firmware runs one command a line and reads every later
#: word as that command's parameter: a maker's own files carry parameter
#: words that look like commands (a buzzer note written ``M60``).  Any other
#: firmware may run a second command written on the same line, so every
#: command word on the line is judged.
_ONE_COMMAND_A_LINE: frozenset[GCodeDialect] = frozenset(
    {GCodeDialect.MARLIN, GCodeDialect.KLIPPER, GCodeDialect.BAMBU}
)


def _is_plain_line(dialect: GCodeDialect, cleaned: str) -> bool:
    """Whether *cleaned* is one of *dialect*'s own non-command lines."""
    pattern = _DIALECT_PLAIN_LINES.get(dialect)
    return pattern is not None and pattern.match(cleaned) is not None


# ---------------------------------------------------------------------------
# Safety limits
# ---------------------------------------------------------------------------

# Maximum temperature values in degrees Celsius.
_MAX_HOTEND_TEMP: float = 300.0
_MAX_BED_TEMP: float = 130.0
_MAX_CHAMBER_TEMP: float = 60.0

# Minimum temperature for cold-extrusion protection.  Setting a hotend
# below this value while extruding can jam the nozzle.
_MIN_EXTRUDE_TEMP: float = 150.0

# Movement safety thresholds.
_MIN_SAFE_Z: float = 0.0
_MAX_SAFE_FEEDRATE: float = 10_000.0

# Hotend temperature commands: M104 (set, no wait), M109 (set and wait).
_HOTEND_TEMP_COMMANDS: set[str] = {"M104", "M109"}

# Bed temperature commands: M140 (set, no wait), M190 (set and wait).
_BED_TEMP_COMMANDS: set[str] = {"M140", "M190"}

# Chamber temperature commands: M141 (set, no wait), M191 (set and wait).
_CHAMBER_TEMP_COMMANDS: set[str] = {"M141", "M191"}

#: Every command that sets a heater's target, and the heater it sets.  The
#: three sets above are the commands a slicer is expected to emit (the
#: missing-temperature check reads them); this is the wider roster the
#: temperature ceilings are enforced on, with the tool-temperature forms
#: RepRapFirmware and Klipper accept: ``G10 Pn Sxxx Rxxx`` and
#: ``M568 Pn Sxxx Rxxx``.  On Marlin ``G10`` is a retract whose ``S1``
#: is a flag, not a temperature -- a value no hotend can be hurt by, so
#: it is judged like any other and never warned about as cold.
_HEAT_COMMANDS: dict[str, str] = {
    "M104": "hotend", "M109": "hotend", "G10": "hotend", "M568": "hotend",
    "M140": "bed", "M190": "bed",
    "M141": "chamber", "M191": "chamber",
    # M143 raises a hotend's firmware temperature limit; M303 drives a
    # heater to its S target to tune it (``E-1`` is the bed, ``E-2`` the
    # chamber, any other E a hotend -- see _heater_for).
    "M143": "hotend", "M303": "hotend",
}

#: The words a heat command states a target in: ``S`` (set), ``R`` (a
#: target too: wait for it in either direction), and on M104/M109 ``B``
#: (Marlin's autotemp ceiling, which the hotend may be driven up to).
#: Every one on the line is judged, the last of a repeated word included.
_HEAT_TARGET_WORDS: dict[str, str] = {"M104": "SRB", "M109": "SRB", "M143": "S", "M303": "S"}
_HEAT_TARGET_WORDS_DEFAULT = "SR"

#: A temperature the way a heat word is allowed to spell one: ASCII digits,
#: an optional sign and point, and nothing else -- or several of those
#: joined by ``:``, RepRapFirmware's per-heater list (``G10 P0 S200:330``),
#: every one of which is judged.  An exponent (``S3.3e2``), an underscore,
#: a second point or a digit outside ASCII is not read as a number at all:
#: firmwares disagree on what such a word means, so it is refused rather
#: than guessed.  Deliberately not :data:`GCODE_NUMBER`, whose ``\d`` takes
#: any Unicode digit.
_PLAIN_TEMP = r"[-+]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)"
_PLAIN_TEMP_LIST_RE = re.compile(rf"(?P<nums>{_PLAIN_TEMP}(?::{_PLAIN_TEMP})*)(?P<rest>[^\s]*)")
_WORD_LETTER_RE = re.compile(r"(?<![A-Za-z])([A-Za-z])\s*")

# Raw G-code that starts a print from a file on the printer.  Every start
# door in Kiln shows the person the print first; these words would reach
# the motors around that rule, so they are refused everywhere and the
# reader is sent to the door that asks.  The adapters' own start and resume
# paths write these words themselves, not through this validator.
_PRINT_START_COMMANDS: dict[str, str] = {
    "M23": "Selecting a file to print (M23) is blocked -- use the start_print tool, which shows the print first",
    "M24": "Starting an SD print (M24) is blocked -- use start_print (shown and signed off first) or resume_print",
    "M32": "Starting a print from a file (M32) is blocked -- use the start_print tool, which shows the print first",
}

# Raw G-code that runs a file on the printer by its path.  A print file run
# that way starts around the door that shows it, so only the printer's own
# macros may be run: RepRapFirmware's system folder (where a name with no
# folder is looked for), its macros folder and its filaments folder (whose
# files the filament load and unload words run), read exactly or not at
# all.  Writing or moving a file into any of them, or pointing the system
# folder somewhere else, would make any file one.
_MACRO_FOLDERS: tuple[str, ...] = ("/sys/", "/macros/", "/filaments/")
#: The macro folders as a sentence names them.
_MACRO_FOLDER_NAMES = (
    ", ".join(f.rstrip("/") for f in _MACRO_FOLDERS[:-1]) + f" or {_MACRO_FOLDERS[-1].rstrip('/')}"
)
#: Files the firmware keeps in its system folder to start the print a power
#: failure or a pause cut off again.  Run by path they restart that print.
_RESUME_FILES: frozenset[str] = frozenset({"/sys/resurrect.g", "/sys/resurrect-prologue.g"})
_RESUMES_A_PRINT = (
    "Restarting an interrupted print from the printer's resume file is blocked -- it starts the print's "
    "file again with nobody asked; resume a paused print with resume_print, or one a power failure "
    "stopped from the printer's own screen"
)
_RUNS_A_FILE: dict[str, str] = {
    "M98": (
        "Running a file by path (M98) is blocked unless it names, in quotes, one of the printer's own "
        f"macros in {_MACRO_FOLDER_NAMES} -- a print file starts through start_print, which shows the print first"
    ),
    "M471": (
        "Moving a file (M471) is blocked unless it names, in quotes, a place outside the printer's "
        f"{_MACRO_FOLDER_NAMES} folders -- a file there runs as a macro, which no one is shown first"
    ),
    "M505": (
        "Changing the printer's system folder (M505) is blocked -- the files there run as macros, which "
        "no one is shown first"
    ),
    # RepRapFirmware's and Marlin's own word for the same restart.
    "M916": _RESUMES_A_PRINT.replace("from the printer's resume file", "after a power failure (M916)"),
    "M1000": _RESUMES_A_PRINT.replace("from the printer's resume file", "after a power failure (M1000)"),
}
#: Words that write a file on the printer, and the folder a bare name lands in.
_WRITES_A_FILE: dict[str, str] = {"M28": "/gcodes", "M559": "/sys", "M560": "/www"}
#: Where each of those writes when no file is named.
_WRITES_BY_DEFAULT: dict[str, str] = {"M559": "/sys/config.g", "M560": "/www/index.html"}
#: Words that run the files of the filament named in ``S`` (load, unload, its
#: settings) from the filaments folder.
_FILAMENT_WORDS = frozenset({"M701", "M702", "M703"})
_RUNS_A_FILAMENT_FILE = (
    "{word} is blocked unless the filament it names (S) is one plain name in quotes -- no folder, no step up, "
    "no expression -- because a name that reaches outside the printer's filaments folder runs a file no one "
    "is shown first"
)
_MAKES_A_FOLDER = (
    "Making a folder (M470) is blocked unless it names, in quotes, a place outside the printer's "
    f"{_MACRO_FOLDER_NAMES} folders -- the files there run as macros, which no one is shown first"
)
_WRITES_INTO_A_MACRO_FOLDER = (
    "Writing a file into the printer's " + _MACRO_FOLDER_NAMES + " folder ({word}) is blocked unless it names, "
    "readably, a place outside them -- a file there runs as a macro, which no one is shown first"
)
#: Macro words, in a print file, that start another file on the printer.
_MACRO_STARTS: dict[str, str] = {
    "SDCARD_PRINT_FILE": (
        "Starting a print from a file (SDCARD_PRINT_FILE) is blocked -- use the start_print tool, which "
        "shows the print first"
    ),
}

# Commands that are unconditionally blocked.
_BLOCKED_COMMANDS: dict[str, str] = {
    **_PRINT_START_COMMANDS,
    "M112": "Emergency stop (M112) is blocked -- use the cancel_print tool instead",
    "M502": "Reset to factory defaults (M502) is blocked -- this can overwrite critical calibration",
    "M500": "Save settings to EEPROM (M500) is blocked -- agents must not persist firmware changes",
    "M501": "Load settings from EEPROM (M501) is blocked -- agents must not modify active firmware settings",
    "M552": "Network configuration (M552) is blocked -- agents must not modify network settings",
    "M553": "Network configuration (M553) is blocked -- agents must not modify network settings",
    "M554": "Network configuration (M554) is blocked -- agents must not modify network settings",
    "M997": "Firmware update (M997) is blocked -- agents must not trigger firmware updates",
    "M936": "Firmware update (M936) is blocked -- agents must not trigger firmware updates",
}

# Commands that generate warnings but are allowed.
_WARN_COMMANDS: dict[str, str] = {
    "G28": "G28 will home all axes -- ensure the bed is clear",
    "M18": "M18 will disable stepper motors -- part may shift if on the bed",
    "M84": "M84 will disable stepper motors -- part may shift if on the bed",
    "M906": "M906 modifies stepper motor current -- incorrect values can damage hardware",
}

# Movement commands that can carry Z and F parameters.
_MOVE_COMMANDS: set[str] = {"G0", "G1", "G2", "G3"}

# Arc commands that require I/J or R parameters.
_ARC_COMMANDS: set[str] = {"G2", "G3"}

#: The materials Kiln states filament-change temperatures for, by the names
#: the filament doors, the CLI pre-flight check and the basic material
#: answers use.  Names only: each material's temperatures are its record's
#: (:func:`kiln._pro_material_properties_bridge.listed_temperatures`).
FILAMENT_CHANGE_MATERIALS: tuple[str, ...] = ("PLA", "PETG", "ABS", "TPU", "ASA", "Nylon", "PC")


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

#: A number the way G-code writers actually spell one.  Slicers drop the
#: leading zero (OrcaSlicer and Bambu Studio write ``E.04805``, ``E-.8``,
#: ``Z.2`` on most lines), firmware accepts a trailing point (``X10.``)
#: and an explicit plus.  No exponent form: nothing that emits G-code
#: writes one, and an ``E`` after digits is the extruder word.  Every
#: reader that pulls an axis value out of a line uses this ONE spelling
#: (``axis_value`` / ``has_axis_word`` below).
GCODE_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)"

#: A slicer's feature line in every spelling Kiln reads: ``;TYPE:Perimeter``
#: (PrusaSlicer, SuperSlicer, OrcaSlicer, Cura) and ``; FEATURE: Outer wall``
#: (Bambu Studio).  Group 1 is the label.  Every reader that asks what a
#: stretch of G-code is uses this ONE spelling (:func:`feature_label`).
#: The capture is greedy because the caller strips the label after matching.
#: A lazy capture followed by ``\s*$`` retries the end anchor at every
#: character when a hostile line has a long run of internal whitespace.
FEATURE_LINE = re.compile(r"^\s*;\s*(?:TYPE|FEATURE)\s*:\s*(.+)\s*$", re.IGNORECASE)

#: Where a sliced file's own moves begin: its first layer line
#: (``;LAYER_CHANGE``, Bambu Studio's ``; CHANGE_LAYER``, Cura's
#: ``;LAYER:n``) or feature line.  In the case the slicers write, so a
#: settings line such as ``; layer_change_gcode = ...`` is not one.
PRINT_START_LINE = re.compile(
    r"^[ \t]*;[ \t]*(?:LAYER_CHANGE|CHANGE_LAYER|LAYER:|TYPE:|FEATURE:)", re.MULTILINE,
)

#: A new layer, in both spellings the slicers Kiln drives write it:
#: PrusaSlicer's ``;LAYER_CHANGE`` and Bambu Studio's / OrcaSlicer's
#: ``; CHANGE_LAYER``.  One pattern for every reader.
LAYER_CHANGE_LINE = re.compile(r"^[ \t]*;[ \t]*(?:LAYER_CHANGE|CHANGE_LAYER)[ \t]*$", re.MULTILINE)

#: The height a layer is laid at, as each family writes it beside its layer
#: line: PrusaSlicer's ``;Z:0.2``, Bambu Studio's ``; Z_HEIGHT: 0.2``.
LAYER_Z_LINE = re.compile(rf"^[ \t]*;[ \t]*(?:Z|Z_HEIGHT)[ \t]*:[ \t]*({GCODE_NUMBER})", re.MULTILINE)


def feature_label(line: str) -> str | None:
    """The feature a slicer's comment line names (``"Outer wall"``), or ``None``."""
    found = FEATURE_LINE.match(line)
    return found.group(1).strip() if found else None

_AXIS_WORD_PATTERNS: dict[str, re.Pattern[str]] = {}


def axis_word_pattern(letters: str) -> re.Pattern[str]:
    """Compiled pattern for any of *letters* as a G-code word.

    Group 1 is the letter, group 2 the number.  The letter must not
    follow another letter (so ``NAME=BEE.5`` is no E word) and may be
    written in either case.
    """
    key = "".join(sorted(set(letters.upper())))
    pattern = _AXIS_WORD_PATTERNS.get(key)
    if pattern is None:
        pattern = re.compile(
            rf"(?<![A-Za-z])([{key}])\s*({GCODE_NUMBER})", re.IGNORECASE
        )
        _AXIS_WORD_PATTERNS[key] = pattern
    return pattern


def axis_value(line: str, letter: str) -> float | None:
    """Value of the *letter* word on one G-code line, or ``None``.

    Comments (``;`` onward) are ignored, so a value quoted in a comment
    is never read as a move.
    """
    m = axis_word_pattern(letter).search(line.split(";", 1)[0])
    return float(m.group(2)) if m else None


def has_axis_word(line: str, letters: str) -> bool:
    """Whether the line carries any of *letters* as a word with a number."""
    return axis_word_pattern(letters).search(line.split(";", 1)[0]) is not None


# Regex to extract parameters from a G-code command.  Matches a letter
# followed by an optional sign and a number (integer or float).
_PARAM_RE = re.compile(rf"([A-Za-z])\s*({GCODE_NUMBER})")

# Regex to extract the command word (letter + digits) from the start of
# a stripped line.  Tolerates an optional space between letter and number.
_CMD_RE = re.compile(r"^([A-Za-z])\s*(\d+(?:\.\d+)?)")

# Regex to match a leading line-number word (e.g. ``N10``, ``N100``).
# The N-word is optional and is stripped before parsing the actual command.
_LINE_NUMBER_RE = re.compile(r"^[Nn]\d+\s*")


#: A trailing transmission checksum (``*45``): a host writes it beside a
#: line number for the firmware to check, and it is never part of the
#: command.
_CHECKSUM_RE = re.compile(r"\s*\*\d+\s*$")


def _strip_line_number(line: str) -> str:
    """Remove a leading G-code line number (N-word) if present.

    G-code lines may be prefixed with ``N<digits>`` (with or without a
    trailing space) for transmission error-checking.  This prefix is not
    part of the command and must be removed before parsing.

    Examples::

        >>> _strip_line_number("N10 G28")
        'G28'
        >>> _strip_line_number("N100G28")
        'G28'
        >>> _strip_line_number("G28")
        'G28'
        >>> _strip_line_number("N10 M104 S210*45")
        'M104 S210'

    A trailing checksum (``*45``) goes with it: the host writes the two
    together, and a checksum left on would read as part of the last word.
    """
    return _CHECKSUM_RE.sub("", _LINE_NUMBER_RE.sub("", line))


def _parse_command_word(line: str) -> str | None:
    """Extract and normalize the command word from a G-code line.

    Returns the command in upper-case canonical form (e.g. ``"G28"``,
    ``"M104"``), or ``None`` if the line doesn't start with a recognized
    command pattern.
    """
    m = _CMD_RE.match(line)
    if m is None:
        return None
    letter = m.group(1).upper()
    number = m.group(2)
    # Normalize: strip leading zeros, drop trailing ".0" for integer commands.
    try:
        num_val = float(number)
        if num_val == int(num_val):
            number = str(int(num_val))
        else:
            number = str(num_val)
    except ValueError:
        pass
    return f"{letter}{number}"


#: Commands whose whole line, after the command word, is text a person
#: wrote: a display message, or a file name on the card.  Nothing in it is
#: run.  When that text is quoted, only what is inside the quotes is text,
#: and a command may follow them; a command that always takes its text in
#: quotes is not here.
_TEXT_COMMANDS: frozenset[str] = frozenset({"M28", "M30", "M36", "M38", "M117"})

#: A quoted run, opened and closed: text, never commands.  A quote left
#: open hides nothing.
_QUOTED_RE = re.compile(r'"[^"]*"')
#: A G or M word, wherever on the line it starts.
_COMMAND_WORD_START_RE = re.compile(r"[GgMm]\s*\d")


def _later_commands(cmd: str, cleaned: str) -> list[str]:
    """Each command word on *cleaned* after its first, with what follows it
    up to the next: what a firmware that runs several commands a line would
    run after *cmd*.  None for a line that is text after its command word,
    and nothing inside quotes is a command.  A text command whose text is
    quoted is text only inside the quotes."""
    starts = _later_starts(cmd, cleaned)
    return [cleaned[a:b].strip() for a, b in itertools.pairwise([*starts, len(cleaned)])]


def _later_starts(cmd: str, cleaned: str) -> list[int]:
    """Where each command :func:`_later_commands` reads on *cleaned* starts."""
    text = _QUOTED_RE.sub(lambda quoted: " " * len(quoted.group()), cleaned)
    first = _CMD_RE.match(text)
    if first is None:
        return []
    if cmd in _TEXT_COMMANDS and not cleaned[first.end():].lstrip().startswith('"'):
        return []
    return [m.start() for m in _COMMAND_WORD_START_RE.finditer(text, first.end())]


def _closing_quote(text: str, opening: int) -> int | None:
    """Where the quote opened at *opening* closes, ``""`` being one quote
    inside it, or ``None`` when it never does."""
    at = opening + 1
    while (close := text.find('"', at)) != -1:
        if text.startswith('""', close):
            at = close + 2
            continue
        return close
    return None


def _quoted_params(cleaned: str, letter: str) -> list[str | None] | None:
    """Each value the *letter* parameter takes on *cleaned* after its command
    word, read the way RepRapFirmware reads parameters: every letter outside
    quotes starts one, with or without a space before it, in either case.  A
    quoted value is its text (``""`` read as one quote); an unquoted one is
    ``None``.  ``None`` for the whole line when it cannot be read one way
    only: braces (an expression) or a quote that never closes."""
    first = _CMD_RE.match(cleaned)
    at, values = (first.end() if first else 0), []
    while at < len(cleaned):
        char = cleaned[at]
        if char in "{}":
            return None
        if char == '"':
            close = _closing_quote(cleaned, at)
            if close is None:
                return None
            at = close + 1
            continue
        at += 1
        if not char.isalpha():
            continue
        while at < len(cleaned) and cleaned[at] in " \t":
            at += 1
        value = None
        if cleaned.startswith('"', at):
            close = _closing_quote(cleaned, at)
            if close is None:
                return None
            value, at = cleaned[at + 1 : close].replace('""', '"'), close + 1
        if char.upper() == letter:
            values.append(value)
    return values


#: The card a RepRapFirmware path names, before its first ``/``.
_DRIVE_RE = re.compile(r"(\d+):")


def _card_path(value: str | None, folder: str | None) -> str | None:
    """*value* as a lower-case absolute path on the printer's main card, a
    bare name read inside *folder*, or ``None`` when it cannot be read as
    one: an expression, another card, an unclosed quote, a step above the
    card's top, a bare name with no folder to read it in, or a part the
    card's file system reads as another name (one ending in a dot or a
    space, or a short alias such as ``NAME~1``)."""
    if not value or any(char in value for char in "{}\\") or any(ord(char) < 32 for char in value):
        return None
    text = value.strip()
    if (drive := _DRIVE_RE.match(text)) is not None:
        if drive.group(1) != "0" or not text[drive.end() :].startswith("/"):
            return None
        text = text[drive.end() :]
    if not text.startswith("/"):
        if folder is None:
            return None
        text = f"{folder}/{text}"
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        if part.endswith((".", " ")) or _SHORT_ALIAS_RE.search(part):
            return None
        parts.append(part)
    return "/" + "/".join(parts).lower()


#: A card's short alias for a long name (``FILAME~1``): another spelling of it.
_SHORT_ALIAS_RE = re.compile(r"~\d")


def _plain_name(value: str | None) -> bool:
    """Whether *value* (a quoted parameter's text; ``None`` when unquoted) is
    one plain name the card reads only as itself: no folder, no step up, no
    expression, nothing the card reads as another name."""
    if not value or ".." in value or value == "." or any(char in value for char in "/\\{}:"):
        return False
    if any(ord(char) < 32 for char in value) or value != value.strip():
        return False
    return not value.endswith((".", " ")) and _SHORT_ALIAS_RE.search(value) is None


def _in_a_macro_folder(path: str | None) -> bool:
    """Whether *path* (from :func:`_card_path`) is a macro folder or inside one."""
    return path is not None and f"{path.rstrip('/')}/".startswith(_MACRO_FOLDERS)


def _paths_named(cleaned: str, letter: str, folder: str | None) -> list[str | None] | None:
    """The card paths the *letter* parameter names on *cleaned* (``None`` for
    one that cannot be read as a path), or ``None`` when the line names none
    or cannot be read one way only."""
    values = _quoted_params(cleaned, letter)
    if not values:
        return None
    return [None if value is None else _card_path(value, folder) for value in values]


def _runs_a_file_unseen(cmd: str, cleaned: str) -> str | None:
    """The refusal for a line that would run a file on the printer nobody
    was shown, or ``None``.  Only a macro in :data:`_MACRO_FOLDERS`, named
    in quotes, may be run by path, and never a resume file; nothing may be
    moved there; the system folder stays put.  A word with a subcode
    (``M24.1``) is judged as the word."""
    word = cmd.split(".", 1)[0]
    if word != cmd and word in _PRINT_START_COMMANDS:
        return _PRINT_START_COMMANDS[word]
    if word == "M98":
        paths = _paths_named(cleaned, "P", "/sys")
        if paths is not None and any(path in _RESUME_FILES for path in paths):
            return _RESUMES_A_PRINT
        unseen = paths is None or not all(_in_a_macro_folder(path) for path in paths)
    elif word == "M471":
        paths = _paths_named(cleaned, "T", None)
        unseen = paths is None or any(path is None or _in_a_macro_folder(path) for path in paths)
    elif word in _WRITES_A_FILE:
        paths = _paths_written(word, cleaned)
        if paths is None or any(path is None or _in_a_macro_folder(path) for path in paths):
            return _WRITES_INTO_A_MACRO_FOLDER.format(word=word)
        return None
    elif word == "M470":
        paths = _paths_named(cleaned, "P", None)
        unseen = paths is None or any(path is None or _in_a_macro_folder(path) for path in paths)
        return _MAKES_A_FOLDER if unseen else None
    elif word in _FILAMENT_WORDS:
        names = _quoted_params(cleaned, "S")
        if names is None or len(names) > 1 or (names and not _plain_name(names[0])):
            return _RUNS_A_FILAMENT_FILE.format(word=word)
        return None
    else:
        unseen = word in _RUNS_A_FILE
    return _RUNS_A_FILE[word] if unseen else None


def _paths_written(word: str, cleaned: str) -> list[str | None] | None:
    """The card paths a file-writing *word* on *cleaned* writes to (``None``
    for one that cannot be read as a path), or ``None`` when the line cannot
    be read one way only.  ``M28`` takes its name as the rest of the line,
    quoted or not; the others take it as ``P``."""
    folder = _WRITES_A_FILE[word]
    if word == "M28":
        first = _CMD_RE.match(cleaned)
        rest = cleaned[first.end() if first else 0 :].strip()
        if rest.startswith('"'):
            close = _closing_quote(rest, 0)
            if close is None:
                return None
            rest = rest[1:close].replace('""', '"')
        return [_card_path(rest, folder)]
    values = _quoted_params(cleaned, "P")
    if values is None:
        return None
    if not values:
        return [_WRITES_BY_DEFAULT[word]]
    return [None if value is None else _card_path(value, folder) for value in values]


def _extract_param(line: str, letter: str) -> float | None:
    """Extract the numeric value for parameter *letter* from *line*.

    The search is case-insensitive.  Returns ``None`` if the parameter
    is not present.
    """
    upper = letter.upper()
    for m in _PARAM_RE.finditer(line):
        if m.group(1).upper() == upper:
            try:
                return float(m.group(2))
            except ValueError:
                return None
    return None


def _strip_comment(line: str) -> str | None:
    """Remove an inline comment and strip whitespace.  A comment starts at
    the first ``;`` outside a quoted string: inside ``"..."`` (``""`` being
    one quote) a ``;`` is text, as RepRapFirmware reads it.  ``None`` when a
    quote is still open where a ``;`` stands: the line cannot be read one
    way only, and every check refuses it (:data:`UNREADABLE_QUOTE`)."""
    semi = line.find(";")
    if semi == -1:
        return line.strip()
    quote = line.find('"')
    while quote != -1 and quote < semi:
        close = _closing_quote(line, quote)
        if close is None:
            return None
        semi = line.find(";", close + 1)
        if semi == -1:
            return line.strip()
        quote = line.find('"', close + 1)
    return line[:semi].strip()


#: The refusal for a line :func:`_strip_comment` cannot read one way only.
UNREADABLE_QUOTE = (
    "Line refused: a quote is still open where a ';' stands, so where the comment starts cannot be "
    "told: {line!r}. Close the quote, or leave the ';' out."
)


def _refuse_unreadable(raw_line: str, errors: list[str], blocked: list[str]) -> None:
    """Record the refusal of a line whose comment cannot be told apart."""
    line = raw_line.strip()
    errors.append(UNREADABLE_QUOTE.format(line=line[:200]))
    blocked.append(line)


def _heat_targets(cmd: str, cleaned: str) -> list[tuple[str, float]] | None:
    """Every target the heat command *cmd* states on *cleaned*, as
    ``(word, value)`` in line order, one entry per number of a ``:`` list --
    or ``None`` when a target word carries no readable number (nothing, or
    a spelling :data:`_PLAIN_TEMP` does not take), which is refused rather
    than guessed.  A plain number may run straight into the next word's
    letter (``S200T0``, ``s210t0``) -- except ``E``, which after a number is
    an exponent as often as a word; anything else on its tail is
    unreadable."""
    letters = _HEAT_TARGET_WORDS.get(cmd, _HEAT_TARGET_WORDS_DEFAULT)
    targets: list[tuple[str, float]] = []
    for m in _WORD_LETTER_RE.finditer(cleaned):
        word = m.group(1).upper()
        if word not in letters:
            continue
        value = _PLAIN_TEMP_LIST_RE.match(cleaned, m.end())
        if value is None:
            return None
        rest = value.group("rest")
        if rest and not ("A" <= rest[0].upper() <= "Z" and rest[0].upper() != "E"):
            return None
        targets.extend((word, float(number)) for number in value.group("nums").split(":"))
    return targets


def _heater_for(cmd: str, cleaned: str) -> str:
    """The heater a heat command *cmd* drives: fixed for every command but
    M303, whose ``E`` word picks it (``E-1`` the bed, ``E-2`` the chamber,
    anything else a hotend), or on RepRapFirmware its ``H`` word (``H0``,
    the bed by that firmware's convention, is judged as the bed: the lower
    ceiling)."""
    if cmd == "M303":
        if _extract_param(cleaned, "H") == 0:
            return "bed"
        index = _extract_param(cleaned, "E")
        if index is not None and index == -1:
            return "bed"
        if index is not None and index == -2:
            return "chamber"
    return _HEAT_COMMANDS[cmd]


def _judge_heat_command(
    cmd: str,
    cleaned: str,
    warnings: list[str],
    errors: list[str],
    blocked: list[str],
    ceilings: dict[str, tuple[float, str]],
) -> bool:
    """Judge a heat command against *ceilings* (heater -> (limit, how the
    limit is named in a refusal)); the one judgement both validators make.
    Returns ``True`` when the line was blocked.  Every target word on the
    line is judged (:func:`_heat_targets`); a cold target on the commands
    a slicer emits to extrude at (M104/M109) is a warning."""
    if cmd not in _HEAT_COMMANDS:
        return False
    heater = _heater_for(cmd, cleaned)
    targets = _heat_targets(cmd, cleaned)
    if targets is None:
        errors.append(f"{cmd} carries a temperature word with no readable number ({cleaned!r}) -- refused")
        blocked.append(cleaned)
        return True
    limit, limit_name = ceilings[heater]
    for word, temp in targets:
        if temp < 0:
            errors.append(f"{cmd} {word}{temp:g} has negative temperature -- temperatures must be >= 0")
            blocked.append(cleaned)
            return True
        if temp > limit:
            errors.append(f"{cmd} {word}{temp:g} exceeds {limit_name}")
            blocked.append(cleaned)
            return True
        if cmd in _HOTEND_TEMP_COMMANDS and 0 < temp < _MIN_EXTRUDE_TEMP:
            warnings.append(
                f"{cmd} {word}{temp:g} is below minimum extrusion temperature "
                f"({_MIN_EXTRUDE_TEMP:g}C) -- risk of cold extrusion jam"
            )
    return False


#: The generic ceilings, named the way the generic validator always has.
_GENERIC_CEILINGS: dict[str, tuple[float, str]] = {
    "hotend": (_MAX_HOTEND_TEMP, f"maximum hotend temperature ({_MAX_HOTEND_TEMP:g}C)"),
    "bed": (_MAX_BED_TEMP, f"maximum bed temperature ({_MAX_BED_TEMP:g}C)"),
    "chamber": (_MAX_CHAMBER_TEMP, f"maximum chamber temperature ({_MAX_CHAMBER_TEMP:g}C)"),
}


def _profile_ceilings(profile: Any) -> dict[str, tuple[float, str]]:
    """*profile*'s ceilings, each named with its provenance; a printer that
    states no chamber limit is held to the generic chamber ceiling, said
    to be generic."""
    from kiln.safety_profiles import limit_provenance_suffix  # noqa: E402

    chamber = profile.max_chamber_temp
    return {
        "hotend": (
            profile.max_hotend_temp,
            f"{profile.display_name} max hotend temperature ({profile.max_hotend_temp:g}°C)"
            + limit_provenance_suffix(profile, "max_hotend_temp"),
        ),
        "bed": (
            profile.max_bed_temp,
            f"{profile.display_name} max bed temperature ({profile.max_bed_temp:g}°C)"
            + limit_provenance_suffix(profile, "max_bed_temp"),
        ),
        "chamber": (
            chamber if chamber is not None else _MAX_CHAMBER_TEMP,
            f"{profile.display_name} max chamber temperature ({chamber:g}°C)"
            + limit_provenance_suffix(profile, "max_chamber_temp")
            if chamber is not None
            else f"the generic chamber ceiling ({_MAX_CHAMBER_TEMP:g}°C; "
            f"{profile.display_name} states no chamber limit)",
        ),
    }


#: A firmware macro line, the way Klipper and its relatives write one: a
#: name, then ``KEY=value`` parameters (``PRINT_START BED=60 EXTRUDER=210``).
_MACRO_LINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\s|$)")
_MACRO_PARAM_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\S+)")


#: A tool word naming no numbered tool, as slicers write them into print
#: files: ``T-1`` puts the tool away (RepRapFirmware toolchangers), and
#: ``T?`` / ``Tx`` / ``Tc`` let a Prusa MMU choose.  It selects; it never heats.
_UNNUMBERED_TOOL_RE = re.compile(r"^T(?:-1|[?xc])$", re.IGNORECASE)

#: What a firmware that reads a line from its first letter skips before it.
_BEFORE_FIRST_LETTER_RE = re.compile(r"^[^A-Za-z_]+")


def _from_first_letter(cleaned: str) -> str | None:
    """A print-file line that does not start with a letter, as Klipper runs
    it, or ``None`` when *cleaned* starts with one.

    Klipper reads a line from its first letter and drops what comes before,
    so ``#M104 S400`` and ``0 M104 S400`` heat the hotend while ``#G28`` and
    an OctoPrint host line (``@BEDLEVELVISUALIZER``) are a home and an
    unknown word.  A slicer writes such lines into real files (a vendor
    template missing its ``;``, a host plugin's command), so a print file is
    judged on what the printer would run from them, never refused for its
    shape and never passed unread.  Marlin runs none of them, so judging
    Klipper's reading is the stricter answer for every firmware.  An empty
    string means the line holds no letter: no firmware runs anything from
    it."""
    m = _BEFORE_FIRST_LETTER_RE.match(cleaned)
    return None if m is None else cleaned[m.end():]


#: How Klipper splits off a line's command word (``klippy/gcode.py``): the
#: first run of letters, then what follows it up to the next letter.
_KLIPPER_WORD_RE = re.compile(r"([A-Za-z_]+)([^A-Za-z_]*)")

#: A name a firmware command or macro can have.
_COMMAND_NAME_RE = re.compile(r"[A-Za-z0-9_]+")


def _names_no_command(cleaned: str) -> bool:
    """Whether the print-file line *cleaned*, starting with a letter, names
    no command a firmware runs.

    Klipper's command word is the first run of letters and what follows it
    up to the next letter (``Filament-specific end gcode`` is ``FILAMENT-``);
    a word carrying anything but letters, digits and ``_`` is a name no
    command or macro can have, so Klipper answers "unknown command" and runs
    nothing, as Marlin does for any line not led by G, M or T.  A vendor
    template that lost its ``;`` writes such lines into real files."""
    m = _KLIPPER_WORD_RE.match(cleaned)
    if m is None:
        return False
    return _COMMAND_NAME_RE.fullmatch(m.group(1) + m.group(2).strip()) is None


def _macro_heater(word: str) -> str | None:
    """The heater a macro word names (a parameter, or the value of a
    ``HEATER=`` parameter), or ``None`` for a word that names no heater."""
    upper = word.upper()
    if "CHAMBER" in upper:
        return "chamber"
    if "BED" in upper:
        return "bed"
    if any(part in upper for part in ("EXTRUDER", "HOTEND", "NOZZLE")):
        return "hotend"
    return None


def _judge_macro_line(
    cleaned: str,
    warnings: list[str],
    errors: list[str],
    blocked: list[str],
    ceilings: dict[str, tuple[float, str]],
) -> bool | None:
    """Judge a macro line in a print file against *ceilings*, or ``None``
    when *cleaned* is not shaped like one.  ``True`` when the line was
    blocked.

    A file a slicer wrote for a Klipper-family printer calls its macros
    (``PRINT_START``, ``SET_PRINT_STATS_INFO``, ``SET_PRESSURE_ADVANCE``),
    and the printer runs them; only the heat they ask for is Kiln's to
    judge.  ``SET_HEATER_TEMPERATURE HEATER=<h> TARGET=<t>`` sets heater
    *h*; any other macro's parameter named for a heater (``EXTRUDER=210``,
    ``BED_TEMP=60``, ``CHAMBER=50``) is judged as that heater's target.  A
    value is read the way the firmware reads a macro parameter (a Python
    float, the language Klipper is written in), and a value that is not a
    number (``EXTRUDER=extruder1``) names no heat."""
    if _MACRO_LINE_RE.match(cleaned) is None:
        return None
    if (said := _MACRO_STARTS.get(cleaned.split(None, 1)[0].upper())) is not None:
        errors.append(said)
        blocked.append(cleaned)
        return True
    params = _MACRO_PARAM_RE.findall(cleaned)
    if cleaned.split(None, 1)[0].upper() == "SET_HEATER_TEMPERATURE":
        named = dict((key.upper(), value) for key, value in params)
        heater = _macro_heater(named.get("HEATER", ""))
        params = [("TARGET", named["TARGET"])] if heater and "TARGET" in named else []
        targets = [(heater, word, value) for word, value in params]
    else:
        targets = [(_macro_heater(word), word, value) for word, value in params]
    for heater, word, value in targets:
        if heater is None:
            continue
        try:
            temp = float(value)
        except ValueError:
            continue
        limit, limit_name = ceilings[heater]
        if temp > limit:
            errors.append(f"{cleaned.split(None, 1)[0]} {word}={value} exceeds {limit_name}")
            blocked.append(cleaned)
            return True
    return False


def _later_command_refused(
    cmd: str,
    cleaned: str,
    dialect: GCodeDialect,
    rules: Any,
    warnings: list[str],
    errors: list[str],
    blocked: list[str],
    ceilings: dict[str, tuple[float, str]],
) -> bool:
    """Judge every command word on the line after its first; ``True`` when
    the line is blocked.

    A later word is held to what stops a printer being harmed or started
    behind the person's back: the blocked commands, this printer's own
    refusals, and the heater ceilings.  A later word that is none of those
    is left as the parameter it may be."""
    if dialect in _ONE_COMMAND_A_LINE:
        return False
    allowed = _DIALECT_ALLOWED.get(dialect, set())
    for part in _later_commands(cmd, cleaned):
        word = _parse_command_word(part)
        if word is None:
            continue
        said = None if word in allowed else _BLOCKED_COMMANDS.get(word)
        said = said or _runs_a_file_unseen(word, part)
        said = said or _DIALECT_BLOCKED.get(dialect, {}).get(word)
        verdict = rules.judge(word, part) if said is None and rules is not None else None
        if verdict is not None and verdict[0] == "refused":
            said = verdict[1]
        if said is not None:
            errors.append(f"{said} (written as a second command on the line {cleaned!r})")
            blocked.append(cleaned)
            return True
        if _judge_heat_command(word, part, warnings, errors, blocked, ceilings):
            return True
    return False


# ---------------------------------------------------------------------------
# Core validation logic
# ---------------------------------------------------------------------------


def _refused_by_rules(
    rules: Any, cmd: str, cleaned: str, warnings: list[str], errors: list[str], blocked: list[str],
) -> bool:
    """Apply one printer's own command rules to a line; ``True`` when it is
    blocked.  A command the firmware ignores is said once, as a warning."""
    if rules is None:
        return False
    verdict = rules.judge(cmd, cleaned)
    if verdict is None:
        return False
    kind, sentence = verdict
    if kind == "refused":
        errors.append(sentence)
        blocked.append(cleaned)
        return True
    if sentence not in warnings:
        warnings.append(sentence)
    return False


def _validate_single(
    raw_line: str,
    warnings: list[str],
    errors: list[str],
    blocked: list[str],
    dialect: GCodeDialect = GCodeDialect.GENERIC,
    *,
    macros: bool = False,
    rules: Any = None,
    ceilings: dict[str, tuple[float, str]] | None = None,
) -> str | None:
    """Validate a single G-code line.

    *rules* are one printer's own command rules, for a line judged against
    the generic limits because that printer's limits are not in hand: what
    its firmware must not be sent does not depend on its limits.

    If the line is safe, returns the cleaned command string.  If the line
    is blocked, appends to *errors* and *blocked* and returns ``None``.
    Non-blocking issues are appended to *warnings*.

    When *dialect* is not ``GENERIC``, dialect-specific blocked commands
    are also checked.

    *ceilings* are the heat limits the line is judged against: the generic
    limits unless a caller names others (:func:`validate_commands`).
    """
    if ceilings is None:
        ceilings = _GENERIC_CEILINGS
    cleaned = _strip_comment(raw_line)
    if cleaned is None:
        _refuse_unreadable(raw_line, errors, blocked)
        return None
    if not cleaned:
        return None  # blank / comment-only line -- skip silently
    cleaned = _strip_line_number(cleaned)

    cmd = _parse_command_word(cleaned)
    if cmd is None:
        if _is_plain_line(dialect, cleaned):
            return cleaned
        if macros and (judged := _judge_macro_line(cleaned, warnings, errors, blocked, ceilings)) is not None:
            return None if judged else cleaned
        if macros and _UNNUMBERED_TOOL_RE.match(cleaned):
            return cleaned
        if macros and (runs := _from_first_letter(cleaned)) is not None:
            return _validate_single(
                runs, warnings, errors, blocked, dialect, macros=True, rules=rules, ceilings=ceilings,
            ) if runs else cleaned
        if macros and _names_no_command(cleaned):
            return cleaned
        # Not a recognisable G-code command -- block to prevent sending
        # arbitrary text to the printer firmware.
        errors.append(f"Unrecognised command format blocked: {cleaned!r}")
        blocked.append(cleaned)
        return None

    # --- Dialect-specific allowlist (overrides global blocks) -------------
    dialect_allows = _DIALECT_ALLOWED.get(dialect, set())

    # --- Blocked commands ------------------------------------------------
    if cmd in _BLOCKED_COMMANDS and cmd not in dialect_allows:
        errors.append(_BLOCKED_COMMANDS[cmd])
        blocked.append(cleaned)
        return None

    # --- A file run by path that nobody was shown --------------------------
    if (said := _runs_a_file_unseen(cmd, cleaned)) is not None:
        errors.append(said)
        blocked.append(cleaned)
        return None

    # --- Dialect-specific blocked commands --------------------------------
    dialect_blocks = _DIALECT_BLOCKED.get(dialect, {})
    if cmd in dialect_blocks:
        errors.append(dialect_blocks[cmd])
        blocked.append(cleaned)
        return None

    # --- This printer's own command rules ---------------------------------
    if _refused_by_rules(rules, cmd, cleaned, warnings, errors, blocked):
        return None

    # --- Every other command word on the line -----------------------------
    if _later_command_refused(cmd, cleaned, dialect, rules, warnings, errors, blocked, ceilings):
        return None

    # --- Warning-level commands ------------------------------------------
    if cmd in _WARN_COMMANDS:
        warnings.append(_WARN_COMMANDS[cmd])

    # --- Temperature limits (BLOCKING) -----------------------------------
    if _judge_heat_command(cmd, cleaned, warnings, errors, blocked, ceilings):
        return None

    # --- Movement safety (WARNING) ---------------------------------------
    if cmd in _MOVE_COMMANDS:
        z_val = _extract_param(cleaned, "Z")
        if z_val is not None and z_val < _MIN_SAFE_Z:
            warnings.append(f"{cmd} moves Z to {z_val:g} which is below the bed plane (Z < 0)")

        f_val = _extract_param(cleaned, "F")
        if f_val is not None and f_val > _MAX_SAFE_FEEDRATE:
            warnings.append(f"{cmd} feedrate F{f_val:g} exceeds recommended maximum ({_MAX_SAFE_FEEDRATE:g} mm/min)")

    # --- Arc command validation (G2/G3) ----------------------------------
    if cmd in _ARC_COMMANDS:
        i_val = _extract_param(cleaned, "I")
        j_val = _extract_param(cleaned, "J")
        r_val = _extract_param(cleaned, "R")
        has_ij = i_val is not None or j_val is not None
        has_r = r_val is not None
        if not has_ij and not has_r:
            warnings.append(f"{cmd} arc command missing I/J or R parameters \u2014 arc is undefined")
        if has_r and r_val == 0:
            warnings.append(f"{cmd} has R=0 (zero-radius arc is degenerate)")

    return cleaned


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def validate_gcode(
    commands: str | list[str],
    dialect: GCodeDialect = GCodeDialect.GENERIC,
    *,
    ceilings: dict[str, tuple[float, str]] | None = None,
    macros: bool = False,
) -> GCodeValidationResult:
    """Parse and validate G-code commands for safety.

    Accepts either a single string (with commands separated by newlines)
    or a list of individual command strings.  Each command is cleaned
    (comments stripped, whitespace normalized) and checked against the
    safety rules.

    Args:
        commands: One or more G-code commands.  A string is split on
            newlines; a list is processed element-by-element.
        dialect: Firmware dialect for dialect-specific validation.
        ceilings: The heat limits to judge against; the generic limits
            when omitted.  Commands Kiln is asked to send to a printer go
            through :func:`validate_commands`, which names the right ones.
        macros: Also take a line that calls a firmware macro by name, judged
            for the print it would start and the heat it asks for.

    Returns:
        A :class:`GCodeValidationResult` summarizing which commands are
        safe to send, which were blocked, and any warnings.

    Examples:
        >>> r = validate_gcode("G28")
        >>> r.valid
        True
        >>> r.commands
        ['G28']

        >>> r = validate_gcode("M104 S999")
        >>> r.valid
        False
        >>> len(r.errors)
        1
    """
    if isinstance(commands, str):
        lines = commands.splitlines()
    else:
        # Flatten: each element might itself contain newlines.
        lines = []
        for item in commands:
            lines.extend(item.splitlines())

    result = GCodeValidationResult()

    for raw_line in lines:
        cleaned = _validate_single(
            raw_line,
            result.warnings,
            result.errors,
            result.blocked_commands,
            dialect=dialect,
            macros=macros,
            ceilings=ceilings,
        )
        if cleaned is not None:
            result.commands.append(cleaned)

    result.valid = len(result.errors) == 0
    return result


def _unidentified_printer_ceilings(
    unnamed: str = "Kiln has not been told this printer's model; set printer_model to judge by its own",
) -> dict[str, tuple[float, str]]:
    """The heat limits for a printer Kiln cannot judge by its own profile.

    Read from :func:`kiln.safety_profiles.resolve_limits`, the floor the
    temperature tool holds the same printer to, so one heater has one limit
    whichever door asks.  The chamber keeps the generic ceiling: there is no
    floor of its own for it.  *unnamed* is the reason the refusal gives.
    """
    from kiln.safety_profiles import resolve_limits  # noqa: E402

    hotend, bed = resolve_limits(None)
    return {
        "hotend": (hotend, f"the generic hotend temperature floor ({hotend:g}°C: {unnamed})"),
        "bed": (bed, f"the generic bed temperature floor ({bed:g}°C: {unnamed})"),
        "chamber": _GENERIC_CEILINGS["chamber"],
    }


def validate_commands(
    commands: str | list[str],
    printer_id: str | None = None,
    dialect: GCodeDialect = GCodeDialect.GENERIC,
    *,
    macros: bool = False,
    printer: Any = None,
) -> GCodeValidationResult:
    """Judge G-code a person or an agent asks Kiln to SEND to a printer.

    With the printer's model known (*printer_id*), its own limits
    (:func:`validate_gcode_for_printer`).  Without one, the floor Kiln holds
    a printer it cannot identify to -- the same limits ``set_temperature``
    applies to that printer -- never the looser generic limits, which would
    let a raw ``M104`` heat a possibly PTFE-lined hotend past what the
    temperature tool refuses.  Every door that sends commands goes through
    here.  A print FILE a slicer made is judged by :func:`scan_gcode_file`
    instead, which keeps the generic limits for a printer whose own are not
    in hand.

    *printer* is the adapter the commands go to: unless it gives a current
    reading that it is free, they are held to :func:`_hold_motion_mid_print`.
    """
    if printer_id:
        result = validate_gcode_for_printer(commands, printer_id, dialect=dialect, macros=macros)
    else:
        result = validate_gcode(commands, dialect=dialect, ceilings=_unidentified_printer_ceilings(), macros=macros)
    if printer is not None:
        _hold_motion_mid_print(result, printer, printer_id)
    return result


#: The only words sent to a print running or paused: heat, fans, speed and flow, reports, messages, a pause,
#: a filament change.
_ANY_TIME_WORDS: frozenset[str] = frozenset({
    "M104", "M109", "M140", "M190", "M141", "M191", "M106", "M107", "M220", "M221",
    "M105", "M114", "M115", "M119", "M27", "M117", "M118", "M400", "M25", "M601", "M600",
})
#: Also sent to a paused print, under the Z rules.
_PAUSED_WORDS: frozenset[str] = frozenset({*_MOVE_COMMANDS, "G28", "G90", "G91"})
#: The pauses and the filament change, which take a park position and a lift of their own on some firmware.
_STOP_WORDS: frozenset[str] = frozenset({"M25", "M601", "M600"})
_AXIS_LETTER_RE = re.compile(r"[XYZxyz]")
#: A Z letter anywhere on a move, with or without a number.
_Z_LETTER_RE = re.compile(r"[Zz]")
#: Everything after the command word of a move sent while a print may be on the plate: each word a letter and
#: its number with nothing between them, then a space, the end, or the next word.
_PLAIN_MOVE_RE = re.compile(
    rf"(?:\s*[XYZEFIJR]{GCODE_NUMBER}(?=\s|$|[YZFIJR][-+.\d]))*\s*", re.IGNORECASE | re.ASCII,
)
#: The number written straight after a Z.
_Z_WORD_RE = re.compile(rf"[Zz]({GCODE_NUMBER})", re.ASCII)
#: What :func:`print_in_flight` answers that is held to the running rules.
_STRICT_JOBS: frozenset[str] = frozenset({"running", "busy"})
#: The most Kiln moves the bed and nozzle apart, in mm, over every batch sent while one pause lasts.
PAUSE_LIFT_LIMIT_MM = 25.0
#: Per printer: (what marked the pause, mm moved apart in it).
_PAUSE_LIFTS: weakref.WeakKeyDictionary[Any, tuple[tuple[Any, ...] | None, float]] = weakref.WeakKeyDictionary()
_CHECK_BEFORE_RESUME = "Check where the bed and nozzle stand before resuming."
#: For the Bambu firmware family, by what carries Z: (a refusal's closing clause, the note on a move sent).
_PUT_BACK_ON_RESUME: dict[str | None, tuple[str, str]] = {
    "bed": ("When the print resumes, the printer puts the bed back where the print needs it.",
            "Resume puts the bed back by itself: do not raise it from here."),
    "head": ("When the print resumes, the printer puts the nozzle back where the print needs it.",
             "Resume puts the nozzle back by itself: do not lower it from here."),
}
#: How a refusal opens, by what the printer reports (:func:`print_in_flight`).
_NOT_SENT_WHILE = {
    "running": "the print is running, and",
    "busy": "the printer reports it is busy, and",
    "paused": "the print is paused, and",
    "unread": "Kiln could not read whether a print is on the printer, and",
    "fault": "the printer reports a fault, so Kiln cannot tell whether a print is still on it, and",
}
#: Who a refusal says the short list is for.
_SENT_ONLY_TO = {
    "running": "a running print",
    "busy": "a busy printer",
    "paused": "a paused print",
    "unread": "a printer it cannot read",
    "fault": "a printer that reports a fault",
}
_STILL_SENT = {
    "unread": (
        "Check that the printer is on and connected, then ask again. If a print is on it, pause, resume and cancel "
        "work from the printer's own screen."
    ),
    "fault": (
        "Clear the fault on the printer's own screen, then ask again. Temperatures, fans and a move that takes the "
        "bed and nozzle apart (G91, then G1 Z with a positive number, then G90, sent together) are still sent."
    ),
    "paused": (
        "While the print is paused, Kiln still sends a move that takes the bed and nozzle apart (G91, then G1 Z "
        "with a positive number, then G90, sent together), and pause, resume, cancel and temperatures work as usual. "
    ),
    "running": "Pause the print first to reach the plate; pause, resume, cancel and temperatures work as usual.",
    "busy": (
        "Ask again once the printer reports the print paused or the plate free; pause, resume, cancel and "
        "temperatures work as usual."
    ),
}


def print_in_flight(printer: Any) -> str | None:
    """``None`` only when *printer* gives a current reading that it is free.  Else ``"running"``,
    ``"paused"``, ``"busy"`` (starting, pausing, resuming, canceling), ``"fault"`` (a fault with no print
    reported under it) or ``"unread"`` (no current reading, or a state Kiln does not know).  A read the
    one-printer rule refuses is raised, for the door to answer."""
    from kiln.printers.base import (
        BUSY_STATES,
        READY_STATES,
        PrinterEngagementError,
        PrinterStatus,
        as_status,
        effective_state_of,
    )

    try:
        reading = printer.get_state()
    except PrinterEngagementError:
        raise
    except Exception:  # noqa: BLE001 -- a printer that cannot be asked is one Kiln cannot read
        return "unread"
    headline, under = as_status(getattr(reading, "state", None)), as_status(effective_state_of(reading))
    if headline in READY_STATES and under in READY_STATES and getattr(reading, "connected", None) is not False:
        return None
    if under is PrinterStatus.PRINTING:
        return "running"
    if under is PrinterStatus.PAUSED:
        return ("paused" if headline in (PrinterStatus.PAUSED, PrinterStatus.ERROR) else "unread")
    if under in BUSY_STATES:
        return "busy"
    return ("fault" if headline is PrinterStatus.ERROR else "unread")


def unread_refusal(not_done: str) -> str:
    """What a door says when it leaves a printer alone because Kiln could not read whether a print is on it.
    *not_done* is what it did not do, and why a print would mind: "level the bed: that homes and probes the plate"."""
    what, _, why = not_done.partition(": ")
    return (
        f"Kiln did not {what}: it could not read whether a print is on the printer"
        f"{f', and {why}' if why else ''}. {_STILL_SENT['unread']}"
    )


def calibration_refusal(printer: Any) -> str | None:
    """Why a calibration is not started on *printer* now, or ``None``."""
    if (job := print_in_flight(printer)) is None:
        return None
    if job == "unread":
        return unread_refusal("start a calibration: calibrating homes and probes the plate")
    if job == "fault":
        return (
            "Kiln did not start a calibration: the printer reports a fault, so Kiln cannot tell whether a print is "
            "still on it, and calibrating homes and probes the plate. Clear the fault on the printer's own screen, "
            "then ask again."
        )
    if job == "busy":
        return (
            "Kiln did not start a calibration: the printer reports it is busy, and calibrating homes and probes "
            "the plate. Pause, resume, cancel and temperatures work as usual; calibrate once the plate is free."
        )
    return (
        f"Kiln did not start a calibration: the print is {job}, and calibrating homes and probes with the print "
        "on the plate. Pause, resume, cancel and temperatures work as usual; calibrate once the print has finished "
        "or been canceled."
    )


def _line_parts(cleaned: str) -> list[str]:
    """Each command word the line *cleaned* carries, with its own words."""
    cmd = _parse_command_word(cleaned)
    starts = [] if cmd is None else _later_starts(cmd, cleaned)
    return [cleaned[a:b].strip() for a, b in itertools.pairwise([0, *starts, len(cleaned)])]


def _sent_any_time(word: str, part: str) -> bool:
    """Whether *part* is a command a print running or paused is still sent: a word on the short list, a pause
    or a filament change only without a park position or lift of its own."""
    return word in _ANY_TIME_WORDS and not (word in _STOP_WORDS and _AXIS_LETTER_RE.search(part))


def _mid_print_refusal(word: str, part: str, job: str, relative: bool) -> str | None:
    """Why *part* (command word *word*) is not sent to a print *job*, or ``None``."""
    from kiln.printers.safe_motion import homes_z

    if _sent_any_time(word, part):
        return None
    if word in _STOP_WORDS:
        return "its X, Y or Z would move the nozzle or the bed over the print; send it without them"
    if job in _STRICT_JOBS:
        return f"Kiln sends {_SENT_ONLY_TO[job]} only temperatures, fans, speed and flow, reports and messages"
    if word not in _PAUSED_WORDS:
        return (
            f"Kiln sends {_SENT_ONLY_TO[job]} only temperatures, fans, speed and flow, reports, messages and moves "
            "that keep the bed and nozzle from coming closer"
        )
    if not part.isascii():
        return "it holds a character outside plain G-code, so a printer may not read it the way Kiln does"
    if word == "G28" and homes_z("G28" + _CMD_RE.sub("", part, count=1)):
        return "homing Z moves the nozzle down to the plate, where a print would be in its way"
    if word == "G28" and job != "paused":
        return "a print may be running, and homing would pull the nozzle or the bed away from where the print needs it"
    rest = _CMD_RE.sub("", part, count=1)
    if word in ("G90", "G91") and rest.strip():
        return "it carries words of its own; send it by itself"
    plain = _PLAIN_MOVE_RE.fullmatch(rest) is not None
    if word in _MOVE_COMMANDS and (letters := _Z_LETTER_RE.findall(part)):
        if not relative:
            return "Kiln does not know where Z stands, so a Z move without G91 could bring the bed and nozzle closer"
        values = _Z_WORD_RE.findall(rest)
        if len(letters) > 1 or len(values) != 1 or not plain:
            return "its Z is not one plain number, so where the move ends cannot be told"
        if float(values[0]) < 0:
            return "this move would bring the bed and nozzle closer"
        if values[0].startswith("-"):
            return "its Z is written with a minus sign, so it is not a move that takes the bed and nozzle apart"
    if word in _MOVE_COMMANDS and not plain:
        return (
            "Kiln sends a move here only as X, Y, Z, E, F, I, J and R words, each a letter with one plain number "
            "and a space before the next word"
        )
    return None


def _pause_mark(printer: Any) -> tuple[Any, ...] | None:
    """The file and layer *printer* reports its job on, or ``None``."""
    try:
        job = printer.get_job()
    except Exception:  # noqa: BLE001 -- a job that cannot be read marks nothing
        return None
    mark = tuple(getattr(job, name, None) for name in ("file_name", "current_layer"))
    return tuple(value if isinstance(value, (str, int, float)) else None for value in mark)


def _pause_lift_so_far(printer: Any, job: str | None) -> tuple[tuple[Any, ...] | None, float]:
    """(what marks this pause, mm Kiln has moved the bed and nozzle apart in it).  The count starts again
    when *printer* reads free or running, or paused on another file or layer."""
    try:
        kept = _PAUSE_LIFTS.get(printer)
        if job is None or job == "running":
            _PAUSE_LIFTS.pop(printer, None)
            return None, 0.0
    except TypeError:
        return None, 0.0
    mark = _pause_mark(printer) if job == "paused" else None
    if kept is None:
        return mark, 0.0
    if mark is None or kept[0] is None:
        return mark or kept[0], kept[1]
    moved_on = any(was is not None and now is not None and was != now for was, now in zip(kept[0], mark, strict=True))
    return mark, 0.0 if moved_on else kept[1]


def _hold_motion_mid_print(result: GCodeValidationResult, printer: Any, printer_id: str | None) -> None:
    """Refuse, unless *printer* gives a current reading that it is free, every command outside the short
    list a print in flight is sent, every line that carries more than one command, and any move that could
    bring the bed and nozzle closer or take them further apart than :data:`PAUSE_LIFT_LIMIT_MM` in one pause."""
    from kiln.motion_facts import motion_facts_for

    lines = [(line, _line_parts(line)) for line in result.commands]
    crowded = [line for line, split in lines if len(split) > 1]
    parts = [(p, _parse_command_word(p) or p.split()[0].upper()) for _line, split in lines if len(split) == 1
             for p in split]
    if not crowded and all(_sent_any_time(word, part) for part, word in parts):
        return
    try:
        job = print_in_flight(printer)
    except Exception:  # noqa: BLE001 -- a read Kiln was refused is a printer it has not read
        job = "unread"
    mark, lifted = _pause_lift_so_far(printer, job)
    if job is None:
        return
    facts = motion_facts_for(printer_id)
    put_back = _PUT_BACK_ON_RESUME.get(facts.z_carrier) if facts and facts.firmware_family == "bambu" else None
    home_bypass = os.environ.get("KILN_SKIP_MIDPRINT_HOMING_CHECK", "").strip() in ("1", "true", "yes")
    relative: str | None = None
    apart, refused = False, list(crowded)
    for line in crowded:
        result.errors.append(
            f"Kiln did not send `{line}`: {_NOT_SENT_WHILE[job]} the line carries more than one command, of "
            "which many printers run only the first. Send one command per line."
        )
    for part, word in parts:
        if word == "G28" and home_bypass:
            continue
        if (why := _mid_print_refusal(word, part, job, relative is not None)) is not None:
            refused.append(part)
            result.errors.append(f"Kiln did not send `{part}`: {_NOT_SENT_WHILE[job]} {why}.")
        elif word in ("G90", "G91"):
            relative = part if word == "G91" else None
        elif word in _MOVE_COMMANDS and (lift := axis_value(part, "Z") or 0) > 0:
            apart, before, lifted = True, lifted, lifted + lift
            if lifted > PAUSE_LIFT_LIMIT_MM:
                refused.append(part)
                result.errors.append(
                    f"Kiln did not send `{part}`: {_NOT_SENT_WHILE[job]} Kiln moves the bed and nozzle at most "
                    f"{PAUSE_LIFT_LIMIT_MM:g} mm apart in one pause, to stay inside the printer's own height. It "
                    f"has moved them {before:g} mm apart so far; move further from the printer's own screen."
                )
    if relative is not None and job not in _STRICT_JOBS:
        refused.append(relative)
        result.errors.append(
            f"Kiln did not send `{relative}`: {_NOT_SENT_WHILE[job]} no G90 follows it, so the printer would still "
            "read moves as relative when the print resumes. Send G91, G1 Z<positive> and G90 together."
        )
    if refused:
        result.blocked_commands.extend(refused)
        if len(result.commands) > 1:
            result.errors.append("Nothing in this batch was sent.")
        tail = (put_back[0] if put_back else _CHECK_BEFORE_RESUME) if job == "paused" else ""
        result.errors.append(_STILL_SENT[job] + tail)
        result.valid, result.code = False, "GCODE_MOTION_MID_PRINT"
        return
    if apart:
        with contextlib.suppress(TypeError):
            _PAUSE_LIFTS[printer] = (mark, lifted)
        if job == "paused":
            result.warnings.append(put_back[1] if put_back else _CHECK_BEFORE_RESUME)


def _bed_for_bounds(profile: Any, printer_id: str | None) -> tuple[float, float, float] | None:
    """The bed the bounds check measures *printer_id* against when *profile*
    is the generic floor: the one every bed door reads (the record, else the
    roster's rated bed), or ``None`` to keep the profile's own.  A profile
    of the printer's own already carries its bed, except a printer built in
    several sizes: the size this one is, else the largest its maker builds,
    so only a move outside every size is warned about."""
    if not printer_id:
        return None
    try:
        from kiln.printers.bed_fit import catalog_printer_id, get_build_volume, kit_beds
        from kiln.printers.kit_bed import bed_of

        row = catalog_printer_id(printer_id)
        sizes = kit_beds(row) if row else ()
        if sizes:
            kept = bed_of(printer_id, row)
            return kept[0] if kept is not None else max(sizes)
        if getattr(profile, "id", None) != "default":
            return None
        return get_build_volume(printer_id)
    except Exception:  # noqa: BLE001 -- a warning helper never stops validation
        return None


def _command_rules(printer_id: str | None) -> Any:
    """This printer's own command rules, or ``None``.  A rule file that
    cannot be read is no rule, never a refused print."""
    try:
        from kiln.firmware_command_rules import rules_for

        return rules_for(printer_id)
    except Exception:  # noqa: BLE001 -- the limits check still runs without it
        return None


def validate_gcode_for_printer(
    commands: str | list[str],
    printer_id: str,
    dialect: GCodeDialect = GCodeDialect.GENERIC,
    *,
    macros: bool = False,
) -> GCodeValidationResult:
    """Validate G-code using printer-specific safety limits.

    Loads the safety profile for *printer_id* from the bundled database
    and applies its temperature/feedrate limits instead of the generic
    defaults.  Falls back to ``validate_gcode()`` if no profile is found.

    Args:
        commands: One or more G-code commands.
        printer_id: Printer profile identifier (e.g. ``"ender3"``,
            ``"bambu_x1c"``).
        dialect: Firmware dialect for dialect-specific validation.

    Returns:
        A :class:`GCodeValidationResult`.
    """
    # Lazy import to avoid circular dependency and keep base validator
    # independent of the data layer.
    from kiln.safety_profiles import get_profile  # noqa: E402

    try:
        profile = get_profile(printer_id)
    except KeyError:
        # No profile held at all, not even the default: the floor the
        # temperature tool falls back to, never the looser generic limits.
        return validate_gcode(
            commands,
            dialect=dialect,
            ceilings=_unidentified_printer_ceilings("Kiln holds no safety profile for this printer"),
        )
    bed = _bed_for_bounds(profile, printer_id)
    rules = _command_rules(printer_id)

    if isinstance(commands, str):
        lines = commands.splitlines()
    else:
        lines = []
        for item in commands:
            lines.extend(item.splitlines())

    result = GCodeValidationResult()

    for raw_line in lines:
        cleaned = _validate_single_with_profile(
            raw_line,
            result.warnings,
            result.errors,
            result.blocked_commands,
            profile,
            dialect=dialect,
            build_volume=bed,
            macros=macros,
            rules=rules,
        )
        if cleaned is not None:
            result.commands.append(cleaned)

    result.valid = len(result.errors) == 0
    return result



def filament_change_material(material: str | None) -> str | None:
    """The name in :data:`FILAMENT_CHANGE_MATERIALS` *material* lands on, or
    ``None`` when it lands on none.

    Case and spelling are free, and a grade lands on the plastic it is a
    grade of (:func:`kiln.cost_estimator.resolve_material`).
    """
    if not material or not str(material).strip():
        return None
    names = {name.upper(): name for name in FILAMENT_CHANGE_MATERIALS}
    own = names.get(str(material).strip().upper())
    if own is not None:
        return own
    from kiln.cost_estimator import resolve_material

    found = resolve_material(str(material))
    return names.get(found.name.upper()) if found is not None else None


def _validate_single_with_profile(
    raw_line: str,
    warnings: list[str],
    errors: list[str],
    blocked: list[str],
    profile: Any,
    dialect: GCodeDialect = GCodeDialect.GENERIC,
    build_volume: tuple[float, float, float] | None = None,
    *,
    macros: bool = False,
    rules: Any = None,
) -> str | None:
    """Validate a single G-code line against a printer safety profile.

    *rules*, when given, are this printer's own command rules
    (:mod:`kiln.firmware_command_rules`): a command its firmware must not be
    sent is blocked, and one it silently ignores passes with a warning.

    *build_volume*, when given, is the bed the bounds check reads instead of
    the profile's own: the one every bed door reads (the record, else the
    roster's rated bed), handed in by :func:`validate_gcode_for_printer` so
    a roster printer held to the generic floor is still measured against
    its own edges rather than the floor's 200 mm cube.  A Kiln-read bed, so
    its warnings carry no provenance clause.

    Works like ``_validate_single`` but uses limits from *profile*
    instead of module-level constants.

    When *dialect* is not ``GENERIC``, dialect-specific blocked commands
    are also checked.

    Every message that quotes one of *profile*'s limits appends that
    limit's provenance when it is not a Kiln-verified number — a refusal
    is the moment the distinction changes what the reader should do, and
    a bare ceiling cannot be told apart from one they typed themselves.
    See :func:`~kiln.safety_profiles.limit_provenance_suffix`, which
    returns ``""`` for the verified case so the common refusal stays
    clean.
    """
    # Lazy, like the profile import in the caller: keeps the base
    # validator independent of the data layer.
    from kiln.safety_profiles import limit_provenance_suffix  # noqa: E402

    cleaned = _strip_comment(raw_line)
    if cleaned is None:
        _refuse_unreadable(raw_line, errors, blocked)
        return None
    if not cleaned:
        return None
    cleaned = _strip_line_number(cleaned)

    cmd = _parse_command_word(cleaned)
    if cmd is None:
        if _is_plain_line(dialect, cleaned):
            return cleaned
        if macros and (
            judged := _judge_macro_line(cleaned, warnings, errors, blocked, _profile_ceilings(profile))
        ) is not None:
            return None if judged else cleaned
        if macros and _UNNUMBERED_TOOL_RE.match(cleaned):
            return cleaned
        if macros and (runs := _from_first_letter(cleaned)) is not None:
            if not runs:
                return cleaned
            return _validate_single_with_profile(
                runs, warnings, errors, blocked, profile, dialect, build_volume, macros=True, rules=rules,
            )
        if macros and _names_no_command(cleaned):
            return cleaned
        errors.append(f"Unrecognised command format blocked: {cleaned!r}")
        blocked.append(cleaned)
        return None

    # --- Dialect-specific allowlist (overrides global blocks) ---
    dialect_allows = _DIALECT_ALLOWED.get(dialect, set())

    # --- Blocked commands (same regardless of printer) ---
    if cmd in _BLOCKED_COMMANDS and cmd not in dialect_allows:
        errors.append(_BLOCKED_COMMANDS[cmd])
        blocked.append(cleaned)
        return None

    # --- A file run by path that nobody was shown --------------------------
    if (said := _runs_a_file_unseen(cmd, cleaned)) is not None:
        errors.append(said)
        blocked.append(cleaned)
        return None

    # --- Dialect-specific blocked commands ---
    dialect_blocks = _DIALECT_BLOCKED.get(dialect, {})
    if cmd in dialect_blocks:
        errors.append(dialect_blocks[cmd])
        blocked.append(cleaned)
        return None

    # --- This printer's own command rules ---
    if _refused_by_rules(rules, cmd, cleaned, warnings, errors, blocked):
        return None

    # --- Every other command word on the line ---
    if _later_command_refused(cmd, cleaned, dialect, rules, warnings, errors, blocked, _profile_ceilings(profile)):
        return None

    # --- Warning-level commands ---
    if cmd in _WARN_COMMANDS:
        warnings.append(_WARN_COMMANDS[cmd])

    # --- Temperature limits from profile (BLOCKING) ---
    if cmd in _HEAT_COMMANDS and _judge_heat_command(
        cmd, cleaned, warnings, errors, blocked, _profile_ceilings(profile),
    ):
        return None

    # --- Movement safety from profile (WARNING) ---
    if cmd in _MOVE_COMMANDS:
        z_val = _extract_param(cleaned, "Z")
        if z_val is not None and z_val < profile.min_safe_z:
            warnings.append(
                f"{cmd} moves Z to {z_val:g} which is below the bed plane "
                f"(Z < {profile.min_safe_z:g})"
                + limit_provenance_suffix(profile, "min_safe_z")
            )

        f_val = _extract_param(cleaned, "F")
        if f_val is not None and f_val > profile.max_feedrate:
            warnings.append(
                f"{cmd} feedrate F{f_val:g} exceeds {profile.display_name} "
                f"recommended maximum ({profile.max_feedrate:g} mm/min)"
                + limit_provenance_suffix(profile, "max_feedrate")
            )

        # --- Volumetric flow estimation (WARNING) ---
        # For extrusion moves (G1 with E parameter), estimate volumetric flow
        # from feedrate and extrusion ratio.  Flow = (E / distance) * feedrate
        # as a rough proxy for mm³/s.  Only warn when a profile limit exists.
        if cmd == "G1" and profile.max_volumetric_flow is not None:
            e_val = _extract_param(cleaned, "E")
            if e_val is not None and e_val > 0 and f_val is not None and f_val > 0:
                # Estimate distance from XY movement (fall back to feedrate-based)
                x_val = _extract_param(cleaned, "X")
                y_val = _extract_param(cleaned, "Y")
                dist = 0.0
                if x_val is not None or y_val is not None:
                    dx = x_val if x_val is not None else 0.0
                    dy = y_val if y_val is not None else 0.0
                    dist = (dx**2 + dy**2) ** 0.5
                if dist > 0:
                    # Filament cross-section: 1.75mm diameter -> area ~2.405 mm²
                    filament_area = 2.405
                    # Volumetric flow = filament_area * (E/dist) * (feedrate / 60)
                    flow = filament_area * (e_val / dist) * (f_val / 60.0)
                    if flow > profile.max_volumetric_flow:
                        warnings.append(
                            f"{cmd} estimated volumetric flow {flow:.1f} mm³/s exceeds "
                            f"{profile.display_name} maximum ({profile.max_volumetric_flow:g} mm³/s)"
                            + limit_provenance_suffix(profile, "max_volumetric_flow")
                        )

        # --- Build volume validation (WARNING) ---
        # Check XY/Z coordinates against the printer's build volume when known.
        if build_volume is not None:
            bed, whose, bed_suffix = build_volume, "the printer's rated", ""
        else:
            bed, whose = profile.build_volume, profile.display_name
            bed_suffix = limit_provenance_suffix(profile, "build_volume")
        if bed is not None and len(bed) >= 3:
            bv_x, bv_y, bv_z = bed[0], bed[1], bed[2]
            x_val = _extract_param(cleaned, "X")
            y_val = _extract_param(cleaned, "Y")
            if x_val is not None and (x_val < 0 or x_val > bv_x):
                warnings.append(
                    f"{cmd} X{x_val:g} is outside {whose} build volume (X: 0–{bv_x:g} mm)" + bed_suffix
                )
            if y_val is not None and (y_val < 0 or y_val > bv_y):
                warnings.append(
                    f"{cmd} Y{y_val:g} is outside {whose} build volume (Y: 0–{bv_y:g} mm)" + bed_suffix
                )
            if z_val is not None and z_val > bv_z:
                warnings.append(
                    f"{cmd} Z{z_val:g} is outside {whose} build volume (Z: 0–{bv_z:g} mm)" + bed_suffix
                )

    # --- Arc command validation (G2/G3) ---
    if cmd in _ARC_COMMANDS:
        i_val = _extract_param(cleaned, "I")
        j_val = _extract_param(cleaned, "J")
        r_val = _extract_param(cleaned, "R")
        has_ij = i_val is not None or j_val is not None
        has_r = r_val is not None
        if not has_ij and not has_r:
            warnings.append(f"{cmd} arc command missing I/J or R parameters \u2014 arc is undefined")
        if has_r and r_val == 0:
            warnings.append(f"{cmd} has R=0 (zero-radius arc is degenerate)")

    return cleaned


# ---------------------------------------------------------------------------
# Missing temperature detection
# ---------------------------------------------------------------------------

# All temperature commands that set hotend or bed temp.
_ALL_HOTEND_TEMP_COMMANDS: set[str] = _HOTEND_TEMP_COMMANDS  # M104, M109
_ALL_BED_TEMP_COMMANDS: set[str] = _BED_TEMP_COMMANDS  # M140, M190


def _check_missing_temperatures(result: GCodeValidationResult) -> None:
    """Check validated commands for missing temperature commands.

    Appends warnings to *result* if no hotend or bed temperature commands
    were found among the validated commands.  This catches gcode files
    that rely on the printer's current temperature state instead of
    explicitly setting temps -- a common source of failed prints.

    Only meaningful for files with actual movement/extrusion commands.
    """
    has_hotend = False
    has_bed = False
    has_extrusion = False

    for cmd_line in result.commands:
        cmd_word = _parse_command_word(cmd_line)
        if cmd_word is None:
            continue

        if cmd_word in _ALL_HOTEND_TEMP_COMMANDS:
            temp = _extract_param(cmd_line, "S")
            if temp is not None and temp > 0:
                has_hotend = True
        elif cmd_word in _ALL_BED_TEMP_COMMANDS:
            temp = _extract_param(cmd_line, "S")
            if temp is not None and temp > 0:
                has_bed = True
        elif cmd_word == "G1":
            # Check for extrusion moves (E parameter present)
            e_val = _extract_param(cmd_line, "E")
            if e_val is not None and e_val > 0:
                has_extrusion = True

    # Only warn if the file actually has extrusion commands -- pure
    # movement/homing scripts shouldn't need temperature commands.
    if not has_extrusion:
        return

    if not has_hotend:
        result.warnings.append(
            "No hotend temperature command found (M104/M109). "
            "The printer will use whatever temperature is currently set, "
            "which may cause cold extrusion or print failure."
        )
    if not has_bed:
        result.warnings.append(
            "No bed temperature command found (M140/M190). "
            "The printer will use whatever bed temperature is currently set, "
            "which may cause adhesion failure."
        )


def check_missing_temperatures(
    commands: str | list[str],
) -> list[str]:
    """Check G-code for missing temperature commands.

    Scans the commands for hotend (M104/M109) and bed (M140/M190)
    temperature setpoints.  Returns a list of warning strings for any
    missing categories.  Returns an empty list if both are present or
    if the gcode has no extrusion commands.

    This is a lightweight check suitable for preflight validation --
    it does NOT perform full G-code safety validation.

    Args:
        commands: G-code as a string (newline-separated) or list of lines.

    Returns:
        List of warning strings.  Empty if no issues found.
    """
    # Build a minimal GCodeValidationResult with parsed command words
    if isinstance(commands, str):
        lines = commands.splitlines()
    else:
        lines = []
        for item in commands:
            lines.extend(item.splitlines())

    # Clean lines (strip comments, blank lines)
    cleaned: list[str] = []
    for raw in lines:
        line = _strip_comment(raw)
        if line:
            line = _strip_line_number(line)
            if _parse_command_word(line) is not None:
                cleaned.append(line)

    result = GCodeValidationResult(commands=cleaned)
    _check_missing_temperatures(result)
    return result.warnings


# ---------------------------------------------------------------------------
# Bambu-specific G-code validation
# ---------------------------------------------------------------------------

# Reasonable temperature ranges for Bambu printers by material category.
_BAMBU_NOZZLE_TEMP_RANGE: tuple[float, float] = (150.0, 300.0)
_BAMBU_BED_TEMP_RANGE: tuple[float, float] = (35.0, 120.0)


@dataclass
class BambuGcodeValidation:
    """Result of Bambu-specific G-code preflight validation.

    :param valid: ``True`` if the gcode is safe to send to a Bambu printer.
    :param errors: Blocking issues that will cause print failure.
    :param warnings: Non-blocking concerns.
    :param has_nozzle_temp: Whether any M104/M109 command was found.
    :param has_bed_temp: Whether any M140/M190 command was found.
    :param nozzle_temp: The highest nozzle temperature setpoint found.
    :param bed_temp: The highest bed temperature setpoint found.
    """

    valid: bool = True
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    has_nozzle_temp: bool = False
    has_bed_temp: bool = False
    nozzle_temp: float | None = None
    bed_temp: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe dictionary."""
        return {
            "valid": self.valid,
            "errors": self.errors,
            "warnings": self.warnings,
            "has_nozzle_temp": self.has_nozzle_temp,
            "has_bed_temp": self.has_bed_temp,
            "nozzle_temp": self.nozzle_temp,
            "bed_temp": self.bed_temp,
        }


def validate_bambu_gcode(
    gcode: str,
) -> BambuGcodeValidation:
    """Validate G-code for Bambu-specific requirements before upload.

    Checks that the gcode contains required temperature commands and that
    temperature values are within reasonable ranges.  This catches the
    common failure where gcode has been stripped of temperature commands
    (M104/M109/M140/M190), causing the printer to enter PREPARE state,
    move around (homing, bed leveling), but never heat the nozzle.

    Args:
        gcode: The full G-code content as a string.

    Returns:
        A :class:`BambuGcodeValidation` with errors/warnings.
    """
    result = BambuGcodeValidation()
    has_extrusion = False
    max_nozzle: float = 0.0
    max_bed: float = 0.0

    for raw_line in gcode.splitlines():
        line = raw_line.split(";")[0].strip()
        if not line:
            continue

        cmd_word = _parse_command_word(line)
        if cmd_word is None:
            continue

        # Check for temperature commands.
        if cmd_word in _HOTEND_TEMP_COMMANDS:
            temp = _extract_param(line, "S")
            if temp is not None and temp > 0:
                result.has_nozzle_temp = True
                if temp > max_nozzle:
                    max_nozzle = temp

        elif cmd_word in _BED_TEMP_COMMANDS:
            temp = _extract_param(line, "S")
            if temp is not None and temp > 0:
                result.has_bed_temp = True
                if temp > max_bed:
                    max_bed = temp

        elif cmd_word == "G1":
            e_val = _extract_param(line, "E")
            if e_val is not None and e_val > 0:
                has_extrusion = True

    # Only validate if gcode has extrusion commands (not pure movement scripts).
    if not has_extrusion:
        return result

    # Missing temperature commands → blocking errors.
    if not result.has_nozzle_temp:
        result.errors.append(
            "No nozzle temperature command found (M104/M109). "
            "The printer will enter PREPARE state but never heat the nozzle, "
            "causing the print to hang indefinitely. Add M104/M109 with a "
            "temperature appropriate for your filament."
        )

    if not result.has_bed_temp:
        result.errors.append(
            "No bed temperature command found (M140/M190). "
            "The printer may fail to achieve proper adhesion. "
            "Add M140/M190 with a temperature appropriate for your filament."
        )

    # Temperature range validation.
    if max_nozzle > 0:
        result.nozzle_temp = max_nozzle
        lo, hi = _BAMBU_NOZZLE_TEMP_RANGE
        if max_nozzle < lo:
            result.warnings.append(
                f"Nozzle temperature {max_nozzle:.0f}°C is below "
                f"minimum recommended ({lo:.0f}°C) — risk of cold extrusion."
            )
        elif max_nozzle > hi:
            result.errors.append(
                f"Nozzle temperature {max_nozzle:.0f}°C exceeds "
                f"Bambu maximum ({hi:.0f}°C)."
            )

    if max_bed > 0:
        result.bed_temp = max_bed
        lo, hi = _BAMBU_BED_TEMP_RANGE
        if max_bed < lo:
            result.warnings.append(
                f"Bed temperature {max_bed:.0f}°C is below "
                f"minimum recommended ({lo:.0f}°C)."
            )
        elif max_bed > hi:
            result.errors.append(
                f"Bed temperature {max_bed:.0f}°C exceeds "
                f"Bambu maximum ({hi:.0f}°C)."
            )

    result.valid = len(result.errors) == 0
    return result


# ---------------------------------------------------------------------------
# File-level scanning
# ---------------------------------------------------------------------------

_MAX_SCAN_BYTES: int = 500 * 1024 * 1024  # 500 MB text cap
_MAX_WARNINGS: int = 50
_MAX_HEADER_LINES: int = 100  # Lines to scan for printer model detection


# Regex patterns for slicer-embedded printer model comments.
# Each pattern captures the printer name/model string.
_PRINTER_HEADER_PATTERNS: list[re.Pattern] = [
    # PrusaSlicer / OrcaSlicer / BambuStudio
    re.compile(r";\s*printer_model\s*=\s*(.+)", re.IGNORECASE),
    re.compile(r";\s*printer_settings_id\s*[:=]\s*(.+)", re.IGNORECASE),
    re.compile(r";\s*machine_name\s*=\s*(.+)", re.IGNORECASE),
    # Cura
    re.compile(r";\s*MACHINE_TYPE\s*[:=]\s*(.+)", re.IGNORECASE),
    # Generic
    re.compile(r";\s*Target\s*[:=]\s*(.+)", re.IGNORECASE),
    re.compile(r";\s*printer\s*[:=]\s*(.+)", re.IGNORECASE),
]


def detect_printer_from_header(file_path: str) -> str | None:
    """Try to detect the printer model from G-code file header comments.

    Reads the first :data:`_MAX_HEADER_LINES` lines of the file looking for
    slicer-embedded printer model comments (PrusaSlicer, Cura, OrcaSlicer,
    BambuStudio all embed this information in G-code file comments).

    Returns a matched safety profile ID if found, or ``None`` if no match.
    """
    try:
        with open(file_path, errors="replace", encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if i >= _MAX_HEADER_LINES:
                    break
                for pattern in _PRINTER_HEADER_PATTERNS:
                    m = pattern.match(line.strip())
                    if m:
                        raw_name = m.group(1).strip()
                        if raw_name:
                            matched = _match_printer_name(raw_name)
                            if matched:
                                return matched
    except (FileNotFoundError, PermissionError, OSError):
        pass
    return None


def _match_printer_name(raw_name: str) -> str | None:
    """The catalog row a slicer-embedded printer name spells, or ``None``.

    The one name rule every door reads (:func:`kiln.printer_profile_ids.
    map_printer_hint_to_profile_id`): the row's id, a name it lists, a vendor
    form, an alias on the row.  Never a profile id that is merely a
    substring of the header, or vice versa: that validates a file sliced
    for a printer Kiln has no row for against some other machine's
    limits.  ``None`` is the honest answer: the generic limits.
    """
    try:
        from kiln.printer_profile_ids import map_printer_hint_to_profile_id

        return map_printer_hint_to_profile_id(raw_name)
    except Exception:  # noqa: BLE001 -- a header that cannot be read is no printer
        return None


def scan_gcode_file(
    file_path: str,
    *,
    printer_id: str | None = None,
    dialect: GCodeDialect = GCodeDialect.GENERIC,
    generic_when_unread: bool = False,
    macros: bool = False,
    keep_commands: bool = True,
) -> GCodeValidationResult:
    """Stream-validate an entire G-code file for safety.

    Reads the file line-by-line without loading it into memory.  Checks
    every line against blocked commands and temperature limits.  Fails fast
    on the first **blocked** command to avoid reading unnecessarily large
    files.  Warnings are collected but capped at :data:`_MAX_WARNINGS`.

    When *printer_id* is provided the per-printer safety profile is used
    for temperature and feedrate limits.  Otherwise the generic module-level
    limits apply.

    When *dialect* is not ``GENERIC``, dialect-specific blocked commands
    are also checked.

    Args:
        file_path: Path to a ``.gcode`` / ``.gco`` / ``.g`` file.
        printer_id: Optional printer profile id (e.g. ``"ender3"``).
        dialect: Firmware dialect for dialect-specific validation.
        generic_when_unread: When the printer's profile resolves to the
            generic floor -- the least capable machine Kiln describes,
            which stands in when Kiln does not hold this printer's own
            limits (signed out, offline, or a model it has no record of)
            -- judge against the generic limits instead, and say so on the
            result.  The floor is a ceiling for a command Kiln is asked to
            send; a file a slicer made for a known machine is not judged
            against a machine it was not made for.
        macros: Read a firmware macro line as a print file carries one
            (:func:`_judge_macro_line`): its heat judged, the rest passed.
        keep_commands: Keep each cleaned line on the result.  A whole
            print file's lines are hundreds of megabytes; a scan that only
            needs the verdict keeps none.

    Returns:
        A :class:`GCodeValidationResult`.  ``valid`` is ``False`` if any
        blocked command was found.

    Raises:
        FileNotFoundError: If *file_path* does not exist.
        PermissionError: If the file cannot be read.
    """
    abs_path = os.path.abspath(file_path)
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"File not found: {abs_path}")

    file_size = os.path.getsize(abs_path)
    if file_size > _MAX_SCAN_BYTES:
        result = GCodeValidationResult(valid=False)
        result.errors.append(
            f"File is too large to scan ({file_size / 1024 / 1024:.1f} MB). "
            f"Maximum scannable size is {_MAX_SCAN_BYTES / 1024 / 1024:.0f} MB."
        )
        return result

    # Resolve validation function based on printer profile.
    # Auto-detect from file header if no explicit printer_id was provided.
    effective_id = printer_id
    if not effective_id:
        effective_id = detect_printer_from_header(abs_path)

    profile = None
    if effective_id:
        try:
            from kiln.safety_profiles import get_profile  # noqa: E402

            profile = get_profile(effective_id)
        except KeyError:
            pass  # fall back to generic validation

    result = GCodeValidationResult()
    if generic_when_unread and (profile is None or getattr(profile, "id", "") == "default"):
        profile = None
        result.generic_limits = True
    bed = _bed_for_bounds(profile, printer_id) if profile is not None else None
    rules = _command_rules(printer_id)

    # Past the warning cap, further warnings land in a list cleared every
    # line: the cap bounds memory, never how much of the file is judged.
    capped = False
    spill: list[str] = []
    with open(abs_path, errors="replace", encoding="utf-8") as fh:
        for raw_line in fh:
            warnings = spill if capped else result.warnings
            if profile is not None:
                cleaned = _validate_single_with_profile(
                    raw_line,
                    warnings,
                    result.errors,
                    result.blocked_commands,
                    profile,
                    dialect=dialect,
                    build_volume=bed,
                    macros=macros,
                    rules=rules,
                )
            else:
                cleaned = _validate_single(
                    raw_line,
                    warnings,
                    result.errors,
                    result.blocked_commands,
                    dialect=dialect,
                    macros=macros,
                    rules=rules,
                )

            if cleaned is not None and keep_commands:
                result.commands.append(cleaned)

            # Fail fast on blocked commands.
            if result.errors:
                result.valid = False
                return result

            if capped:
                spill.clear()
            elif len(result.warnings) > _MAX_WARNINGS:
                result.warnings = result.warnings[:_MAX_WARNINGS]
                result.warnings.append(f"(warnings capped at {_MAX_WARNINGS} -- additional warnings suppressed)")
                capped = True

    result.valid = len(result.errors) == 0

    # -- Missing temperature check (warning, not blocking) -----------------
    if result.valid and result.commands:
        _check_missing_temperatures(result)

    return result


# ---------------------------------------------------------------------------
# Filament: the moves, and the slicer's own totals
# ---------------------------------------------------------------------------

#: A tool index at or above this (``T255``, ``T1000``) is not a tray; what
#: is extruded under it counts against the filament already selected.
FIRST_PSEUDO_TOOL = 255

#: The command word at the head of a line: ``G1`` in ``G1X10E.5`` and in
#: ``G01 X10``.  A subcode (``G91.1``, the arc-center mode) is a different
#: command and never changes how E is read.
_COMMAND_WORD_RE = re.compile(r"([A-Za-z])\s*(\d+)(\.\d+)?")

#: The moves that can lay filament down.  ``G0``/``G1`` are the straight
#: ones; ``G2``/``G3`` arcs carry an E word exactly the same way.
_EXTRUDING_MOVES = frozenset({"G0", "G1", "G2", "G3"})


def extruded_mm_per_tool(gcode: str | Iterable[str]) -> list[float]:
    """Filament laid down, in mm, per tool index (``[T0, T1, ...]``).

    Counted so it matches the slicer's own ``filament used`` total: a
    positive E delta on a move that also travels (an X, Y or Z word, or an
    arc) is plastic on the plate; an E-only line is a retract, an
    unretract or a prime, and is not counted.

    Absolute E (``M82``/``G90``, the G-code default) is differenced and
    reset by ``G92``; relative E (``M83``/``G91``) is read as written, the
    last mode word winning.  ``T<n>`` selects the tool the next moves
    count against; a pseudo-tool (``T255``, ``T1000``) keeps the current
    one.  Never raises; an empty list means nothing was extruded.
    """
    lines = gcode.splitlines() if isinstance(gcode, str) else gcode
    totals: dict[int, float] = {}
    tool = 0
    relative = False
    last_e = 0.0
    for raw in lines:
        code = raw.split(";", 1)[0].strip()
        if not code:
            continue
        head = _COMMAND_WORD_RE.match(code)
        if head is None or head.group(3):
            continue
        letter = head.group(1).upper()
        number = int(head.group(2))
        if letter == "T":
            if number < FIRST_PSEUDO_TOOL:
                tool = number
            continue
        word = f"{letter}{number}"
        if word in ("M82", "G90"):
            relative = False
            continue
        if word in ("M83", "G91"):
            relative = True
            continue
        if word == "G92":
            value = axis_value(code, "E")
            if value is not None:
                last_e = value
            continue
        if word not in _EXTRUDING_MOVES:
            continue
        value = axis_value(code, "E")
        if value is None:
            continue
        if relative:
            delta = value
            last_e += value
        else:
            delta = value - last_e
            last_e = value
        if delta > 0 and (word in ("G2", "G3") or has_axis_word(code, "XYZ")):
            totals[tool] = totals.get(tool, 0.0) + delta
    if not totals:
        return []
    out = [0.0] * (max(totals) + 1)
    for index, total in totals.items():
        out[index] = total
    return out


def tool_changes(gcode: str | Iterable[str]) -> tuple[int, int]:
    """``(changes, tools)``: how many times the file changes tool, and how
    many different tools it selects.

    A ``T<n>`` command selects a tool; the first selection arms it, and each
    later one naming a different tool is a change.  A file whose slicer
    names the opening filament in a note before any selection opens with
    that one, so a first selection of another is a change from it.  A
    pseudo-tool (``T255``, ``T1000``) neither changes nor counts, as in
    :func:`extruded_mm_per_tool`.  Never raises.
    """
    lines = gcode.splitlines() if isinstance(gcode, str) else gcode
    tools: set[int] = set()
    changes = 0
    active: int | None = None
    for raw in lines:
        if active is None and not tools:
            noted = _OPENING_FILAMENT_NOTE_RE.match(raw)
            if noted and int(noted.group(1)) < FIRST_PSEUDO_TOOL:
                active = int(noted.group(1))
                tools.add(active)
                continue
        code = raw.split(";", 1)[0].strip()
        head = _COMMAND_WORD_RE.match(code) if code else None
        if head is None or head.group(3) or head.group(1).upper() != "T":
            continue
        number = int(head.group(2))
        if number >= FIRST_PSEUDO_TOOL:
            continue
        tools.add(number)
        if active is not None and number != active:
            changes += 1
        active = number
    return changes, len(tools)


#: The line a slicer writes after its start block to name the filament the
#: print opens with, when it leaves the selecting of it to the start block.
_OPENING_FILAMENT_NOTE_RE = re.compile(r"^;\s*VT(\d+)\b")


def state_first_filament(gcode_path: str) -> int | None:
    """Write the missing first ``T<n>`` into the file at *gcode_path*.

    A file that changes filament and never selects the one it opens with
    reads, to every count and every printer, as opening with the first tray.
    Where the slicer named the opening filament in a note instead, this
    writes the selection on the line after the note, so the file states it
    as a command.  Returns the filament written, or ``None`` when the file
    was left alone: it already selects a filament before it first extrudes,
    it carries no such note, the note names the first tray, or it never
    changes filament.  Never raises.
    """
    try:
        with open(gcode_path, encoding="utf-8", errors="surrogateescape", newline="") as src:
            lines = src.readlines()
    except OSError:
        return None
    noted: int | None = None
    note_at = -1
    selects_later = False
    extruded = False
    for index, raw in enumerate(lines):
        if not extruded and noted is None:
            found = _OPENING_FILAMENT_NOTE_RE.match(raw)
            if found and int(found.group(1)) < FIRST_PSEUDO_TOOL:
                noted, note_at = int(found.group(1)), index
                continue
        code = raw.split(";", 1)[0].strip()
        head = _COMMAND_WORD_RE.match(code) if code else None
        if head is None or head.group(3):
            continue
        letter = head.group(1).upper()
        number = int(head.group(2))
        if letter == "T":
            if number >= FIRST_PSEUDO_TOOL:
                continue
            if not extruded:
                return None
            selects_later = True
            break
        if (
            not extruded
            and f"{letter}{number}" in _EXTRUDING_MOVES
            and has_axis_word(code, "XYZ")
            and (axis_value(code, "E") or 0.0) > 0
        ):
            extruded = True
    if not noted or not selects_later:
        return None
    ending = "\r\n" if lines[note_at].endswith("\r\n") else "\n"
    lines.insert(note_at + 1, f"T{noted}{ending}")
    tmp_path = f"{gcode_path}.first"
    try:
        with open(tmp_path, "w", encoding="utf-8", errors="surrogateescape", newline="") as dst:
            dst.writelines(lines)
        os.replace(tmp_path, gcode_path)
    except OSError:
        return None
    return noted


@dataclass(frozen=True)
class SlicerFilamentTotals:
    """What a slicer wrote about the filament a file uses, per extruder.

    ``mm``, ``grams`` and ``cm3`` list one value per extruder the print
    uses, as the slicer lists them; empty when it wrote no such line.
    ``total_g`` is the one-number total some slicers write beside the
    list (``; total filament used [g]``), or ``None``.
    """

    mm: tuple[float, ...] = ()
    grams: tuple[float, ...] = ()
    cm3: tuple[float, ...] = ()
    total_g: float | None = None

    @property
    def total_mm(self) -> float:
        return float(sum(self.mm))

    @property
    def weight_g(self) -> float | None:
        """The plate's grams: the per-extruder sum when it is written and
        positive, else the one-number total, else ``None``."""
        if self.grams and sum(self.grams) > 0:
            return float(sum(self.grams))
        if self.total_g is not None and self.total_g > 0:
            return self.total_g
        return None


#: Each spelling of a filament total Kiln reads, with the kind of value it
#: holds.  PrusaSlicer, SuperSlicer and OrcaSlicer write ``; filament used
#: [mm] = 11040.26, 584.30`` (one value per extruder the print uses),
#: Bambu Studio ``; total filament length [mm] : 1227.58``, Cura
#: ``;Filament used: 4.523m``, Slic3r ``; filament used = 1034.5mm
#: (7.4cm3)`` and Simplify3D ``; Filament length: 4523.4 mm``.  Where the
#: kind is ``None`` the unit written with the value decides it, millimeters
#: when none is written.  Every value of a list is kept.
_FILAMENT_LINES: tuple[tuple[str | None, re.Pattern[str]], ...] = (
    ("mm", re.compile(r"^;[ \t]*filament used \[mm\][ \t]*=[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M)),
    ("mm", re.compile(r"^;[ \t]*total filament length \[mm\][ \t]*:[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M)),
    ("g", re.compile(r"^;[ \t]*filament used \[g\][ \t]*=[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M)),
    ("g", re.compile(r"^;[ \t]*total filament weight \[g\][ \t]*:[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M)),
    ("cm3", re.compile(r"^;[ \t]*filament used \[cm3\][ \t]*=[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M)),
    ("total_g", re.compile(r"^;[ \t]*total filament used \[g\][ \t]*=[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M)),
    (None, re.compile(r"^;[ \t]*filament[ _]used[ \t]*[:=][ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M)),
    (None, re.compile(r"^;[ \t]*filament length[ \t]*[:=]?[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M)),
)

_FILAMENT_PIECE_RE = re.compile(rf"\s*(?P<n>{GCODE_NUMBER})\s*(?P<unit>mm|m|g|cm3)?(?![a-z])", re.I)
_UNIT_KINDS = {"mm": ("mm", 1.0), "m": ("mm", 1000.0), "g": ("g", 1.0), "cm3": ("cm3", 1.0)}


def filament_values(text: str) -> tuple[list[float], str | None]:
    """The numbers of a slicer's comma-separated list, and their kind.

    Each piece is read from its head, so trailing text is left alone
    (``1034.5mm (7.4cm3)`` is 1034.5 mm), and meters become millimeters.
    The kind is ``"mm"``, ``"g"`` or ``"cm3"`` when a unit is written and
    ``None`` when none is.  The list stops at the first piece that does
    not start with a number; pieces written in different kinds of unit
    read as nothing.
    """
    values: list[float] = []
    kinds: set[str] = set()
    for piece in re.split(r"[,;]", text):
        if not piece.strip():
            break
        m = _FILAMENT_PIECE_RE.match(piece)
        if m is None:
            break
        value = float(m.group("n"))
        unit = (m.group("unit") or "").lower()
        if unit:
            kind, scale = _UNIT_KINDS[unit]
            kinds.add(kind)
            value *= scale
        values.append(value)
    if len(kinds) > 1:
        return [], None
    return values, (kinds.pop() if kinds else None)


def slicer_filament_totals(text: str) -> SlicerFilamentTotals:
    """The filament totals a slicer wrote into *text*, per extruder.

    The one reader for what a slicer says a file uses.  A door that must
    find one printer's own spelling (the completion step for a printer
    screen, :mod:`kiln.printers.gcode_complete`) matches that line itself
    and reads its numbers with :func:`filament_values`.  The first line of
    each kind wins.  Never raises.
    """
    # Only a comment that names filament can carry a total, so only those
    # comments are searched.
    candidates = "\n".join(
        line
        for line in text.splitlines()
        if ("ilament" in line or "ILAMENT" in line) and line.lstrip().startswith(";")
    )
    found: dict[str, tuple[float, ...]] = {}
    total_g: float | None = None
    for kind, pattern in _FILAMENT_LINES:
        m = pattern.search(candidates)
        if m is None:
            continue
        values, unit_kind = filament_values(m.group("v"))
        if not values:
            continue
        if kind == "total_g":
            if total_g is None and unit_kind in (None, "g"):
                total_g = values[0]
            continue
        if kind is None:
            kind = unit_kind or "mm"
        elif unit_kind not in (None, kind):
            continue
        found.setdefault(kind, tuple(values))
    return SlicerFilamentTotals(
        mm=found.get("mm", ()),
        grams=found.get("g", ()),
        cm3=found.get("cm3", ()),
        total_g=total_g,
    )


#: The filament types a slicer sliced for, one per filament slot:
#: PrusaSlicer, OrcaSlicer and Bambu Studio write ``; filament_type =
#: PLA;PLA;PETG`` in a G-code file's settings block, and PrusaSlicer writes
#: the same line into a project it saves; a settings file of bare lines
#: writes it without the ``;``.  Bambu Studio and OrcaSlicer save a
#: project's settings as one JSON object instead, the types a list under
#: the same key (:func:`slicer_json_settings`).  Cura-style headers write
#: one ``;MATERIAL:PLA``.  OrcaSlicer's note at each prime-tower tool
#: change, ``; material : PLA -> PETG``, is not a setting and is never read.
_FILAMENT_TYPE_LINE = re.compile(r"^(?:;[ \t]*)?filament_type[ \t]*=[ \t]*(?P<v>\S.*?)[ \t]*$", re.I | re.M)
_CURA_MATERIAL_LINE = re.compile(r"^;[ \t]*MATERIAL:[ \t]*(?P<v>\S.*?)[ \t]*$", re.M)


_JSON_OBJECT_START = re.compile(r"\s*\{")


def slicer_json_settings(text: str) -> dict[str, Any] | None:
    """The settings of a project Bambu Studio or OrcaSlicer saved, which
    they write as one JSON object: each value a string, or a list with one
    entry per extruder or filament.  ``None`` for text that is not one
    JSON object -- a G-code file, PrusaSlicer's lines, a file cut short.
    Never raises.
    """
    if _JSON_OBJECT_START.match(text) is None:
        return None
    try:
        settings = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return settings if isinstance(settings, dict) else None


def slicer_filament_types(text: str) -> tuple[str, ...]:
    """The filament type the slicer sliced each filament slot for, as it
    wrote them into *text* (a G-code file or a 3MF's settings text), or
    ``()`` when it names none.

    The one reader of a print file's material: every door that reports
    what a file was sliced for calls it.  One entry per slot, in slot
    order, so entry ``i`` is tool ``T<i>``'s; a slot the slicer left blank
    stays ``""`` to keep that order.  The first line wins: a file Kiln
    wrapped for a printer states the types it told the printer before the
    slicer's own block.  Never raises.
    """
    settings = slicer_json_settings(text)
    if settings is not None:
        listed = settings.get("filament_type")
        if isinstance(listed, str):
            listed = listed.split(";") if listed.strip() else []
        return tuple(str(slot).strip() for slot in listed) if isinstance(listed, list) else ()
    candidates = "\n".join(
        line.strip()
        for line in text.splitlines()
        if "filament_type" in line.lower() or "MATERIAL:" in line
    )
    m = _FILAMENT_TYPE_LINE.search(candidates)
    if m is not None:
        return tuple(part.strip().strip('"').strip() for part in m.group("v").split(";"))
    m = _CURA_MATERIAL_LINE.search(candidates)
    return (m.group("v"),) if m is not None else ()


def slicer_material_label(types: Iterable[str]) -> str | None:
    """A print file's material as one label: each filament type once, in
    slot order, upper-cased and joined with `` + `` (``"PLA"``, ``"PLA +
    PETG"``); ``None`` when it names none.  What a listing shows; never the
    raw per-slot list, which read as one material called ``"PLA;PLA"``."""
    words = [str(t).strip().upper() for t in types]
    return " + ".join(dict.fromkeys(w for w in words if w)) or None


# ---------------------------------------------------------------------------
# The nozzle a file was sliced for
# ---------------------------------------------------------------------------

#: PrusaSlicer, OrcaSlicer and Bambu Studio write ``; nozzle_diameter = 0.4``
#: in their settings block, one entry per extruder (``0.4,0.4``).  Cura
#: writes no such line.
_NOZZLE_DIAMETER_LINE = re.compile(r"^;[ \t]*nozzle_diameter[ \t]*=[ \t]*(?P<v>\S.*?)[ \t]*$", re.I | re.M)
#: Nozzles run from 0.2 mm to under 2 mm; a figure outside this is not one.
_NOZZLE_DIAMETER_BOUNDS_MM = (0.0, 5.0)


def slicer_nozzle_diameters(text: str) -> tuple[tuple[float, ...], ...]:
    """Every statement *text* makes of the nozzle it was sliced for, in file
    order: one tuple per ``nozzle_diameter`` setting line, one entry per
    extruder.  ``()`` when it states none.

    A file a printer's package was wrapped around can state it twice -- in
    the header the printer reads, then in the slicer's own block.  The LAST
    statement is the slicer's: the size the toolpath was laid out for.
    Never raises.
    """
    candidates = "\n".join(line.strip() for line in text.splitlines() if "nozzle_diameter" in line.lower())
    low, high = _NOZZLE_DIAMETER_BOUNDS_MM
    statements: list[tuple[float, ...]] = []
    for m in _NOZZLE_DIAMETER_LINE.finditer(candidates):
        sizes: list[float] = []
        for part in re.split(r"[,;]", m.group("v")):
            with contextlib.suppress(ValueError):
                size = float(part)
                if low < size <= high:
                    sizes.append(size)
        if sizes:
            statements.append(tuple(sizes))
    return tuple(statements)


# ---------------------------------------------------------------------------
# The filament-to-nozzle map a file states
# ---------------------------------------------------------------------------

_FILAMENT_MAP_LINE = re.compile(r"^;\s*filament_map\s*=\s*(.+?)\s*$")
_FILAMENT_MAP_MODE_LINE = re.compile(r"^;\s*filament_map_mode\s*=\s*(.+?)\s*$")


def stated_filament_map(lines: Iterable[str]) -> tuple[list[int] | None, str | None]:
    """``(map, mode)`` as the sliced file whose *lines* are given states it.

    ``map`` lists, per filament in order, the nozzle (1 for the first) that
    prints it, or is ``None`` when the file states none in whole numbers;
    ``mode`` is who chose it, in the slicer's own word, or ``None``.  The
    first statement of each counts.  Never raises.
    """
    stated: list[int] | None = None
    mode: str | None = None
    for line in lines:
        if not line.startswith(";"):
            continue
        found = _FILAMENT_MAP_LINE.match(line)
        if found:
            if stated is None:
                parts = [part.strip() for part in found.group(1).split(",")]
                if parts and all(part.isdigit() for part in parts):
                    stated = [int(part) for part in parts]
            continue
        found = _FILAMENT_MAP_MODE_LINE.match(line)
        if found and mode is None:
            mode = found.group(1)
    return stated, mode


_FILAMENT_MAP_STATEMENT = re.compile(r"^;\s*filament_map\s*=.*$", re.MULTILINE)


def states_several_nozzles(text: str) -> bool:
    """Whether the sliced file *text* puts a filament on a nozzle beyond
    the first, by its own stated filament-to-nozzle map
    (:func:`stated_filament_map`, read from its statement lines only)."""
    stated, _mode = stated_filament_map(m.group(0) for m in _FILAMENT_MAP_STATEMENT.finditer(text))
    return bool(stated) and max(stated) > 1


def file_states_several_nozzles(path: str | None) -> bool:
    """:func:`states_several_nozzles` for the sliced file at *path*, read
    where a slicer writes its own figures
    (:func:`kiln.file_metadata.sliced_gcode_lines`); ``False`` for a file
    that cannot be read.  Never raises."""
    if not path:
        return False
    from kiln.file_metadata import sliced_gcode_lines

    return states_several_nozzles("\n".join(sliced_gcode_lines(path) or ()))


# ---------------------------------------------------------------------------
# The slicer's own print time and layer count
# ---------------------------------------------------------------------------

_DURATION_PART_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])",
    re.IGNORECASE,
)
_SECONDS_PER_UNIT = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_duration(text: str) -> int | None:
    """Seconds in a duration the way slicers write one, or ``None``.

    ``1d 2h 30m 15s`` (PrusaSlicer, OrcaSlicer, Bambu Studio), ``1 hours 42
    minutes`` (Simplify3D), ``6632`` (Cura writes bare seconds).
    """
    raw = text.strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return int(float(raw))
    parts = _DURATION_PART_RE.findall(raw)
    if not parts:
        return None
    return int(round(sum(float(n) * _SECONDS_PER_UNIT[unit[0].lower()] for n, unit in parts)))


def format_duration(seconds: int) -> str:
    """*seconds* the way slicers write a duration (``1h 50m 32s``), which
    :func:`parse_duration` reads back to the same number."""
    days, rest = divmod(max(0, int(seconds)), 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{n}{unit}" for n, unit in ((days, "d"), (hours, "h"), (minutes, "m"), (secs, "s")) if n]
    return " ".join(parts) or "0s"


@dataclass(frozen=True)
class SlicerPrintTime:
    """The whole print's time as a slicer wrote it: seconds, and its words."""

    seconds: int
    as_written: str


#: Each spelling of the whole print's time, most trusted first.  PrusaSlicer
#: and OrcaSlicer write ``; estimated printing time (normal mode) = 1h 50m
#: 32s``, then a slower ``(silent mode)`` line for printers that have one;
#: Bambu Studio ``; model printing time: 14m 49s; total estimated time: 21m
#: 5s``; Cura ``;TIME:6632`` (``;PRINT.TIME:6632`` in its UltiMaker header);
#: Simplify3D ``;   Build time: 1 hours 42 minutes``.  A first-layer time is
#: never the print's time, and neither is Cura's per-layer ``;TIME_ELAPSED``.
_PRINT_TIME_LINES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^;[ \t]*estimated printing time(?:[ \t]*\(normal mode\))?[ \t]*=[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M),
    re.compile(r"^;(?:[^\n]*;)?[ \t]*total estimated time[ \t]*:[ \t]*(?P<v>[^;\n]+?)[ \t]*(?:;|$)", re.I | re.M),
    re.compile(r"^;[ \t]*(?:PRINT\.)?TIME[ \t]*[:=][ \t]*(?P<v>\d+(?:\.\d+)?)[ \t]*$", re.I | re.M),
    re.compile(r"^;[ \t]*Build time[ \t]*:?[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M),
    re.compile(r"^;[ \t]*estimated printing time[ \t]*\([^)\n]*\)[ \t]*=[ \t]*(?P<v>.+?)[ \t]*$", re.I | re.M),
)

#: Each spelling of the print's layer total.  OrcaSlicer and Bambu Studio
#: write ``; total layer number: 225`` at the top (OrcaSlicer also ``; total
#: layers count = 225`` at the end); Cura writes ``;LAYER_COUNT:150``.
#: PrusaSlicer writes none — its ``; interlocking_beam_layer_count = 2`` is a
#: setting, never the print's layer count.
_LAYER_COUNT_LINES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^;[ \t]*total layer number[ \t]*[:=][ \t]*(?P<v>\d+)[ \t]*$", re.I | re.M),
    re.compile(r"^;[ \t]*total layers count[ \t]*[:=][ \t]*(?P<v>\d+)[ \t]*$", re.I | re.M),
    re.compile(r"^;[ \t]*LAYER_COUNT[ \t]*[:=][ \t]*(?P<v>\d+)[ \t]*$", re.I | re.M),
)


def _comments_naming(text: str, *words: str) -> str:
    """The comment lines of *text* that contain any of *words* — the only
    lines a slicer's own figures can be on, and a small fraction of a plate."""
    return "\n".join(
        line
        for line in text.splitlines()
        if any(word in line for word in words) and line.lstrip().startswith(";")
    )


#: The banner a file that carries a print on from a layer opens with
#: (``; ... RESUME FROM LAYER`` then ``; target_layer: N``): a resume after a
#: stop, or the rest of a print edited while it ran.
_CONTINUES_FROM_LAYER = re.compile(r"^;[^\n]*\bRESUME FROM LAYER[ \t]*$|^;[ \t]*target_layer[ \t]*:", re.M)
#: How far into a file that banner is looked for.
_CONTINUES_WITHIN_CHARS = 2048


def continues_a_print(text: str | Iterable[str]) -> bool:
    """Whether *text* (a file's text or its lines) carries a print on from a
    layer rather than printing from the first: such a file keeps the whole
    print's time comments, which are never its own time.  Never raises."""
    try:
        if not isinstance(text, str):
            head: list[str] = []
            size = 0
            for line in text:
                head.append(line)
                size += len(line) + 1
                if size >= _CONTINUES_WITHIN_CHARS:
                    break
            text = "\n".join(head)
        return bool(_CONTINUES_FROM_LAYER.search(text.lstrip()[:_CONTINUES_WITHIN_CHARS]))
    except Exception:  # noqa: BLE001 -- unreadable text is an ordinary file
        return False


def states_print_time(line: str) -> bool:
    """Whether *line* is a comment stating the print's time in one of the
    spellings :func:`slicer_print_time` reads."""
    stripped = line.strip()
    return stripped.startswith(";") and any(p.search(stripped) for p in _PRINT_TIME_LINES)


def slicer_print_time(text: str) -> SlicerPrintTime | None:
    """The whole print's time as the slicer wrote it into *text*, or ``None``.

    The one reader of a slicer's time estimate: every door that reports a
    print time from a G-code file's own comments calls it.  A file that
    carries a print on from a layer (:func:`continues_a_print`) states no
    time of its own: ``None``.  Never raises.
    """
    if continues_a_print(text):
        return None
    candidates = _comments_naming(text, "ime", "IME")
    for pattern in _PRINT_TIME_LINES:
        m = pattern.search(candidates)
        if m is None:
            continue
        seconds = parse_duration(m.group("v"))
        if seconds is not None:
            return SlicerPrintTime(seconds=seconds, as_written=m.group("v").strip())
    return None


@dataclass(frozen=True)
class SlicerMadeBy:
    """The slicer that wrote a file, as the file says: its name and version.

    ``version`` is ``None`` when the file names the slicer and no version.
    """

    name: str
    version: str | None

    @property
    def label(self) -> str:
        """``"BambuStudio 02.06.00.51"``, or the name alone."""
        return f"{self.name} {self.version}" if self.version else self.name


#: A version as slicers write it: ``2.9.4``, ``02.06.00.51``, ``2.9.0-rc1``,
#: Creality Print's ``V6.0.0`` (the V is not kept).  It stops at
#: PrusaSlicer's build tag (``2.9.4+MacOS-arm64``) and at the `` on <date>``
#: that follows.
_VERSION = r"[Vv]?(?P<version>\d+(?:\.\d+)*(?:-[0-9A-Za-z.]+)?)"

#: The line a slicer signs a file with.  PrusaSlicer, OrcaSlicer and their
#: forks write ``; generated by PrusaSlicer 2.9.4+MacOS-arm64 on <date>
#: at <time> UTC``; Cura ``;Generated with Cura_SteamEngine 5.5.0``;
#: Simplify3D ``; G-Code generated by Simplify3D(R) Version 4.1.2``.
_SIGNED_BY = re.compile(
    rf"^;[ \t]*(?:G-Code[ \t]+)?generated (?:by|with)[ \t]+(?P<name>[A-Za-z][\w\-]*)"
    rf"(?:\(R\))?(?:[ \t]+Version)?(?:[ \t]+{_VERSION})?",
    re.I,
)

#: The header line a file names a slicer on when nothing signed it: Bambu
#: Studio writes ``; BambuStudio 02.06.00.51`` under ``; HEADER_BLOCK_START``
#: and no "generated by" anywhere; an older Simplify3D ``; Simplify3D(R)
#: Version 5.0``.  Read only in the first :data:`_STAMP_WITHIN_LINES` lines.
#: Kiln writes the same Bambu header (``; BambuStudio 02.05.00.66``) when it
#: packages a file for a Bambu printer, because the printer looks for it, and
#: says so on :data:`PACKAGED_BY_KILN`; the slicer's own signature, kept in
#: the body, wins wherever it is.
_HEADER_STAMPS: tuple[re.Pattern[str], ...] = (
    re.compile(rf"^;[ \t]*(?P<name>[A-Za-z][\w\-]*(?:Studio|Slicer))[ \t]+{_VERSION}[ \t]*$"),
    re.compile(rf"^;[ \t]*(?P<name>Simplify3D)\(R\)[ \t]*Version[ \t]+{_VERSION}", re.I),
)
_STAMP_WITHIN_LINES = 20

#: UltiMaker's header names its engine on two lines:
#: ``;GENERATOR.NAME:Cura_SteamEngine`` and ``;GENERATOR.VERSION:5.5.0``.
_GENERATOR_NAME = re.compile(r"^;[ \t]*GENERATOR\.NAME[ \t]*:[ \t]*(?P<name>[A-Za-z][\w\-]*)")
_GENERATOR_VERSION = re.compile(rf"^;[ \t]*GENERATOR\.VERSION[ \t]*:[ \t]*{_VERSION}")

#: The line Kiln writes, after the Bambu header, on a file it packaged for a
#: Bambu printer: that header is then Kiln's, never a fact about the slicer.
PACKAGED_BY_KILN = "; packaged by Kiln for a Bambu printer"

#: Names a file can be signed with that are no slicer: Kiln signs the files it
#: merges (``; Generated by Kiln``) above the slicer's own line.
_NOT_A_SLICER = frozenset({"kiln"})

#: The most of a name or a version that is kept, so a crafted line is never
#: recorded whole.
_NAME_CHARS = 48
_VERSION_CHARS = 24


def _each_line(text: str) -> Iterator[str]:
    """Each line of *text*, one at a time, never building the whole list: a
    sliced file is tens of megabytes of short lines."""
    start, end = 0, len(text)
    while start < end:
        stop = text.find("\n", start)
        if stop < 0:
            stop = end
        yield text[start:stop]
        start = stop + 1


def _made_by(name: str, version: str | None) -> SlicerMadeBy:
    return SlicerMadeBy(name=name[:_NAME_CHARS], version=version[:_VERSION_CHARS] if version else None)


def _is_a_name(name: str) -> bool:
    """A slicer's name as slicers write it (``PrusaSlicer``, ``Cura_SteamEngine``,
    ``Slic3r``), never a plain word (``; generated by the slicer``)."""
    return name.lower() not in _NOT_A_SLICER and any(c.isupper() or c.isdigit() for c in name)


def slicer_made_by(text: str | Iterable[str]) -> SlicerMadeBy | None:
    """The slicer that wrote a file, read from its own lines, or ``None`` when
    the file does not say.

    *text* is the file's text or its lines, read one at a time and stopping
    at the slicer's signature.  The line a slicer signs the file with wins;
    UltiMaker's two-line generator header next; a Bambu-style header line
    counts only when nothing signed the file and Kiln did not write that
    header (see :data:`_HEADER_STAMPS`).

    The one reader of which slicer made a file: every door that records or
    reports it calls this, never a pattern of its own.  Never raises.
    """
    stamp: SlicerMadeBy | None = None
    generator: str | None = None
    generator_version: str | None = None
    packaged = False
    lines = _each_line(text) if isinstance(text, str) else text
    for number, raw in enumerate(lines):
        line = raw.strip()
        if not line.startswith(";"):
            continue
        m = _SIGNED_BY.match(line)
        if m is not None and _is_a_name(m.group("name")):
            return _made_by(m.group("name"), m.group("version"))
        if line.startswith(PACKAGED_BY_KILN):
            packaged = True
        if generator is None and (m := _GENERATOR_NAME.match(line)) is not None:
            generator = m.group("name")
        if generator_version is None and (m := _GENERATOR_VERSION.match(line)) is not None:
            generator_version = m.group("version")
        if stamp is None and number < _STAMP_WITHIN_LINES:
            for pattern in _HEADER_STAMPS:
                m = pattern.match(line)
                if m is not None:
                    stamp = _made_by(m.group("name"), m.group("version"))
                    break
    if generator is not None:
        return _made_by(generator, generator_version)
    return None if packaged else stamp


def slicer_layer_count(text: str) -> int | None:
    """The print's layer total as the slicer wrote it into *text*, or
    ``None`` when it wrote none (PrusaSlicer never does).  Never raises."""
    candidates = _comments_naming(text, "ayer", "AYER")
    for pattern in _LAYER_COUNT_LINES:
        m = pattern.search(candidates)
        if m is not None:
            return int(m.group("v"))
    return None
