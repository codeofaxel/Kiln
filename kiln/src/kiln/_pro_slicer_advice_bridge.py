"""Public-Kiln -> kiln-pro bridge for one question: would another slicer on
this computer do this job better?

Kiln slices with the slicer the person named, or the one they set as their
default, and never switches it for them.  When there is another slicer on the
computer, a slice made that way asks Kiln's servers (https://kiln3d.com),
free at every plan with a Kiln account, and says the one sentence it gets
back: which slicer, what the person gets for this part, and the words that
switch.  Nothing to say is the usual answer, and then nothing is said.

What is sent: which slicers are here and which one made the print, the
printer's model, the kind of file, how many filaments and parts it has, its
material, and what the project or the slice asked for that a slicer may or
may not print.  Never a path, a file name or a serial.  A sentence about this
printer (rather than this file) is said once per printer and slicer on this
computer, kept beside :mod:`kiln.maker_slicer_notes`.

A call with no answer -- offline, signed out, the servers silent or saying no
-- leaves the slice and its message as they are and is recorded in the
slice's ``slicer_advice``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import zipfile
from collections.abc import Mapping
from typing import Any

from kiln.gcode_metadata import read_member_text

logger = logging.getLogger(__name__)

WIRE_TOOL = "slicer_advice"

#: The answer is about this one job, or about every print on this printer.
_JOB, _PRINTER = "job", "printer"

#: What the servers may be told of a setting: its name, when it is about how
#: something prints, and a value that is a number or one of the slicers' own
#: words for a choice.  What a person writes for themselves (a note, a file's
#: name, a printer's address or password) is never sent, whatever it says.
_SETTING_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_NUMBER = re.compile(r"-?\d{1,5}(?:\.\d{1,5})?%?")
_CHOICES = frozenset({"none", "external", "all", "aligned", "nearest", "random", "rear"})
_THEIR_OWN = re.compile(
    r"(?:^|_)(?:printhost|host|port|apikey|key|password|user|notes?|ids?|name|filename|serial)(?:_|$)"
)

#: Where a project names the program that saved it, near the top of the file,
#: and the part of that line the servers are told: a slicer's own name and
#: version, and no other word somebody put there.
_APPLICATION = re.compile(
    rb"""<metadata\b[^<>]{0,1024}?\bname\s{0,8}=\s{0,8}["']Application["'][^<>]{0,1024}>([^<]{0,64})<"""
)
_APPLICATION_WITHIN = 64 * 1024
_A_SLICER = re.compile(r"(?:PrusaSlicer|OrcaSlicer|BambuStudio|Creality_Print)[-_ V]{1,3}\d[\d.]{0,23}")
_ITEM = re.compile(rb"<item\b[^<>]{0,4096}>")
_NOT_PRINTED = re.compile(rb"""\bprintable\s*=\s*["']0["']""")
#: What is painted on a project's faces, as either family writes it: the
#: attribute's name, and one that says something.
_PAINTED = {
    "painted_supports": (b"custom_supports", b"paint_supports"),
    "painted_seam": (b"custom_seam", b"paint_seam"),
}
_SAYS_SOMETHING = rb"""\s{0,8}=\s{0,8}["'][^"']"""
_PIECE = 1024 * 1024
#: How much of the end of one piece is read again with the next, so a mark
#: that falls across two pieces is still seen.
_OVERLAP = 5 * 1024
#: The most Kiln unpacks of a project's shapes to look for these marks, and of
#: any other part of it.  A project past either says nothing.
_MOST_SHAPES = 512 * _PIECE
_MOST_BESIDE = 16 * _PIECE

__all__ = ["WIRE_TOOL", "in_the_project", "note_slicer", "still_to_say", "was_said"]


def _saved_by(head: bytes) -> str:
    """The slicer a project's *head* names as the one that saved it, with its
    version, as the project writes them; ``""`` when it names none."""
    found = _APPLICATION.search(head)
    named = _A_SLICER.match(found.group(1).decode("utf-8", "replace").strip()) if found else None
    return named.group() if named else ""


