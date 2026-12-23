"""Starting a print in several filaments on a printer whose filament slots each
feed a tool of their own.

One answer for every place such a start is judged: the doors, before a person
is asked and before anything is sent, and the printer's own start step.  Given
what the print uses and what the printer reports, :func:`decide` returns the
slot each filament prints from, or a refusal: one sentence saying what
happened, what Kiln can print instead and what to do next.

What starts: one plastic, each color in a loaded slot of its own, from the
slots Kiln prints from in that printer's unit (:class:`kiln.bambu_trays.ToolBox`),
on tools with one nozzle size and one plastic (:data:`PLASTIC`,
:data:`NOZZLE_MM`).  Anything Kiln cannot read is a refusal.  Such a print
starts on a yes to its sliced plate and the spools it prints from.  On a
model in :data:`FINISHED_ON` a permission with an end, given for that printer
by name, starts it too, on a pick Kiln's servers make
(:mod:`kiln._pro_spool_pick_bridge`) that :func:`pick_refusal` accepts.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from kiln.ams_routing import (
    ASK_EQUALLY_CLOSE,
    ASK_NO_COLOR,
    ASK_NO_PLASTIC,
    ASK_SAME_SLOT,
    AmsPlan,
    Filament,
    SlotAsk,
    Tray,
    _color_name,
    _count,
    _listed,
    _option,
    loaded_trays,
    plan_ams_mapping,
    plastic_words,
    same_plastic,
)
from kiln.bambu_trays import (
    KIND_AMS_3H,
    KIND_AMS_3P,
    NO_TRAY,
    TOOL_BOXES,
    TOOL_STANDARD,
    TOOL_THICK,
    ReadingSlot,
    ToolBox,
    reading_slots,
    tool_box,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ASK_CODE",
    "ATTENDED_CODE",
    "CODES",
    "Decision",
    "FINISHED_ON",
    "Job",
    "MODELS",
    "NOT_YET_CODE",
    "NOZZLE_MM",
    "PLASTIC",
    "SHORT_CODE",
    "SLOT_CODE",
    "decide",
    "finished_one",
    "queue_refusal",
    "unnamed_queue_refusal",
    "has_tool_slots",
    "job_of_file",
    "job_of_model",
    "job_of_wanted",
    "pick_refusal",
    "start_up_words",
    "unattended_refusal",
]

#: The printers Kiln starts such a print on, each with the kind of unit its slots are in.
MODELS = {"bambu_p3c": KIND_AMS_3P, "bambu_h3c": KIND_AMS_3H}
#: Of those, the ones a print Kiln started this way has finished on.
FINISHED_ON = frozenset({"bambu_p3c"})
PLASTIC = "PLA"
NOZZLE_MM = 0.4

#: A color no slot can be told for: the person names the slot.
ASK_CODE = "COLOR_SLOT_UNCLEAR"
#: A slot the print needs that is not ready to print from.
SLOT_CODE = "COLOR_SLOT_NOT_READY"
#: A slot that holds less than its color needs.
SHORT_CODE = "COLOR_SLOT_RUNS_SHORT"
#: Something about the print Kiln does not start on such a printer yet.
NOT_YET_CODE = "SEVERAL_FILAMENTS_NOT_YET"
#: A start nobody asked for, before the printer has finished one such print.
ATTENDED_CODE = "FIRST_SEVERAL_COLORS_NEEDS_A_PERSON"
#: A yes that was not given to this sliced plate and the spools it prints from.
APPROVAL_CODE = "SEVERAL_COLORS_NEED_THIS_PLATE_APPROVED"
#: The printer's door, a fault or its state keeps the start from being sent.
PRINTER_HOLD_CODE = "SEVERAL_COLORS_PRINTER_NOT_READY"

#: A second filament unit beside the printer's own, by the own one's kind, and what to do: one wording.
ANOTHER_UNIT = {
    kind: (
        f"this printer has another filament unit beside its {box.label}, and Kiln prints in several colors here "
        f"only with the {box.label} alone for now"
    )
    for kind, box in TOOL_BOXES.items()
}
ANOTHER_UNIT_REMEDY = "Unplug the other unit and start again, or print it in one color through Kiln."

CODES = frozenset({ASK_CODE, SLOT_CODE, SHORT_CODE, NOT_YET_CODE, ATTENDED_CODE, APPROVAL_CODE, PRINTER_HOLD_CODE})


@dataclass(frozen=True)
class Job:
    """What a print uses, by filament counted from 0."""

    filaments: tuple[Filament, ...]
    #: The filaments the print lays plastic with.
    used: frozenset[int]
    #: Grams per filament, where the file states them.
    grams: dict[int, float] = field(default_factory=dict)
    nozzle_mm: float | None = None
    #: The kind of tool the file was sliced for (:func:`kiln.bambu_trays.tool_kind`), by filament, where it names one.
    tools: dict[int, str] = field(default_factory=dict)
    #: Read from a sliced file; ``False`` for a print not sliced yet.
    sliced: bool = False

    @property
    def several(self) -> bool:
        return len(self.used) >= 2


@dataclass
class Decision:
    """Where each filament prints from, or why the print does not start."""

    #: One tray id per filament the file lists, ``-1`` for one it does not use.
    mapping: list[int] | None = None
    code: str = ""
    message: str = ""
    options: list[dict[str, Any]] = field(default_factory=list)
    plan: AmsPlan | None = None
    #: ``orange PLA from slot 1``, one per filament used.
    spools: list[str] = field(default_factory=list)
    #: The spool each filament used prints from, by its place in the file: ``orange PLA``.
    names: dict[int, str] = field(default_factory=dict)
    #: What the person is told about a start that goes ahead.
    notes: list[str] = field(default_factory=list)

    @property
    def refused(self) -> bool:
        return bool(self.message)


def box_of(model: str | None) -> ToolBox | None:
    """The unit *model*'s slots are in, for a printer in :data:`MODELS`; ``None`` for any other."""
    return TOOL_BOXES.get(MODELS.get(str(model or "").strip().lower(), ""))


