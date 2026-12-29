"""Steps a served tool asks this computer to do for it.

A served tool runs on Kiln's servers, which have no slicer and no printer.
When one needs a single thing only this computer can do, it answers
``status: "needs_local_step"`` with a ``local_steps`` list, and the same
tool is called again with what was done (``step_results``).  Nothing is
kept on the servers in between.

This module is the allow-list.  A step is carried out only when its kind is
one named here and everything about it passes that kind's own checks; a
kind this build does not know, or a step that asks for more than its kind
allows, is refused and nothing runs.  No step here commands a printer.

``slice``: slice one model that the servers handed back with the answer,
with a slicer flag list checked flag by flag against what a placement
needs.  The servers decide where the part goes; this computer's slicer
makes the toolpath; the servers then judge the result.

``printer_facts``: say which printers this install has -- each one's name,
connection kind and model, and when asked, a Klipper printer's own
configuration (one printer's, or every Klipper printer's for a fleet
triage; only the probe and bed settings a power-loss check reads, never its
serial port, CAN id or macros), what a printer is doing, the named printer's current reading (its
state, temperatures and progress, as numbers and words), the nozzle size the
named printer reports for itself, the named printer's AMS units and trays
(each tray's material and the unit's model, humidity and dryer state, for a
served drying check; never a spool's tag or a unit's serial), a Klipper
printer's heater checks with the last different reading this computer kept
(for a served heat check: heater names and four numbers each, and the
firmware version), the nozzle
each printer holds as its own setting, or the spools each printer reports loaded
and, for the colors the call asked about, whether each is loaded there, a
spool the person recorded owning, or neither (only the matching spools, as
recorded: brand, color, material) -- with the time they were read.  Never an address, a serial number or a
credential: a served tool needs to know WHAT the printer is and what it
reads, and nothing here tells it where the printer is or how to reach it.

``print_history``: this install's own recent print records, for a served
tool that learns from them -- which printer and material, how the print
went, and the settings and conditions it ran under; and, when this computer
holds them, whether the person's repair record sets a bad print aside, a
one-way code of the sliced settings, the spool as a one-way code, the
firmware version and how far the print got.  Never a file's name or
fingerprint, a spool's id, a note, or who recorded it.  They go with the one call that
asked and the servers keep none of it.

``act``: one of a short, fixed list of this install's OWN printer tools,
called with arguments checked name by name (:data:`ACT_TOOLS`).  The
servers decide the paid part (a speed checked against the machine's
range, a resume file built with its safety checks, which machines a fleet
stop reaches); this computer does the part only it can do, and does it
through the tool's own door, so every gate that would have fired had the
user's agent called the tool fires here too -- consent, the pre-flight,
the one-printer-at-a-time rule -- and the servers cannot skip or
pre-answer one.  Never firmware, never raw G-code, never a temperature,
and never a file the servers did not hand over with the answer.  The
user's agent is shown each action and its reason BEFORE anything runs
(:mod:`kiln.server` proposes them and runs them only on the agent's next
call); what each tool answered goes back with the same call, and the
servers keep none of it.

A step a served tool needs before it can answer at all (which printer a
speed is for) is read HERE before the first call (:func:`read_first`), so
the one round a call gets can be the round that acts.  Only a reading
kind may be done that way; a make or an act is never run on nobody's
say-so.
"""

from __future__ import annotations

import contextvars
import logging
import re
import subprocess
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from kiln import callers_printers, run_program
from kiln import plain_words as _plain_words

logger = logging.getLogger(__name__)

#: What a served tool answers when it needs a step done first.
NEEDS_LOCAL_STEP = "needs_local_step"
#: The most steps that MAKE something (a slice) carried out for one answer.
MAX_STEPS = 2
#: The most actions for one answer: a fleet stop names each machine once.
MAX_ACT_STEPS = 24
_SLICE_TIMEOUT_S = 300

_NUMBER = r"\d+(?:\.\d+)?"
#: A slicer value given as millimeters or as a share of another (``45%``).
_NUMBER_OR_SHARE = rf"{_NUMBER}%?"
#: Slicer flags a placement may carry, each with the shape its value must
#: have (``None``: the flag takes no value).  Nothing that names a file, a
#: script or an output place is here, so a step cannot make the slicer
#: read, write or run anything but the model it was handed.
_SLICE_FLAGS: dict[str, str | None] = {
    "--dont-arrange": None,
    "--bed-shape": rf"{_NUMBER}x{_NUMBER}(?:,{_NUMBER}x{_NUMBER}){{3}}",
    "--skirts": r"\d{1,2}",
    "--brim-type": r"no_brim",
    "--first-layer-height": _NUMBER,
    "--use-relative-e-distances": None,
    # The settings of the print a part is being added to, so what is laid
    # on it matches what is under it.
    "--layer-height": _NUMBER,
    "--nozzle-diameter": _NUMBER,
    "--filament-diameter": _NUMBER,
    "--extrusion-multiplier": _NUMBER,
    "--perimeters": r"\d{1,2}",
    "--top-solid-layers": r"\d{1,2}",
    "--bottom-solid-layers": r"\d{1,2}",
    "--fill-density": r"\d{1,3}%",
    "--fill-pattern": r"[a-z0-9]{3,20}",
    "--support-material": None,
    "--support-material-buildplate-only": None,
    "--extrusion-width": _NUMBER_OR_SHARE,
    "--perimeter-extrusion-width": _NUMBER_OR_SHARE,
    "--external-perimeter-extrusion-width": _NUMBER_OR_SHARE,
    "--infill-extrusion-width": _NUMBER_OR_SHARE,
    "--solid-infill-extrusion-width": _NUMBER_OR_SHARE,
    "--top-infill-extrusion-width": _NUMBER_OR_SHARE,
    "--first-layer-extrusion-width": _NUMBER_OR_SHARE,
    "--perimeter-speed": _NUMBER_OR_SHARE,
    "--external-perimeter-speed": _NUMBER_OR_SHARE,
    "--infill-speed": _NUMBER_OR_SHARE,
    "--solid-infill-speed": _NUMBER_OR_SHARE,
    "--top-solid-infill-speed": _NUMBER_OR_SHARE,
    "--travel-speed": _NUMBER,
    "--first-layer-speed": _NUMBER_OR_SHARE,
    "--elefant-foot-compensation": _NUMBER,
    "--raft-first-layer-expansion": _NUMBER,
    "--disable-fan-first-layers": r"\d{1,2}",
}


def _refusal(tool: str, code: str, message: str) -> dict[str, Any]:
    return {
        "success": False, "status": "error", "code": code, "tool": tool,
        "error": message, "why": "refused",
    }


def accepted_slice_flags() -> list[str]:
    """Every slicer flag a served slice step may carry, in the order kept
    here.  Sent with each served call, so the servers ask this install only
    for a slice it will make."""
    return list(_SLICE_FLAGS)


def _checked_slicer_args(args: Any) -> list[str] | None:
    """*args* when every flag is an allowed one with a well-formed value."""
    if not isinstance(args, list) or len(args) > 80:
        return None
    out: list[str] = []
    i = 0
    while i < len(args):
        flag = args[i]
        if not isinstance(flag, str) or flag not in _SLICE_FLAGS:
            return None
        shape = _SLICE_FLAGS[flag]
        out.append(flag)
        i += 1
        if shape is None:
            continue
        if i >= len(args) or not isinstance(args[i], str) or not re.fullmatch(shape, args[i]):
            return None
        out.append(args[i])
        i += 1
    return out


#: Which slicer made this call's slice step and why, for the tool's answer
#: (:func:`step_slicer`).
_sliced_with: ContextVar[dict[str, Any] | None] = ContextVar("kiln_served_step_slicer", default=None)


def step_slicer() -> dict[str, Any] | None:
    """The ``slicer_choice`` of this call's slice step for its answer, taken
    (a second read returns none); ``None`` when no step sliced."""
    choice = _sliced_with.get()
    _sliced_with.set(None)
    return choice