def _setting_names(zf: zipfile.ZipFile, names: Mapping[str, str]) -> frozenset[str]:
    """The print settings the project itself lists, by name."""
    if (own := names.get("metadata/project_settings.config")) is not None:
        saved = json.loads(read_member_text(zf, own, _MOST_BESIDE))
        return frozenset(saved) if isinstance(saved, dict) else frozenset()
    if (own := names.get("metadata/slic3r_pe.config")) is not None:
        lines = read_member_text(zf, own, _MOST_BESIDE).splitlines()
        return frozenset(line.lstrip("; ").split("=", 1)[0].strip() for line in lines if "=" in line)
    return frozenset()


def _parts_and_settings(zf: zipfile.ZipFile, names: Mapping[str, str]) -> set[str]:
    """What the project's own list of its parts says it holds: areas with
    settings of their own, places marked for supports, and objects with
    settings of their own."""
    from kiln.multicolor_3mf import _BAMBU_CONFIG, _PRUSA_CONFIG, _sidecar_root

    held: set[str] = set()
    listed = _setting_names(zf, names)
    for config in (_BAMBU_CONFIG, _PRUSA_CONFIG):
        root = _sidecar_root(zf, config)
        if not hasattr(root, "iter"):
            continue
        for thing in root.iter("object"):
            for said in thing.findall("metadata"):
                if said.get("key") in listed and said.get("key") not in ("name", "extruder"):
                    held.add("object_settings")
        kinds = {str(part.get("subtype") or "") for part in root.iter("part")}
        kinds |= {
            str(said.get("value") or "") for said in root.iter("metadata") if said.get("key") == "volume_type"
        }
        if kinds & {"modifier_part", "ParameterModifier"}:
            held.add("zones")
        if kinds & {"support_blocker", "support_enforcer", "SupportBlocker", "SupportEnforcer"}:
            held.add("support_marks")
    return held


def _by_height(zf: zipfile.ZipFile, names: Mapping[str, str]) -> set[str]:
    """What the project sets by height: settings for a range of heights, and
    layers that vary."""
    held: set[str] = set()
    for own in ("metadata/prusa_slicer_layer_config_ranges.xml", "metadata/layer_config_ranges.xml"):
        if own in names and "<range" in read_member_text(zf, names[own], _MOST_BESIDE):
            held.add("height_ranges")
    for own in ("metadata/slic3r_pe_layer_heights_profile.txt", "metadata/layer_heights_profile.txt"):
        for line in read_member_text(zf, names[own], _MOST_BESIDE).splitlines() if own in names else ():
            numbers = line.partition("|")[2].split(";")
            if len({round(float(height), 4) for height in numbers[1::2]}) > 1:
                held.add("layer_heights")
    return held


def _is_painted(text: bytes, marks: tuple[bytes, ...]) -> bool:
    return any(mark in text and re.search(mark + _SAYS_SOMETHING, text) is not None for mark in marks)


def in_the_project(path: str) -> tuple[str, list[str], int]:
    """``(the slicer it names as the one that saved it, what it holds besides
    its shapes, how many parts print)`` of the 3MF at *path*; ``("", [], 1)``
    for any other file, for one that cannot be read and for one larger than
    Kiln looks through.  Never raises."""
    if not str(path).lower().endswith(".3mf"):
        return "", [], 1
    from kiln.untrusted_zip import open_untrusted_zip

    try:
        with open_untrusted_zip(path) as zf:
            names = {name.lower(): name for name in zf.namelist()}
            held, saved_by, parts, left = set(), "", 0, _MOST_SHAPES
            for lowered, name in names.items():
                if not lowered.endswith(".model"):
                    continue
                with zf.open(name) as fh:
                    kept, first = b"", True
                    while piece := fh.read(_PIECE):
                        left -= len(piece)
                        if left < 0:
                            raise ValueError("the project is larger than Kiln looks through for this")
                        text = kept + piece
                        held |= {what for what in _PAINTED if what not in held and _is_painted(text, _PAINTED[what])}
                        if lowered == "3d/3dmodel.model":
                            if first:
                                saved_by = _saved_by(piece[:_APPLICATION_WITHIN])
                            parts += sum(
                                1 for item in (_ITEM.finditer(text) if b"<item" in text else ())
                                if item.end() > len(kept) and not _NOT_PRINTED.search(item.group())
                            )
                        kept, first = text[-_OVERLAP:], False
            held |= _parts_and_settings(zf, names) | _by_height(zf, names)
    except Exception:  # noqa: BLE001 -- a file that cannot be read says nothing
        logger.debug("what %s holds was not read", os.path.basename(path), exc_info=True)
        return "", [], 1
    return saved_by, sorted(held), max(parts, 1)


