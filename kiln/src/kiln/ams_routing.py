"""Color-aware AMS routing — the file's filaments meet the printer's spools."""

from __future__ import annotations

import io
import os
import re
import zipfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from kiln.bambu_trays import TOOL_BOXES, UNPICKED_COLOR
from kiln.bambu_trays import TRAYS_PER_UNIT as _TRAYS_PER_UNIT
from kiln.bambu_trays import reading_slots as _reading_slots
from kiln.bambu_trays import tray_id as _bambu_tray_id
from kiln.color_distance import delta_e_76, hex_to_lab, normalize_hex
from kiln.gcode import slicer_filament_types
from kiln.gcode_metadata import read_member_text, sliced_gcode_member
from kiln.spool_said import from_bambu_tray, from_slot
from kiln.untrusted_zip import UntrustedZipFile

__all__ = [
    "AmsPlan",
    "FileFilaments",
    "Filament",
    "MATCH_DELTA_E",
    "SpoolAdvisory",
    "SpoolMiss",
    "Tray",
    "advise_colors",
    "empty_slots",
    "first_spool_said",
    "may_feed",
    "no_plastic_said",
    "plastic_note",
    "loaded_trays",
    "normalize_hex",
    "plan_ams_mapping",
    "plastic_words",
    "read_file_filaments",
    "same_plastic",
    "spool_miss",
    "tray_for",
    "tray_to_name",
    "unsure_of",
]

MATCH_DELTA_E = 28.0

#: The color read as "not read".  A unit of :data:`kiln.bambu_trays.TOOL_BOXES`
#: has its own word for that (:data:`kiln.bambu_trays.UNPICKED_COLOR`).
_UNREAD_SENTINEL = "000000"

_RE_COLOR_LINE = re.compile(r";\s*filament_colou?r\s*=\s*(.+)", re.IGNORECASE)
#: A Bambu Studio file's own line for the filaments it prints with, counted from 1.
_RE_USED_LINE = re.compile(r";\s*filament:\s*(\d+(?:\s*,\s*\d+)*)\s*$")

# : How much of a G-code file to read from each end
_HEAD_BYTES = 64 * 1024
_TAIL_BYTES = 256 * 1024


# ---------------------------------------------------------------------------
# Color maths
# ---------------------------------------------------------------------------


_lab = hex_to_lab


def _delta_e(a: str, b: str) -> float:
    """CIE76 distance between two normalized codes: the planner's measure."""
    return delta_e_76(hex_to_lab(a), hex_to_lab(b))


#: Every word :func:`_color_name` gives a color code.
COLOR_WORDS = frozenset(
    {"white", "black", "gray", "red", "orange", "yellow", "magenta", "green", "cyan", "purple", "blue"}
)


def _color_name(hex6: str | None) -> str:
    """A short name a person recognizes, for messages: one of
    :data:`COLOR_WORDS` for a color code."""
    if hex6 is None:
        return "unknown color"
    r, g, b = int(hex6[0:2], 16), int(hex6[2:4], 16), int(hex6[4:6], 16)
    hi, lo = max(r, g, b), min(r, g, b)
    if hi - lo < 24:
        if hi > 225:
            return "white"
        if hi < 40:
            return "black"
        return "gray"
    if r >= g and r >= b:
        if b > g:
            return "magenta" if b > 140 and g < 100 else "red"
        # The hue between red (0°) and yellow (60°).
        hue = 60.0 * (g - b) / (hi - lo)
        if hue < 15:
            return "red"
        return "orange" if hue < 45 else "yellow"
    if g >= r and g >= b:
        return "cyan" if b > 160 and r < 100 else "green"
    return "purple" if r > 120 else "blue"


# ---------------------------------------------------------------------------
# What the file wants
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Filament:
    """One extruder's filament as the file declares it."""

    hex6: str | None
    material: str | None = None
    #: ``False`` for a filament the file lists and lays no plastic with.
    used: bool = True
    #: The nozzle it prints from (``"left"``, ``"right"``), on a printer whose slots each feed one (:mod:`kiln.spool_sides`).
    nozzle: str | None = None

    @property
    def label(self) -> str:
        if self.hex6 is None and self.material:
            return self.material
        return _color_name(self.hex6) + (f" {self.material}" if self.material else "")


@dataclass
class FileFilaments:
    """The filaments a print file declares, in extruder order."""

    filaments: list[Filament] = field(default_factory=list)
    source: str = "none"

    @property
    def multicolour(self) -> bool:
        return len(self.filaments) >= 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "filaments": [
                {"color": f"#{f.hex6}" if f.hex6 else None, "material": f.material}
                for f in self.filaments
            ],
        }


def _split_list(raw: str) -> list[str]:
    return [p.strip() for p in raw.strip().split(";")]


def _filaments_from_gcode_text(text: str, top: Iterable[str]) -> list[Filament]:
    """The filaments a sliced file states: *text* holds its settings, and the
    first lines of *top* Kiln's own notes."""
    colors: list[str] | None = None
    used: set[int] = set()
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(";"):
            if not used and (lays := _RE_USED_LINE.match(s)):
                used = {int(n) for n in lays.group(1).split(",")}
            m = _RE_COLOR_LINE.match(s)
            if m:
                colors = _split_list(m.group(1))
                break
    # The types, by the one reader of what a file was sliced for.
    types = slicer_filament_types(text)
    if not colors:
        return []
    # A filament the file gave no color is drawn in a placeholder: it asks
    # for no color (kiln.slicer.SLOT_COLORS_LINE).
    from kiln.slicer import slot_color_sources, top_lines

    sources = slot_color_sources(top_lines(top)) or []
    out: list[Filament] = []
    for i, c in enumerate(colors):
        mat = types[i] if types and i < len(types) and types[i] else None
        unstated = i < len(sources) and sources[i] == "not_stated"
        out.append(Filament(
            hex6=None if unstated else normalize_hex(c), material=mat.upper() if mat else None,
            used=not used or i + 1 in used,
        ))
    return out


def _read_ends(path: str) -> str:
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(min(size, _HEAD_BYTES))
        if size > _HEAD_BYTES + _TAIL_BYTES:
            fh.seek(size - _TAIL_BYTES)
            tail = fh.read()
        elif size > _HEAD_BYTES:
            tail = fh.read()
        else:
            tail = b""
    return (head + b"\n" + tail).decode(errors="replace")


def _filaments_from_painted_3mf(path: str) -> list[Filament]:
    try:
        from kiln.threemf_parser import parse_colored_3mf
    except ImportError:  # pragma: no cover - parser is part of this package
        return []
    try:
        mesh = parse_colored_3mf(path)
    except Exception:  # noqa: BLE001 - not a mesh we can read is "unknown"
        return []
    if not getattr(mesh, "colors_found", False):
        return []
    seen: list[str] = []
    for tri in getattr(mesh, "triangles", []) or []:
        rgb = getattr(tri, "color", None)
        if not rgb:
            continue
        hex6 = "{:02X}{:02X}{:02X}".format(*rgb)
        if hex6 not in seen:
            seen.append(hex6)
    return [Filament(hex6=h) for h in seen]