def has_tool_slots(reading: Any) -> bool:
    """Whether a ``get_ams_status`` reading lists slots that each feed a tool of their own."""
    return tool_box(reading) is not None


# ---------------------------------------------------------------------------
# What the print uses
# ---------------------------------------------------------------------------


def job_of_wanted(wanted: Sequence[Filament]) -> Job:
    """The print a door names filament by filament, before it is sliced."""
    return Job(tuple(wanted), frozenset(i for i, f in enumerate(wanted) if f.used))


def job_of_model(path: str | None, material: str | None = None) -> Job | None:
    """What a 3MF not sliced yet will print with, its colors in the filament
    order the slice gives them; ``None`` for a file that is no such 3MF, or
    prints in one color."""
    if not path or not str(path).lower().endswith(".3mf") or not os.path.isfile(path):
        return None
    try:
        from kiln.ams_routing import normalize_hex
        from kiln.multicolor_3mf import detect_3mf_multicolor, multicolor_filament_colors

        evidence = detect_3mf_multicolor(path) or {}
        used = {int(n) - 1 for n in evidence.get("filament_numbers") or ()}
        if len(used) < 2 or min(used) < 0:
            return None
        colors = multicolor_filament_colors(evidence, max(max(used) + 1, int(evidence.get("filament_slots_needed") or 0)))
        return Job(
            tuple(Filament(normalize_hex(c), material, used=i in used) for i, c in enumerate(colors)), frozenset(used),
        )
    except Exception:  # noqa: BLE001 -- a model that cannot be read is judged once it is sliced
        logger.debug("colors of the model %s not read", path, exc_info=True)
        return None


def job_of_file(path: str | None, plate_number: int | None = None) -> Job | None:
    """What the sliced file at *path* prints with; ``None`` when that cannot be read."""
    if not path or not os.path.isfile(path):
        return None
    try:
        from kiln.ams_routing import read_file_filaments
        from kiln.printers.print_gate import _filaments_printed_with

        plate = plate_number or 1
        sliced = str(path).lower().endswith(".3mf")
        listed = tuple(read_file_filaments(path, plate_number=plate if sliced else None).filaments)
        used = frozenset(_filaments_printed_with(path, plate))
        if not used or not listed or max(used) >= len(listed):
            return None
        return Job(
            listed, used, _grams(path, plate, listed, used), _nozzle_of(path, plate),
            tools=tools_of_file(path, plate) if sliced else {}, sliced=True,
        )
    except Exception:  # noqa: BLE001 -- a file that cannot be read is said as that
        logger.debug("filaments of %s not read", path, exc_info=True)
        return None


def _grams(path: str, plate: int, listed: tuple[Filament, ...], used: frozenset[int]) -> dict[int, float]:
    """Grams per filament used, where the file gives one figure for each."""
    try:
        from kiln.file_metadata import printed_gcode_lines
        from kiln.gcode import slicer_filament_totals

        stated = [float(g) for g in slicer_filament_totals("\n".join(printed_gcode_lines(path, plate) or [])).grams or ()]
    except Exception:  # noqa: BLE001 -- unknown grams are left unknown
        logger.debug("grams per filament not read", exc_info=True)
        return {}
    if len(stated) == len(listed):
        return {i: g for i, g in enumerate(stated) if i in used and g > 0}
    if len(stated) == len(used):
        return {i: g for i, g in zip(sorted(used), stated, strict=True) if g > 0}
    return {}


def _nozzle_of(path: str, plate: int) -> float | None:
    try:
        from kiln.nozzle_size_check import file_nozzle_mm

        return file_nozzle_mm(path, plate if str(path).lower().endswith(".3mf") else None)
    except Exception:  # noqa: BLE001 -- an unread size is said as that
        logger.debug("nozzle size of %s not read", path, exc_info=True)
        return None