def _told(value: str) -> str:
    """*value* as the servers may be told it, once when a list repeats it;
    ``""`` for one they may not."""
    said = {one.strip() for one in value.split(",")}
    one = said.pop() if len(said) == 1 else ""
    return one if _NUMBER.fullmatch(one) or one in _CHOICES else ""


def _asked_settings(profile: str | None, result: Any, used: str) -> tuple[list[str], dict[str, str]]:
    """The settings this slice was asked for by name that the servers may be
    told: the ones its print carries, by name, and the ones it does not, each
    with its value."""
    from kiln.slicer_orca import ini_to_settings
    from kiln.slicer_profiles import profile_origin
    from kiln.slicer_receipt import overrides_in_file

    stated = profile_origin(profile).stated if profile else frozenset()
    if not stated:
        return [], {}
    values = ini_to_settings(profile)
    asked = {
        key: str(values[key]).strip() for key in sorted(stated)
        if key in values and _SETTING_NAME.fullmatch(key) and not _THEIR_OWN.search(key)
    }
    _carried, missing = overrides_in_file(asked, result.output_path, used)
    left_out = {key: _told(asked[key]) for key in asked if key in missing}
    return [key for key in asked if key not in missing], {key: value for key, value in left_out.items() if value}


def _supports_asked(path: str, result: Any) -> bool:
    """Whether this print carries supports, or its project asked for them."""
    from kiln.project_plates import saved_supports

    if result.supports is not None and result.supports.enabled:
        return True
    return (saved_supports(path) or {}).get("support_material") == "1"


def _brim(profile: str | None, result: Any) -> str:
    """``drawn`` or ``left_out`` for a slice asked for a brim, else ``""``."""
    from kiln.slicer import _asked_brim_mm

    if result.brim is not None:
        return "left_out"
    return "drawn" if _asked_brim_mm(profile) else ""


def _makers_own(result: Any, profile: str | None, made_with: Any) -> dict[str, str]:
    """What this print goes without that the printer's maker's slicer, here
    too, would add, by that slicer; *made_with* is the one that made it."""
    from kiln.maker_slicer import USE, Miss, slicer_for_file_routines, slicer_for_layer_routines
    from kiln.slicer_choice import read
    from kiln.slicer_profiles import nozzle_record_of

    adds: dict[str, str] = {}
    for what, look in (("time_lapse", slicer_for_layer_routines), ("start_routine", slicer_for_file_routines)):
        if getattr(result, what, None) is None:
            continue
        found = look(nozzle_record_of(profile), made_with, profile=profile)
        slicer = read(found.said) if isinstance(found, Miss) and found.need == USE else None
        if slicer:
            adds[what] = slicer
    return adds


def _job_of(result: Any, input_path: str, profile: str | None, here: dict[str, Any], used: str) -> dict[str, Any]:
    """The slice as Kiln's servers are told of it; *here* is each slicer on
    this computer by the name Kiln knows it by."""
    from kiln.slicer import _printer_id_of

    sliced = str((result.project_plate or {}).get("file") or input_path)
    saved_by, holds, parts = in_the_project(sliced)
    carried, left_out = _asked_settings(profile, result, used)
    filament = result.filament
    return {
        "slicers": list(here),
        "used": used,
        "why": result.slicer_choice["why"],
        "printer": _printer_id_of(profile) or "",
        "file": os.path.splitext(input_path)[1].lstrip(".").lower(),
        "saved_by": saved_by,
        "holds": holds,
        "supports": _supports_asked(sliced, result),
        "brim": _brim(profile, result),
        "filaments": max(len(result.slot_colors or ()), 1),
        "parts": parts,
        "material": str(getattr(filament, "material", "") or getattr(filament, "filament_type", "") or ""),
        "settings_carried": carried,
        "settings_left_out": left_out,
        "makers_own": _makers_own(result, profile, here[used]),
    }