def read_file_filaments(path: str | None, *, plate_number: int | None = None) -> FileFilaments:
    """The filaments ``path`` declares, or an empty answer.  A sliced 3MF
    is read as plate *plate_number* when one is named."""
    if not path or not os.path.isfile(path):
        return FileFilaments()
    lower = path.lower()
    try:
        if lower.endswith(".3mf"):
            with UntrustedZipFile(path) as zf:
                if plate_number is None:
                    member = sliced_gcode_member(zf)
                else:
                    from kiln.gcode_metadata import plate_gcode_member

                    member = plate_gcode_member(zf, plate_number)
                    if member is None:
                        return FileFilaments()
                if member is not None:
                    from kiln.gcode import _MAX_SCAN_BYTES

                    data = read_member_text(zf, member, _MAX_SCAN_BYTES)
                    text = data[:_HEAD_BYTES] + "\n" + data[-_TAIL_BYTES:]
                    lines = (line.group() for line in re.finditer(r"[^\n]+", data))
                    fils = _filaments_from_gcode_text(text, lines)
                    if fils:
                        return FileFilaments(fils, source="gcode_3mf")
            fils = _filaments_from_painted_3mf(path)
            return FileFilaments(fils, source="painted_3mf" if fils else "none")
        if lower.endswith((".gcode", ".gco", ".g")):
            with open(path, encoding="utf-8", errors="replace") as fh:
                fils = _filaments_from_gcode_text(_read_ends(path), fh)
            return FileFilaments(fils, source="gcode" if fils else "none")
    except (OSError, ValueError, zipfile.BadZipFile, io.UnsupportedOperation):
        return FileFilaments()
    return FileFilaments()


# ---------------------------------------------------------------------------
# What the printer has
# ---------------------------------------------------------------------------


# : A loaded slot whose MATERIAL the printer did not report
UNREAD_MATERIAL = "UNKNOWN"


# : Slots on a chained Bambu unit
TRAYS_PER_UNIT = _TRAYS_PER_UNIT


@dataclass(frozen=True)
class Tray:
    """One loaded AMS tray."""

    slot: int
    material: str
    hex6: str | None
    remain: int | None = None
    unit: int = 0
    name: str | None = None
    #: The id a start names the tray by, where the reading gave one.
    start_id: int | None = None
    #: A slot that feeds one tool of its own (:data:`kiln.bambu_trays.TOOL_BOXES`).
    own_tool: bool = False
    #: Such a slot, and one Kiln starts a print from.
    prints_from: bool = False
    #: Whether the slot's color says nothing about the spool in it.
    unlabeled: bool = False
    #: The one nozzle its unit feeds (``"left"``, ``"right"``), where the printer says so.
    feeds: str | None = None
    #: All the printer states of the spool itself, for a print's record; never read to plan one.
    spool: dict[str, Any] | None = field(default=None, compare=False)

    @property
    def said(self) -> dict[str, Any] | None:
        """The spool as this reading states it (:mod:`kiln.spool_said`)."""
        if self.spool is not None:
            return self.spool
        return from_slot("" if self.material == UNREAD_MATERIAL else self.material, None if self.unlabeled else self.hex6)

    @property
    def tray_id(self) -> int:
        """The printer's id for this tray (see :func:`kiln.bambu_trays.tray_id`)."""
        if self.start_id is not None:
            return self.start_id
        return _bambu_tray_id(self.unit, self.slot)

    @property
    def where(self) -> str:
        """``slot B2`` on a Bambu; ``slot 3`` on a one-unit changer."""
        return f"slot {self.name}" if self.name else f"slot {self.slot + 1}"

    @property
    def label(self) -> str:
        # "red UNKNOWN in slot 1" reads like a material called UNKNOWN
        material = "filament" if self.material == UNREAD_MATERIAL else self.material
        if self.unlabeled:
            return f"{material} in {self.where} (no color picked on the printer yet)"
        return f"{_color_name(self.hex6)} {material} in {self.where}"


def loaded_trays(ams_info: dict[str, Any] | None) -> list[Tray]:
    """Loaded trays from an ``ams_status`` reading, in slot order."""
    out: list[Tray] = []
    if not isinstance(ams_info, dict):
        return out
    # A slot a start cannot name (a unit of unknown kind) is not a tray to plan with.
    for found in _reading_slots(ams_info):
        tray = found.tray
        material = str(tray.get("tray_type", "") or "").strip()
        if not material or found.tray_id is None:
            continue
        box = TOOL_BOXES.get(found.kind or "")
        hex6 = normalize_hex(tray.get("tray_color"))
        if hex6 == _UNREAD_SENTINEL and (box is None or not str(tray["tray_color"]).strip().upper().endswith("FF")):
            hex6 = None
        remain: int | None
        try:
            remain = int(tray.get("remain")) if tray.get("remaining_known", True) else None
        except (TypeError, ValueError):
            remain = None
        out.append(
            Tray(
                slot=found.slot, material=material.upper(), hex6=hex6, remain=remain, unit=found.unit,
                name=found.name, start_id=found.tray_id if found.kind is not None else None,
                own_tool=box is not None, prints_from=box is not None and found.slot in box.prints_from,
                unlabeled=box is not None and hex6 == UNPICKED_COLOR,
                feeds=found.unit_record.get("feeds_nozzle"),
                spool=None if box is not None and hex6 == UNPICKED_COLOR else from_bambu_tray(tray),
            )
        )
    out.sort(key=lambda t: (t.unit, t.slot))
    return out


def empty_slots(ams_info: dict[str, Any] | None, nozzle: str | None = None) -> list[str]:
    """Studio's names for the slots an ``ams_status`` reading reports empty:
    those that feed *nozzle*, when one is named and the printer says."""
    out: list[str] = []
    if not isinstance(ams_info, dict):
        return out
    return [
        found.name for found in _reading_slots(ams_info)
        if not found.loaded and (nozzle is None or found.unit_record.get("feeds_nozzle") in (None, nozzle))
    ]


# ---------------------------------------------------------------------------
# Is this spool that plastic?
# ---------------------------------------------------------------------------


def _is_spool_type(word: str) -> bool:
    """True when *word* spells a filament type a multi-material unit reports."""
    from kiln.catalog_keys import same_material_spelling
    from kiln.printers.bambu_3mf import BAMBU_FILAMENT_TYPES

    return any(same_material_spelling(word, t) for t in BAMBU_FILAMENT_TYPES)