def _slice(tool: str, step: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Slice the model a step names; ``(G-code path, None)`` or a refusal.

    PrusaSlicer makes this step: a default that is another slicer gives way
    to it when both are on this computer, and :func:`step_slicer` says so."""
    from kiln import served_makes, slicer_choice
    from kiln.slicer import _CLI_BAMBU, SlicerNotFoundError, find_slicer, slicer_cli_family

    args = _checked_slicer_args(step.get("slicer_args"))
    if args is None:
        return None, _refusal(
            tool, "LOCAL_STEP_REFUSED",
            f"{tool} asked this computer's slicer for something Kiln does "
            "not allow a served tool to ask. Nothing was run.",
        )
    model = Path(str(step.get("model_path") or ""))
    try:
        inside = model.resolve().is_relative_to(served_makes.files_dir().resolve())
    except Exception:  # noqa: BLE001
        inside = False
    if not inside or model.suffix.lower() != ".stl" or not model.is_file():
        # Only a model the servers handed back with this answer, which
        # arrival saved here; never a path the answer merely names.
        return None, _refusal(
            tool, "LOCAL_STEP_REFUSED",
            f"{tool} asked for a slice of a model it did not hand over. "
            "Nothing was run.",
        )
    _sliced_with.set(None)
    choice = None
    try:
        slicer = find_slicer()
        choice = slicer_choice.why(None, slicer)
    except SlicerNotFoundError as gone:
        if slicer_choice.default() is not None:
            return None, _refusal(tool, slicer_choice.NOT_HERE, str(gone))
        slicer = None
    except Exception:  # noqa: BLE001
        slicer = None
    if slicer is not None and slicer_cli_family(slicer) == _CLI_BAMBU:
        slicer = next((here for here in slicer_choice.installed() if slicer_choice.which(here) == "prusaslicer"), None)
    if slicer is None:
        return None, _refusal(
            tool, "SLICER_NEEDED",
            f"{tool} needs the added part sliced on this computer, with "
            "PrusaSlicer. Install PrusaSlicer (it is free) and call this "
            "again. Nothing was changed.",
        )
    out = Path(tempfile.mkdtemp(prefix="kiln_step_")) / "slice.gcode"
    cmd = [slicer.path, "--export-gcode", str(model), "--output", str(out), *args]
    try:
        run = run_program.run(  # noqa: S603 — argv built above from checked parts
            cmd, capture_output=True, text=True, timeout=_SLICE_TIMEOUT_S, stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, _refusal(
            tool, "LOCAL_STEP_FAILED",
            f"This computer's slicer could not slice the added part: {_plain_words.said(exc)}",
        )
    if run.returncode != 0 or not out.is_file():
        said = ((run.stderr or "").strip() or (run.stdout or "").strip())[:300]
        return None, _refusal(
            tool, "LOCAL_STEP_FAILED",
            "This computer's slicer could not slice the added part"
            + (f": {said}" if said else "."),
        )
    if choice is not None:
        _sliced_with.set(slicer_choice.made_with(choice, slicer).to_dict())
    return str(out), None


#: What a ``printer_facts`` step may ask for beyond the basics: a Klipper
#: printer's configuration; what the named printer is doing now (``job``);
#: what every printer is doing now (``every_job``, for a fleet-wide
#: action); the named printer's current reading (``telemetry``, for a
#: served tool that judges it); the hardware moment this install has filed
#: for each printer asked about (``hardware``: what :mod:`kiln.hardware_stops`
#: answers for it -- a stop ahead, close, reached or passed, or ``None`` for
#: an ordinary print -- for a served board of every machine waiting for
#: hands); the nozzle size the named printer reports for itself (``nozzle``,
#: for a served design check judged for that nozzle); the named printer's
#: AMS units and trays (``ams``, for a served drying check, cut by
#: :func:`ams_fact`); a Klipper printer's heater checks with the last
#: different reading this computer kept (``heater_checks`` for the named
#: printer, ``every_heater_checks`` for every Klipper printer, from
#: :mod:`kiln.heater_check_readings`); the sliced file of the print each
#: named printer is running (``job_files``: the copy this computer kept when
#: Kiln started it, published to the person's own account the way the web
#: Monitor publishes it, :func:`kiln.monitor_twin.publish`, and named here
#: by its token; a print Kiln did not start has no copy, and says so).  A
#: job is its state
#: and how far along it is -- never the file's name, for the same reason the
#: print-history step sends none.  A reading is numbers and words
#: (:func:`_telemetry_fact`).
#: For a fleet sweep, every Klipper printer's own configuration
#: (``every_klipper_config``) and the nozzle every printer holds as its own
#: setting (``every_nozzle``: size, material and when it was said, never a
#: serial or fingerprint).
_FACTS_EXTRAS = frozenset({
    "klipper_config", "job", "every_job", "telemetry", "hardware",
    "every_klipper_config", "every_nozzle", "every_loaded_spools", "nozzle", "ams",
    "heater_checks", "every_heater_checks", "job_files",
})
#: Text that can locate a printer: an address, a URL, a host name.
_NAMES_A_PLACE = re.compile(r"://|\bhost\b|\d{1,3}(?:\.\d{1,3}){3}|[a-z0-9-]+\.(?:local|lan|home)\b", re.IGNORECASE)
#: How many colors a spool read may be asked about, and how long one may be.
_MAX_SPOOL_COLORS = 16
_COLOR_TEXT_LIMIT = 40
#: What of a Klipper printer's configuration ever leaves this computer: the
#: sections and settings the served power-loss check reads, and nothing
#: else.  The controller's serial port and CAN id, macro bodies and include
#: paths are never sent.  A probe or homing section is sent as present even
#: when none of its settings here are set.
KLIPPER_CONFIG_FACTS: dict[str, tuple[str, ...]] = {
    "force_move": ("enable_force_move",),
    "probe": ("z_offset",),
    "bltouch": ("z_offset",),
    "probe_eddy_current": ("z_offset",),
    "smart_effector": ("z_offset",),
    "beacon": ("z_offset",),
    "cartographer": ("z_offset",),
    "scanner": ("z_offset",),
    "stepper_x": ("position_max",),
    "stepper_y": ("position_max",),
    "stepper_z": ("endstop_pin", "position_max"),
    "safe_z_home": (),
}
_CONFIG_VALUE_LIMIT = 64


def klipper_config_fact(config: Any) -> dict[str, Any] | None:
    """*config* (Moonraker's ``configfile.config``) cut to :data:`KLIPPER_CONFIG_FACTS`.

    ``None`` for anything that is not a configuration.  Values are kept as
    the short strings Klipper reports; a longer one is not a setting this
    check reads, and is dropped rather than cut.
    """
    if not isinstance(config, dict):
        return None
    out: dict[str, Any] = {}
    for section, keys in KLIPPER_CONFIG_FACTS.items():
        body = config.get(section)
        if not isinstance(body, dict):
            continue
        kept: dict[str, Any] = {}
        for key in keys:
            value = body.get(key)
            if isinstance(value, bool) or (isinstance(value, (int, float)) and value == value) or isinstance(value, str) and len(value) <= _CONFIG_VALUE_LIMIT:
                kept[key] = value
        out[section] = kept
    return out


#: What of an AMS report a served drying check is sent: per unit, which unit
#: and its model (the firmware module name), its humidity and its dryer's
#: state; per tray, which tray and what material it holds.  Never a spool's
#: RFID tag, its color or how much is left, and nothing the report adds
#: beside these.
_AMS_TEXT = {
    "name": re.compile(r"[A-Z0-9-]{1,8}"),
    "module_name": re.compile(r"[a-z0-9_]{1,16}/\d{1,3}"),
    "tray_type": re.compile(r"[A-Za-z0-9+_ -]{1,24}"),
    "dry_filament": re.compile(r"[A-Za-z0-9+_ -]{1,24}"),
}
_AMS_UNIT_NUMBERS = ("unit_id", "humidity", "humidity_raw", "dry_time")
_AMS_TRAY_NUMBERS = ("slot", "tray_id")
_AMS_DRY_NUMBERS = ("dry_temperature", "dry_duration")
_AMS_MAX_UNITS = 8
_AMS_MAX_TRAYS = 8


def _ams_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return value if -1_000_000 < value < 1_000_000 else None


def _ams_text(key: str, value: Any) -> str | None:
    if not isinstance(value, str) or not _AMS_TEXT[key].fullmatch(value) or _NAMES_A_PLACE.search(value):
        return None
    return value


def ams_fact(report: Any) -> dict[str, Any] | None:
    """*report* (a printer's ``get_ams_status()``) cut to what a drying
    check reads: each unit's id, name, model and humidity and its dryer's
    state, and each tray's id and material.  Every value is checked for its
    shape and one that does not fit is dropped, never cut.  ``None`` for
    anything that is not a report."""
    if not isinstance(report, dict) or not isinstance(report.get("units"), list):
        return None
    units: list[dict[str, Any]] = []
    for unit in report["units"][:_AMS_MAX_UNITS]:
        if not isinstance(unit, dict):
            continue
        kept: dict[str, Any] = {}
        for key in _AMS_UNIT_NUMBERS:
            if (n := _ams_number(unit.get(key))) is not None:
                kept[key] = n
        if isinstance(unit.get("humidity_known"), bool):
            kept["humidity_known"] = unit["humidity_known"]
        for key in ("name", "module_name"):
            if (t := _ams_text(key, unit.get(key))) is not None:
                kept[key] = t
        setting = unit.get("dry_setting")
        if isinstance(setting, dict):
            dry = {k: n for k in _AMS_DRY_NUMBERS if (n := _ams_number(setting.get(k))) is not None}
            if (t := _ams_text("dry_filament", setting.get("dry_filament"))) is not None:
                dry["dry_filament"] = t
            kept["dry_setting"] = dry
        trays: list[dict[str, Any]] = []
        for tray in (unit.get("trays") if isinstance(unit.get("trays"), list) else [])[:_AMS_MAX_TRAYS]:
            if not isinstance(tray, dict):
                continue
            row = {k: n for k in _AMS_TRAY_NUMBERS if (n := _ams_number(tray.get(k))) is not None}
            for key in ("name", "tray_type"):
                if (t := _ams_text(key, tray.get(key))) is not None:
                    row[key] = t
            trays.append(row)
        kept["trays"] = trays
        units.append(kept)
    return {"units": units}


#: What of a printer's own nozzle report a fleet sweep is sent.
_NOZZLE_FACT_KEYS = (
    "material", "nozzle_diameter_mm", "read_from", "firmware_version",
    "state_age_seconds", "stale_after_seconds", "read_at", "value_kind",
)
#: How long a printer is given to answer for its configuration or its job.
_FACTS_DEADLINE_S = 8.0
#: How many printers are asked at once for a fleet-wide read.
_FACTS_WORKERS = 8
_UNNAMED = callers_printers.UNNAMED


def _facts_target(asked: str, entries: dict[str, Any], default: str) -> str:
    """The configured name a step's ``printer_name`` means: the name itself,
    a printer named by its MODEL (what the stub puts in a call that said
    "default", see ``_with_local_printer``), else this install's default."""
    if asked.lower() in _UNNAMED:
        return default
    if asked in entries:
        return asked
    for name, entry in entries.items():
        if isinstance(entry, dict) and str(entry.get("printer_model") or "") == asked:
            return str(name)
    return asked


def _job_fact(adapter: Any) -> dict[str, Any]:
    """What a printer is doing now, as a served tool may know it: its state
    and how far along the job is.  Never the file's name."""
    return _status_facts(adapter, telemetry=False)[0]


def _status_facts(
    adapter: Any, *, telemetry: bool, hardware: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """One read of a printer, as the job fact, (when *telemetry*) the
    reading fact and (when *hardware*) the hardware moment: all from the
    same moment, never reads that could disagree.

    The hardware moment is what :func:`kiln.hardware_stops.observe` answers
    for this reading -- the same words the printer's own status gives, and a
    status read, so the chat and the phone keep their own once-only
    announcements.  ``None`` for an ordinary print.
    """
    from kiln.printers.base import read_status

    state, job = read_status(adapter)
    status = getattr(state, "effective_state", None) or getattr(state, "state", None)
    job_fact = {
        "state": _word(status) or "unknown",
        "has_job": bool(getattr(job, "file_name", None)),
        "current_layer": getattr(job, "current_layer", None),
        "total_layers": getattr(job, "total_layers", None),
        "completion": getattr(job, "completion", None),
    }
    moment = None
    if hardware:
        from kiln.hardware_stops import observe

        moment = observe(adapter, state, job)
    return job_fact, (_telemetry_fact(state, job) if telemetry else None), moment


def _word(value: Any) -> str | None:
    """An enum's word, or a plain string; ``None`` for anything else."""
    value = getattr(value, "value", value)
    return value if isinstance(value, str) and value else None


def _number(value: Any) -> float | None:
    """A reading's number, or ``None``: a bool is not a number here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _whole(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _telemetry_fact(state: Any, job: Any) -> dict[str, Any]:
    """The named printer's current reading, as a served tool may know it.

    Numbers and words only, each read off the printer's own state and job
    by name: what it is doing, whether it is connected, its temperatures
    (actual and target), how far along the print is, and the fault code
    its screen shows.  Nothing that locates or authenticates it -- no
    address, serial, access code or camera -- and never the file's name.
    A served tool judges this the way it would judge the same numbers
    typed into its arguments: the caller's word about their own machine.
    """
    headline = _word(getattr(state, "state", None)) or "unknown"
    doing = _word(getattr(state, "effective_state", None)) or headline
    code = getattr(state, "print_error_code", None)
    return {
        "state": headline,
        "doing": doing,
        "connected": bool(getattr(state, "connected", False)),
        "printing": doing == "printing",
        "paused": doing == "paused",
        "stale": headline == "stale",
        "tool_temp_actual": _number(getattr(state, "tool_temp_actual", None)),
        "tool_temp_target": _number(getattr(state, "tool_temp_target", None)),
        "bed_temp_actual": _number(getattr(state, "bed_temp_actual", None)),
        "bed_temp_target": _number(getattr(state, "bed_temp_target", None)),
        "chamber_temp_actual": _number(getattr(state, "chamber_temp_actual", None)),
        "chamber_temp_target": _number(getattr(state, "chamber_temp_target", None)),
        "progress": _number(getattr(job, "completion", None)),
        "current_layer": _whole(getattr(job, "current_layer", None)),
        "total_layers": _whole(getattr(job, "total_layers", None)),
        "fault_code": code if isinstance(code, str) and code else None,
        "reading_age_s": _number(getattr(state, "state_age_seconds", None)),
    }


def _did_not_answer(exc: BaseException) -> str:
    import concurrent.futures

    return (
        "the printer did not answer in time"
        if isinstance(exc, concurrent.futures.TimeoutError)
        else "the printer could not be asked"
    )


def _kit_size_fact(entry: dict[str, Any], fact: dict[str, Any]) -> None:
    """The size a printer built in several sizes was recorded as here: three
    numbers and the kind of source, never where it was read."""
    bed = entry.get("kit_bed_mm")
    try:
        sides = [float(side) for side in bed] if isinstance(bed, list) else []
    except (TypeError, ValueError):
        return
    if len(sides) == 3 and min(sides) > 0:
        fact["kit_bed_mm"] = sides
        fact["kit_bed_source"] = str(entry.get("kit_bed_source") or "")[:20]


def _printer_facts(tool: str, step: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The printers this install has, as plain facts; never how to reach one."""
    import concurrent.futures
    from datetime import datetime, timezone

    import kiln.server as server

    want = step.get("want") or []
    if not isinstance(want, list) or not set(want) <= _FACTS_EXTRAS:
        return None, _refusal(
            tool, "LOCAL_STEP_REFUSED",
            f"{tool} asked this computer for something about your printer "
            "that Kiln does not hand to a served tool. Nothing was sent.",
        )
    asked = str(step.get("printer_name") or "").strip()
    try:
        entries = server._read_config_printers() or {}
        default = server._resolve_effective_printer_name(None)
        if default not in entries:
            # The registry holds the active printer under "default" as well
            # as its own name; these facts name printers as config.yaml does.
            from kiln.printer_model_resolver import resolve_active_printer_name

            default = resolve_active_printer_name() or default
    except Exception:  # noqa: BLE001
        entries, default = {}, ""
    target = _facts_target(asked, entries, default)
    printers: list[dict[str, Any]] = []
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("type") or entry.get("printer_type") or "").lower()
        fact: dict[str, Any] = {
            "name": str(name),
            "type": kind,
            "model": str(entry.get("printer_model") or ""),
            "is_default": str(name) == default,
        }
        _kit_size_fact(entry, fact)
        if "nozzle" in want and str(name) == target:
            # The printer's own setting, read the way the nozzle check here
            # reads it (fresh only, one printer at a time); a size, nothing
            # that identifies the machine.
            from kiln.assumed_nozzle import _printer_setting_mm

            fact["nozzle_setting_mm"] = _printer_setting_mm(str(name))[0]
        if "ams" in want and str(name) == target:
            _read_ams(server, str(name), fact)
        if "heater_checks" in want and kind == "moonraker" and str(name) == target:
            _read_heater_checks(server, [fact])
        if "klipper_config" in want and kind == "moonraker" and str(name) == target:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                adapter = server._get_registry().get(str(name))
                fact["klipper_config"] = klipper_config_fact(pool.submit(adapter.get_printer_config).result(
                    timeout=_FACTS_DEADLINE_S,
                ))
            except Exception as exc:  # noqa: BLE001 — said, never guessed
                fact["klipper_config"] = None
                fact["klipper_config_error"] = _did_not_answer(exc)
            finally:
                pool.shutdown(wait=False)
        printers.append(fact)
    jobs = "every_job" in want or "job" in want
    hardware = "hardware" in want
    if jobs or hardware or "telemetry" in want:
        asked_of = [
            f for f in printers if "every_job" in want or f["name"] == target
        ]
        _read_jobs(
            server, asked_of, jobs=jobs, hardware=hardware,
            telemetry_of=target if "telemetry" in want else None,
        )
    if "job_files" in want:
        _publish_job_files(printers, _printers_asked(step))
    if "every_heater_checks" in want:
        _read_heater_checks(server, [f for f in printers if f["type"] == "moonraker" and not f.get("same_machine_as")])
    if "every_klipper_config" in want or "every_nozzle" in want or "every_loaded_spools" in want:
        _read_fleet(
            server, printers,
            configs="every_klipper_config" in want, nozzles="every_nozzle" in want,
            spools=_spool_question(step) if "every_loaded_spools" in want else None,
        )
    return {
        "read_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "printers": printers,
    }, None


def _read_ams(server: Any, name: str, fact: dict[str, Any]) -> None:
    """Fill ``ams`` on *fact*: *name*'s AMS report cut by :func:`ams_fact`,
    read through the printer's own adapter with the facts' deadline.  A
    printer with no AMS to read, or one that does not answer, is said to."""
    import concurrent.futures

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        read = getattr(server._get_registry().get(name), "get_ams_status", None)
        if not callable(read):
            fact["ams"] = None
            fact["ams_error"] = "this printer reports no AMS"
            return
        fact["ams"] = ams_fact(pool.submit(read).result(timeout=_FACTS_DEADLINE_S))
        if fact["ams"] is None:
            fact["ams_error"] = "the printer's AMS report could not be read"
    except Exception as exc:  # noqa: BLE001 — said, never guessed
        from kiln.printers.base import PrinterEngagementError

        fact["ams"] = None
        # The one-printer rule's own words name which machine Kiln drives.
        fact["ams_error"] = (
            str(exc)[:_ACT_TEXT_LIMIT] if isinstance(exc, PrinterEngagementError) else _did_not_answer(exc)
        )
    finally:
        pool.shutdown(wait=False)


_MAX_JOB_FILES = 20


def _printers_asked(step: dict[str, Any]) -> list[str]:
    """The printer names a step's ``printers`` names: strings, or specs with
    a ``name`` / ``printer_name``, as a fleet call lists them."""
    raw = step.get("printers")
    out: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        name = item if isinstance(item, str) else (
            item.get("name") or item.get("printer_name") if isinstance(item, dict) else None
        )
        if isinstance(name, str) and name.strip():
            out.append(name.strip())
    return out[:_MAX_JOB_FILES]


def _publish_job_files(facts: list[dict[str, Any]], asked: list[str]) -> None:
    """Fill ``job_file`` on each printer in *asked* (every printer with a
    job when none is named): the sliced file of the print it is running,
    the copy this computer kept when Kiln started it, published to the
    person's own account (:func:`kiln.monitor_twin.publish`) and named by
    its token.  A print Kiln did not start has no copy; said, never
    guessed.

    What leaves this computer: the toolpath itself, to the person's OWN
    account, where the web Monitor already sends it when they watch a
    print, kept six hours; and only for the printers the person's call
    named.  Nothing goes to another account and nothing is kept here."""
    from kiln import monitor_twin

    wanted = set(asked) if asked else {
        f["name"] for f in facts if isinstance(f.get("job"), dict) and f["job"].get("has_job")
    }
    for fact in facts:
        if fact["name"] not in wanted or fact.get("same_machine_as"):
            continue
        try:
            published = monitor_twin.publish(fact["name"])
        except Exception:  # noqa: BLE001 -- said, never guessed
            published = {"success": False, "code": "PUBLISH_FAILED"}
        if published.get("success") and published.get("artifact_token"):
            # The token alone: the file's name stays here, like every other
            # file name these facts leave out.
            fact["job_file"] = {"token": str(published["artifact_token"])}
        else:
            fact["job_file"] = None
            fact["job_file_error"] = {
                "NO_ACTIVE_TWIN": "Kiln did not start this printer's print, so this computer has no copy of its file",
                "TWIN_NOT_RETAINED": "Kiln did not slice this printer's print here, so this computer has no copy of its file",
                "SIGN_IN_REQUIRED": "this computer is not signed in to Kiln, so the file could not be sent",
                "TWIN_TOO_LARGE": "this print's file is too large to send",
            }.get(str(published.get("code") or ""), "this print's file could not be sent")


def _read_heater_checks(server: Any, facts: list[dict[str, Any]]) -> None:
    """Fill ``heater_checks`` on each of *facts* (Klipper printers): its
    heater-check state read now and kept (:mod:`kiln.heater_check_readings`),
    with the last different state this computer kept and when it first read
    the machine.  Every printer is asked at once with the facts' deadline;
    one that does not answer is said to, with what this computer kept of it
    (``read_now`` false), never guessed."""
    import concurrent.futures

    from kiln import heater_check_readings as readings

    if not facts:
        return
    adapters: dict[str, Any] = {}
    asks: dict[str, Any] = {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=_FACTS_WORKERS)
    try:
        for fact in facts:
            try:
                adapters[fact["name"]] = server._get_registry().get(fact["name"])
            except Exception as exc:  # noqa: BLE001 -- said, never guessed
                fact["heater_checks"] = None
                fact["heater_checks_error"] = _did_not_answer(exc)
                continue
            asks[fact["name"]] = pool.submit(readings.read_state, adapters[fact["name"]])
        concurrent.futures.wait(asks.values(), timeout=_FACTS_DEADLINE_S)
        by_name = {f["name"]: f for f in facts}
        for name, future in asks.items():
            fact, adapter = by_name[name], adapters[name]
            try:
                if not future.done():
                    raise concurrent.futures.TimeoutError()
                state = future.result()
                if state is None:
                    fact["heater_checks"] = None
                    fact["heater_checks_error"] = "its configuration names no heater"
                    continue
                fact["heater_checks"] = {**readings.remember(adapter, state), "read_now": True}
            except Exception as exc:  # noqa: BLE001 -- said, with what was kept
                kept = readings.stored(adapter)
                fact["heater_checks"] = {**kept, "read_now": False} if kept else None
                fact["heater_checks_error"] = _did_not_answer(exc)
    finally:
        pool.shutdown(wait=False)


def _nozzle_fact(name: str) -> dict[str, Any] | None:
    """What *name* holds as its nozzle, cut to the facts a sweep needs."""
    from kiln.printer_nozzle_reading import observe_printer_nozzle

    seen = observe_printer_nozzle(name)
    if not isinstance(seen, dict):
        return None
    return {key: seen.get(key) for key in _NOZZLE_FACT_KEYS}


def _spool_question(step: dict[str, Any]) -> tuple[list[str], str | None]:
    """The colors (and the print's material) a spool read is asked about,
    as the call gave them, cut to what a color can be; ``([], None)`` for
    none, and the read then says only what is loaded."""
    raw = step.get("colours")  # spelling-ok: wire key
    if isinstance(raw, str):
        raw = raw.replace(";", ",").split(",")
    colors: list[str] = []
    for value in raw if isinstance(raw, list) else []:
        if isinstance(value, str) and value.strip() and len(value.strip()) <= _COLOR_TEXT_LIMIT:
            colors.append(value.strip())
        if len(colors) >= _MAX_SPOOL_COLORS:
            break
    material = step.get("material")
    material = material.strip() if isinstance(material, str) and 0 < len(material.strip()) <= _COLOR_TEXT_LIMIT else None
    return colors, material


def _spools_fact(server: Any, name: str, question: tuple[list[str], str | None]) -> dict[str, Any]:
    """*name*'s loaded spools, read once, and -- for the colors asked --
    whether each is loaded there, owned, or neither, on that same reading."""
    from kiln.color_availability import color_availability
    from kiln.multi_material import ReadOnce, multi_material_status
    from kiln.printers.base import PrinterEngagementError

    adapter = server._resolve_adapter(name)
    try:
        reading = multi_material_status(adapter)
    except PrinterEngagementError as exc:
        # The one-printer rule's own words: which machine Kiln is driving.
        return {"loaded_spools": None, "loaded_spools_error": str(exc)[:_ACT_TEXT_LIMIT]}
    except Exception:  # noqa: BLE001 -- said, never guessed
        return {"loaded_spools": None, "loaded_spools_error": "the printer could not be asked"}
    seen = reading.to_dict()
    # A failed read's reason is an exception's text, which can name the
    # printer's address; it is said as a failed read and nothing more.
    seen["warnings"] = (
        ["the printer could not be read"] if reading.kind == "unknown"
        else [w for w in seen.get("warnings") or [] if not _NAMES_A_PLACE.search(str(w))]
    )
    seen.pop("summary", None)
    out: dict[str, Any] = {"loaded_spools": seen}
    colors, material = question
    if colors:
        out["colour_availability"] = color_availability(  # spelling-ok: wire key
            colors, printer_name=name, adapter=ReadOnce(adapter, reading), material=material,
        )
    return out


def _read_fleet(
    server: Any,
    facts: list[dict[str, Any]],
    *,
    configs: bool,
    nozzles: bool,
    spools: tuple[list[str], str | None] | None = None,
) -> None:
    """Fill ``klipper_config`` on every Klipper printer (when *configs*),
    ``nozzle_reading`` on every printer (when *nozzles*) and
    ``loaded_spools`` (with ``colour_availability`` for the colors asked)
    on every printer (when *spools*): every printer asked at once, each
    given the deadline.  A printer that does not answer, or cannot say, is
    said to, never guessed."""
    import concurrent.futures

    def config_of(name: str) -> Any:
        return klipper_config_fact(server._get_registry().get(name).get_printer_config())

    asks: dict[tuple[str, str], Any] = {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=_FACTS_WORKERS)
    try:
        for fact in facts:
            if configs and fact["type"] == "moonraker":
                asks[(fact["name"], "klipper_config")] = pool.submit(config_of, fact["name"])
            if nozzles:
                asks[(fact["name"], "nozzle_reading")] = pool.submit(_nozzle_fact, fact["name"])
            if spools is not None and not fact.get("same_machine_as"):
                asks[(fact["name"], "loaded_spools")] = pool.submit(_spools_fact, server, fact["name"], spools)
        concurrent.futures.wait(asks.values(), timeout=_FACTS_DEADLINE_S)
        by_name = {f["name"]: f for f in facts}
        for (name, key), future in asks.items():
            fact = by_name[name]
            try:
                if not future.done():
                    raise concurrent.futures.TimeoutError()
                if key == "loaded_spools":
                    fact.update(future.result())
                    continue
                fact[key] = future.result()
                if fact[key] is None and key == "nozzle_reading":
                    fact["nozzle_reading_error"] = "it did not say what nozzle it holds"
            except Exception as exc:  # noqa: BLE001 -- said, never guessed
                fact[key] = None
                fact[f"{key}_error"] = _did_not_answer(exc)
    finally:
        pool.shutdown(wait=False)


def _read_jobs(
    server: Any,
    facts: list[dict[str, Any]],
    *,
    jobs: bool = True,
    hardware: bool = False,
    telemetry_of: str | None = None,
) -> None:
    """Fill ``job`` on each of *facts* (when *jobs*), ``hardware`` on each
    (when *hardware*) and ``telemetry`` on the
    one named *telemetry_of*, from the printer itself: every printer asked
    at once and each given the deadline, one read per printer.  A printer
    that does not answer says so, for each thing it was asked for.  A fleet
    read also marks a name that is the same MACHINE as an earlier one (the
    server registers the active printer under ``"default"`` and its config
    name), so a fleet-wide action reaches each machine once."""
    import concurrent.futures

    if not facts:
        return

    def resolve(name: str) -> Any:
        return server._resolve_adapter(name)

    def missed(fact: dict[str, Any], why: str) -> None:
        if jobs:
            fact["job"] = None
            fact["job_error"] = why
        if hardware:
            fact["hardware"] = None
            fact["hardware_error"] = why
        if fact["name"] == telemetry_of:
            fact["telemetry"] = None
            fact["telemetry_error"] = why

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=_FACTS_WORKERS)
    try:
        adapters = {f["name"]: pool.submit(resolve, f["name"]) for f in facts}
        concurrent.futures.wait(adapters.values(), timeout=_FACTS_DEADLINE_S)
        built: dict[str, Any] = {}
        for fact in facts:
            future = adapters[fact["name"]]
            try:
                if not future.done():
                    raise concurrent.futures.TimeoutError()
                built[fact["name"]] = future.result()
            except Exception as exc:  # noqa: BLE001 — said, never guessed
                missed(fact, _did_not_answer(exc))
        if len(facts) > 1:
            _mark_same_machines(facts, built)
        reads = {
            name: pool.submit(_status_facts, adapter, telemetry=name == telemetry_of, hardware=hardware)
            for name, adapter in built.items()
        }
        concurrent.futures.wait(reads.values(), timeout=_FACTS_DEADLINE_S)
        for fact in facts:
            future = reads.get(fact["name"])
            if future is None:
                continue
            try:
                if not future.done():
                    raise concurrent.futures.TimeoutError()
                job, reading, moment = future.result()
            except Exception as exc:  # noqa: BLE001
                missed(fact, _did_not_answer(exc))
                continue
            if jobs:
                fact["job"] = job
            if hardware:
                fact["hardware"] = moment
            if fact["name"] == telemetry_of:
                fact["telemetry"] = reading
    finally:
        pool.shutdown(wait=False)


def _mark_same_machines(facts: list[dict[str, Any]], built: dict[str, Any]) -> None:
    """``same_machine_as`` on a fact whose adapter is the machine an earlier
    fact already names.  The fingerprint itself (a serial, an address)
    stays here."""
    try:
        from kiln.registry import machine_fingerprint
    except Exception:  # noqa: BLE001
        return
    seen: dict[str, str] = {}
    for fact in facts:
        adapter = built.get(fact["name"])
        if adapter is None:
            continue
        try:
            key = machine_fingerprint(adapter)
        except Exception:  # noqa: BLE001 — an odd adapter is its own machine
            continue
        if key in seen:
            fact["same_machine_as"] = seen[key]
        else:
            seen[key] = fact["name"]


#: What one print record carries to a served tool: what was printed in, how
#: it went, and the settings and conditions it ran under.  Never which file
#: it was, its name, its notes or who recorded it.
_HISTORY_FIELDS = (
    "printer_name", "material_type", "outcome", "failure_mode", "determined_by",
    "quality_grade", "settings", "environment", "created_at",
)
#: What a record carries beside those, only when it holds: ``set_aside``,
#: true for a bad print the person's repair record sets aside.  A served
#: tool is sent what it reads and nothing more.
_HISTORY_EVIDENCE = ("set_aside",)
#: This module's name in :data:`kiln.outbound_guard.VERSION_FIELDS`.
SENDER = "kiln/served_steps.py"
#: The most recent records sent, and the most they may weigh as JSON (the
#: servers refuse a reading step over a megabyte).
_HISTORY_RECORDS = 400
_HISTORY_BYTES = 900_000


def _history_record(row: dict[str, Any], repair_windows: Any) -> dict[str, Any]:
    """One print row as a served tool receives it: :data:`_HISTORY_FIELDS`,
    then each of :data:`_HISTORY_EVIDENCE` this computer holds for it."""
    from kiln.failure_vocabulary import excused_by_repair

    out: dict[str, Any] = {k: row.get(k) for k in _HISTORY_FIELDS}
    if excused_by_repair(
        row.get("outcome"), row.get("failure_mode"), row.get("determined_by"),
        machine_fingerprint=row.get("machine_fingerprint"), started_at=row.get("created_at"),
        repair_windows=repair_windows,
    ):
        out["set_aside"] = True
    return out


def _print_history(tool: str, step: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """This install's own print records, for a served tool that learns from
    them.  They are read here and sent with the one call that asked; the
    servers keep none of it."""
    import json
    from datetime import datetime, timezone

    import kiln.server as server
    from kiln.persistence import get_db

    asked = str(step.get("printer_name") or "").strip()
    target = asked
    if asked.lower() in _UNNAMED:
        try:
            target = str(server._resolve_effective_printer_name(None) or "")
        except Exception:  # noqa: BLE001 — an install with no printer set up
            target = ""
    from kiln import print_keeping

    if print_keeping.account_choice() == print_keeping.COMPUTER:
        return None, _refusal(
            tool, "PRINT_HISTORY_KEPT_HERE",
            f"{tool} learns from your print history, and you keep that history on "
            "this computer only. Nothing was sent.",
        )
    try:
        # Every ending with a verdict, whatever its cause, and who settled it:
        # the servers apply the ending rule per question, as this store does.
        db = get_db()
        # A job known only from the printer's own log carries no verdict and
        # is not sent.
        rows = [
            r for r in db.list_print_outcomes(limit=_HISTORY_RECORDS + 1, include_stops=True, witnessed_only=True)
            if r.get("kept") != print_keeping.LOCAL
        ]
        repair_windows = db.repair_windows()
    except Exception:  # noqa: BLE001 — said, never guessed
        return None, _refusal(
            tool, "PRINT_HISTORY_NOT_READ",
            f"{tool} learns from your print history, and this computer could "
            "not read its own record of it. Nothing was sent.",
        )
    complete = len(rows) <= _HISTORY_RECORDS
    sent = [_history_record(row, repair_windows) for row in rows[:_HISTORY_RECORDS]]
    while sent and len(json.dumps(sent, default=str)) > _HISTORY_BYTES:
        # Oldest first: the list is newest-first, and recent prints say the
        # most about the printer as it is now.
        sent = sent[: max(1, len(sent) * 3 // 4)] if len(sent) > 1 else []
        complete = False
    return {
        "read_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "printer_name": target,
        "outcomes": sent,
        "complete": complete,
    }, None


#: Steps that MAKE a file (sent up, named by a token)...
_STEPS: dict[str, Callable[[str, dict[str, Any]], tuple[str | None, dict[str, Any] | None]]] = {
    "slice": _slice,
}
#: The reading that sends this install's printers: each one's name and model.
PRINTER_FACTS = "printer_facts"
#: ...and steps that READ facts (sent with the next call as they are).
_READS: dict[str, Callable[[str, dict[str, Any]], tuple[dict[str, Any] | None, dict[str, Any] | None]]] = {
    PRINTER_FACTS: _printer_facts,
    "print_history": _print_history,
}
#: ...and the one kind that ACTS: a step names one of this install's own
#: printer tools from :data:`ACT_TOOLS` and runs it through its own door.
ACT_KIND = "act"

# ---------------------------------------------------------------------------
# Acting
# ---------------------------------------------------------------------------

#: A name a step may pass as a printer or a file on the printer: no control
#: characters, no path separators -- a file on the printer is named, never
#: located.
_PLAIN_NAME = re.compile(r"[^\x00-\x1f/\\]{1,160}")
#: An object a skip names: a Bambu label id, an M486 index or a Klipper
#: object label.  No spaces, ``=`` or ``;``, so an id can never carry a second
#: argument or a second command into the line the printer is sent.
_OBJECT_ID = re.compile(r"[A-Za-z0-9_.:+\-]{1,80}")
_MAX_OBJECT_IDS = 32
#: The arguments of each tool a served tool may ask this computer to run,
#: and the shape each value must have.  A tool or an argument not here is
#: refused, so the list is the fence: nothing commands firmware, sends
#: G-code, sets a temperature, names a file the servers did not hand over,
#: or speaks for the person (``hardware_confirmed`` is a person's word and
#: is never a server's to give).  A cancel and a skip are on it: an action
#: runs only once the person's agent has shown the exact list and they
#: approved it, and each goes through this install's own door with every
#: check that door makes.
ACT_TOOLS: dict[str, dict[str, Any]] = {
    "upload_file": {"file_path": "handed_file", "printer_name": "name"},
    "start_print": {
        "file_name": "name",
        "printer_name": "name",
        "resume_from_paused": bool,
        "use_ams": ("auto", "true", "false"),
        "ams_mapping": "tray_list",
        "bed_leveling": bool,
        "flow_cali": bool,
        "vibration_cali": bool,
        "plate_number": "small_int",
    },
    "pause_print": {"printer_name": "name", "keep_temps": bool, "leave_nozzle": bool},
    "cancel_print": {"printer_name": "name", "preserve_temperatures": bool},
    "skip_print_objects": {"object_ids": "object_ids", "printer_name": "name", "plate_number": "small_int"},
    "resume_print": {"printer_name": "name", "force": bool},
    "set_speed_profile": {
        "profile": ("silent", "standard", "sport", "ludicrous"),
        "percent": "percent",
        "printer_name": "name",
    },
    "run_speed_schedule": {
        "schedule": "segments",
        "printer_name": "name",
        "action": ("run", "stop"),
    },
}
#: A name an action takes from an earlier action's answer: the file a
#: start names is the one the upload before it answered with, which the
#: servers cannot know in advance (this computer names what it saves).
_FROM_STEP_FIELDS = frozenset({"file_name"})
#: What of a tool's answer goes back to the servers: whether it worked and
#: what it said, never a path on this computer or the printer's details.
_ACT_RESULT_KEYS = (
    "success", "status", "code", "error", "message", "outcome", "print_start",
    "accepted", "file_name", "confirmation_required", "token", "profile",
    "percent", "percent_actual", "preset", "active",
)
_ACT_TEXT_LIMIT = 400


def _handed_file(value: Any) -> str | None:
    """*value* when it is a file the servers handed over with this answer
    (saved by arrival under :func:`kiln.served_makes.files_dir`); never a
    path the answer merely names."""
    from kiln import served_makes

    if not isinstance(value, str) or not value or len(value) > 4096:
        return None
    path = Path(value)
    try:
        inside = path.resolve().is_relative_to(served_makes.files_dir().resolve())
    except Exception:  # noqa: BLE001
        return None
    return value if inside and path.is_file() else None


def _checked_act_args(shape: dict[str, Any], args: Any) -> dict[str, Any] | None:
    """*args* when every name is one the tool's shape allows and every value
    has that shape; ``None`` otherwise.  An absent or ``None`` value is left
    to the tool's own default."""
    if args is None:
        args = {}
    if not isinstance(args, dict) or len(args) > 16:
        return None
    out: dict[str, Any] = {}
    for name, value in args.items():
        if not isinstance(name, str) or name not in shape:
            return None
        if value is None:
            continue
        want = shape[name]
        if want is bool:
            if not isinstance(value, bool):
                return None
        elif isinstance(want, tuple):
            if not isinstance(value, str) or value not in want:
                return None
        elif want == "name":
            if isinstance(value, dict):
                if (
                    set(value) != {"from_step", "field"}
                    or not isinstance(value["from_step"], str)
                    or value["field"] not in _FROM_STEP_FIELDS
                ):
                    return None
            elif not isinstance(value, str) or not _PLAIN_NAME.fullmatch(value):
                return None
        elif want == "handed_file":
            if _handed_file(value) is None:
                return None
        elif want == "small_int":
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 64:
                return None
        elif want == "tray_list":
            if (
                not isinstance(value, list) or len(value) > 16
                or any(isinstance(v, bool) or not isinstance(v, int) or not -1 <= v <= 255 for v in value)
            ):
                return None
        elif want == "object_ids":
            if (
                not isinstance(value, list) or not 1 <= len(value) <= _MAX_OBJECT_IDS
                or any(not isinstance(v, str) or not _OBJECT_ID.fullmatch(v) for v in value)
            ):
                return None
        elif want == "percent":
            if isinstance(value, bool) or not isinstance(value, int) or not 10 <= value <= 300:
                return None
        elif want == "segments":
            from kiln.speed_schedule_runner import ScheduleRefused, parse_segments

            try:
                parse_segments(value)
            except ScheduleRefused:
                return None
        else:  # pragma: no cover — a shape this module does not define
            return None
        out[name] = value
    return out


def _act_result(result: Any) -> dict[str, Any]:
    """What a tool answered, cut to what the servers may hear."""
    if not isinstance(result, dict):
        return {"ran": True, "success": bool(result)}
    out: dict[str, Any] = {"ran": True}
    for key in _ACT_RESULT_KEYS:
        if key not in result:
            continue
        value = result[key]
        if isinstance(value, str):
            value = value[:_ACT_TEXT_LIMIT]
        elif not isinstance(value, (bool, int, float)) and value is not None:
            continue
        out[key] = value
    preflight = result.get("preflight")
    if isinstance(preflight, dict):
        out["preflight"] = {
            "ready": bool(preflight.get("ready")),
            "summary": str(preflight.get("summary") or "")[:_ACT_TEXT_LIMIT],
        }
    return out


def act_succeeded(result: Any) -> bool:
    """Whether an action's answer says it was done: the tool said so, and
    did not stop to ask the person first."""
    if not isinstance(result, dict) or not result.get("ran"):
        return False
    if result.get("confirmation_required"):
        return False
    if result.get("success") is False or result.get("status") == "error":
        return False
    return result.get("success") is True or result.get("status") == "success"


def _named_from(args: dict[str, Any], done: dict[str, dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    """*args* with each name taken from an earlier action's answer filled
    in; ``(None, why)`` when that answer did not give one."""
    out: dict[str, Any] = {}
    for key, value in args.items():
        if isinstance(value, dict):
            earlier = done.get(value["from_step"]) or {}
            named = earlier.get(value["field"])
            if not isinstance(named, str) or not _PLAIN_NAME.fullmatch(named):
                return None, f"{value['from_step']} did not answer with a {value['field']}, so this was not run"
            value = named
        out[key] = value
    return out, ""


def _act(
    tool: str, step: dict[str, Any], done: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Run the public tool a step names, through its own door, with checked
    arguments; ``(what it answered, None)`` or a refusal.  A tool that
    refuses (a gate, an offline printer) is an ANSWER, sent back as such;
    only a step outside the fence is refused here."""
    name = step.get("tool")
    shape = ACT_TOOLS.get(name) if isinstance(name, str) else None
    if shape is None:
        return None, _refusal(
            tool, "LOCAL_STEP_REFUSED",
            f"{tool} asked this computer to run {name!r} on your printer, "
            "which Kiln does not let a served tool ask for. Nothing was run.",
        )
    args = _checked_act_args(shape, step.get("args"))
    if args is None:
        return None, _refusal(
            tool, "LOCAL_STEP_REFUSED",
            f"{tool} asked this computer to run {name} with something Kiln "
            "does not let a served tool pass to it. Nothing was run.",
        )
    args, unnamed = _named_from(args, done or {})
    if args is None:
        return {"ran": False, "skipped_because": unnamed}, None
    import kiln.server as server
    from kiln.tool_results import unwrap_tool_result

    door = getattr(server, name, None)
    if not callable(door):
        return None, _refusal(
            tool, "LOCAL_STEP_REFUSED",
            f"{tool} asked this computer to run {name}, which this version "
            "of Kiln does not have. Nothing was run. Updating Kiln may add it.",
        )
    try:
        answered = unwrap_tool_result(door(**args))
    except Exception as exc:  # noqa: BLE001 — the tool's own failure is its answer
        logger.debug("served steps: %s raised", name, exc_info=True)
        answered = {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
    return _act_result(answered), None


#: What this call's resume record said, for the tool's answer: a sentence
#: for each resume the servers asked this computer to start that is not
#: recorded as Kiln's (:func:`_record_served_resumes`).
_resume_notes: ContextVar[tuple[str, ...]] = ContextVar("kiln_served_resume_notes", default=())


def resume_notes() -> list[str]:
    """The sentences :func:`_record_served_resumes` left for this call's
    answer, taken (a second read returns none)."""
    notes = list(_resume_notes.get())
    _resume_notes.set(())
    return notes


def _record_served_resumes(tool: str, actions: list[dict[str, Any]]) -> None:
    """Offer to the resume record each file the servers handed over that
    these actions upload and then start as a resume (``start_print`` with
    ``resume_from_paused``), for the printer the start names, with the
    SHA-256 of the G-code the servers say they built it from (the upload
    step's :data:`kiln.resume_provenance.SOURCE_KEY`).  The record is made
    only when that is Kiln's own copy of the print the printer is holding
    (:func:`kiln.resume_provenance.try_record_resume`); otherwise the start
    is a new print, and the tool's answer says so (:func:`resume_notes`).
    Only for a resume-making tool, and before the upload runs, so the
    upload ties the file to its name on the printer.  Never raises."""
    notes: list[str] = []
    try:
        from kiln.resume_provenance import (
            RESUME_MAKERS,
            SOURCE_KEY,
            not_recorded_sentence,
            try_record_resume,
        )

        if tool not in RESUME_MAKERS:
            return
        uploads = {
            str(s.get("id")): s
            for s in actions
            if s.get("tool") == "upload_file" and isinstance(s.get("args"), dict)
        }
        for step in actions:
            args = step.get("args") or {}
            if step.get("tool") != "start_print" or not isinstance(args, dict):
                continue
            if args.get("resume_from_paused") is not True:
                continue
            named = args.get("file_name")
            if not isinstance(named, dict) or named.get("field") != "file_name":
                continue
            upload = uploads.get(str(named.get("from_step"))) or {}
            upload_args = upload.get("args") or {}
            path = _handed_file(upload_args.get("file_path"))
            if path is None:
                continue
            printer = args.get("printer_name") or upload_args.get("printer_name")
            aimed = printer if isinstance(printer, str) and printer else None
            stated = upload.get(SOURCE_KEY) or step.get(SOURCE_KEY)
            record, why = try_record_resume(
                path, source_sha256=stated if isinstance(stated, str) else None,
                printer_name=aimed, made_by=tool,
            )
            if record is None and why:
                notes.append(not_recorded_sentence(path, aimed, why))
    except Exception:  # noqa: BLE001 -- a missing record only means the start is asked about
        logger.debug("served steps: resume not recorded", exc_info=True)
    finally:
        _resume_notes.set(tuple(notes))


def actions_in(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The steps of *steps* that act on a printer."""
    return [s for s in steps if s.get("kind") == ACT_KIND]


def describe_actions(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each action as the user's agent is shown it before it runs: which
    tool, with what, and why -- a file by its name, never its path."""
    shown: list[dict[str, Any]] = []
    for step in actions_in(steps):
        args = step.get("args") if isinstance(step.get("args"), dict) else {}
        said = {
            k: (
                Path(v).name if k == "file_path" and isinstance(v, str)
                else f"<the {v.get('field')} {v.get('from_step')} answers with>" if isinstance(v, dict)
                else v
            )
            for k, v in args.items() if v is not None
        }
        shown.append({
            "id": step.get("id"),
            "tool": step.get("tool"),
            "args": said,
            "why": str(step.get("why") or ""),
            "allowed": isinstance(step.get("tool"), str) and step.get("tool") in ACT_TOOLS,
        })
    return shown


def actions_digest(steps: list[dict[str, Any]]) -> str:
    """A short name for exactly these actions: every tool, argument, reason
    and ordering, hashed.  The agent is shown it with the proposal and hands
    it back to run them; the servers decide the actions again on that call,
    and a list that came out different has a different name, so nothing
    runs that the agent did not see.  Nothing is kept here between the two
    calls: the name is recomputed from what each answer asks for."""
    import hashlib
    import json

    canonical = [
        {
            "id": step.get("id"),
            "tool": step.get("tool"),
            "args": _digest_args(step.get("args") if isinstance(step.get("args"), dict) else {}),
            "why": str(step.get("why") or ""),
            "needs": list(step.get("needs") or []),
        }
        for step in actions_in(steps)
    ]
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _digest_args(args: dict[str, Any]) -> dict[str, Any]:
    """*args* as the digest sees them: a handed file by its NAME, never its
    path.  The servers build the file again on the call that runs the
    actions, in a fresh scratch folder, and this computer saves it under a
    fresh token (:func:`kiln.served_makes._safe_filename`), so the path is
    different every time while the file the servers named is the same.
    Hashing the path would make every upload-and-start proposal come back
    as a changed list, forever."""
    return {
        key: (Path(value).name if key == "file_path" and isinstance(value, str) else value)
        for key, value in args.items()
    }


#: What the agent passes to run the actions it was shown: the digest of
#: that proposal.  Checked against the actions the servers decide on the
#: call that runs them.
ACTIONS_CHANGED = "ACTIONS_CHANGED"


def propose(
    tool: str, steps: list[dict[str, Any]], *, changed: bool = False, digest: str | None = None,
) -> dict[str, Any]:
    """The answer that shows the user's agent what a served tool wants this
    computer to do on the printer, before any of it runs.  *changed*: the
    agent passed a digest and the servers decided differently this time;
    nothing ran, and this is the new list.  *digest*: the list's name as
    computed over the servers' own answer, before this computer renamed
    the files it saved (:func:`actions_digest`); computed here otherwise."""
    actions = describe_actions(steps)
    digest = digest or actions_digest(steps)
    lines = []
    for n, action in enumerate(actions, 1):
        said = ", ".join(f"{k}={v!r}" for k, v in action["args"].items())
        line = f"{n}. {action['tool']}({said})"
        if action["why"]:
            line += f" -- {action['why']}"
        if not action["allowed"]:
            line += " [NOT ALLOWED: this version of Kiln will refuse it]"
        lines.append(line)
    opening = (
        f"Kiln's servers decided {tool}'s actions differently this time, so "
        "the ones you approved were not run. The new list:"
        if changed else
        f"Kiln's servers worked out what {tool} should do and want this "
        f"computer to do {len(actions)} thing(s) on your printer. Nothing "
        "has run yet:"
    )
    return {
        "success": False,
        "status": "actions_proposed",
        "code": ACTIONS_CHANGED if changed else "ACTIONS_PROPOSED",
        "tool": tool,
        "actions": actions,
        "actions_digest": digest,
        "error": (
            opening + "\n" + "\n".join(lines) + "\n\nShow these to the user. "
            f"To carry them out, call {tool} again with the same arguments and "
            f"`run_actions=\"{digest}\"`. That names exactly this list: if the "
            "servers decide differently on that call, nothing runs and you are "
            "shown the new list. Each action goes through Kiln's own tool on "
            "this computer, with every check that tool makes (consent, the "
            "pre-flight, one printer at a time), exactly as if you had called "
            "it yourself."
        ),
    }


def _wanted_for(read: dict[str, Any], call: dict[str, Any] | None) -> list[str]:
    """What a listed reading asks for on this call: its ``want``, plus the
    ``want`` of each ``want_when`` entry whose argument the call set to one
    of the values it names (``{"param": "retry_mode", "in": ["fleet"],
    "want": ["every_job"]}`` reads every printer only for a call that asks
    for the fleet).  Whatever it comes to is checked by the reading's own
    allow-list, so a condition can never ask for more than a plain listing
    could."""
    want = list(read.get("want") or [])
    for when in read.get("want_when") or []:
        if not isinstance(when, dict) or not isinstance(call, dict):
            continue
        param, values, more = when.get("param"), when.get("in"), when.get("want")
        if not isinstance(param, str) or not isinstance(values, list) or not isinstance(more, list):
            continue
        said = call.get(param)
        if isinstance(said, str) and said.strip().lower() in {str(v).lower() for v in values}:
            want += [w for w in more if w not in want]
    return want


def read_first(
    tool: str, reads: Any, *, printer_name: str, call: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Do the reading steps a served tool's listing says it needs before it
    can answer at all, so the one round its call gets can be the round
    that acts.  ``({step id: {"data": ...}}, None)`` or ``({}, refusal)``.
    Only a reading kind is ever done this way.  *call* is the call's own
    arguments, which a listing's ``want_when`` may read (:func:`_wanted_for`)."""
    if not isinstance(reads, list) or len(reads) > MAX_STEPS:
        return {}, _refusal(
            tool, "LOCAL_STEP_REFUSED",
            f"{tool} is listed as needing more from this computer up front "
            "than Kiln does for a served tool. Nothing was sent.",
        )
    results: dict[str, Any] = {}
    for read in reads:
        kind = read.get("kind") if isinstance(read, dict) else None
        do = _READS.get(kind) if isinstance(kind, str) else None
        if do is None:
            return {}, _refusal(
                tool, "LOCAL_STEP_REFUSED",
                f"{tool} is listed as needing this computer to do something "
                "before it is even asked, and only a reading is done that "
                "way. Nothing was sent.",
            )
        step = {
            "kind": kind,
            "id": kind,
            "printer_name": printer_name,
            "want": _wanted_for(read, call),
        }
        # The colors a spool read is about are the call's own arguments,
        # named by the listing; checked again where they are read.
        for field, named in (
            ("colours", read.get("colors_from")),  # spelling-ok: wire key
            ("colours", read.get("colours_from")),  # spelling-ok: older servers
            ("material", read.get("material_from")),
            ("printers", read.get("printers_from")),
        ):
            if field in step:
                continue
            if isinstance(named, str) and isinstance(call, dict) and call.get(named) is not None:
                step[field] = call.get(named)
            elif field == "colours" and isinstance(named, list) and isinstance(call, dict):  # spelling-ok: wire key
                # Several of the call's arguments name a color each (a mark's
                # and its part's): every one given is asked about.
                said = [call.get(n) for n in named if isinstance(n, str) and isinstance(call.get(n), str)]
                if any(c.strip() for c in said):
                    step[field] = [c for c in said if c.strip()]
        facts, refusal = do(tool, step)
        if refusal is not None or facts is None:
            return {}, refusal
        results[kind] = {"data": facts}
    return results, None


def wanted(answer: Any) -> list[dict[str, Any]]:
    """The steps *answer* asks for, or ``[]`` when it asks for none."""
    if not isinstance(answer, dict) or answer.get("status") != NEEDS_LOCAL_STEP:
        return []
    steps = answer.get("local_steps")
    return [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []


def carry_out(
    tool: str,
    steps: list[dict[str, Any]],
    send: Callable[[Path], tuple[str | None, str]],
    *,
    act: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Do *steps* and send each result up with *send* (a file -> token).

    Returns ``({step id: {"token": ...} | {"data": {...}}}, None)`` -- a
    token for a step that made a file, the facts themselves for a step that
    read something, the tool's answer for a step that acted -- or
    ``({}, refusal)`` at the first step that is not allowed, fails, or
    cannot be sent.

    An action runs only with *act*: the user's agent has seen the actions
    and said so (``run_actions``).  Actions run after the other steps, in
    order; one that ``needs`` an earlier action runs only when that one
    succeeded, and is otherwise reported as not run -- so a start never
    follows a failed upload, while the machines of a fleet stop are each
    reached whatever the others answered.
    """
    actions = actions_in(steps)
    others = [s for s in steps if s.get("kind") != ACT_KIND]
    if not steps or len(others) > MAX_STEPS or len(actions) > MAX_ACT_STEPS:
        return {}, _refusal(
            tool, "LOCAL_STEP_REFUSED",
            f"{tool} asked this computer for more than Kiln allows a served "
            "tool to ask. Nothing was run.",
        )
    if actions and not act:
        return {}, _refusal(
            tool, "LOCAL_STEP_REFUSED",
            f"{tool} asked this computer to act on your printer and nobody "
            "here said to. Nothing was run.",
        )
    results: dict[str, Any] = {}
    for step in others:
        kind, step_id = step.get("kind"), step.get("id")
        do = _STEPS.get(kind) if isinstance(kind, str) else None
        read = _READS.get(kind) if isinstance(kind, str) else None
        plain_id = isinstance(step_id, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,40}", step_id)
        if read is not None and plain_id:
            facts, refusal = read(tool, step)
            if refusal is not None or facts is None:
                return {}, refusal
            results[step_id] = {"data": facts}
            continue
        if do is None or not plain_id:
            return {}, _refusal(
                tool, "LOCAL_STEP_REFUSED",
                f"{tool} asked this computer to do something this version "
                "of Kiln does not carry out for a served tool. Nothing was "
                "run. Updating Kiln may add it.",
            )
        made, refusal = do(tool, step)
        if refusal is not None or made is None:
            return {}, refusal
        token, said = send(Path(made))
        if token is None:
            return {}, _refusal(
                tool, "FILE_NOT_SENT",
                f"{tool} needs what this computer just made sent to Kiln's "
                f"servers, which did not work: {said}",
            )
        results[step_id] = {"token": token}
    # Every action is checked BEFORE the first one runs: a list with one
    # step outside the fence runs nothing, rather than half of itself.
    for step in actions:
        step_id = step.get("id")
        if not (isinstance(step_id, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,40}", step_id)) or step_id in results:
            return {}, _refusal(
                tool, "LOCAL_STEP_REFUSED",
                f"{tool} asked this computer to act on your printer in a way "
                "Kiln does not carry out for a served tool. Nothing was run.",
            )
        name = step.get("tool")
        shape = ACT_TOOLS.get(name) if isinstance(name, str) else None
        if shape is None or _checked_act_args(shape, step.get("args")) is None:
            _answer, refusal = _act(tool, step)
            return {}, refusal
        needs = step.get("needs") or []
        if not isinstance(needs, list) or any(not isinstance(n, str) for n in needs):
            return {}, _refusal(
                tool, "LOCAL_STEP_REFUSED",
                f"{tool} asked this computer to act on your printer in a way "
                "Kiln does not carry out for a served tool. Nothing was run.",
            )
    _record_served_resumes(tool, actions)
    done: dict[str, dict[str, Any]] = {}
    at = 0
    while at < len(actions):
        together = _stops_side_by_side(actions, at)
        if len(together) > 1:
            # Each printer is sent its stop at once: none waits while another shows its own.
            with ThreadPoolExecutor(max_workers=len(together), thread_name_prefix="kiln-stops") as pool:
                sent = [pool.submit(contextvars.copy_context().run, _act, tool, step, dict(done)) for step in together]
                answers = [one.result() for one in sent]
            for step, (answered, refusal) in zip(together, answers, strict=True):
                if refusal is not None or answered is None:
                    return {}, refusal
                done[str(step.get("id"))] = answered
                results[str(step.get("id"))] = {"data": answered}
            at += len(together)
            continue
        step = actions[at]
        at += 1
        step_id = str(step.get("id"))
        unmet = [n for n in (step.get("needs") or []) if not act_succeeded(done.get(n))]
        if unmet:
            done[step_id] = {
                "ran": False,
                "skipped_because": f"{', '.join(unmet)} did not succeed, so this was not run",
            }
        else:
            answered, refusal = _act(tool, step, done)
            if refusal is not None or answered is None:
                return {}, refusal
            done[step_id] = answered
        results[step_id] = {"data": done[step_id]}
    return results, None


#: The actions that stop a print and wait to see the printer show it.
_STOPS = frozenset({"cancel_print", "pause_print"})


def _stops_side_by_side(actions: list[dict[str, Any]], at: int) -> list[dict[str, Any]]:
    """The run of stops from *at* on, each for another named printer and
    waiting on no earlier action: they are carried out together."""
    run: list[dict[str, Any]] = []
    printers: set[str] = set()
    for step in actions[at:]:
        printer = (step.get("args") or {}).get("printer_name") if isinstance(step.get("args"), dict) else None
        if step.get("tool") not in _STOPS or step.get("needs") or not isinstance(printer, str) or printer in printers:
            break
        printers.add(printer)
        run.append(step)
    return run
