"""Printer intelligence database — firmware quirks, material compatibility,
calibration guidance, speed intelligence, and known failure modes.

Ships a curated JSON database of operational knowledge for popular 3D
printers.  Agents query this to make informed decisions without
trial-and-error.

Usage::

    from kiln.printer_intelligence import get_printer_intel, list_intel_profiles

    intel = get_printer_intel("ender3")
    print(intel.materials["PLA"])       # MaterialProfile(hotend=..., bed=..., fan=...)
    print(intel.quirks)                 # ["PTFE tube degrades above 240C...", ...]
    print(intel.failure_modes[0])       # {"symptom": ..., "cause": ..., "fix": ...}
    print(intel.load_sequence)          # [LoadStep(step=1, zone="feed", ...), ...]

Load-failure diagnosis::

    from kiln.printer_intelligence import extract_load_step, read_load_step

    step = extract_load_step("load fails at step 5")
    read_load_step("bambu_a1", step)["ruled_out"]
    # "Step 5 ... is upstream of the melt zone ... a nozzle clog cannot be
    #  the cause of a failure here."

Speed intelligence::

    from kiln.printer_intelligence import get_slicer_speed_overrides

    overrides = get_slicer_speed_overrides("bambu_a1")
    # Returns PrusaSlicer INI keys for the Bambu A1's ecosystem envelope.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kiln.motion_facts import MotionFacts, firmware_label, load_motion_facts

logger = logging.getLogger(__name__)

_DATA_FILE = Path(__file__).resolve().parent / "data" / "printer_intelligence.json"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MaterialProfile:
    """Recommended settings for a specific material on a specific printer."""

    hotend: int
    bed: int
    fan: int
    notes: str = ""


#: The materials the generic row (``"default"``: a printer Kiln does not
#: recognize, or whose own record is not in hand) has settings for.  Names
#: only: the settings are each material's record's
#: (:func:`kiln._pro_material_properties_bridge.listed_temperatures`).
GENERIC_ROW_MATERIALS: tuple[str, ...] = ("PLA", "PETG", "TPU")


@dataclass(frozen=True)
class FailureMode:
    """Known failure pattern and resolution.

    ``codes`` and ``load_steps`` match a mode by the fault code or load-step
    number the printer reports; a mode lists only the load steps it can
    explain.
    """

    symptom: str
    cause: str
    fix: str
    codes: tuple[str, ...] = ()
    load_steps: tuple[int, ...] = ()


@dataclass(frozen=True)
class LoadStep:
    """One step of a printer's filament-load sequence.

    ``zone`` is the diagnostic payload: ``"feed"`` is everything upstream of
    the melt zone (the path from spool to extruder gears) and ``"melt"`` is
    the hot end itself.  A load that fails in a ``feed`` step cannot be a
    nozzle clog — the filament never reached the nozzle — which is the single
    fact that turns "it will not load" from a shotgun into a diagnosis.
    """

    step: int
    name: str
    zone: str
    note: str = ""


@dataclass(frozen=True)
class PrinterIntel:
    """Operational intelligence for a specific printer model.

    Attributes:
        id: Short identifier matching safety_profiles.json.
        display_name: Human-readable name.
        firmware: Firmware type (``"marlin"``, ``"klipper"``, ``"bambu"``).
        extruder_type: ``"direct_drive"`` or ``"bowden"``.
        hotend_type: ``"all_metal"`` or ``"ptfe_lined"``.
        has_enclosure: Whether the printer has a stock enclosure.
        has_abl: Whether automatic bed leveling is available.
        has_chamber_sensor: Whether the machine has a chamber temperature
            sensor its firmware reports.  ``None`` where no primary source
            has settled it -- unknown is never "no": an enclosure is not a
            sensor (the P1S has one and not the other), and an open frame
            is not proof either way for a machine someone has instrumented.
        capabilities: Extended model facts such as camera and multicolor support.
        materials: Material compatibility map (name → settings).
        quirks: List of printer-specific gotchas and tips.
        calibration: Calibration guidance keyed by procedure name.
        failure_modes: Known failure patterns with fixes.
        load_sequence: The printer's filament-load steps, in order, each
            marked ``feed`` or ``melt``.  Empty for a printer whose sequence
            has not been established.
    """

    id: str
    display_name: str
    firmware: str
    extruder_type: str
    hotend_type: str
    has_enclosure: bool
    has_abl: bool
    capabilities: dict[str, Any]
    materials: dict[str, MaterialProfile]
    quirks: list[str]
    calibration: dict[str, str]
    failure_modes: list[FailureMode]
    load_sequence: list[LoadStep] = field(default_factory=list)
    has_chamber_sensor: bool | None = None
    #: Where this machine's own start sequence parks to flush and where it
    #: wipes -- the record the filament and homing doors drive.  Served by
    #: kiln-pro's overlay only; the public file carries no such block, so
    #: without the overlay every model reads ``None`` and the doors refuse by
    #: name rather than move the head to a guessed coordinate.
    purge_station: dict[str, Any] | None = None
    motion: MotionFacts | None = None


# ---------------------------------------------------------------------------
# Caches — process-wide DATA, per-caller ENTITLEMENT
# ---------------------------------------------------------------------------
#
# Two questions live here and they have different lifetimes.  WHAT DATA EXISTS
# is the same for every caller — one JSON file, one merge — so it is decoded
# once per process.  WHETHER A CALLER MAY READ the curated half is a question
# about the caller, so it is asked on every read.
#
# Caching the two together behind a single "loaded" flag froze the second
# answer at whatever the first read of the process happened to be.  That is
# invisible where one operator is the only caller, and wrong wherever one
# process serves many: every later reader inherited the first reader's
# entitlement, in whichever direction it happened to fall.

#: Profiles built from the full rows alone — the floor every caller gets.
_public_cache: dict[str, PrinterIntel] = {}
_public_loaded: bool = False
_public_built_at: int = -1

#: The parsed public JSON, kept so the merge below never re-reads the file.
#: It is a ROSTER: each row carries ``display_name`` and the
#: ``motion`` block, and the generic ``default`` row carries everything.  A
#: printer's spec sheet, limits and material recipes are kiln-pro's, one
#: record per printer, fetched through :mod:`kiln._pro_catalog_bridge` the
#: first time a door asks and merged into the roster row here.
_public_raw: dict[str, Any] | None = None

#: Catalog rows this process has resolved: ``{id: the roster row merged
#: with the record's intel block}``.  Grows per printer; never the roster.
_catalog_rows: dict[str, dict[str, Any]] = {}
#: The whole record behind each row above, by catalog id: the four blocks
#: the bridge parsed.  This module reads ``intel``; :mod:`kiln.slicer_profiles`
#: and :mod:`kiln.design_intelligence` read their blocks through
#: :func:`catalog_block`, so the record is fetched ONCE per printer and
#: resolved ONCE (:func:`_row_for`), never three times by three loaders.
_catalog_records: dict[str, dict[str, Any]] = {}
#: Bumped when a row lands, so every decoded view rebuilds on its next read
#: instead of answering from before the row existed.
_rows_version: int = 0
#: ``(rows_version, the full rows)`` -- the rows a profile can be built
#: from: the generic row, a fixture's full rows, and every fetched record.
_full_rows_cache: tuple[int, dict[str, dict[str, Any]]] | None = None

#: ``(the overlay payload that was merged, the profiles merged from it)``.
#: Holding the payload object instead of a boolean keeps the merge reusable
#: exactly as long as it is still the same data, and re-merges by itself if
#: kiln-pro ever serves this kind per-caller — a field-level tier projection
#: hands back a different object, which this comparison notices.
_merged_cache: tuple[dict[str, Any], int, dict[str, PrinterIntel]] | None = None


def _deep_merge_dicts(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``overlay`` into ``base``, returning a new dict.

    Overlay values win on conflict; lists are replaced wholesale (matches
    the helper in kiln.design_intelligence so the printer_intelligence
    overlay merges the same way the other kiln-pro overlays do).
    """
    result = dict(base)
    for key, value in overlay.items():
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(value, dict)
        ):
            result[key] = _deep_merge_dicts(result[key], value)
        else:
            result[key] = value
    return result