def _reported_as(material: str) -> str | None:
    """The filament type a spool of *material* is reported as, or ``None``
    for a name with no one type in it ("PLA+" and "Silk PLA" load as PLA)."""
    from kiln.catalog_keys import material_label
    from kiln.printers.bambu_3mf import BAMBU_FILAMENT_TYPES, bambu_filament_type

    label = material_label(material)
    if not label:
        return None
    if _is_spool_type(label):
        return label
    named = {w for w in re.findall(r"[A-Z0-9]+", label.replace("NYLON", "PA")) if w in BAMBU_FILAMENT_TYPES}
    typed = bambu_filament_type(label)
    return typed if named == {typed.split("-")[0]} else None


def same_plastic(wanted: str | None, loaded: str | None) -> bool | None:
    """Whether the *loaded* spool is the plastic a job *wanted*.

    ``True`` for one material under two spellings, or a spool of the type
    *wanted* is loaded as; ``False`` when both are known and differ (``PLA``
    is not ``PLA-CF``); ``None`` when either is blank, unread or no type.
    """
    from kiln.catalog_keys import same_material_spelling

    a, b = str(wanted or "").strip(), str(loaded or "").strip()
    if not a or not b or b.upper() == UNREAD_MATERIAL:
        return None
    if same_material_spelling(a, b):
        return True
    word = _reported_as(a)
    if word is None or not _is_spool_type(b):
        return None
    return same_material_spelling(word, b)


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------


#: Two slots whose distances from a color differ by less than this are equally
#: close to it, or by less than this share of the nearer distance.
EQUALLY_CLOSE_DELTA_E = 3.0
EQUALLY_CLOSE_SHARE = 0.25

#: Why no slot can be told for a filament (:attr:`SlotAsk.why`).
ASK_NONE_CLOSE = "none_close"
ASK_EQUALLY_CLOSE = "equally_close"
ASK_SAME_SLOT = "same_slot"
ASK_NO_COLOR = "no_color"
ASK_NO_PLASTIC = "no_plastic"


@dataclass(frozen=True)
class SlotAsk:
    """One filament the person is asked to name a slot for."""

    #: The filament, counted from 0.
    extruder: int
    why: str
    #: The slots the question is about, nearest first.
    trays: tuple[Tray, ...] = ()
    #: Loaded slots of the plastic whose color nobody picked on the printer.
    unlabeled: tuple[Tray, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "filament": self.extruder + 1,
            "why": self.why,
            "slots": [{"slot": t.name, "tray_id": t.tray_id, "holds": t.label} for t in self.trays],
        }


@dataclass
class AmsPlan:
    """Which AMS slot feeds each extruder, and what could not be decided."""

    mapping: list[int] | None
    matches: list[dict[str, Any]] = field(default_factory=list)
    #: Extruders (0-indexed) that no loaded tray can honestly stand in for.
    unmatched: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: On a printer whose slots each feed a tool of their own: what the person
    #: is asked about each filament no slot can be told for.
    asks: list[SlotAsk] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.mapping is not None

    @property
    def summary(self) -> str:
        """``white → slot A1, red → slot B1, black → slot A2``; unmatched named."""
        parts: list[str] = []
        for m in self.matches:
            if m.get("unused"):
                continue
            if m["slot"] is None:
                parts.append(f"{m['wanted']} → no spool loaded")
            else:
                parts.append(f"{m['wanted']} → slot {m.get('name') or m['slot'] + 1}")
        return ", ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mapping": list(self.mapping) if self.mapping is not None else None,
            "summary": self.summary,
            "matches": list(self.matches),
            "unmatched": list(self.unmatched),
            "warnings": list(self.warnings),
            **({"asks": [a.to_dict() for a in self.asks]} if self.asks else {}),
        }


def plan_ams_mapping(
    wanted: list[Filament],
    trays: list[Tray],
    *,
    tolerance: float = MATCH_DELTA_E,
) -> AmsPlan:
    """Map each wanted filament to a distinct loaded tray.

    On a printer whose slots each feed a tool of their own, a print in
    several filaments takes, for each, the one loaded slot plainly nearest
    its color; where there is none the plan carries what to ask."""
    plan = AmsPlan(mapping=None)
    if not wanted:
        return plan
    if len(wanted) >= 2 and any(t.own_tool for t in trays):
        return _plan_own_tools(wanted, [t for t in trays if t.own_tool], tolerance)
    if not trays:
        plan.unmatched = list(range(len(wanted)))
        plan.warnings.append("No AMS trays report loaded filament.")
        plan.matches = [
            {"extruder": i, "wanted": f.label, "slot": None, "name": None, "tray": None,
             "delta_e": None, "exact": False, "warning": "no spool loaded"}
            for i, f in enumerate(wanted)
        ]
        return plan

    # Every (extruder, tray) pairing scored; None = not an acceptable match
    def _score(f: Filament, t: Tray) -> tuple[float, float | None, str | None] | None:
        if not reaches(f, t):
            return None
        # An unstated material on the file's side is unjudgeable, as is an
        # unread one on the tray's; a known disagreement is never a match.
        same = True if f.material is None or t.material.upper() == UNREAD_MATERIAL else same_plastic(f.material, t.material)
        if same is False:
            return None
        if f.hex6 is None:
            return (tolerance, None, None) if same else None
        if t.hex6 is None:
            if not same or t.material.upper() == UNREAD_MATERIAL:
                return None
            return (
                2 * tolerance + 1.0,
                None,
                f"{t.where}'s color was not read; matched on material only",
            )
        de = _delta_e(f.hex6, t.hex6)
        if de > tolerance:
            return None
        if same is None:
            return (
                de + tolerance,
                de,
                f"{f.label} matched {t.label}: color agrees, material differs",
            )
        return (de, de, None)

    scored: list[tuple[float, int, int, float | None, str | None]] = []
    for i, f in enumerate(wanted):
        for t in trays:
            s = _score(f, t)
            if s is not None:
                scored.append((s[0], i, t.tray_id, s[1], s[2]))
    scored.sort(key=lambda x: (x[0], x[1], x[2]))

    chosen: dict[int, tuple[Tray, float | None, str | None]] = {}
    used_slots: set[int] = set()
    by_slot = {t.tray_id: t for t in trays}
    for _rank, i, slot, de, warning in scored:
        if i in chosen or slot in used_slots:
            continue
        chosen[i] = (by_slot[slot], de, warning)
        used_slots.add(slot)

    mapping: list[int] = []
    for i, f in enumerate(wanted):
        if i in chosen:
            tray, de, warning = chosen[i]
            plan.matches.append(
                {
                    "extruder": i,
                    "wanted": f.label,
                    "slot": tray.tray_id,
                    "name": tray.name,
                    "tray": tray.label,
                    "delta_e": round(de, 1) if de is not None else None,
                    "exact": de is not None and de < 1.0 and warning is None,
                    "warning": warning,
                }
            )
            if warning:
                plan.warnings.append(warning)
            mapping.append(tray.tray_id)
        else:
            nearest = None
            if f.hex6 is not None:
                cands = [(t, _delta_e(f.hex6, t.hex6)) for t in trays if t.hex6]
                if cands:
                    nearest = min(cands, key=lambda c: c[1])
            if f.material and not any(same_plastic(f.material, t.material) is not False for t in trays):
                why = f"no loaded spool is {f.material}"
            else:
                why = (
                    f"no loaded spool is close to {f.label}"
                    + (f" (nearest: {nearest[0].label}, ΔE {nearest[1]:.0f})" if nearest else "")
                )
            plan.matches.append(
                {"extruder": i, "wanted": f.label, "slot": None, "name": None, "tray": None,
                 "delta_e": None, "exact": False, "warning": why}
            )
            plan.unmatched.append(i)
            plan.warnings.append(why)

    if not plan.unmatched:
        plan.mapping = mapping
    return plan