def tools_of_file(path: str, plate: int) -> dict[int, str]:
    """The kind of tool the plate of the sliced 3MF at *path* names for each
    filament, counted from 0 (:func:`kiln.bambu_trays.tool_kind`'s words);
    empty where it names none or cannot be read."""
    import xml.etree.ElementTree as ET

    from kiln.cost_estimator import _slice_info_plate
    from kiln.untrusted_zip import UntrustedZipFile

    try:
        with UntrustedZipFile(path) as zf:
            record = _slice_info_plate(ET.fromstring(zf.read("Metadata/slice_info.config")), plate)
        rows = record.findall("filament") if record is not None else ()
        return {int(row.get("id") or 0) - 1: row.get("volume_type").strip() for row in rows if row.get("volume_type")}
    except Exception:  # noqa: BLE001 -- a file that names no tool is one for ordinary tools
        logger.debug("kinds of tool of %s not read", path, exc_info=True)
        return {}


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------


def decide(job: Job, reading: Any, *, mapping: Sequence[int] | None = None, name: str = "this print") -> Decision:
    """Where each filament of *job* prints from on the printer that gave *reading*.

    *mapping* is the slots the person named, one tray id per filament in the
    file's order; without it each filament takes the slot plainly nearest its
    color.  A slot the person named stands even where its color differs or it
    holds less than the print needs, and the notes say so.
    """
    slots = {found.tray_id: found for found in reading_slots(reading) if found.tray_id is not None}
    box = tool_box(reading)
    if box is None:
        return _refuse(SLOT_CODE, (
            f"{_lead(name)}: the printer doesn't report the filament slots its tools print from. Check the loaded "
            "spools on the printer, then start it again."
        ))
    if refusal := _not_yet(job, reading, box, name):
        return refusal
    trays = loaded_trays(reading)
    by_id = {t.tray_id: t for t in trays}
    plan: AmsPlan | None = None
    if mapping is None:
        wanted = [
            Filament(f.hex6, f.material or (PLASTIC if not job.sliced else None), used=i in job.used)
            for i, f in enumerate(job.filaments)
        ]
        plan = plan_ams_mapping(wanted, trays)
        if not plan.ok:
            return _ask(job, plan, trays, box, name)
        chosen = list(plan.mapping or [])
    else:
        named = _named(job, mapping, slots, name)
        if isinstance(named, Decision):
            return named
        chosen = named
    for i in sorted(job.used):
        if refusal := _slot_refusal(job, i, slots.get(chosen[i]), by_id, box, name):
            refusal.plan = plan
            return refusal
    refusal = _runs_short(job, chosen, slots, by_id, name, named=mapping is not None)
    if refusal is not None and refusal.refused:
        refusal.plan = plan
        return refusal
    decision = Decision(mapping=chosen, plan=plan)
    decision.names = {i: _holds(by_id[chosen[i]]) for i in sorted(job.used)}
    decision.spools = [f"{held} from {by_id[chosen[i]].where}" for i, held in decision.names.items()]
    if refusal is not None:
        decision.notes.extend(refusal.notes)
    empty = [f"slot {slots[chosen[i]].name}" for i in sorted(job.used) if slots[chosen[i]].tray.get("loaded_in_tool") is False]
    if empty:
        decision.notes.append(
            f"The printer reports no filament yet in the tool{'s' if len(empty) > 1 else ''} of {_listed(empty)}, and "
            f"feeds {'each one' if len(empty) > 1 else 'it'} itself before that color prints."
        )
    if mapping is not None:
        decision.notes.extend(_differs(job, chosen, by_id))
    return decision


def spools_named(mapping: Sequence[int], reading: Any) -> dict[int, str]:
    """The loaded spool each tray id of *mapping* names, by its place there: ``orange PLA``."""
    by_id = {tray.tray_id: tray for tray in loaded_trays(reading)}
    return {i: _holds(by_id[tray_id]) for i, tray_id in enumerate(mapping) if tray_id in by_id}


def approval_slots(mapping: list[int], reading: Any) -> list[list[Any]]:
    """The loaded spools an approval names, in the order the plate uses them."""
    by_id = {tray.tray_id: tray for tray in loaded_trays(reading)}
    slots = []
    for tray_id in mapping:
        if tray_id == -1:
            continue
        tray = by_id.get(tray_id)
        if tray is None:
            return []
        slots.append([tray_id, None if tray.unlabeled else tray.hex6, tray.material, tray.where])
    return slots


def color_sources(path: str, plate: int) -> list[str]:
    """Where the sliced file at *path* says each filament's color came from
    (:func:`kiln.slicer.slot_color_sources`); empty when it says nothing."""
    from kiln.file_metadata import printed_gcode_lines
    from kiln.slicer import slot_color_sources, top_lines

    return slot_color_sources(top_lines(printed_gcode_lines(path, plate) or [])) or []