def _read_public_json() -> dict[str, Any]:
    """The public ``printer_intelligence.json``, parsed once per process."""
    global _public_raw
    if _public_raw is None:
        try:
            _public_raw = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            logger.error("Failed to load printer intelligence: %s", exc)
            _public_raw = {}
    return _public_raw


def _is_full_row(row: Any) -> bool:
    """A row a profile may be built from: one that states its ceiling.  A
    roster row never is -- built, it would claim an all-metal hotend and a
    Marlin board for a machine nobody has described."""
    return isinstance(row, dict) and "max_hotend_temp" in row


def _full_rows() -> dict[str, dict[str, Any]]:
    """Every row a profile can be built from, keyed by id, in the public
    file's order with fetched records after it."""
    global _full_rows_cache
    cached = _full_rows_cache
    if cached is not None and cached[0] == _rows_version:
        return cached[1]
    rows = {k: v for k, v in _read_public_json().items() if not k.startswith("_") and _is_full_row(v)}
    for key, row in _catalog_rows.items():
        rows.setdefault(key, row)
    _full_rows_cache = (_rows_version, rows)
    return rows


def _normalize(printer_id: str) -> str:
    return printer_id.lower().replace("-", "_").strip()


def _candidates(printer_id: str) -> list[str]:
    normalized = _normalize(printer_id)
    candidates = [normalized]
    if normalized.startswith("creality_"):
        candidates.append(normalized.removeprefix("creality_"))
    return candidates


def _fetch_row(spelling: str) -> tuple[str, dict[str, Any]] | None:
    """The catalog's row for *spelling*, merged into this process, or ``None``."""
    global _rows_version
    if not spelling or spelling == "default":
        return None
    try:
        from kiln._pro_catalog_bridge import printer_record

        record = printer_record(spelling)
    except Exception:  # noqa: BLE001 -- the bridge never raises; a lookup never fails for it
        logger.debug("printer record not fetched", exc_info=True)
        return None
    if record is None:
        return None
    key = str(record["printer_id"])
    held = _catalog_rows.get(key)
    if held is not None:
        return key, held
    public = _read_public_json().get(key)
    row = dict(public) if isinstance(public, dict) else {}
    row.update(record.get("intel") or {})
    row.setdefault("display_name", record.get("display_name") or key)
    _catalog_rows[key] = row
    _catalog_records[key] = record
    _rows_version += 1
    return key, row