def _plan_own_tools(wanted: list[Filament], trays: list[Tray], tolerance: float) -> AmsPlan:
    """The slot of each filament a print uses, where every slot feeds one
    tool: never one slot twice, never a guess between two."""
    plan = AmsPlan(mapping=None)
    usable = [t for t in trays if t.prints_from]
    picked: dict[int, tuple[Tray, float | None]] = {}
    asks: dict[int, SlotAsk] = {}
    for i, f in enumerate(wanted):
        if not f.used:
            continue
        found = _own_slot(i, f, usable, tolerance)
        if isinstance(found, SlotAsk):
            asks[i] = found
        else:
            picked[i] = found
    by_slot: dict[int, list[int]] = {}
    for i, (tray, _de) in picked.items():
        by_slot.setdefault(tray.tray_id, []).append(i)
    for sharers in by_slot.values():
        for i in sharers if len(sharers) >= 2 else ():
            asks[i] = SlotAsk(i, ASK_SAME_SLOT, (picked.pop(i)[0],))
    mapping: list[int] = []
    for i, f in enumerate(wanted):
        entry: dict[str, Any] = {
            "extruder": i, "wanted": f.label, "slot": None, "name": None, "tray": None,
            "delta_e": None, "exact": False, "warning": None,
        }
        if not f.used:
            entry["unused"] = True
            mapping.append(-1)
        elif i in picked:
            tray, de = picked[i]
            entry.update({
                "slot": tray.tray_id, "name": tray.name, "tray": tray.label,
                "delta_e": round(de, 1) if de is not None else None, "exact": de is not None and de < 1.0,
            })
            mapping.append(tray.tray_id)
        else:
            entry["warning"] = f"no loaded slot can be told for {f.label}"
            plan.unmatched.append(i)
            plan.warnings.append(entry["warning"])
        plan.matches.append(entry)
    plan.asks = [asks[i] for i in sorted(asks)]
    if not plan.unmatched:
        plan.mapping = mapping
    return plan


def _own_slot(i: int, f: Filament, trays: list[Tray], tolerance: float) -> tuple[Tray, float | None] | SlotAsk:
    """The one slot filament *i* plainly prints from, or what to ask."""
    fits = [t for t in trays if f.material is None or same_plastic(f.material, t.material) is True]
    if not fits:
        return SlotAsk(i, ASK_NO_PLASTIC)
    unlabeled = tuple(t for t in fits if t.unlabeled or t.hex6 is None)
    if f.hex6 is None:
        return (fits[0], None) if len(fits) == 1 else SlotAsk(i, ASK_NO_COLOR, tuple(fits), unlabeled)
    near = sorted(
        ((_delta_e(f.hex6, t.hex6), t) for t in fits if t.hex6 and not t.unlabeled), key=lambda d: (d[0], d[1].slot),
    )
    if not near:
        return SlotAsk(i, ASK_NONE_CLOSE, (), unlabeled)
    best, tray = near[0]
    others = [d for d, _t in near[1:]]
    if others and others[0] - best < max(EQUALLY_CLOSE_DELTA_E, best * EQUALLY_CLOSE_SHARE):
        if best <= tolerance:
            tied = tuple(t for d, t in near if d - best < max(EQUALLY_CLOSE_DELTA_E, best * EQUALLY_CLOSE_SHARE))
            return SlotAsk(i, ASK_EQUALLY_CLOSE, tied, unlabeled)
        return SlotAsk(i, ASK_NONE_CLOSE, (tray,), unlabeled)
    if best > tolerance:
        # Another shade of the same color, held by one slot only, still names that slot.
        word = _color_name(f.hex6)
        same = [t for _d, t in near if _color_name(t.hex6) == word]
        if unlabeled or same != [tray]:
            return SlotAsk(i, ASK_NONE_CLOSE, (tray,), unlabeled)
    return tray, best


@dataclass(frozen=True)
class Feed:
    """Which loaded tray each filament of a start prints from."""

    #: One per filament, in the file's order; ``None`` for one whose tray
    #: cannot be told.
    trays: list[Tray | None] = field(default_factory=list)
    #: The filaments no loaded tray holds.
    unheld: list[int] = field(default_factory=list)
    #: Whether a color is part of what *unheld* lacks.  A color a slicer
    #: wrote into a file of one filament is nobody's choice, so a loaded
    #: spool of the right plastic is never short of it.
    by_color: bool = False


def reaches(want: Filament, tray: Tray) -> bool:
    """Whether *tray* feeds the nozzle *want* prints from: no only where both are said and differ."""
    return want.nozzle is None or tray.feeds is None or want.nozzle == tray.feeds


def unsure_of(wanted: str | None, tray: Tray) -> bool:
    """Whether the printer names *tray*'s plastic and Kiln cannot tell if that
    is *wanted*.  A blank or unread plastic is not named, so not this."""
    return bool(wanted) and tray.material.upper() != UNREAD_MATERIAL and same_plastic(wanted, tray.material) is None


def may_feed(want: Filament | None, trays: Sequence[Tray]) -> list[Tray]:
    """The loaded spools a print in *want* may come from: those of its plastic
    and those whose plastic the printer does not state, else those Kiln cannot
    tell (:func:`unsure_of`).  Never one known to be another plastic."""
    if want is None or not want.material:
        return list(trays)
    may = [t for t in trays if same_plastic(want.material, t.material) is not False]
    return [t for t in may if not unsure_of(want.material, t)] or may


def tray_for(want: Filament | None, trays: Sequence[Tray]) -> tuple[Tray | None, bool]:
    """``(tray, matched)`` for a print in one filament, out of the spools it
    :func:`may_feed` from: the one of *want*'s color, else the first of its
    plastic, else the first.  ``(None, False)`` when every spool is known to
    be another plastic."""
    may = may_feed(want, trays)
    if want is not None and want.hex6:
        plan = plan_ams_mapping([want], may)
        if plan.ok and plan.mapping:
            for tray in may:
                if tray.tray_id == plan.mapping[0]:
                    return tray, True
    if want is not None and want.material:
        may.sort(key=lambda t: same_plastic(want.material, t.material) is not True)
    return (may[0] if may else None), False