def pick_refusal(job: Job, mapping: Sequence[int], reading: Any) -> str:
    """Why a pick made with nobody asked does not start *job*, or ``""``:
    each filament used has one slot and no slot has two; the slot is one Kiln
    prints from, is loaded, holds the print's plastic and has a color set on
    the printer; and none is known to hold less than its color needs."""
    decision = decide(job, reading, mapping=list(mapping))
    if decision.refused or not decision.mapping:
        return "the loaded spools do not fit it"
    slots = {found.tray_id: found for found in reading_slots(reading) if found.tray_id is not None}
    by_id = {t.tray_id: t for t in loaded_trays(reading)}
    for i in sorted(job.used):
        tray = by_id[decision.mapping[i]]
        if tray.unlabeled or not tray.hex6:
            return f"nobody has picked a color for {tray.where} on the printer"
    if _runs_short(job, decision.mapping, slots, by_id, "it", named=False) is not None:
        return "a loaded spool holds less than its color needs"
    return ""


def _refuse(code: str, message: str, **more: Any) -> Decision:
    return Decision(code=code, message=message, **more)


def _lead(name: str) -> str:
    return f"Kiln did not start {name}"


def _not_yet(job: Job, reading: Any, box: ToolBox, name: str) -> Decision | None:
    """What this print or this printer has that such a start does not cover yet."""
    found = reading_slots(reading)
    units = {(s.unit, s.kind) for s in found}
    if len(units) > 1:
        return _refuse(NOT_YET_CODE, (
            f"{_lead(name)}: {ANOTHER_UNIT[box.kind]}. {ANOTHER_UNIT_REMEDY}"
        ))
    if not job.several:
        return None
    if len(job.used) > box.most_colors:
        return _refuse(NOT_YET_CODE, (
            f"{_lead(name)}: it prints in {_count(len(job.used))} colors, and Kiln prints up to "
            f"{_count(box.most_colors)} at once on this printer, one from each of slots {box.numbers}. "
            f"Let some parts share a color, or split it into plates of {_count(box.most_colors)} colors or fewer, "
            "and Kiln prints each one."
        ))
    kinds: list[str] = []
    unnamed = False
    for i in sorted(job.used):
        material = job.filaments[i].material if i < len(job.filaments) else None
        if not material:
            unnamed = True
        elif same_plastic(material, PLASTIC) is not True and same_plastic(PLASTIC, material) is not True:
            kinds.append(plastic_words(material))
    if kinds:
        others = sorted(set(kinds))
        mixed = len(kinds) + int(unnamed) < len(job.used)
        what = f"it mixes {PLASTIC} with {_listed(others)}" if mixed else f"it prints in {_listed(others)}"
        return _refuse(NOT_YET_CODE, (
            f"{_lead(name)}: {what}, and on this printer Kiln prints in several colors with {PLASTIC} only for "
            f"now. Slice it with every color in {PLASTIC}, or print each plastic's parts as a print of their own."
        ))
    if unnamed and job.sliced:
        return _refuse(NOT_YET_CODE, (
            f"{_lead(name)}: the file doesn't say which plastic each of its colors is, so Kiln can't check it "
            "against the loaded spools. Slice it again through Kiln and start the new file."
        ))
    if job.sliced and (job.nozzle_mm is None or abs(job.nozzle_mm - NOZZLE_MM) > 0.001):
        size = f"it was sliced for a {job.nozzle_mm:g} mm nozzle" if job.nozzle_mm else "the file states no one nozzle size"
        return _refuse(NOT_YET_CODE, (
            f"{_lead(name)}: {size}, and on this printer Kiln prints in several colors with {NOZZLE_MM:g} mm "
            f"nozzles only for now. Slice it again for {NOZZLE_MM:g} mm nozzles with those fitted, or print it in "
            "one color through Kiln."
        ))
    return None


def _named(job: Job, mapping: Sequence[int], slots: dict[int, ReadingSlot], name: str) -> list[int] | Decision:
    """The person's own slots as a start sends them, or why they cannot be."""
    need = max(job.used) + 1
    listed = _loaded_line(slots.values())
    if len(mapping) < need:
        return _refuse(ASK_CODE, (
            f"{_lead(name)}: it prints with {_count(len(job.used))} filaments and the start names "
            f"{_count(len(mapping))} {'slot' if len(mapping) == 1 else 'slots'}. Name one slot for each, in the "
            f"file's order. {listed}"
        ))
    chosen = [int(mapping[i]) if i in job.used else -1 for i in range(max(len(job.filaments), need))]
    for i in sorted(job.used):
        if chosen[i] not in slots:
            return _refuse(ASK_CODE, (
                f"{_lead(name)}: {_part(job, i)} is sent to tray {chosen[i]}, which is not a slot this printer "
                f"reports. {listed}"
            ))
    for i in sorted(job.used):
        twin = next((k for k in sorted(job.used) if k < i and chosen[k] == chosen[i]), None)
        if twin is not None:
            return _refuse(ASK_CODE, (
                f"{_lead(name)}: {_part(job, twin)} and {_part(job, i)} are both sent to slot "
                f"{slots[chosen[i]].name}, and one slot can't print two colors. Name a slot for each. {listed}"
            ))
    return chosen