def catalog_block(
    printer_id: str, block: str, *, exact: bool = False,
) -> tuple[str, dict[str, Any]] | None:
    """``(id, the record's *block*)`` for *printer_id*, or ``None``.

    The one door the other loaders read their block of a record through
    (``design`` for :mod:`kiln.design_intelligence`, ``slicer`` for
    :mod:`kiln.slicer_profiles`): resolved by :func:`_row_for` -- exact among
    the rows held, else the catalog's answer (fetched, and held with its
    whole record), else the prefix rule -- so a spelling cannot get one
    printer's spec sheet and another's slicer profile.  ``exact`` demands the
    resolved id BE the spelling, for a fact that belongs to one model.

    ``None`` when nothing resolved, or when what resolved is a bundled row
    with no record behind it (the generic row, a fixture's full row): the
    caller then reads its own bundled copy.  Never raises.
    """
    normalized = _normalize(printer_id or "")
    if not normalized or normalized == "default":
        return None
    resolved = _row_for(normalized)
    if resolved is None or (exact and resolved[0] != normalized):
        return None
    record = _catalog_records.get(resolved[0])
    found = record.get(block) if isinstance(record, dict) else None
    if not isinstance(found, dict):
        return None
    return resolved[0], dict(found)


def held_catalog_blocks(block: str) -> dict[str, dict[str, Any]]:
    """Every record this process has fetched so far, as ``{id: block}``.
    Never fetches: a listing on an install whose records are served must
    not ask the servers for every printer on the roster."""
    return {
        key: dict(record[block])
        for key, record in _catalog_records.items()
        if isinstance(record.get(block), dict)
    }


def catalog_here() -> bool:
    """True when kiln-pro's catalog is on this computer: every record is a
    dict read away, so a listing may resolve the whole roster."""
    try:
        from kiln._pro_catalog_bridge import available

        return available()
    except Exception:  # noqa: BLE001
        return False


def _row_for(printer_id: str) -> tuple[str, dict[str, Any]] | None:
    """``(id, row)`` for *printer_id*: exact among the rows held, else the
    catalog's answer (fetched and held), else the prefix rule over the
    rows held -- the order every public door has always resolved in, with
    the catalog in the middle so one resolver answers family and prefix
    for the spec sheet and the ceilings alike."""
    if not printer_id:
        return None
    candidates = _candidates(printer_id)
    rows = _full_rows()
    for candidate in candidates:
        row = rows.get(candidate)
        if row is not None:
            return candidate, row
    roster = _read_public_json()
    listed = next((c for c in candidates if c in roster and not c.startswith("_")), None)
    fetched = _fetch_row(listed or candidates[0])
    if fetched is not None:
        return fetched
    try:
        from kiln._pro_catalog_bridge import available
    except Exception:  # noqa: BLE001
        available = lambda: False  # noqa: E731
    if available():
        # kiln-pro here is the resolver; its "no row" is final (see
        # safety_profiles._curated_match for why a prefix hit over held
        # rows would be wrong on a shared server).
        return None
    for key, row in rows.items():
        if key == "default":
            continue
        for candidate in candidates:
            if candidate.startswith(key) or key.startswith(candidate):
                return key, row
    return None


# ---------------------------------------------------------------------------
# Structured diagnostic signals
# ---------------------------------------------------------------------------
#
# Fault codes and wizard step numbers in a symptom are matched exactly; the
# remaining prose is matched by words.


def _normalize_code(raw: object) -> str:
    """A fault code reduced to its bare uppercase hex digits, or ``""``.

    ``1200-8007``, ``1200_8007``, ``12008007`` and ``"1200-8007 031520"``
    all reduce to the same digits.  Fewer than 8 hex digits is not a code.
    """
    if not isinstance(raw, str):
        return ""
    head = raw.split()[0] if raw.split() else ""
    hex_only = "".join(c for c in head.upper() if c in "0123456789ABCDEF")
    if len(hex_only) < 8:
        return ""
    # Fault codes are compared in the adapter's canonical form, so a code
    # matches whichever AMS unit and slot it was reported from.
    try:
        from kiln.printers.bambu import normalize_bambu_hms

        canonical = normalize_bambu_hms(hex_only)[0].replace("_", "")
    except Exception:  # noqa: BLE001 — matching must survive without the adapter
        return hex_only
    return canonical[: len(hex_only)] if canonical else hex_only


def _normalize_codes(raw: object) -> tuple[str, ...]:
    """The codes a failure mode claims, normalized and de-duplicated."""
    if not isinstance(raw, (list, tuple)):
        return ()
    seen: list[str] = []
    for item in raw:
        code = _normalize_code(item)
        if code and code not in seen:
            seen.append(code)
    return tuple(seen)


def _normalize_steps(raw: object) -> tuple[int, ...]:
    """The load-sequence steps a failure mode claims, as sorted ints."""
    if not isinstance(raw, (list, tuple)):
        return ()
    steps: set[int] = set()
    for item in raw:
        try:
            steps.add(int(item))
        except (TypeError, ValueError):
            continue
    return tuple(sorted(steps))


#: How a user writes a wizard step in free text: only a word that MEANS a
#: step, immediately followed by its number.
_STEP_PHRASES: tuple[str, ...] = ("step", "stage", "phase")


def extract_load_step(symptom: str) -> int | None:
    """The load-wizard step number named in *symptom*, or ``None``.

    Accepts ``"step 5"``, ``"step5"``, ``"Step #5"``, ``"stage 5"``.  Returns
    ``None`` when no step word is present, when the number is absent, or when
    two different step numbers are named — an ambiguous reading is not a
    signal, and guessing which one the user meant is how a narrowing turns
    into a misdirection.
    """
    lowered = str(symptom).lower()
    found: set[int] = set()
    for phrase in _STEP_PHRASES:
        start = 0
        while True:
            at = lowered.find(phrase, start)
            if at < 0:
                break
            start = at + len(phrase)
            tail = lowered[start : start + 6].lstrip(" \t:#-")
            digits = ""
            for char in tail:
                if char.isdigit():
                    digits += char
                else:
                    break
            if digits:
                found.add(int(digits))
    if len(found) == 1:
        return found.pop()
    return None