def tray_to_name(want: Filament, trays: Sequence[Tray]) -> Tray | None:
    """The spool a question names before the print is sliced: :func:`tray_for`'s,
    or ``None`` when *want* names no plastic and the spool turns on which one
    the print is sliced for."""
    if want.material:
        return tray_for(want, trays)[0]
    each = [tray_for(Filament(hex6=want.hex6, material=t.material), trays) for t in trays]
    found = {t for t, matched in each if matched} or {t for t, _matched in each}
    return found.pop() if len(found) == 1 else None


def trays_that_feed(
    wanted: Sequence[Filament],
    trays: Sequence[Tray],
    *,
    mapping: Sequence[int] | None = None,
    material: str | None = None,
    held_to_color: bool = False,
) -> Feed:
    """The loaded tray each of *wanted* prints from.

    With *mapping* (tray ids in filament order), the tray it names; without,
    the tray the start itself would choose.  *held_to_color* says a color was
    chosen, not only stated by a slicer.  A tray that cannot be told is ``None``."""
    if not wanted:
        return Feed()
    unknown: list[Tray | None] = [None] * len(wanted)
    if not trays:
        return Feed(unknown)
    by_id = {t.tray_id: t for t in trays}
    no_such_plastic = [
        i for i, f in enumerate(wanted)
        if f.used and f.material and all(same_plastic(f.material, t.material) is False for t in trays)
    ]
    if mapping is not None:
        fed = [by_id.get(v) for v in mapping[: len(wanted)]] if len(mapping) >= len(wanted) else unknown
        return Feed(fed, no_such_plastic)
    if any(f.hex6 for f in wanted):
        plan = plan_ams_mapping(list(wanted), may_feed(wanted[0], trays) if len(wanted) == 1 else list(trays))
        if plan.ok or held_to_color or len(wanted) >= 2:
            fed = [by_id.get(m["slot"]) if m.get("slot") is not None else None for m in plan.matches]
            return Feed(fed, list(plan.unmatched), by_color=True)
    if len(wanted) >= 2:
        return Feed(unknown, no_such_plastic)
    if material:
        of_it = [t for t in trays if same_plastic(material, t.material)]
        if not of_it:
            return Feed(unknown, [0])
        return Feed([max(of_it, key=lambda t: -1 if t.remain is None else t.remain)])
    return Feed([tray_for(wanted[0], trays)[0]], no_such_plastic)


# ---------------------------------------------------------------------------
# What a print door says when no loaded spool fits
# ---------------------------------------------------------------------------