def _slot_refusal(
    job: Job, i: int, found: ReadingSlot | None, by_id: dict[int, Tray], box: ToolBox, name: str,
) -> Decision | None:
    """Why filament *i* cannot print from its slot as the printer reports it."""
    part = _part(job, i)
    if found is None:
        return _refuse(SLOT_CODE, f"{_lead(name)}: the printer doesn't report the slot {part} would print from.")
    slot = f"slot {found.name}"
    ready = "Then start it again."
    if found.slot not in box.prints_from:
        return _refuse(SLOT_CODE, (
            f"{_lead(name)}: {part} would print from {slot}, and Kiln prints several colors from slots "
            f"{box.numbers} only for now. Move that spool to one of those slots. {ready}"
        ))
    if not found.loaded or found.tray_id not in by_id:
        return _refuse(SLOT_CODE, (
            f"{_lead(name)}: {part} would print from {slot}, and the printer reports nothing loaded there. Load "
            f"it, or name another slot. {ready}"
        ))
    holds = str(found.tray.get("tray_type") or "").strip()
    wants = PLASTIC if job.several else job.filaments[i].material or PLASTIC
    if same_plastic(wants, holds) is not True:
        only = f", and on this printer Kiln prints in several colors with {PLASTIC} only for now" if job.several else ""
        return _refuse(SLOT_CODE, (
            f"{_lead(name)}: {part} would print from {slot}, which holds {plastic_words(holds)}{only}. Load "
            f"{plastic_words(wants)} there, or name another slot. {ready}"
        ))
    if found.tray.get("tool_fitted") is not True:
        return _refuse(SLOT_CODE, (
            f"{_lead(name)}: {part} would print from {slot}, and the printer reports no tool in the place that "
            f"slot feeds. Fit one there, or move the spool to a slot whose tool is fitted. {ready}"
        ))
    if why := wrong_tool(found, box, job.tools.get(i)):
        return _refuse(SLOT_CODE, f"{_lead(name)}: {why} {ready}")
    size = found.tray.get("tool_nozzle_mm")
    want = job.nozzle_mm or NOZZLE_MM
    if not isinstance(size, (int, float)) or abs(float(size) - want) > 0.001:
        has = f"has a {float(size):g} mm nozzle" if isinstance(size, (int, float)) and size else "states no nozzle size"
        return _refuse(SLOT_CODE, (
            f"{_lead(name)}: the tool {slot} feeds {has}, and this print needs {want:g} mm. Fit a {want:g} mm "
            f"tool there, or move the spool to a slot whose tool has one. {ready}"
        ))
    if why := other_filament(found):
        return _refuse(SLOT_CODE, f"{_lead(name)}: {why} {ready}")
    if found.tray.get("loaded_in_tool") is not True and not (
        box.feeds_tools and found.tray.get("loaded_in_tool") is False
    ):
        return _refuse(SLOT_CODE, (
            f"{_lead(name)}: {slot} has a spool set for {part}, and its filament isn't in the tool yet. Push it "
            f"in until the printer takes it, as its screen shows. {ready}"
        ))
    return None


def wrong_tool(found: ReadingSlot, box: ToolBox, wants: str | None) -> str:
    """Why the tool a slot feeds is not the kind the file was sliced for
    (*wants*, an ordinary one where the file names none) and what to do, or
    ``""`` when nothing says so."""
    kind, wants = found.tray.get("tool_kind"), wants or TOOL_STANDARD
    slot = f"slot {found.name}"
    if kind == TOOL_THICK:
        why = f"the tool {slot} feeds takes 2.85 mm filament only, and the slots hold 1.75 mm filament"
    elif not box.checks_tool_kind or kind == wants:
        return ""
    elif kind is None:
        why = f"the printer doesn't say what kind of tool {slot} feeds, and this print was sliced for {_tool_words(wants)}"
    else:
        why = f"this print was sliced for {_tool_words(wants)}, and the one {slot} feeds is {_tool_words(kind)}"
    return f"{why}. Fit {_tool_words(wants)} there, or move the spool to a slot that feeds one."


def other_filament(found: ReadingSlot) -> str:
    """What is said of a slot whose tool holds filament the printer doesn't
    say came from that slot, or ``""``."""
    if found.tray.get("tool_holds_another") is not True:
        return ""
    return (
        f"the tool slot {found.name} feeds holds filament, and the printer doesn't say it came from that slot. "
        "Pull it out at the printer."
    )


def _tool_words(kind: str) -> str:
    """A kind of tool as a sentence names it."""
    return {
        TOOL_STANDARD: "an ordinary tool", "High Flow": "a high-flow tool", "TPU High Flow": "a high-flow TPU tool",
        "E3D High Flow": "an E3D high-flow tool", TOOL_THICK: "a tool for 2.85 mm filament",
    }.get(kind, "a tool of another kind")