def _ask(job: dict[str, Any]) -> tuple[Mapping[str, Any] | None, Any]:
    """``(the suggestion or None, the miss or None)`` for one job."""
    import kiln.server as _srv
    from kiln import served_answer

    answer, miss = served_answer.ask_briefly(
        lambda wait: _srv._pro_api_call(WIRE_TOOL, _timeout=wait, _asked_by_user=False, **job),
        host=getattr(_srv, "_HOSTED_KILN_API_URL", None),
    )
    if miss is not None:
        return None, miss
    if isinstance(answer, dict) and answer.get("success") is True:
        found = answer.get("suggestion")
        return (found if isinstance(found, dict) else None), None
    return None, served_answer.classify_answer(answer) or served_answer.Miss("unanswered", detail="no answer to read")


def _offered(printer: str) -> list[str]:
    """The slicers already named to the person in a sentence about *printer*
    on this computer."""
    from kiln.maker_slicer_notes import _note

    before = _note(printer).get("default_offered")
    return [name for name in before if isinstance(name, str)] if isinstance(before, list) else []


def still_to_say(advice: Mapping[str, Any]) -> bool:
    """Whether *advice* (a slice's ``slicer_advice``) is news to the person: a
    sentence about a printer is said once.  Never raises."""
    return advice.get("about") != _PRINTER or advice.get("slicer") not in _offered(str(advice.get("printer")))


def was_said(advice: Mapping[str, Any]) -> None:
    """The person was told *advice*.  Never raises."""
    from kiln.maker_slicer_notes import _note

    if advice.get("about") == _PRINTER and still_to_say(advice):
        printer = str(advice.get("printer"))
        _note(printer, default_offered=[*_offered(printer), advice.get("slicer")])


def _its_own_message_is_shown() -> bool:
    """Whether the person reads the slice's own message.  They do at a
    terminal, where a command slices on the main thread and no tool runs,
    unless the file is scratch for another one.  Everywhere else a reply is
    built from the slice and says it (:func:`kiln.slicer_choice.on_reply`): a
    slice whose reply is a refusal, or that only timed a plate, tells
    nobody."""
    from kiln.slicer import _unrecorded
    from kiln.tool_context import current_tool_name

    at_a_terminal = current_tool_name() is None and threading.current_thread() is threading.main_thread()
    return at_a_terminal and not _unrecorded.get()


def note_slicer(result: Any, input_path: str, profile: str | None) -> None:
    """Put Kiln's one sentence about another slicer on *result*, a slice of
    *input_path* that succeeded with a slicer the person chose: in
    ``result.slicer_advice``, and in its message where the person reads that
    (:func:`_its_own_message_is_shown`).  The slice itself is never changed.
    Never raises."""
    try:
        from kiln import served_answer, slicer_choice
        from kiln.maker_slicer_notes import _hosted

        choice = result.slicer_choice or {}
        if choice.get("why") not in (slicer_choice.NAMED, slicer_choice.DEFAULT) or _hosted():
            return
        if result.multicolor_flattened is not None:
            return  # its colors print together, and the message names what keeps them
        used = choice.get("slicer")
        here = {name: info for info in slicer_choice.installed() if (name := slicer_choice.which(info))}
        if used not in here or len(here) < 2:
            return
        job = _job_of(result, input_path, profile, here, used)
        found, miss = _ask(job)
        if miss is not None:
            result.slicer_advice = {
                "not_read": "Kiln didn't check whether another slicer here suits this job better, because "
                + served_answer.clause(
                    miss, feature="slicer suggestions", cannot="compare the slicers here", then="slice again",
                ) + ".",
                **served_answer.fields(miss),
            }
            return
        if found is None:
            return
        slicer, says, about = found.get("slicer"), found.get("says"), found.get("about")
        if slicer not in here or slicer == used or not isinstance(says, str) or not says.strip():
            return
        if about == _PRINTER and not job["printer"]:
            return
        advice = {
            "slicer": slicer, "name": slicer_choice.SLICERS[slicer], "says": says.strip(),
            **({"about": _PRINTER, "printer": job["printer"]} if about == _PRINTER else {"about": _JOB}),
        }
        if not still_to_say(advice):
            return
        result.slicer_advice = advice
        if _its_own_message_is_shown():
            result.message = f"{result.message.rstrip('. ')}. {says.strip()}".lstrip(". ")
            was_said(advice)
    except Exception:  # noqa: BLE001 -- a suggestion never fails a slice
        logger.debug("another slicer was not looked at", exc_info=True)