_COUNT_WORDS = ("none", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve")

#: Asks whether each loaded plastic suits the part: ``(job's plastic, loaded
#: plastics) -> {"verdicts": {plastic: {"suits", "why"}}, "missed": str}`` or ``None``.
Judge = Callable[[str, list[str]], Any]


#: The refusal of a print whose plastic no loaded spool is.
MATERIAL_NOT_LOADED_CODE = "AMS_MATERIAL_NOT_LOADED"


@dataclass
class SpoolMiss:
    """What a print door says, and offers, when no loaded spool fits."""

    code: str
    message: str
    options: list[dict[str, Any]] = field(default_factory=list)


def _count(n: int, *, capital: bool = False) -> str:
    word = _COUNT_WORDS[n] if 0 <= n < len(_COUNT_WORDS) else str(n)
    return word[:1].upper() + word[1:] if capital else word


def _listed(words: Sequence[str], conjunction: str = "and") -> str:
    kept = [w for w in words if w]
    if len(kept) <= 1:
        return "".join(kept)
    return f"{', '.join(kept[:-1])} {conjunction} {kept[-1]}"


def _a(words: str) -> str:
    return f"an {words}" if words[:1].upper() in "AEIOU" else f"a {words}"


def plastic_words(material: str | None) -> str:
    """A plastic as a sentence says it: ``PLA``, ``nylon``, ``PLA matte``."""
    from kiln.catalog_keys import material_label
    from kiln.printers.bambu_3mf import BAMBU_FILAMENT_TYPES

    text = str(material or "").strip()
    if not text or text.upper() == UNREAD_MATERIAL:
        return "filament"
    words = (material_label(text) or text.upper()).split()
    return " ".join(w if not w.isalpha() or w in BAMBU_FILAMENT_TYPES or len(w) <= 3 else w.lower() for w in words)


def _spool(color: str | None, material: str | None) -> str:
    plastic = plastic_words(material) if material else ""
    return " ".join(w for w in (color, plastic) if w) or "filament"


def _loaded_said(trays: Sequence[Tray]) -> str:
    """``white, black and red PLA, and gray ABS``."""
    groups: dict[str, list[str]] = {}
    for t in trays:
        names = groups.setdefault(plastic_words(t.material), [])
        name = _color_name(t.hex6) if t.hex6 else ""
        if name and name not in names:
            names.append(name)
    parts = [f"{_listed(names)} {plastic}".strip() for plastic, names in groups.items()]
    if len(parts) > 1 and any(" and " in p for p in parts):
        return f"{', '.join(parts[:-1])}, and {parts[-1]}"
    return _listed(parts)


def _close(hex6: str | None, tray: Tray) -> bool:
    return bool(hex6 and tray.hex6) and _delta_e(hex6, tray.hex6) <= MATCH_DELTA_E


def _nearest(hex6: str | None, trays: Sequence[Tray]) -> list[Tray]:
    read = [t for t in trays if t.hex6]
    return sorted(read, key=lambda t: _delta_e(hex6, t.hex6)) if hex6 else read


def _option(action: str, *, tray: Tray | None = None, material: str | None = None,
            color: str | None = None, hex6: str | None = None, **more: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"action": action, "slot": tray.name or str(tray.slot + 1) if tray else None}
    if tray is not None:
        out["tray_id"] = tray.tray_id
    out.update({"material": material, "color": color, "hex": f"#{hex6.upper()}" if hex6 else None, **more})
    return out


@dataclass
class _Check:
    """What the goal check said about the loaded plastics."""

    verdicts: dict[str, Any] = field(default_factory=dict)
    missed: str | None = None
    pro_adds: str | None = None

    def of(self, material: str) -> dict[str, Any]:
        verdict = self.verdicts.get(material)
        return verdict if isinstance(verdict, dict) else {}

    def unsafe(self, material: str) -> bool:
        return self.of(material).get("offer") is False and bool(self.of(material).get("why"))

    def fields(self, material: str) -> dict[str, Any]:
        """The option fields the check adds for *material*."""
        verdict = self.of(material)
        out: dict[str, Any] = {}
        if isinstance(verdict.get("suits"), bool):
            out["suits_goal"] = verdict["suits"]
        if verdict.get("why"):
            out["why"] = verdict["why"]
        if verdict.get("ask"):
            out["ask"] = verdict["ask"]
        if verdict and (verdict.get("why") or isinstance(verdict.get("suits"), bool)):
            out["offered"] = verdict.get("offer") is not False
        if self.missed:
            out["goal_check_missed"] = self.missed
        return out


def _judged(judge: Judge | None, wanted: str | None, stand_ins: list[str]) -> _Check:
    """The goal check's answer for *stand_ins*; empty when nothing was asked."""
    if judge is None or not wanted or not stand_ins:
        return _Check()
    try:
        answer = judge(wanted, stand_ins) or {}
    except Exception:  # noqa: BLE001 -- an unanswered check offers with the hedge
        return _Check()
    verdicts = answer.get("verdicts") if isinstance(answer.get("verdicts"), dict) else {}
    missed = answer.get("missed") if isinstance(answer.get("missed"), str) else None
    pro_adds = answer.get("pro_adds") if isinstance(answer.get("pro_adds"), str) else None
    return _Check(verdicts, missed, pro_adds)


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def _steer(sliced: bool, plastic: str, why: str) -> str:
    """The sentence for a loaded plastic that would be unsafe for the part."""
    return f"{'Re-slicing' if sliced else 'Slicing'} for {plastic} isn't a good idea here: {why}."


def _after_offer(check: _Check, offered: list[tuple[str, str]], verb: str) -> str:
    """What follows an offer: why a judged plastic is worse, a guess and its
    question, and the plan line once."""
    said: list[str] = []
    asked = False
    for plastic, material in offered:
        verdict = check.of(material)
        if verdict.get("suits") is False and verdict.get("why"):
            said.append(f"{_cap(verdict['why'])}, so {verb} it for {plastic} only if that's fine.")
        elif verdict.get("suits") is None and verdict.get("why"):
            said.append(f"{_cap(verdict['why'])}.")
            if verdict.get("ask") and not asked:
                said.append(verdict["ask"])
                asked = True
    if check.pro_adds and any(not check.of(m).get("why") and check.of(m).get("suits") is None for _p, m in offered):
        said.append(check.pro_adds)
    return "".join(f" {s}" for s in said)


def spool_miss(
    wanted: Sequence[Filament],
    trays: Sequence[Tray],
    *,
    plan: AmsPlan | None = None,
    names: Sequence[str | None] = (),
    color_counts: bool = True,
    sliced: bool = True,
    free_slots: Sequence[str] = (),
    noun: str = "part",
    judge: Judge | None = None,
    on_record: dict[int, str] | None = None,
    reslice: bool = True,
) -> SpoolMiss | None:
    """The sentence and choices for *wanted* when no loaded spool fits, or ``None`` when one does.

    *names* are the color words the person used; *sliced* whether the file is already sliced;
    *on_record* the person's recorded spool for a filament, by its index; *reslice* whether the
    door can take a re-slice for another plastic.
    """
    trays = list(trays)
    if not wanted or not trays:
        return None
    if len(wanted) >= 2:
        plan = plan or plan_ams_mapping(list(wanted), trays)
        return None if plan.ok else _parts_missing(list(wanted), trays, plan, list(names), free_slots, noun,
                                                   on_record or {})
    want = wanted[0]
    name = (names[0] if names else None) or (_color_name(want.hex6) if want.hex6 else None)
    hex6 = want.hex6 if color_counts else None
    plastic = [t for t in trays if want.material is None or same_plastic(want.material, t.material)]
    if plastic and (hex6 is None or any(_close(hex6, t) or not t.hex6 for t in plastic)):
        return None
    shade = [t for t in _nearest(hex6, trays) if _close(hex6, t) and t.material != UNREAD_MATERIAL]
    if plastic:
        return _color_not_loaded(want, name, plastic, shade, sliced, judge if reslice else None, reslice)
    if shade:
        return _color_in_other_plastic(want, name, shade, sliced, judge if reslice else None, reslice)
    return _plastic_not_loaded(want, name if hex6 else None, trays, sliced, judge if reslice else None, reslice)


def _color_not_loaded(want: Filament, name: str | None, plastic: list[Tray], other: list[Tray], sliced: bool,
                       judge: Judge | None, reslice: bool = True) -> SpoolMiss:
    near = _nearest(want.hex6, plastic)[0]
    shade = _color_name(near.hex6)
    said = "another shade of " + shade if shade == name else shade
    if want.material:
        kind = plastic_words(want.material)
        message = (f"This print wants {name} {kind}. You have {kind} loaded, but no {name}: "
                   f"the closest is {said} in {near.where}.")
    else:
        message = f"This print wants {name}. No {name} spool is loaded: the closest is {said} {plastic_words(near.material)} in {near.where}."
    options = [_option("print_from_slot", tray=near, material=near.material, color=shade, hex6=near.hex6)]
    alt = other[0] if other and want.material and reslice else None
    check = _judged(judge, want.material, [alt.material]) if alt is not None else _Check()
    if alt is not None:
        options.append(_option("reslice_for", tray=alt, material=alt.material, color=name, hex6=alt.hex6,
                               **check.fields(alt.material)))
    verb = "re-slice" if sliced else "slice"
    choices = [f"Print it in {'that shade' if shade == name else shade}"]
    offered = alt is not None and not check.unsafe(alt.material)
    if offered:
        choices.append(f"{verb} it for the {name} {plastic_words(alt.material)} in {alt.where}")
    message += f" {', '.join(choices)}, or load {name} first?"
    if offered:
        message += _after_offer(check, [(plastic_words(alt.material), alt.material)], verb)
    options.append(_option("load_spool", material=want.material, color=name, hex6=want.hex6))
    return SpoolMiss("COLOR_NOT_LOADED", message, options)


def _color_in_other_plastic(want: Filament, name: str | None, shade: list[Tray], sliced: bool,
                             judge: Judge | None, reslice: bool = True) -> SpoolMiss:
    picks: dict[str, Tray] = {}
    for t in shade:
        picks.setdefault(plastic_words(t.material), t)
    check = _judged(judge, want.material, [t.material for t in picks.values()])
    kind = plastic_words(want.material)
    spools = _listed([f"{name} {p} in {t.where}" for p, t in picks.items()])
    first = (f"This print is set up for {name} {kind}, but the only {name} spool loaded is {spools}."
             if len(picks) == 1 else f"This print is set up for {name} {kind}, but the {name} spools loaded are {spools}.")
    who = f"{next(iter(picks))} can't" if len(picks) == 1 else ("Neither can" if len(picks) == 2 else "None of them can")
    basis = "the file is sliced for" if sliced else "this print is set up for"
    first += f" {who} just stand in, because {basis} {kind}'s temperatures."
    unsafe = [(p, t) for p, t in picks.items() if check.unsafe(t.material)]
    offered = [(p, t) for p, t in picks.items() if reslice and (p, t) not in unsafe]
    message = first + "".join(f" {_steer(sliced, p, check.of(t.material)['why'])}" for p, t in unsafe)
    lead = "re-slice it" if sliced else "slice it"
    instead = "" if sliced else " instead"
    if offered:
        asks = _listed([f"for {p} and print from {t.name or t.where}" for p, t in offered], "or")
        if all(check.of(t.material).get("suits") is False and check.of(t.material).get("why") for _p, t in offered):
            whys = "".join(f" {_cap(check.of(t.material)['why'])}." for _p, t in offered)
            message += f"{whys} Load {name} {kind}, or I can {lead} {asks}{instead} if that's fine."
        else:
            message += (f" Want me to {lead} {asks}{instead}? Or load {name} {kind} and I'll start it as is."
                        + _after_offer(check, [(p, t.material) for p, t in offered], lead.split()[0]))
    else:
        message += f" Load {name} {kind} and I'll start it as is."
    reslices = [_option("reslice_for", tray=t, material=t.material, color=name, hex6=t.hex6, **check.fields(t.material))
                for t in picks.values()] if reslice else []
    load = _option("load_spool", material=want.material, color=name, hex6=want.hex6)
    options = [*reslices, load] if offered else [load, *reslices]
    return SpoolMiss(MATERIAL_NOT_LOADED_CODE, message, options)


def _plastic_not_loaded(want: Filament, name: str | None, trays: list[Tray], sliced: bool,
                        judge: Judge | None, reslice: bool = True) -> SpoolMiss:
    kind = plastic_words(want.material)
    needs = f"{name} {kind}" if name else kind
    first = f"This print needs {needs}, and none of your spools are {kind} (you have {_loaded_said(trays)})."
    stand_ins: dict[str, Tray] = {}
    for t in sorted(trays, key=lambda t: -1 if t.remain is None else -t.remain):
        if t.material != UNREAD_MATERIAL:
            stand_ins.setdefault(plastic_words(t.material), t)
    if not reslice:
        stand_ins = {}
    check = _judged(judge, want.material, [t.material for t in stand_ins.values()])
    unsafe = [p for p, t in stand_ins.items() if check.unsafe(t.material)]
    offered = [(p, t.material) for p, t in stand_ins.items() if p not in unsafe]
    verb = "re-slice" if sliced else "slice"
    instead = "" if sliced else " instead"
    message = first + "".join(f" {_steer(sliced, p, check.of(stand_ins[p].material)['why'])}" for p in unsafe)
    load = f"Load {_a(needs)} spool and I'll start it."
    verdicts = [check.of(m) for _p, m in offered]
    if not offered:
        message += f" {load}"
    elif all(v.get("suits") is False and v.get("why") for v in verdicts):
        whys = "".join(f" {_cap(v['why'])}." for v in verdicts)
        message += f"{whys} Load {_a(needs)} spool, or I can {verb} it for {_listed([p for p, _m in offered], 'or')}{instead} if that's fine."
    else:
        message += f" {load} Or I can {verb} it for {_listed([p for p, _m in offered], 'or')}{instead}"
        unknown = [p for (p, _m), v in zip(offered, verdicts, strict=True) if v.get("suits") is None and not v.get("why")]
        if unknown:
            hedge = f"if {offered[0][0]} suits" if len(offered) == 1 else "if one of them suits"
            message += f", {hedge} what this part is for."
        else:
            message += "."
        message += _after_offer(check, offered, verb)
    options = [_option("load_spool", material=want.material, color=name, hex6=want.hex6 if name else None)]
    for t in stand_ins.values():
        options.append(_option("reslice_for", tray=t, material=t.material, color=_color_name(t.hex6) if t.hex6 else None,
                               hex6=t.hex6, **check.fields(t.material)))
    return SpoolMiss(MATERIAL_NOT_LOADED_CODE, message, options)


def first_spool_said(file_material: str | None, tray: Tray | None, *, first: bool = True) -> str | None:
    """What a door says when a file that names only its own plastic prints from *tray* (:func:`tray_for`).
    *first* is whether it is the first spool loaded, of any plastic."""
    if not file_material or str(file_material).upper() == UNREAD_MATERIAL:
        return None
    if tray is None:
        return f"This file was made for {plastic_words(file_material)}, and no loaded slot holds it."
    slot = tray.name or str(tray.slot + 1)
    if same_plastic(file_material, tray.material) is True:
        spool = _spool(_color_name(tray.hex6) if tray.hex6 else None, tray.material)
        which = "the first spool loaded" if first else f"the first {plastic_words(tray.material)} spool loaded"
        return f"Printing from slot {slot}, {spool}: {which}."
    spool = f"slot {slot}, {_color_name(tray.hex6)}" if tray.hex6 else f"slot {slot}"
    if tray.material.upper() == UNREAD_MATERIAL:
        return f"Printing from {spool}: the printer does not say what plastic it holds."
    return f"Printing from {spool}. {plastic_note(file_material, tray)}"


def _reported_type(tray: Tray) -> str:
    """The plastic the printer names for *tray*, as an approval may show it;
    ``""`` for words that are no filament type, which are never shown."""
    from kiln.print_consent import facts_material

    return facts_material(tray.material)


def _type_of(material: str | None) -> str:
    """A file's plastic as an approval may name it: its filament type, or the
    one a spool of it is reported as (``PLA SILK`` is PLA).  ``""`` for words
    that are neither, which are never shown."""
    from kiln.print_consent import facts_material

    raw = str(material or "").strip()
    known = facts_material(raw) or facts_material(_reported_as(raw) or "")
    return plastic_words(known) if known else ""


def plastic_note(wanted: str | None, tray: Tray) -> str:
    """One sentence when *tray* is not known to be the plastic a file is made
    for; ``""`` when it is, or either is not stated."""
    if not wanted or tray.material.upper() == UNREAD_MATERIAL:
        return ""
    same = same_plastic(wanted, tray.material)
    if same:
        return ""
    called, kind = _reported_type(tray), _type_of(wanted)
    if not kind:
        return ("Kiln can't tell what plastic the file is made for, "
                + (f"and the printer calls that spool {called}." if called else "or what plastic that spool is."))
    made = f"The file is made for {kind}"
    if same is None:
        return (f"{made}, and Kiln can't tell whether that spool is {kind}"
                + (f": the printer calls it {called}." if called else "."))
    return f"{made}, and that spool is another plastic" + (f", {called}." if called else ".")


def no_plastic_said(want: Filament, trays: Sequence[Tray]) -> str:
    """Why a start nobody is asked about waits: no loaded spool is known to be
    *want*'s plastic.  ``""`` when one is, or may be."""
    tray, _matched = tray_for(want, trays)
    if tray is None:
        miss = spool_miss([want], trays, color_counts=False, reslice=False) if trays else None
        return miss.message if miss is not None else ""
    if not unsure_of(want.material, tray):
        return ""
    unsure = [f"{_reported_type(t) or 'an unfamiliar plastic'} in {t.where}" for t in trays if unsure_of(want.material, t)]
    kind = plastic_words(want.material)
    return (f"This print needs {kind}, and Kiln can't tell whether a loaded spool is {kind}: the printer says "
            f"{_listed(unsure)}. Load {_a(kind)} spool, or start the print yourself and say yes to that spool.")


def _parts_missing(wanted: list[Filament], trays: list[Tray], plan: AmsPlan, names: list[str | None],
                   free_slots: Sequence[str], noun: str, on_record: dict[int, str]) -> SpoolMiss:
    missing = [i for i in plan.unmatched if i < len(wanted)]
    used = {m["slot"] for m in plan.matches if m.get("slot") is not None}
    have, total = len(wanted) - len(missing), len(wanted)
    is_are = "is" if have == 1 else "are"
    message = f"{_count(have, capital=True)} of the {_count(total)} colors {is_are} loaded."

    def color_of(i: int) -> str | None:
        return (names[i] if i < len(names) else None) or (_color_name(wanted[i].hex6) if wanted[i].hex6 else None)

    subs: dict[int, list[Tray]] = {}
    for i in missing:
        fits = [t for t in trays if t.tray_id not in used and reaches(wanted[i], t)
                and (wanted[i].material is None or same_plastic(wanted[i].material, t.material))]
        subs[i] = _nearest(wanted[i].hex6, fits)[:4]
    spare = [t for t in trays if t.tray_id not in used]
    where = ("into any empty slot" if len(free_slots) > 1 else f"into empty slot {free_slots[0]}" if free_slots
             else "in place of a spool this print doesn't use" if spare else "into the AMS")
    parts = [color_of(i) or plastic_words(wanted[i].material) for i in missing]
    needs = [_spool(color_of(i), wanted[i].material) for i in missing]
    if len(missing) == 1:
        message += f" The {parts[0]} {noun} needs {needs[0]}, and there's none loaded."
        mine = on_record.get(missing[0])
        load = f"Load your {mine} {where}" if mine else f"Load {color_of(missing[0]) or needs[0]} {where}"
        pick = f"pick a loaded color for that {noun}"
    else:
        none = "neither is" if len(missing) == 2 else "none of them is"
        nouns = noun[:-1] + "ies" if noun.endswith("y") else noun + "s"
        message += f" The {_listed(parts)} {nouns} need {_listed(needs)}, and {none} loaded."
        load = "Load them " + ("into empty slots" if free_slots else where.replace(" a spool", " spools"))
        pick = f"pick loaded colors for those {nouns}"
    message += f" {load}, or {pick}." if any(subs.values()) else f" {load} and I'll start it."

    mapping = [m.get("slot") for m in plan.matches]
    options: list[dict[str, Any]] = []
    for i in missing:
        options.append(_option("load_spool", part=i, material=wanted[i].material, color=color_of(i),
                               hex6=wanted[i].hex6, empty_slots=list(free_slots),
                               **({"on_record": on_record[i]} if i in on_record else {})))
        for t in subs[i]:
            whole = [t.tray_id if k == i else s for k, s in enumerate(mapping)] if len(missing) == 1 else None
            options.append(_option("print_from_slot", tray=t, part=i, material=t.material,
                                   color=_color_name(t.hex6), hex6=t.hex6,
                                   **({"mapping": whole} if whole else {})))
    return SpoolMiss("AMS_COLOR_MISMATCH", message, options)


# ---------------------------------------------------------------------------
# What a coloring tool says at the moment of intent
# ---------------------------------------------------------------------------


@dataclass
class SpoolAdvisory:
    """Whether colors a tool just applied are loaded on a printer."""

    verdict: str
    message: str
    printer: str | None = None
    missing: list[dict[str, Any]] = field(default_factory=list)
    matched: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "message": self.message,
            "printer": self.printer,
            "missing": list(self.missing),
            "matched": list(self.matched),
        }