def _runs_short(
    job: Job, chosen: list[int], slots: dict[int, ReadingSlot], by_id: dict[int, Tray], name: str, *, named: bool,
) -> Decision | None:
    """The slots that hold less than their color needs, where both are known:
    a refusal, or for slots the person named a note on a print that goes ahead."""
    short: list[tuple[int, float, float]] = []
    for i in sorted(job.used):
        left = slots[chosen[i]].tray.get("remaining_grams")
        needs = job.grams.get(i)
        if isinstance(left, (int, float)) and needs and needs > left:
            short.append((i, needs, float(left)))
    if not short:
        return None
    said = _listed([
        f"slot {slots[chosen[i]].name} has about {left:.0f} g left and its {_word(by_id[chosen[i]])} needs {needs:.0f} g"
        for i, needs, left in short
    ])
    if named:
        return Decision(notes=[f"{said[:1].upper()}{said[1:]}: the printer asks for more filament if it runs out."])
    options = [_option("print_from_slot", tray=by_id[chosen[i]], part=i, material=by_id[chosen[i]].material,
                       color=_color_name(by_id[chosen[i]].hex6), hex6=by_id[chosen[i]].hex6, mapping=list(chosen))
               for i, _needs, _left in short[:1]]
    options.append({"action": "load_spool", "slot": slots[chosen[short[0][0]]].name})
    return _refuse(SHORT_CODE, (
        f"{_lead(name)}: {said}. Load a fuller spool and start again, or say to print it anyway: the printer asks "
        "for more filament if that slot runs out."
    ), options=options)


def _differs(job: Job, chosen: list[int], by_id: dict[int, Tray]) -> list[str]:
    """What is said of a slot the person named whose color is not the file's."""
    from kiln.ams_routing import _close

    notes = []
    for i in sorted(job.used):
        tray, want = by_id[chosen[i]], job.filaments[i]
        if want.hex6 and not tray.unlabeled and tray.hex6 and not _close(want.hex6, tray):
            notes.append(f"The file's {_color_name(want.hex6)} prints in the {_holds(tray)} of {tray.where}, as named.")
        elif tray.unlabeled:
            notes.append(f"Nobody has picked a color for {tray.where} on the printer, so Kiln can't say what color it is.")
    return notes


# ---------------------------------------------------------------------------
# The question
# ---------------------------------------------------------------------------


def _ask(job: Job, plan: AmsPlan, trays: Sequence[Tray], box: ToolBox, name: str) -> Decision:
    """What the person is asked when a slot cannot be told for a color."""
    said: list[str] = []
    shared: dict[str, list[SlotAsk]] = {}
    for ask in plan.asks:
        if ask.why == ASK_SAME_SLOT:
            shared.setdefault(ask.trays[0].where, []).append(ask)
    for ask in plan.asks:
        part = _part(job, ask.extruder)
        if ask.why == ASK_NO_PLASTIC:
            said.append(f"none of slots {box.numbers} holds {PLASTIC} for {part}")
        elif ask.why == ASK_NO_COLOR:
            said.append(f"no color was given for {part}")
        elif ask.why == ASK_EQUALLY_CLOSE:
            said.append(f"{_listed([t.where for t in ask.trays])} are equally close to {part}")
        elif ask.why == ASK_SAME_SLOT:
            group = shared.pop(ask.trays[0].where, None)
            if group:
                parts = _listed([_part(job, a.extruder) for a in group])
                said.append(f"{parts} both match only {ask.trays[0].where}" if len(group) == 2
                            else f"{parts} all match only {ask.trays[0].where}")
        elif ask.trays and not ask.unlabeled:
            said.append(f"no loaded color is close to {part}; the nearest is the {_holds(ask.trays[0])} in {ask.trays[0].where}")
        else:
            said.append(f"no loaded color is close to {part}")
    unlabeled = sorted({t.name or "" for ask in plan.asks for t in ask.unlabeled} - {""})
    message = f"{_lead(name)}: {'; '.join(said)}. {_loaded_said(trays)}"
    if unlabeled:
        some = len(unlabeled) > 1
        message += (
            f" Nobody has picked a color for slot{'s' if some else ''} {_listed(unlabeled)} on the printer yet, so "
            f"{'one of them' if some else 'it'} may be the right spool: set its color on the printer's screen."
        )
    asks = plan.asks
    if any(a.why == ASK_NO_PLASTIC for a in asks):
        message += f" Load {PLASTIC} in one of those slots and start again."
    else:
        message += (
            " Which slot should it print from? Tell me, or load the right color and start again." if len(asks) == 1
            else " Which slot should each one print from? Tell me, or load the right colors and start again."
        )
    return Decision(code=ASK_CODE, message=message, options=_choices(job, plan, trays), plan=plan)