def _is_code_shaped(token: str) -> bool:
    """Whether *token* is written the way Bambu writes a fault code.

    Hex digits throughout, and then either a separator (``1200-8007``,
    ``1200_8007``) or exactly the 8 or 16 digits a bare code has
    (``12008007``).

    A bare run of any other length (a decimal error number such as
    ``302022663``) is refused; callers holding a raw decimal error field
    pass it through ``printers.base.format_error_code`` first.
    """
    if not token or not all(c in "0123456789abcdefABCDEF-_" for c in token):
        return False
    if "-" in token or "_" in token:
        return True
    return len(token) in (8, 16)


def extract_codes(symptom: str) -> tuple[str, ...]:
    """Every Bambu-shaped fault code named in *symptom*, normalized.

    Splits on non-code characters so a code embedded in a sentence is found,
    and keeps only tokens written the way a fault code is written — so
    ``"1200-8007"`` is a code, ``"PLA-CF"`` is not, and a raw decimal
    ``print_error`` is not either (see :func:`_is_code_shaped`).
    """
    codes: list[str] = []
    token = ""
    for char in str(symptom) + " ":
        if char.isalnum() or char in "-_":
            token += char
        else:
            if _is_code_shaped(token):
                code = _normalize_code(token)
                if code and code not in codes:
                    codes.append(code)
            token = ""
    return tuple(codes)