def advise_colors(
    colors: Sequence[str | None],
    trays: Sequence[Tray],
    *,
    printer: str | None = None,
    tolerance: float = MATCH_DELTA_E,
) -> SpoolAdvisory | None:
    """Judge *colors* against loaded *trays*; ``None`` when there is nothing to judge."""
    wanted: list[str] = []
    for raw in colors:
        hex6 = normalize_hex(raw)
        if hex6 and hex6 not in wanted:
            wanted.append(hex6)
    if not wanted:
        return None

    where = f" on {printer}" if printer else ""
    if not trays:
        return SpoolAdvisory(
            "empty",
            f"No loaded filament is reported{where}, so these colors could not be checked.",
            printer,
        )
    if not any(t.hex6 for t in trays):
        return SpoolAdvisory(
            "unknown",
            f"Filament is loaded{where} but the printer did not report its "
            "colors, so these colors could not be checked.",
            printer,
        )

    plan = plan_ams_mapping(
        [Filament(hex6=h) for h in wanted], list(trays), tolerance=tolerance,
    )
    matched: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    by_slot = {t.tray_id: t for t in trays}
    for hex6, match in zip(wanted, plan.matches, strict=True):
        entry = {
            "color": f"#{hex6}",
            "name": _color_name(hex6),
            "nearest": match["tray"],
            "nearest_color": None,
            "slot": match["slot"],
            "slot_name": match["name"],
            "delta_e": match["delta_e"],
        }
        if match["slot"] is None:
            cands = [(t, _delta_e(hex6, t.hex6)) for t in trays if t.hex6]
            nearest = min(cands, key=lambda c: c[1]) if cands else None
            entry["nearest"] = nearest[0].label if nearest else None
            entry["nearest_color"] = f"#{nearest[0].hex6}" if nearest else None
            entry["delta_e"] = round(nearest[1], 1) if nearest else None
            missing.append(entry)
        else:
            tray = by_slot[match["slot"]]
            entry["nearest_color"] = f"#{tray.hex6}" if tray.hex6 else None
            entry["where"] = tray.where
            matched.append(entry)

    if not missing:
        names = ", ".join(m["name"] for m in matched)
        return SpoolAdvisory(
            "true", f"Every color is loaded{where}: {names}.", printer, missing, matched,
        )
    parts = []
    for m in missing:
        nearest = (
            f" — nearest is {m['nearest']} (ΔE {m['delta_e']:.0f})"
            if m["nearest"] else ""
        )
        parts.append(f"no {m['name']} ({m['color']}) loaded{where}{nearest}")
    message = "; ".join(parts)
    return SpoolAdvisory(
        "mismatch", message[0].upper() + message[1:] + ".", printer, missing, matched,
    )


# Old names, still importable.  spelling-ok: old names
_colour_name = _color_name  # spelling-ok: old name
advise_colours = advise_colors  # spelling-ok: old name


# Old names, still importable.  spelling-ok: old names
_colour_name = _color_name  # spelling-ok: old name
advise_colours = advise_colors  # spelling-ok: old name