def _choices(job: Job, plan: AmsPlan, trays: Sequence[Tray]) -> list[dict[str, Any]]:
    """The slots the person can name.  With one color open, each choice
    carries the whole start; with several, each says what it holds."""
    taken = {m["slot"] for m in plan.matches if m.get("slot") is not None}
    free = [t for t in trays if t.prints_from and t.tray_id not in taken]
    out: list[dict[str, Any]] = []
    for ask in plan.asks:
        want = job.filaments[ask.extruder]
        first = [*ask.trays, *(t for t in free if t not in ask.trays)]
        for tray in first:
            if tray not in free or same_plastic(PLASTIC, tray.material) is not True:
                continue
            whole = None
            if len(plan.asks) == 1:
                whole = [
                    tray.tray_id if m["extruder"] == ask.extruder else -1 if m.get("unused") else m["slot"]
                    for m in plan.matches
                ]
            out.append(_option(
                "print_from_slot" if whole else "name_slot", tray=tray, part=ask.extruder, material=tray.material,
                color=None if tray.unlabeled or not tray.hex6 else _color_name(tray.hex6),
                hex6=None if tray.unlabeled else tray.hex6, **({"mapping": whole} if whole else {}),
            ))
        out.append(_option("load_spool", part=ask.extruder, material=PLASTIC,
                           color=_color_name(want.hex6) if want.hex6 else None, hex6=want.hex6))
    return out


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------


def _part(job: Job, i: int) -> str:
    """A filament as a sentence names it: ``the file's red``, with its number
    where another filament goes by the same word."""
    want = job.filaments[i] if i < len(job.filaments) else None
    owner = "the file's" if job.sliced else "the print's"
    if want is None or not want.hex6:
        return f"{owner} filament {i + 1}"
    word = _color_name(want.hex6)
    twins = [k for k in job.used if job.filaments[k].hex6 and _color_name(job.filaments[k].hex6) == word]
    return f"{owner} {word}" + (f" (filament {i + 1})" if len(twins) > 1 else "")


def _word(tray: Tray) -> str:
    return "color" if tray.unlabeled or not tray.hex6 else _color_name(tray.hex6)


def _holds(tray: Tray) -> str:
    """``orange PLA``; the plastic alone where nobody picked a color."""
    plastic = plastic_words(tray.material)
    return plastic if tray.unlabeled or not tray.hex6 else f"{_color_name(tray.hex6)} {plastic}"


def _loaded_said(trays: Sequence[Tray]) -> str:
    if not trays:
        return "The printer reports nothing loaded."
    return "Loaded now: " + ", ".join(
        f"{t.where} {_holds(t)}" + (" (no color picked)" if t.unlabeled else "") for t in trays
    ) + "."


def _loaded_line(slots: Any) -> str:
    """The loaded slots with the tray id a start names each by."""
    listed = [f"slot {s.name} is tray {s.tray_id}" for s in slots if s.loaded and s.tray_id not in (None, NO_TRAY)]
    return f"The loaded ones: {', '.join(listed)}." if listed else "The printer reports nothing loaded."


def start_up_words(colors: int, adapter: Any, box: ToolBox) -> str:
    """What a person sees before the first layer of a print in *colors* colors
    from *box* and, until a print Kiln started this way has finished on that
    model or on this printer, a word to stay with it."""
    if box.kind not in {MODELS[model] for model in FINISHED_ON}:
        stay = "" if finished_one(adapter) else (
            " Kiln hasn't finished a print in several colors on this printer model yet, so stay with this one "
            "through its first color changes."
        )
        return (
            f"Before the first layer the printer gets each of the {_count(colors)} tools it will use ready, one "
            f"after another. That can take several minutes, all of it at 0%, and it is not stuck.{stay}"
        )
    return (
        f"Before the first layer the printer lines up each of the {_count(colors)} tools it will use, one after "
        f"another. That takes about two minutes a tool on top of its usual start-up, all of it at 0%, and it is "
        "not stuck. The first change to each color takes a minute or two and later ones a few seconds. Opening "
        "the front door pauses the print."
    )


# ---------------------------------------------------------------------------
# A start with nobody there
# ---------------------------------------------------------------------------


def queue_refusal(adapter: Any, file_name: str, local_path: str | None = None) -> dict[str, str] | None:
    """The refusal for adding *file_name* to the queue or a watched folder for *adapter*'s printer, when
    starting it needs a yes to its sliced plate and spools (:func:`kiln.print_signoff.kept_for_later_refusal`);
    ``None`` otherwise, or when that cannot be told."""
    asks = [getattr(adapter, name, None) for name in ("_prints_several_filaments", "_prints_from_the_rack")]
    here = {"local_file_path": local_path} if local_path else {}
    try:
        held = any(callable(ask) and ask(str(file_name), 1, here) is True for ask in asks)
    except Exception:  # noqa: BLE001 -- an unread file is judged when it is started
        return None
    if not held:
        return None
    from kiln.print_signoff import kept_for_later_refusal, prints_that_need_it

    return kept_for_later_refusal(
        file_name, local_path=local_path, adding=True, prints=prints_that_need_it(adapter),
    )


