"""Creality Print as a slicer Kiln drives.

Creality Print is built on OrcaSlicer and takes the same command line
(``--slice``, ``--outputdir``, ``--load-settings``, ``--load-filaments``, JSON
presets), so :func:`kiln.slicer.slice_file` drives it on the Orca path.  This
module holds the five ways it differs, in one place:

* its command line runs only after ``--cli``; without it the program opens
  its window (:func:`command_for`);
* it writes G-code only when asked with ``--need-gcode-file``
  (:func:`command_for`);
* it has no ``--arrange``, ``--orient`` or ``--export-3mf`` and refuses a
  command naming them, and it moves and turns every plate that is not a
  project file.  A project is sliced where its parts are placed, with the
  settings inside it, so a plate goes to it as a project carrying Kiln's
  settings (:func:`as_project`).  A plate of several objects is joined into
  one object first (:func:`kiln.multicolor_3mf.one_object_copy`), and where
  the plate landed is read back from the G-code (:func:`plate_placed`);
* a project file another slicer saved carries that slicer's settings
  (:func:`is_project_3mf`), and any 3MF may carry settings of its own, so
  a plate goes over rebuilt as Kiln's own, carrying none of them;
* its G-code's accelerations are brought in line with the settings it
  states (:func:`settle_accelerations`).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import zipfile
from collections.abc import Sequence
from typing import Any

from kiln import run_program

logger = logging.getLogger(__name__)

#: What people call it.
SAID = "Creality Print"

#: Words its program's name or version banner carries.
MARKS = ("crealityprint", "creality print", "creality_print")

#: Flags its command line does not have; each takes one value.
_NOT_ITS_FLAGS = frozenset({"--arrange", "--orient", "--export-3mf"})

#: Flags it refuses for a project, whose settings are inside it; each takes
#: one value.
_PRESET_FLAGS = frozenset({"--load-settings", "--load-filaments"})

#: Where a project keeps its settings.
_PROJECT_SETTINGS = "Metadata/project_settings.config"

#: Fields that say where a preset came from, not how to print: a project
#: names its presets under its own keys instead (:func:`as_project`).
_PRESET_RECORD = frozenset({
    "type", "name", "from", "instantiation", "inherits", "compatible_printers",
    "compatible_printers_condition", "version", "setting_id", "filament_id",
})

#: Routines each filament states for itself.  The slicer records one per
#: loaded filament, ``" "`` for a filament whose preset states none, so a
#: project states one per slot the same way.
_PER_FILAMENT_ROUTINES = ("filament_start_gcode", "filament_end_gcode")
_UNSTATED_ROUTINE = " "

#: Settings stated once that a project keeps one of per plate.
_PER_PLATE = ("wipe_tower_x", "wipe_tower_y")

#: The purge volumes a plate may carry into its project, numbers only.
_PURGE = ("flush_volumes_matrix", "flush_multiplier")

#: The parts of Kiln's plate a project copies, beside the model under ``3D/``
#: and its pictures: the package's own records, the per-object filaments
#: Kiln wrote, and the pauses and color changes placed at layer heights.
_PROJECT_PARTS = frozenset({
    "[content_types].xml", "_rels/.rels", "metadata/model_settings.config",
    "metadata/custom_gcode_per_layer.xml",
})
_PICTURES = (".png", ".jpg", ".jpeg")

#: The ``Application`` a project Creality Print saves names, before its version.
_OWN_APPLICATION = "Creality_Print V"
_MODEL_TAG = re.compile(rb"<model\b[^>]*>")

#: The version line its command-line help opens with: ``Creality-7.3.2.6412:``.
_HELP_BANNER = re.compile(r"^Creality-(?P<version>\d+(?:\.\d+)+)", re.M)

#: The generators whose 3MF it opens as a project: the ``Application`` tag
#: prefixes it reads, and the Creality sidecar it also accepts.
_PROJECT_APPLICATIONS = ("BambuStudio-", "OrcaSlicer-", "Creality_Print V")
_CREALITY_SIDECAR = "metadata/creality.config"
_APPLICATION_TAG = re.compile(rb"""<metadata\b[^>]*\bname\s*=\s*["']Application["'][^>]*>([^<]*)</metadata>""")

#: What Creality Print says when it refuses Kiln's settings for a file it
#: reads as a project, whatever :func:`is_project_3mf` concluded.
PROJECT_REFUSAL = "cannot be used when slicing a 3MF project"

#: The sentence a person is told when a project file cannot be sliced with
#: Kiln's settings on this computer.
PROJECT_REFUSED_SAID = (
    "This 3MF is a project file saved by another slicer, with that slicer's settings inside. "
    "Creality Print slices a project only with those settings, not with Kiln's settings for your "
    "printer, so nothing was sliced. Install OrcaSlicer or Bambu Studio and Kiln will slice it with "
    "that, or export the parts as STL files and slice those."
)

#: How far the printed parts may sit from where the plate placed them before
#: the plate counts as moved, in mm.  Extrusion centrelines run half a line
#: inside a part's outline, so the drawn footprint is about one line width
#: smaller than the mesh's; this is well above that.
PLACEMENT_TOLERANCE_MM = 1.5

#: Feature types that are not the parts themselves: the skirt, brim, purge
#: and prime towers, supports, and the printer's own start and end lines.
_NOT_THE_PARTS = ("skirt", "brim", "tower", "purge", "support", "custom")


def is_creality_print(info: Any) -> bool:
    """Whether the installed slicer *info* (a :class:`kiln.slicer.SlicerInfo`)
    is Creality Print, by its name, its program's file name or its version
    banner."""
    seen = " ".join(
        str(part or "")
        for part in (getattr(info, "name", ""), os.path.basename(getattr(info, "path", "") or ""), getattr(info, "version", ""))
    ).lower()
    return any(mark in seen for mark in MARKS)


def named_creality_print(path: str) -> bool:
    """Whether the program at *path* is Creality Print by its file name."""
    return any(mark in os.path.basename(path).lower() for mark in MARKS)


def version_banner(path: str) -> str | None:
    """Creality Print's version as ``CrealityPrint-7.3.2.6412``, read from its
    command-line help; ``None`` when it cannot be read.  ``--version`` is not
    one of its options."""
    try:
        result = run_program.run(
            [path, "--cli", "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:  # noqa: BLE001 -- a version is a nicety
        logger.debug("No version from %s: %s", path, exc)
        return None
    found = _HELP_BANNER.search(f"{result.stdout or ''}\n{result.stderr or ''}")
    return f"CrealityPrint-{found.group('version')}" if found else None


def command_for(cmd: list[str], *, project: bool = False) -> list[str]:
    """*cmd*, an Orca-dialect slicing command (program first), as Creality
    Print takes it: ``--cli`` and ``--need-gcode-file`` after the program,
    and every flag it does not have dropped with its value.  For a *project*
    (:func:`as_project`) the preset flags go too: its settings are inside it."""
    dropped = _NOT_ITS_FLAGS | (_PRESET_FLAGS if project else frozenset())
    out = [cmd[0], "--cli", "--need-gcode-file"]
    skip = False
    for word in cmd[1:]:
        if skip:
            skip = False
            continue
        if word in dropped:
            skip = True
            continue
        out.append(word)
    return out


def project_version(info: Any) -> str | None:
    """The version of the installed Creality Print *info* (a
    :class:`kiln.slicer.SlicerInfo`), as a project it saves names it
    (``7.3.3.6461``); ``None`` when its version was not read."""
    found = re.search(r"\d+(?:\.\d+)+", str(getattr(info, "version", "") or ""))
    return found.group(0) if found else None


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else value


def project_settings(
    machine: dict[str, Any], process: dict[str, Any], filaments: Sequence[dict[str, Any]],
    purge: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """The settings a project carries for Kiln's *machine*, *process* and
    *filaments* presets (one per slot, in slot order), as the slicer records
    the settings of presets it loads: the machine's and the process's as they
    are, each filament setting one entry per slot, and each preset named under
    the key a project names it by.  *purge* is the purge volumes the plate
    saved, numbers only (:func:`kiln.project_plates.saved_purge_settings`),
    for the presets that do not state them; nothing else a file says of
    itself is carried."""
    settings: dict[str, Any] = {}
    for preset in (machine, process):
        settings.update({key: value for key, value in preset.items() if key not in _PRESET_RECORD})
    stated = set().union(*filaments) - _PRESET_RECORD if filaments else set()
    for key in sorted(stated):
        entries: list[Any] = []
        for preset in filaments:
            value = preset.get(key, filaments[0].get(key))
            entries.extend(value if isinstance(value, list) else [value])
        settings[key] = entries
    for key in _PER_FILAMENT_ROUTINES:
        settings[key] = [_first(preset.get(key)) or _UNSTATED_ROUTINE for preset in filaments]
    for key in _PER_PLATE:
        if key in settings and not isinstance(settings[key], list):
            settings[key] = [str(settings[key])]
    settings["printer_settings_id"] = str(machine.get("name") or "")
    settings["print_settings_id"] = str(process.get("name") or "")
    settings["filament_settings_id"] = [str(preset.get("name") or "") for preset in filaments]
    for key in _PURGE:
        if purge and key in purge:
            settings.setdefault(key, list(purge[key]))
    return settings


def as_project(
    plate_path: str, out_path: str, *, machine_path: str, process_path: str,
    filament_paths: Sequence[str], version: str, purge: dict[str, list[str]] | None = None,
) -> bool:
    """Write *out_path*: the plate at *plate_path*, which Kiln wrote
    (:func:`kiln.multicolor_3mf.one_object_copy`), as a project Creality
    Print *version* opens, carrying Kiln's presets and *purge*
    (:func:`project_settings`).  Creality Print slices a project with the
    settings inside it and where its parts are placed.  Only the plate's
    parts, their filaments and painting, its pictures and the pauses placed
    in it are copied; a setting that runs a program is never written.
    ``False``, nothing written, when a preset or the plate cannot be read or
    the settings would run a program."""
    from kiln.slicer_profiles import runs_a_program
    from kiln.untrusted_zip import open_untrusted_zip

    try:
        machine, process = (_read_json(path) for path in (machine_path, process_path))
        filaments = [_read_json(path) for path in filament_paths]
        settings = project_settings(machine, process, filaments, purge)
        if not filaments or any(runs_a_program(str(key)) for key in settings):
            return False
        with open_untrusted_zip(plate_path) as src:
            names = [name for name in src.namelist() if _copied_into_project(name)]
            model = next((name for name in names if name.lower() == "3d/3dmodel.model"), None)
            if model is None:
                return False
            with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as dst:
                for name in names:
                    data = src.read(name)
                    if name == model:
                        data = _named_as_own(data, version)
                        if data is None:
                            raise ValueError("the plate's model has no model element")
                    dst.writestr(name, data)
                dst.writestr(_PROJECT_SETTINGS, json.dumps(settings, indent=1))
    except Exception as exc:  # noqa: BLE001 -- a plate not written goes as it was
        logger.debug("Plate %s not written as a project: %s", plate_path, exc)
        with contextlib.suppress(OSError):
            os.remove(out_path)
        return False
    return True


def _copied_into_project(name: str) -> bool:
    """Whether a part of Kiln's plate goes into the project: the model and its
    relationships, the per-object filaments Kiln wrote, pictures, and the
    pauses and color changes placed at layer heights."""
    low = name.lower()
    if low in _PROJECT_PARTS or low.startswith("3d/"):
        return not low.endswith("/")
    return low.startswith("metadata/") and low.endswith(_PICTURES)


def _read_json(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a preset")
    return data


def _named_as_own(model: bytes, version: str) -> bytes | None:
    """*model* (a 3MF model part) naming Creality Print *version* as the
    program that saved it; ``None`` when it has no model element."""
    tag = f'<metadata name="Application">{_OWN_APPLICATION}{version}</metadata>'.encode()
    found = _APPLICATION_TAG.search(model)
    if found is not None:
        return model[: found.start()] + tag + model[found.end():]
    opening = _MODEL_TAG.search(model)
    if opening is None:
        return None
    return model[: opening.end()] + b"\n " + tag + model[opening.end():]



def is_project_3mf(path: str) -> bool:
    """Whether Creality Print opens the 3MF at *path* as a project file: one
    whose model names Bambu Studio, OrcaSlicer or Creality Print as the
    program that saved it, or that carries Creality's own sidecar naming
    Creality.  ``False`` for anything else, an unreadable file included."""
    from kiln.untrusted_zip import open_untrusted_zip

    try:
        with open_untrusted_zip(path) as zf:
            names = {name.lower(): name for name in zf.namelist()}
            sidecar = names.get(_CREALITY_SIDECAR)
            if sidecar is not None:
                text = zf.read(sidecar)[:65536].decode("utf-8", "replace").lower()
                if "creality" in text:
                    return True
            model = names.get("3d/3dmodel.model")
            if model is None:
                return False
            with zf.open(model) as fh:
                head = fh.read(65536)
    except Exception as exc:  # noqa: BLE001 -- unreadable is not a project
        logger.debug("3MF %s not read as a project: %s", path, exc)
        return False
    return (_saved_by(head) or "").startswith(_PROJECT_APPLICATIONS)


def _saved_by(head: bytes) -> str | None:
    """The program a 3MF model part's *head* names as the one that saved it."""
    found = _APPLICATION_TAG.search(head)
    return found.group(1).decode("utf-8", "replace").strip() if found else None


def part_footprint(gcode_path: str) -> dict[str, float] | None:
    """The XY bounds of the moves that print the parts in the G-code at
    *gcode_path*: every extruding move outside the skirt, brim, towers,
    supports and the printer's own lines.  ``None`` when there are none or
    the file cannot be read."""
    x_lo = y_lo = float("inf")
    x_hi = y_hi = float("-inf")
    feature = ""
    in_tower = False
    found = False
    try:
        with open(gcode_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith(";"):
                    if line.startswith(";TYPE:"):
                        feature = line[6:].strip().lower()
                    elif "WIPE_TOWER_START" in line:
                        in_tower = True
                    elif "WIPE_TOWER_END" in line:
                        in_tower = False
                    continue
                if in_tower or not line.startswith("G1 ") or any(word in feature for word in _NOT_THE_PARTS):
                    continue
                x = y = None
                extrudes = False
                for word in line.split(";", 1)[0].split()[1:]:
                    axis, value = word[:1], word[1:]
                    try:
                        if axis == "X":
                            x = float(value)
                        elif axis == "Y":
                            y = float(value)
                        elif axis == "E":
                            extrudes = float(value) > 0
                    except ValueError:
                        continue
                if not extrudes:
                    continue
                if x is not None:
                    x_lo, x_hi, found = min(x_lo, x), max(x_hi, x), True
                if y is not None:
                    y_lo, y_hi, found = min(y_lo, y), max(y_hi, y), True
    except OSError as exc:
        logger.debug("No footprint from %s: %s", gcode_path, exc)
        return None
    if not found or x_lo == float("inf") or y_lo == float("inf"):
        return None
    return {"x_min": x_lo, "x_max": x_hi, "y_min": y_lo, "y_max": y_hi}


def plate_placed(
    expected: dict[str, float] | None, gcode_path: str, *, kept_together: bool,
) -> dict[str, Any] | None:
    """What Creality Print did to a plate's place on the bed: ``{"moved_mm",
    "turned", "kept_together", "said"}`` when the printed parts in the G-code
    at *gcode_path* stand away from where the plate placed them (*expected*,
    the plate's XY bounds) or are turned; ``None`` when they stand where they
    were placed, or either footprint is unknown.

    *kept_together* says whether the parts could only move as one (a plate
    of one object, or one joined by :func:`kiln.multicolor_3mf.one_object_copy`);
    when they could not, the sentence says the parts may have been moved
    apart.  Turned is read from the footprint's width and depth, so a half
    turn, which keeps both, reads as not turned.
    """
    actual = part_footprint(gcode_path)
    if expected is None or actual is None:
        return None
    width = expected["x_max"] - expected["x_min"]
    depth = expected["y_max"] - expected["y_min"]
    moved = (
        ((actual["x_min"] + actual["x_max"]) - (expected["x_min"] + expected["x_max"])) ** 2
        + ((actual["y_min"] + actual["y_max"]) - (expected["y_min"] + expected["y_max"])) ** 2
    ) ** 0.5 / 2.0
    turned = (
        abs((actual["x_max"] - actual["x_min"]) - width) > PLACEMENT_TOLERANCE_MM
        or abs((actual["y_max"] - actual["y_min"]) - depth) > PLACEMENT_TOLERANCE_MM
    )
    if moved <= PLACEMENT_TOLERANCE_MM and not turned:
        return None
    if turned and moved > PLACEMENT_TOLERANCE_MM:
        what = f"moved it about {moved:.0f} mm and turned it"
    elif turned:
        what = "turned it"
    else:
        what = f"moved it about {moved:.0f} mm"
    if kept_together:
        said = (
            f"{SAID} placed the plate on the bed itself: it {what}. The parts print the same, and "
            f"stay where you put them relative to each other."
        )
    else:
        said = (
            f"{SAID} arranged the plate on the bed itself, so the parts may not be where you put "
            f"them. Look at the preview before you print."
        )
    return {"moved_mm": round(moved, 1), "turned": turned, "kept_together": kept_together, "said": said}


#: The slicer named when none that keeps a plate's placement is installed.
_EXACT_LAYOUT_DOWNLOAD = "OrcaSlicer, a free slicer from orcaslicer.com,"


def offer_exact_layout(placed: dict[str, Any], slicer_name: str | None, slicer_path: str | None) -> dict[str, Any]:
    """*placed* (from :func:`plate_placed`) with the way to keep the plate
    exactly where it was placed: slicing with *slicer_name*, an installed
    Orca-family slicer at *slicer_path* that keeps a plate's placement, or,
    with none installed, OrcaSlicer as a free download.  Adds
    ``exact_with`` (``{"slicer", "path", "installed"}``) and says it in
    ``said``."""
    installed = bool(slicer_name and slicer_path)
    if installed:
        offer = f"If where they sit on the bed matters, slice with {slicer_name}, which is installed and keeps the placement exactly."
    else:
        offer = f"If where they sit on the bed matters, {_EXACT_LAYOUT_DOWNLOAD} keeps the placement exactly."
    return {
        **placed,
        "exact_with": {
            "slicer": slicer_name if installed else "OrcaSlicer",
            "path": slicer_path if installed else None,
            "installed": installed,
        },
        "said": f"{placed['said']} {offer}",
    }


_BUILD_ITEM = re.compile(rb"<item\b")


def build_object_count(path: str) -> int | None:
    """How many objects the 3MF at *path* places on the plate (its build
    items); ``None`` when it cannot be read."""
    from kiln.untrusted_zip import open_untrusted_zip

    try:
        with open_untrusted_zip(path) as zf:
            names = {name.lower(): name for name in zf.namelist()}
            model = names.get("3d/3dmodel.model")
            if model is None:
                return None
            data = zf.read(model)
    except Exception as exc:  # noqa: BLE001 -- unknown is said as unknown
        logger.debug("3MF %s build items not read: %s", path, exc)
        return None
    build = data.split(b"<build", 1)
    return len(_BUILD_ITEM.findall(build[1])) if len(build) == 2 else None


#: An acceleration command, in each form a G-code flavour takes.
_ACCELERATION_LINE = re.compile(r"^(?:M204\b[^;\n]*\b[SPT](?P<m204>[\d.]+)|SET_VELOCITY_LIMIT\b[^;\n]*\bACCEL=(?P<klipper>[\d.]+))")
_FIRST_FEATURE = ";TYPE:"
_SETTING = re.compile(r"^; (?P<key>gcode_flavor|default_acceleration|initial_layer_acceleration) = (?P<value>.*)$", re.M)


def _stated(value: str) -> float:
    """The first number of a setting the G-code's own settings block states
    (``10000`` or ``10000,10000``), ``0`` when there is none."""
    found = re.match(r"\s*([\d.]+)", value or "")
    return float(found.group(1)) if found else 0.0


def settle_accelerations(gcode_path: str) -> dict[str, int]:
    """Make the accelerations in Creality Print's G-code at *gcode_path* the
    ones its own settings state, the way the rest of the Orca family writes
    them.

    An acceleration of ``0`` is a setting nobody stated, never a request, so
    every command setting one is taken out.  When the file sets no
    acceleration at all while its settings state a first-layer one, that
    value is written once before the first printed line, in the form the
    file's G-code flavour takes.  Returns ``{"zero_taken", "first_layer_written"}``.
    """
    with open(gcode_path, encoding="utf-8", errors="surrogateescape", newline="") as fh:
        text = fh.read()
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    zero_taken = 0
    any_set = False
    for line in lines:
        found = _ACCELERATION_LINE.match(line)
        if found:
            value = float(found.group("m204") or found.group("klipper") or 0)
            if value == 0:
                zero_taken += 1
                continue
            any_set = True
        kept.append(line)
    settings = {m.group("key"): m.group("value") for m in _SETTING.finditer(text)}
    first_layer = _stated(settings.get("initial_layer_acceleration", "")) or _stated(settings.get("default_acceleration", ""))
    written = 0
    if not any_set and first_layer > 0 and _stated(settings.get("default_acceleration", "")) > 0:
        flavor = (settings.get("gcode_flavor") or "").strip().lower()
        value = int(round(first_layer))
        if flavor == "klipper":
            command = f"SET_VELOCITY_LIMIT ACCEL={value}"
        elif flavor in ("marlin2", "reprapfirmware"):
            command = f"M204 P{value}"
        else:
            command = f"M204 S{value}"
        for i, line in enumerate(kept):
            if line.startswith(_FIRST_FEATURE):
                newline = "\r\n" if line.endswith("\r\n") else "\n"
                kept.insert(i, f"{command} ; first-layer acceleration from the settings{newline}")
                written = value
                break
    if zero_taken or written:
        tmp = f"{gcode_path}.accel"
        with open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
            fh.writelines(kept)
        os.replace(tmp, gcode_path)
    return {"zero_taken": zero_taken, "first_layer_written": written}