def _build_profiles(raw: dict[str, Any]) -> dict[str, PrinterIntel]:
    """Decode a raw profile map — public, or public merged with the overlay."""
    profiles: dict[str, PrinterIntel] = {}
    for key, data in raw.items():
        if key == "_meta":
            continue
        try:
            materials = {}
            for mat_name, mat_data in data.get("materials", {}).items():
                try:
                    materials[mat_name] = MaterialProfile(
                        hotend=int(mat_data["hotend"]),
                        bed=int(mat_data["bed"]),
                        fan=int(mat_data["fan"]),
                        notes=mat_data.get("notes", ""),
                    )
                except (KeyError, TypeError, ValueError) as mat_exc:
                    # An overlay can enrich a material this profile carries
                    # no temp triple for (the merge runs before parsing) —
                    # drop that one entry, never the whole profile.
                    logger.debug(
                        "Skipping intel material '%s.%s' without a full "
                        "temp profile: %s",
                        key,
                        mat_name,
                        mat_exc,
                    )

            failure_modes = []
            for fm in data.get("failure_modes", []):
                failure_modes.append(
                    FailureMode(
                        symptom=fm["symptom"],
                        cause=fm["cause"],
                        fix=fm["fix"],
                        codes=_normalize_codes(fm.get("codes")),
                        load_steps=_normalize_steps(fm.get("load_steps")),
                    )
                )

            load_sequence = []
            for raw_step in data.get("load_sequence", []):
                try:
                    load_sequence.append(
                        LoadStep(
                            step=int(raw_step["step"]),
                            name=str(raw_step["name"]),
                            zone=str(raw_step["zone"]),
                            note=str(raw_step.get("note", "")),
                        )
                    )
                except (KeyError, TypeError, ValueError) as step_exc:
                    # One malformed step must not cost the profile its whole
                    # sequence — the remaining steps still narrow a diagnosis.
                    logger.debug(
                        "Skipping malformed load step in '%s': %s", key, step_exc
                    )
            load_sequence.sort(key=lambda entry: entry.step)

            profiles[key] = PrinterIntel(
                id=key,
                display_name=data.get("display_name", key),
                firmware=firmware_label(data) or "marlin",
                extruder_type=data.get("extruder_type", "direct_drive"),
                hotend_type=data.get("hotend_type", "all_metal"),
                has_enclosure=bool(data.get("has_enclosure", False)),
                has_abl=bool(data.get("has_abl", False)),
                capabilities=dict(data.get("capabilities", {})),
                materials=materials,
                quirks=list(data.get("quirks", [])),
                calibration=dict(data.get("calibration", {})),
                failure_modes=failure_modes,
                load_sequence=load_sequence,
                has_chamber_sensor=_stated_bool(data.get("has_chamber_sensor")),
                purge_station=(dict(data["purge_station"]) if isinstance(data.get("purge_station"), dict) else None),
                motion=load_motion_facts(key, data.get("motion")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Skipping malformed intel profile '%s': %s", key, exc)
    return profiles


def _public_profiles() -> dict[str, PrinterIntel]:
    """The public safety floor: spec sheet, limits, per-material temp recipes.

    Served to every caller who is not entitled to the curated overlay, and it
    is the same floor a kiln-pro-less install has always had.  Losing the
    overlay costs depth; it never costs a printer limit.
    """
    global _public_loaded, _public_built_at
    if not _public_loaded or _public_built_at != _rows_version:
        _public_cache.clear()
        _public_cache.update(_build_profiles(_full_rows()))
        _public_loaded = True
        _public_built_at = _rows_version
        logger.debug(
            "Loaded %d printer intel profiles from %s",
            len(_public_cache),
            _DATA_FILE,
        )
    return _public_cache


def _overlay_for_caller() -> dict[str, Any] | None:
    """The printer_intelligence overlay THIS caller may read, or ``None``.

    ``kiln_pro.data_overlays.load_overlay`` is the authority and is asked on
    every read, because it is the thing that knows the answer per caller: it
    owns whether the overlay exists at all, whether the calling tool declared
    it, and whether this caller's tier has earned it.  Public Kiln deliberately
    does not re-implement any of that — it asks, and it degrades on a no.

    Asking every time is cheap.  kiln-pro caches the payload for the process,
    so a repeat ask is a dict lookup plus the entitlement check — never a
    re-fetch, and (see :func:`_profiles_for_caller`) never a re-merge.

    ``None`` means "serve the public floor": kiln-pro absent, a build without
    this overlay kind, an unreachable overlay, or a caller who has not earned
    the depth.  All four are a degrade rather than an error, and kiln-pro logs
    the genuine unavailability cases itself at its own severity — repeating
    them here at warning level would only drown that signal.
    """
    try:
        from kiln_pro.data_overlays import load_overlay  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        overlay = load_overlay("printer_intelligence")
    except Exception as exc:
        logger.debug(
            "printer_intelligence overlay not served to this caller, "
            "falling back to safety-floor: %s",
            exc,
        )
        return None
    return overlay if isinstance(overlay, dict) and overlay else None


def _profiles_for_caller() -> dict[str, PrinterIntel]:
    """Profiles at the depth this caller is entitled to, right now.

    The merge itself is process-wide — it is the same file for everybody — so
    it happens once and is reused; only the entitlement question is re-asked.
    """
    global _merged_cache
    overlay = _overlay_for_caller()
    if overlay is None:
        return _public_profiles()
    cached = _merged_cache
    if cached is not None and cached[0] is overlay and cached[1] == _rows_version:
        return cached[2]
    merged = _build_profiles(_deep_merge_dicts(_full_rows(), overlay))
    _merged_cache = (overlay, _rows_version, merged)
    return merged


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_printer_intel(printer_id: str) -> PrinterIntel:
    """Return operational intelligence for *printer_id*.

    Falls back to the ``"default"`` profile if no match is found.  Curated
    depth (quirks, calibration recipes, failure modes) is included only for a
    caller entitled to it; everyone else gets the public floor.
    """
    resolved = _row_for(printer_id)
    profiles = _profiles_for_caller()
    if resolved is not None:
        profile = profiles.get(resolved[0])
        if profile is not None:
            return profile

    default = profiles.get("default")
    if default is not None:
        return default
    raise KeyError(f"No printer intelligence for '{printer_id}' and no default available.")


def list_intel_profiles() -> list[str]:
    """Every printer the roster lists (plus the generic row), by id."""
    return sorted(k for k in _read_public_json() if not k.startswith("_"))


def get_material_settings(
    printer_id: str,
    material: str,
) -> MaterialProfile | None:
    """Get recommended settings for a material on a specific printer.

    Returns ``None`` if the material isn't in the printer's profile, or, on
    the generic row, while its settings are not in hand
    (:func:`generic_material_settings` says why).
    """
    intel = get_printer_intel(printer_id)
    if intel.id == "default":
        return generic_material_settings(material)[0]
    return intel.materials.get(material.upper())


def generic_material_settings(material: str) -> tuple[MaterialProfile | None, Any]:
    """``(settings, temps)`` for *material* on the generic row, asked for
    that one material.

    *settings* when *material* is one of :data:`GENERIC_ROW_MATERIALS` by
    name and its record's settings are in hand, else ``None``.  *temps* is
    the record's answer, whose ``miss`` says why the settings are not in
    hand; ``None`` for a material the generic row does not list.
    """
    name = str(material or "").upper()
    if name not in GENERIC_ROW_MATERIALS:
        return None, None
    from kiln._pro_material_properties_bridge import listed_temperatures

    temps = listed_temperatures(name, "generic_printer_nozzle", "generic_printer_bed", "generic_printer_fan")
    return (None if temps.missing else _generic_settings(name, temps)), temps


def _generic_settings(name: str, temps: Any) -> MaterialProfile:
    """The generic row's settings for *name* from *temps* (in hand), with
    the caller's notes for it when the caller has them."""
    notes = ((((_overlay_for_caller() or {}).get("default") or {}).get("materials") or {}).get(name) or {}).get("notes")
    return MaterialProfile(
        hotend=int(temps.generic_printer_nozzle),
        bed=int(temps.generic_printer_bed),
        fan=int(temps.generic_printer_fan),
        notes=str(notes or ""),
    )


def material_settings_listed(intel: PrinterIntel) -> dict[str, MaterialProfile]:
    """*intel*'s material settings by name: its own, or on the generic row,
    each of :data:`GENERIC_ROW_MATERIALS` whose settings are already in hand.
    Asks for no material's record."""
    if intel.id != "default":
        return dict(intel.materials)
    from kiln._pro_material_properties_bridge import kept_temperatures

    needs = ("generic_printer_nozzle", "generic_printer_bed", "generic_printer_fan")
    found = {name: kept_temperatures(name, *needs) for name in GENERIC_ROW_MATERIALS}
    return {name: _generic_settings(name, temps) for name, temps in found.items() if temps.in_hand}


#: Said beside the generic row's settings when some are not yet in hand.
GENERIC_SETTINGS_NOTE = (
    "Kiln gives its settings for a printer it does not know one plastic at a time, so this shows them "
    "only for plastics it has already looked up. Ask `get_material_recommendation` for the one you print."
)


def generic_settings_note(intel: PrinterIntel | None = None) -> str:
    """:data:`GENERIC_SETTINGS_NOTE` when settings the generic row lists are
    not in hand, or ``""`` when every one is.  Asks nothing."""
    listed = material_settings_listed(intel if intel is not None else get_printer_intel("default"))
    return "" if set(GENERIC_ROW_MATERIALS) <= set(listed) else GENERIC_SETTINGS_NOTE


def diagnose_issue(
    printer_id: str,
    symptom: str,
) -> list[dict[str, str]]:
    """Search failure modes for matching symptoms.

    Returns a list of matching ``{symptom, cause, fix}`` dicts, most specific
    first.  Each carries ``matched_on`` naming the signal that selected it:

    * **code** — the printer named the fault itself;
    * **load_step** — the wizard said where it failed;
    * **text** — the user's own words; used alone only when no code or step
      matches.

    A named code that no mode carries does not suppress the text matches.
    The door that calls this (``troubleshoot_printer``) names such codes in
    ``codes_without_a_playbook`` and reads them through the fault reader.
    """
    intel = get_printer_intel(printer_id)
    symptom_lower = symptom.lower()
    named_codes = extract_codes(symptom)
    named_step = extract_load_step(symptom)

    # Matches are ordered so the most specific failure mode comes first.
    by_code: list[tuple[int, dict[str, str]]] = []
    by_step: list[tuple[int, dict[str, str]]] = []
    by_text: list[dict[str, str]] = []

    for fm in intel.failure_modes:
        record = {"symptom": fm.symptom, "cause": fm.cause, "fix": fm.fix}
        if named_codes and any(code in fm.codes for code in named_codes):
            by_code.append((len(fm.codes), {**record, "matched_on": "code"}))
            continue
        if named_step is not None and named_step in fm.load_steps:
            by_step.append((len(fm.load_steps), {**record, "matched_on": "load_step"}))
            continue
        if (
            symptom_lower in fm.symptom.lower()
            or symptom_lower in fm.cause.lower()
            or any(word in fm.symptom.lower() for word in symptom_lower.split() if len(word) > 3)
        ):
            by_text.append({**record, "matched_on": "text"})

    if by_code or by_step:
        # Stable sort: ties keep the curated file order.
        by_code.sort(key=lambda pair: pair[0])
        by_step.sort(key=lambda pair: pair[0])
        return [match for _, match in by_code] + [match for _, match in by_step]
    return by_text


def read_load_step(printer_id: str, step: int) -> dict[str, Any] | None:
    """What a failure at load-wizard *step* tells you, or ``None``.

    ``None`` when the printer has no established load sequence or the number
    is outside it — an honest silence, never an invented reading.

    For a step upstream of the melt zone, ``ruled_out`` says a nozzle clog
    cannot be the cause and names the feed path to check.
    """
    intel = get_printer_intel(printer_id)
    for entry in intel.load_sequence:
        if entry.step != step:
            continue
        total = len(intel.load_sequence)
        reading: dict[str, Any] = {
            "step": entry.step,
            "of": total,
            "name": entry.name,
            "zone": entry.zone,
        }
        if entry.note:
            reading["note"] = entry.note
        if entry.zone == "feed":
            melt = [s.name for s in intel.load_sequence if s.zone == "melt"]
            # What to check is named from the sequence's own earlier steps,
            # so it only mentions parts this model has.
            upstream = [
                s.name for s in intel.load_sequence
                if s.zone == "feed" and s.step <= entry.step
            ]
            reading["ruled_out"] = (
                f"Step {entry.step} ({entry.name}) is upstream of the melt "
                "zone — the filament has not reached the nozzle yet, so a "
                "nozzle clog cannot be the cause of a failure here."
                + (
                    " Everything up to and including this step is the feed "
                    f"path: {', '.join(upstream)}."
                    if upstream
                    else ""
                )
                + (f" The melt zone is reached at: {', '.join(melt)}." if melt else "")
            )
        elif entry.zone == "melt":
            reading["ruled_out"] = (
                f"Step {entry.step} ({entry.name}) is the melt zone — the "
                "filament reached the hot end and did not come through. The "
                "feed path above it is working, so this is the nozzle, the "
                "heat break, or the melt itself."
            )
        return reading
    return None


def intel_to_dict(intel: PrinterIntel) -> dict[str, Any]:
    """Serialize a :class:`PrinterIntel` to a plain dict for MCP responses."""
    return {
        "id": intel.id,
        "display_name": intel.display_name,
        "firmware": intel.firmware,
        "extruder_type": intel.extruder_type,
        "hotend_type": intel.hotend_type,
        "has_enclosure": intel.has_enclosure,
        "has_abl": intel.has_abl,
        "has_chamber_sensor": intel.has_chamber_sensor,
        "motion": intel.motion.to_dict() if intel.motion is not None else None,
        "capabilities": intel.capabilities,
        "materials": {
            name: {"hotend": mp.hotend, "bed": mp.bed, "fan": mp.fan, "notes": mp.notes}
            for name, mp in material_settings_listed(intel).items()
        },
        "quirks": intel.quirks,
        "calibration": intel.calibration,
        "failure_modes": [{"symptom": fm.symptom, "cause": fm.cause, "fix": fm.fix} for fm in intel.failure_modes],
        "load_sequence": [
            {"step": s.step, "name": s.name, "zone": s.zone, "note": s.note}
            for s in intel.load_sequence
        ],
        **({"materials_note": note} if intel.id == "default" and (note := generic_settings_note(intel)) else {}),
    }


# ---------------------------------------------------------------------------
# Raw JSON cache (for fields not captured by the PrinterIntel dataclass)
# ---------------------------------------------------------------------------

_raw_cache: dict[str, dict[str, Any]] = {}
_raw_loaded: bool = False


def _load_raw() -> None:
    """Fill ``_raw_cache`` with the full rows this process holds.

    Kept for callers that walk it (the intel-derived design profiles); a
    row a door has not resolved yet is not in it, and a reader that wants
    ONE printer asks :func:`_get_raw`, which fetches.
    """
    global _raw_loaded
    _raw_cache.clear()
    _raw_cache.update(_full_rows())
    _raw_loaded = True


def _stated_bool(value: Any) -> bool | None:
    """A catalog boolean that may be unstated.

    Only a literal ``true`` / ``false`` counts; anything else is "nobody has
    written this down", which is a different answer from either.
    """
    return value if isinstance(value, bool) else None


def chamber_sensor_for_model(printer_id: str | None) -> bool | None:
    """Whether *printer_id* has a chamber temperature sensor, per the catalog.

    ``True`` / ``False`` only where the public catalog states
    ``has_chamber_sensor`` for exactly this id; ``None`` for an unknown id,
    an empty one, or a row that never recorded the fact.

    EXACT match, deliberately not :func:`_get_raw`'s prefix match.  That
    fuzziness is fine for quirks and calibration prose and wrong for a fact
    that decides whether a number is a measurement: ``bambu_x1`` must not
    borrow the X1C's answer, and ``bambu`` must not borrow anyone's.

    Public data only, at every tier -- whether the machine can measure its
    chamber is a physical fact about the hardware, the same band as
    ``has_enclosure``, and a paid caller and a free one are told the same
    thing.  Read by adapters whose protocol publishes a chamber field for
    every model regardless of hardware (Bambu's ``chamber_temper``), which
    is the one case where the field's presence says nothing.
    """
    if not printer_id:
        return None
    normalized = _normalize(printer_id)
    if normalized == "default":
        return None
    resolved = _row_for(normalized)
    if resolved is None or resolved[0] != normalized:
        return None
    return _stated_bool(resolved[1].get("has_chamber_sensor"))


def _get_raw(printer_id: str) -> dict[str, Any] | None:
    """Return the raw row for *printer_id* (the catalog's answer, by the
    same resolution as :func:`get_printer_intel`), or ``None``."""
    resolved = _row_for(printer_id)
    return resolved[1] if resolved is not None else None


def roster_firmware(printer_id: str) -> str | None:
    """The coarse firmware label the public ROSTER states for *printer_id*
    (its cited ``motion.firmware_family``), or ``None``.

    Public at every tier and in hand before any record is fetched, so a door
    that only needs to know the firmware family -- which free line to say --
    reads it here rather than off a record a signed-out install does not
    hold.  Exact roster id only, a vendor prefix tolerated.
    """
    from kiln.motion_facts import firmware_label

    roster = _read_public_json()
    for candidate in _candidates(printer_id or ""):
        row = roster.get(candidate)
        if isinstance(row, dict) and candidate != "default":
            return firmware_label(row)
    return None


def row_for_exact(printer_id: str) -> dict[str, Any] | None:
    """The catalog row for the EXACT roster id *printer_id*, or ``None``.

    Fetched through the bridge like every other read, but never a prefix
    hit: a fact read here (a probe rectangle, a sensor) belongs to one
    model, and a sibling's would be a wrong fact stated confidently.
    Never the generic row.
    """
    normalized = _normalize(printer_id or "")
    if not normalized or normalized == "default":
        return None
    resolved = _row_for(normalized)
    if resolved is None or resolved[0] != normalized:
        return None
    return resolved[1]


def build_volume_for(printer_id: str) -> tuple[str, tuple[float, float, float]] | None:
    """``(id, (x, y, z))`` for the EXACT roster id *printer_id*, or ``None``.

    The one build-volume read :mod:`kiln.printers.bed_fit` makes per
    candidate.  Exact: the caller walks its own spellings, and a fuzzy hit
    here would answer a candidate it never meant.  Never the generic row.
    """
    normalized = _normalize(printer_id or "")
    if not normalized or normalized == "default":
        return None
    resolved = _row_for(normalized)
    if resolved is None or resolved[0] != normalized:
        return None
    volume = resolved[1].get("build_volume_mm")
    if isinstance(volume, dict):
        volume = [volume.get("x"), volume.get("y"), volume.get("z")]
    if not volume or len(volume) < 3:
        return None
    try:
        return normalized, (float(volume[0]), float(volume[1]), float(volume[2]))
    except (TypeError, ValueError):
        return None


def _reset_caches() -> None:
    """Drop every decoded profile and the parsed JSON behind them.  For tests."""
    global _public_loaded, _public_raw, _merged_cache, _raw_loaded, _rows_version, _full_rows_cache
    _public_cache.clear()
    _public_loaded = False
    _public_raw = None
    _merged_cache = None
    _raw_cache.clear()
    _raw_loaded = False
    _catalog_rows.clear()
    _catalog_records.clear()
    _rows_version += 1
    _full_rows_cache = None


# ---------------------------------------------------------------------------
# Per-printer speed intelligence for PrusaSlicer
# ---------------------------------------------------------------------------

# Generic speed envelopes by printer ecosystem, used when no printer-specific
# figure is in hand.  Values: max_speed (mm/s), max_accel (mm/s2),
# input_shaping, quality_factor (the fraction of max_speed a quality print
# uses).
_TYPE_SPEED_DEFAULTS: dict[str, dict[str, Any]] = {
    "bambu": {
        "max_speed": 250,
        "max_accel": 10000,
        "input_shaping": True,
        "quality_factor": 0.75,
    },
    "octoprint": {
        "max_speed": 80,
        "max_accel": 800,
        "input_shaping": False,
        "quality_factor": 0.70,
    },
    "moonraker": {
        "max_speed": 150,
        "max_accel": 3000,
        "input_shaping": True,
        "quality_factor": 0.70,
    },
}


#: The ecosystem envelope a roster printer falls back to, by the coarse
#: firmware label its public row states.
_FIRMWARE_SPEED_TYPE: dict[str, str] = {
    "bambu": "bambu",
    "klipper": "moonraker",
    "marlin": "octoprint",
}


def _build_speed_overrides(caps: dict[str, Any]) -> dict[str, str]:
    """Convert a speed capability dict into PrusaSlicer INI key-value pairs.

    Speeds and accelerations are derived from the printer's envelope.
    """
    max_speed: int = caps["max_speed"]
    max_accel: int = caps["max_accel"]
    has_is: bool = caps["input_shaping"]
    qf: float = caps["quality_factor"]

    # Derive operational speeds from the printer's envelope.
    perimeter = int(max_speed * qf)
    external_perimeter = int(perimeter * 0.65)
    infill = int(max_speed * qf * 1.05)
    infill = min(infill, max_speed)  # never above the hardware max
    solid_infill = int(perimeter * 0.90)
    top_solid_infill = int(external_perimeter * 0.90)
    # First-layer and travel speeds for the overrides this returns.
    first_layer = max(15, int(max_speed * 0.20))  # 20% of max, floor 15
    first_layer = min(first_layer, 40)  # cap at 40mm/s for reliability
    travel = int(max_speed * 0.95)
    travel = min(travel, 300)  # PrusaSlicer cap is typically 300
    max_print = int(max_speed * qf)

    overrides: dict[str, str] = {
        "perimeter_speed": str(perimeter),
        "external_perimeter_speed": str(external_perimeter),
        "infill_speed": str(infill),
        "solid_infill_speed": str(solid_infill),
        "top_solid_infill_speed": str(top_solid_infill),
        "first_layer_speed": str(first_layer),
        "travel_speed": str(travel),
        "max_print_speed": str(max_print),
    }

    # Acceleration overrides, set only when the printer's maximum is known.
    if max_accel >= 500:
        # General printing acceleration, derived from the printer's maximum.
        default_accel = int(max_accel * 0.70)
        # First-layer acceleration.
        first_layer_accel = max(200, int(max_accel * 0.20))
        first_layer_accel = min(first_layer_accel, 1000)
        overrides["default_acceleration"] = str(default_accel)
        overrides["first_layer_acceleration"] = str(first_layer_accel)

    # Printers with input shaping also get per-feature accelerations.
    if has_is and max_accel >= 3000:
        perimeter_accel = int(max_accel * 0.55)
        overrides["perimeter_acceleration"] = str(perimeter_accel)
        overrides["infill_acceleration"] = str(int(max_accel * 0.80))
        overrides["external_perimeter_acceleration"] = str(int(max_accel * 0.45))

    return overrides


def _resolve_caps(printer_id: str) -> dict[str, Any] | None:
    """Resolve speed capabilities for a printer.

    Priority order:
    1. A printer row in hand that states ``max_speed_mm_s`` (a hardware
       maximum, derated through a conservative quality factor).
    2. The ecosystem envelope for the firmware the public roster row names
       (``_TYPE_SPEED_DEFAULTS`` through ``_FIRMWARE_SPEED_TYPE``).  Never a
       per-model figure: the same answer for every printer of that firmware,
       offline and signed out included.
    """
    normalized = printer_id.lower().replace("-", "_").strip()

    raw = _get_raw(normalized)
    if raw and "max_speed_mm_s" in raw:
        # has_input_shaping is read from the printer entry, the same at every
        # plan; an entry without the field falls back to its firmware.
        has_is = raw.get("has_input_shaping")
        if has_is is None:
            has_is = firmware_label(raw) in ("bambu", "klipper")
        return {
            "max_speed": int(raw["max_speed_mm_s"]),
            "max_accel": int(raw.get("max_acceleration_mm_s2", 5000)),
            "input_shaping": bool(has_is),
            "quality_factor": 0.50,
        }

    ecosystem = _FIRMWARE_SPEED_TYPE.get(roster_firmware(normalized) or "")
    if ecosystem is not None:
        return _TYPE_SPEED_DEFAULTS[ecosystem]
    return None


def get_slicer_speed_overrides(printer_id: str) -> dict[str, str]:
    """Generate PrusaSlicer speed overrides tuned for a specific printer model.

    Uses the printer intelligence database to produce speed and
    acceleration settings for PrusaSlicer.

    The returned dict maps PrusaSlicer INI keys to string values,
    ready for injection into the slicer command line or profile.

    Args:
        printer_id: Printer model identifier (e.g. ``"bambu_a1"``,
            ``"ender3"``, ``"voron_2.4"``, ``"prusa_mk4"``,
            ``"bambu_x1c"``, ``"klipper_generic"``).

    Returns:
        Dict of PrusaSlicer speed overrides.  Empty dict if the printer
        is not recognized (falls back to PrusaSlicer defaults).
    """
    caps = _resolve_caps(printer_id)
    if caps is None:
        return {}
    return _build_speed_overrides(caps)


def get_slicer_speed_overrides_for_type(printer_type: str) -> dict[str, str]:
    """Fallback: get generic speed overrides by printer type.

    Useful when the exact printer model is unknown but the connection
    type is known (e.g. ``"bambu"``, ``"octoprint"``, ``"moonraker"``).

    Args:
        printer_type: One of ``"bambu"``, ``"octoprint"``, or
            ``"moonraker"``.

    Returns:
        Dict of PrusaSlicer speed overrides for a generic printer
        of the given type.  Empty dict if the type is not recognized.
    """
    normalized = printer_type.lower().strip()
    caps = _TYPE_SPEED_DEFAULTS.get(normalized)
    if caps is None:
        return {}
    return _build_speed_overrides(caps)


# Old names, still importable.  spelling-ok: old names
_normalise = _normalize  # spelling-ok: old name