def unnamed_queue_refusal(file_name: str, printers: list[str], prints: str = "in several colors") -> dict[str, str]:
    """The refusal for adding *file_name* to the queue with no printer named, when *printers* start
    a print that *prints* so only on a yes to its sliced plate and spools."""
    name = os.path.basename(str(file_name or "")) or "this file"
    where = " or ".join(printers)
    return {"code": APPROVAL_CODE, "reason": (
        f"Kiln did not add {name} to the queue: it prints {prints} and names no printer, so Kiln "
        f"cannot tell whose spools it would print from. Nothing was sent to a printer. To print it on {where}, "
        f"ask Kiln to start {name} there: Kiln shows the sliced plate and its spools and asks. To queue it "
        "for another printer, name that printer."
    )}


def finished_one(adapter: Any, *, db: Any = None) -> bool:
    """Whether this printer has finished a print in several filaments that
    Kiln started, seen ending or said by a person.  Never raises."""
    try:
        from kiln.persistence import get_db
        from kiln.registry import printer_names, stable_machine_fingerprint

        rows = (db or get_db()).finished_filament_weights(
            printer_names(adapter) or [], stable_machine_fingerprint(adapter) or None,
        )
        return any(sum(1 for g in _figures(row) if g > 0) >= 2 for row in rows)
    except Exception:  # noqa: BLE001 -- a record that cannot be read has finished nothing
        logger.debug("finished prints in several filaments not read", exc_info=True)
        return False


def _figures(raw: Any) -> list[float]:
    try:
        said = json.loads(raw) if isinstance(raw, str) else raw
        return [float(g) for g in said or [] if isinstance(g, (int, float)) and not isinstance(g, bool)]
    except (TypeError, ValueError):
        return []


def unattended_refusal(
    adapter: Any, file_name: str, local_copy: str | None, a_person_asked: bool, *, plate_number: int | None = None,
    db: Any = None,
) -> dict[str, str] | None:
    """The refusal for a start no person asked for in the call making it, of a
    print in several filaments on a printer whose slots each feed a tool of
    their own, or that Kiln sliced for a model whose color changes it has not
    seen on a real one (:func:`kiln.print_lineage.untried_changes`), until
    that printer has finished one; ``None`` otherwise.
    A file that cannot be read is refused as such a print is.  Never raises."""
    if a_person_asked:
        return None
    try:
        reading = adapter.get_ams_status() if hasattr(adapter, "get_ams_status") else None
        own_tools = has_tool_slots(reading)
    except Exception:  # noqa: BLE001 -- a printer that cannot be read is judged by its own start step
        logger.debug("filament slots not read for an unattended start", exc_info=True)
        own_tools = False
    if not own_tools:
        local_copy = _untried_file(file_name, local_copy)
        if local_copy is None:
            return None
    job = job_of_file(local_copy, plate_number)
    if (job is not None and not job.several) or finished_one(adapter, db=db):
        return None
    if job is None and _one_filament(local_copy, plate_number):
        return None
    from kiln.quoted_text import fence

    base = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    shown = fence(base) if base else "this print"
    where = getattr(adapter, "_kiln_registered_name", None) or "this printer"
    then = (
        "Ask Kiln to start it: Kiln shows the sliced plate and its spools and asks." if own_tools
        else "Start it yourself when you are at the printer, and watch its first color change."
    )
    return {
        "reason": (
            f"{shown} prints in several colors, and {where} hasn't finished one of those through Kiln yet, so Kiln "
            f"did not start it without you. {then}"
        ),
        "code": ATTENDED_CODE,
    }


def _untried_file(file_name: str, local_copy: str | None) -> str | None:
    """The file a start would print, when Kiln sliced it in several colors for
    a model whose color changes it has not seen on a real one
    (:func:`kiln.print_lineage.untried_changes`), else ``None``: its local
    copy, or with none the file Kiln sliced under that name."""
    from kiln.print_lineage import untried_changes

    paths = [local_copy]
    if not local_copy:
        try:
            from kiln.monitor_twin import sliced_entry_for

            entry = sliced_entry_for(str(file_name or "")) or {}
        except Exception:  # noqa: BLE001 -- no record: nothing to read
            entry = {}
        paths = [entry.get("wrapped"), entry.get("output")]
    return next((path for path in paths if isinstance(path, str) and untried_changes(path)), None)


def _one_filament(path: str | None, plate_number: int | None) -> bool:
    """Whether a file whose filaments could not all be read lists no more
    than one: a print in one color starts as it always has."""
    try:
        from kiln.printers.bambu import BambuAdapter

        count = BambuAdapter.filament_count_3mf(path, plate_number or 1) if path else None
        return count is None or count < 2
    except Exception:  # noqa: BLE001
        return False
