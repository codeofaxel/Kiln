"""Design recipe system for tracking multi-part 3D printing designs.

A design recipe is a JSON sidecar (``.kiln_recipe.json``) that lives next to a
design's output files.  It records every part, color, filament slot, slicer
profile, OpenSCAD source, parameters, and merge pipeline so that future edits
("change the color", "make it bigger") can be applied without re-doing the
entire pipeline from scratch.
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from kiln.print_lineage import SPEED_BY_HEIGHT_KEY
from kiln.slicer_estimate import RECORD_KEY as SLICER_ESTIMATE_KEY

_RECIPE_FILENAME = ".kiln_recipe.json"


@dataclass
class DesignPart:
    """A single part in a multi-part design."""

    name: str
    role: str  # "structural", "decoration", "functional"
    stl_path: str
    color: str  # e.g. "white", "black", "#FF0000"
    filament_slot: int | None = None  # AMS slot index (0-3 for Bambu AMS Lite)
    slicer_profile: str | None = None
    gcode_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role,
            "stl_path": self.stl_path,
            "color": self.color,
            "filament_slot": self.filament_slot,
            "slicer_profile": self.slicer_profile,
            "gcode_path": self.gcode_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DesignPart:
        return cls(
            name=data["name"],
            role=data["role"],
            stl_path=data["stl_path"],
            color=data["color"],
            filament_slot=data.get("filament_slot"),
            slicer_profile=data.get("slicer_profile"),
            gcode_path=data.get("gcode_path"),
        )


@dataclass
class DesignRecipe:
    """Full recipe describing a multi-part design and its build pipeline.

    Recipes are version-aware: each modification creates a new version
    rather than overwriting the original.  ``version`` is an incrementing
    integer, ``parent_version`` links back to the previous version, and
    ``changes`` records a delta of what changed (e.g.,
    ``{"portrait.color": "white -> black"}``).
    """

    name: str
    created: str  # ISO-8601 timestamp
    parts: list[DesignPart] = field(default_factory=list)
    source_scad: str | None = None
    parameters: dict[str, Any] = field(default_factory=dict)
    merge_order: list[str] = field(default_factory=list)
    final_3mf: str | None = None
    notes: str = ""
    version: int = 1
    parent_version: str | None = None  # path to the parent recipe file
    changes: dict[str, str] | None = None  # delta from parent
    # Provenance fields (absorbed from DesignVersion system)
    design_id: str | None = None  # unique identifier grouping versions of the same design
    prompt: str | None = None  # natural-language prompt that produced this design
    generation_provider: str | None = None  # e.g. "openscad", "meshy", "manual"
    provenance: dict[str, Any] | None = None  # freeform context (tools_used, change_summary, source_files)
    stl_path: str | None = None  # path to the primary output STL
    # Saved-goal provenance: when the recipe was produced via the
    # kiln-pro design_session lifecycle, ``brief_id`` is the saved-goal
    # identifier (kiln_pro.design_brief.DesignBrief.brief_id) and
    # ``intent_hash`` is the content hash of the goal's derived intent
    # payload.  Both fields are optional — recipes produced outside the
    # design_session flow leave them unset.  Recipes that DO carry
    # these fields promise the caller that the recipe was generated
    # against that saved goal at that intent hash, so downstream
    # audits can verify the mesh against the same goal without
    # re-resolving it.
    brief_id: str | None = None
    intent_hash: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "created": self.created,
            "version": self.version,
            "source_scad": self.source_scad,
            "parameters": self.parameters,
            "parts": [p.to_dict() for p in self.parts],
            "merge_order": self.merge_order,
            "final_3mf": self.final_3mf,
            "notes": self.notes,
        }
        if self.parent_version is not None:
            d["parent_version"] = self.parent_version
        if self.changes is not None:
            d["changes"] = self.changes
        if self.design_id is not None:
            d["design_id"] = self.design_id
        if self.prompt is not None:
            d["prompt"] = self.prompt
        if self.generation_provider is not None:
            d["generation_provider"] = self.generation_provider
        if self.provenance is not None:
            d["provenance"] = self.provenance
        if self.stl_path is not None:
            d["stl_path"] = self.stl_path
        if self.brief_id is not None:
            d["brief_id"] = self.brief_id
        if self.intent_hash is not None:
            d["intent_hash"] = self.intent_hash
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DesignRecipe:
        parts = [DesignPart.from_dict(p) for p in data.get("parts", [])]
        return cls(
            name=data["name"],
            # Tolerate a recipe seeded by the design-slot primitive
            # (which writes ``created_at``) so loading it never raises
            # a KeyError; fall back to an empty string if neither form
            # is present rather than crashing the whole load path.
            created=data.get("created") or data.get("created_at") or "",
            parts=parts,
            source_scad=data.get("source_scad"),
            parameters=data.get("parameters", {}),
            merge_order=data.get("merge_order", []),
            final_3mf=data.get("final_3mf"),
            notes=data.get("notes", ""),
            version=data.get("version", 1),
            parent_version=data.get("parent_version"),
            changes=data.get("changes"),
            design_id=data.get("design_id"),
            prompt=data.get("prompt"),
            generation_provider=data.get("generation_provider"),
            provenance=data.get("provenance"),
            stl_path=data.get("stl_path"),
            brief_id=data.get("brief_id"),
            intent_hash=data.get("intent_hash"),
        )

    def save(self, directory: str) -> str:
        """Write recipe to ``<directory>/.kiln_recipe.json`` and return the path."""
        return save_recipe(self, directory)

    @classmethod
    def load(cls, path: str) -> DesignRecipe:
        """Load a recipe from a ``.kiln_recipe.json`` file."""
        return load_recipe(path)


# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------


#: The provenance key a version keeps the AI app it was made with under, as
#: that app's word in ``kiln.agent_host.APPS``.  One version's own: it is
#: written when the version is first kept and never afterwards, so a later
#: save, push or pull by another app leaves it as it was.
MADE_WITH_KEY = "made_with_app"


def _kept_before(directory: str, recipe: DesignRecipe) -> dict[str, Any] | None:
    """The kept file that already holds this version, whatever it is filed
    under (its number, its id, or the design's current recipe), or ``None``
    when this is the first time the version is kept here.

    A version is known by when it was made.  One that says no time is
    known by its number: the file already kept under that number is it.
    A version's own file is read before the design's current recipe, which
    is a copy of whichever version is the head.
    """
    made = recipe.created or ""
    if not made:
        try:
            with open(os.path.join(directory, f".kiln_recipe.v{int(recipe.version)}.json"), encoding="utf-8") as fh:
                kept = json.load(fh)
        except (OSError, ValueError, TypeError):
            return None
        return kept if isinstance(kept, dict) else None
    try:
        names = sorted(
            (n for n in os.listdir(directory) if n.startswith(".kiln_recipe") and n.endswith(".json")),
            key=lambda n: (n == _RECIPE_FILENAME, n),
        )
    except OSError:
        return None
    for name in names:
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as fh:
                kept = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(kept, dict) and (kept.get("created") or kept.get("created_at") or "") == made:
            return kept
    return None


def _made_with(provenance: dict[str, Any] | None, kept_before: dict[str, Any] | None) -> dict[str, Any] | None:
    """*provenance* with :data:`MADE_WITH_KEY` as this save may state it.

    A version kept for the first time names the app it is being made with
    now (``kiln.agent_host.making_app``), or no app.  A version written
    again keeps what its kept file already says, whatever the recipe in
    hand carries.  Only a listed word is ever written.
    """
    try:
        from kiln.agent_host import APPS, making_app

        if kept_before is None:
            word = making_app()
        else:
            word = (kept_before.get("provenance") or {}).get(MADE_WITH_KEY)
        word = word if isinstance(word, str) and word in APPS else ""
    except Exception:  # noqa: BLE001 -- an app that cannot be named is unnamed
        word = ""
    out = {k: v for k, v in (provenance or {}).items() if k != MADE_WITH_KEY}
    if word:
        out[MADE_WITH_KEY] = word
    return out if (out or provenance is not None) else None


def save_recipe(recipe: DesignRecipe, directory: str) -> str:
    """Serialize *recipe* to ``<directory>/.kiln_recipe.json``.

    Also writes a versioned copy (e.g., ``.kiln_recipe.v2.json``) so that
    every version is preserved on disk alongside the "current" recipe.  The
    copy is never written over another version's: when a kept file already
    holds the recipe's number for a different version, the recipe takes the
    design's next number, and ``recipe.version`` says which on return.

    :returns: The absolute path of the written file.
    :raises FileNotFoundError: If *directory* does not exist.
    """
    if not os.path.isdir(directory):
        raise FileNotFoundError(f"Directory does not exist: {directory}")
    # Durability (repair-on-save): copy the mesh INTO the design directory so
    # the saved recipe never references an ephemeral temp file.  A stl_path in
    # /tmp or /var/folders is persisted content-addressed and the reference is
    # rewritten to the ~/.kiln home BEFORE the recipe + its versioned snapshot
    # are written.  Single chokepoint — see kiln.asset_store + the
    # audit_asset_durability gate.
    from kiln import part_notes
    from kiln.asset_store import persist_asset
    from kiln.slicer_layer import keep_on_record

    if recipe.stl_path:
        # What is known of the part is on the version, read from the file it
        # was saved from: the design's own copy can stand for two versions.
        given = os.path.abspath(os.path.expanduser(recipe.stl_path))
        recipe.provenance = part_notes.on_record(
            recipe.provenance, part_notes.of_file(given),
            record_first=os.path.dirname(given) == os.path.abspath(directory),
        )
        recipe.stl_path = persist_asset(recipe.stl_path, directory, prefix="mesh")
    # The layer height the mesh was designed in rides on the version, so a
    # copy of the version anywhere slices in it (kiln.slicer_layer).
    recipe.provenance = keep_on_record(recipe.provenance, recipe.stl_path)
    from kiln.version_numbers import library_design_id, number_to_write, numbers_lock, numbers_on_record

    # A version saved without a name takes the one its design already has.
    library_id = library_design_id(directory)
    if library_id is not None:
        from kiln.design_names import name_for

        recipe.name = name_for(library_id, recipe) or recipe.name

    path = os.path.join(directory, _RECIPE_FILENAME)
    # Checked and written under the design's numbers lock: a kept file that
    # holds this number for another version (a pull laid it down after this
    # version took the number) is never written over; this version takes
    # the next number instead.  A version written again keeps the id its
    # file names.
    with numbers_lock(directory):
        # Read before a number is taken: which kept file, if any, already
        # holds this version.
        kept_before = _kept_before(directory, recipe)

        def recorded() -> set[int]:
            return numbers_on_record(recipe.design_id or library_design_id(directory))

        recipe.version, version_id = number_to_write(directory, recipe.version, recipe.created, recorded)
        versioned = os.path.join(directory, f".kiln_recipe.v{recipe.version}.json")
        recipe.provenance = _made_with(recipe.provenance, kept_before)
        body = recipe.to_dict()
        if version_id:
            body["version_id"] = version_id
        # The versioned snapshot (v1, v2, ...) first, then the current
        # recipe, each written whole and moved into place: a reader never
        # meets half a file, and the current recipe never names a version
        # with no snapshot.
        for target in (versioned, path):
            part = f"{target}.{os.getpid()}.part"
            with open(part, "w", encoding="utf-8") as fh:
                json.dump(body, fh, indent=2)
            os.replace(part, target)
    return os.path.abspath(path)


def load_recipe(path: str) -> DesignRecipe:
    """Deserialize a recipe from *path* — a recipe file OR a design directory.

    Accepts either the design directory or the recipe file, matching
    ``save_recipe``; a directory resolves to its ``.kiln_recipe.json``.

    :raises FileNotFoundError: If *path* does not exist, or is a directory
        with no ``.kiln_recipe.json`` inside it.
    :raises json.JSONDecodeError: If the file is not valid JSON.
    :raises KeyError: If required fields are missing.
    """
    if os.path.isdir(path):
        candidate = os.path.join(path, _RECIPE_FILENAME)
        if not os.path.isfile(candidate):
            raise FileNotFoundError(
                f"No {_RECIPE_FILENAME} in directory: {path}"
            )
        path = candidate
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return DesignRecipe.from_dict(data)


def find_recipe(directory: str) -> str | None:
    """Return the path to ``.kiln_recipe.json`` inside *directory*, or ``None``."""
    if not os.path.isdir(directory):
        return None
    candidate = os.path.join(directory, _RECIPE_FILENAME)
    if os.path.isfile(candidate):
        return os.path.abspath(candidate)
    return None


def find_recipes_recursive(directory: str) -> list[str]:
    """Return all ``.kiln_recipe.json`` paths under *directory* (recursive)."""
    results: list[str] = []
    if not os.path.isdir(directory):
        return results
    for root, _dirs, files in os.walk(directory):
        if _RECIPE_FILENAME in files:
            results.append(os.path.abspath(os.path.join(root, _RECIPE_FILENAME)))
    return sorted(results)


def update_part_color(
    recipe: DesignRecipe,
    part_name: str,
    new_color: str,
    *,
    new_slot: int | None = None,
) -> DesignRecipe:
    """Return a copy of *recipe* with the named part's color (and optionally slot) updated.

    :raises ValueError: If no part with *part_name* exists.
    """
    updated = copy.deepcopy(recipe)
    for part in updated.parts:
        if part.name == part_name:
            part.color = new_color
            if new_slot is not None:
                part.filament_slot = new_slot
            return updated
    raise ValueError(f"Part {part_name!r} not found in recipe {recipe.name!r}")


def update_parameter(
    recipe: DesignRecipe,
    param_name: str,
    value: Any,
) -> DesignRecipe:
    """Return a copy of *recipe* with the given OpenSCAD parameter changed.

    :raises ValueError: If *param_name* is empty.
    """
    if not param_name:
        raise ValueError("param_name must not be empty")
    updated = copy.deepcopy(recipe)
    updated.parameters[param_name] = value
    return updated


def create_recipe(
    name: str,
    parts: list[dict[str, Any]],
    *,
    source_scad: str | None = None,
    parameters: dict[str, Any] | None = None,
    merge_order: list[str] | None = None,
    final_3mf: str | None = None,
    notes: str = "",
) -> DesignRecipe:
    """Convenience factory to build a :class:`DesignRecipe` from raw dicts."""
    design_parts = [DesignPart.from_dict(p) for p in parts]
    return DesignRecipe(
        name=name,
        created=datetime.now(timezone.utc).isoformat(),
        parts=design_parts,
        source_scad=source_scad,
        parameters=parameters or {},
        merge_order=merge_order or [p.name for p in design_parts],
        final_3mf=final_3mf,
        notes=notes,
    )


def create_new_version(
    parent: DesignRecipe,
    parent_path: str,
    *,
    changes: dict[str, str] | None = None,
    notes: str = "",
) -> DesignRecipe:
    """Create a new version of *parent*, numbered by
    :func:`kiln.version_numbers.next_version_number`.

    Returns a deep copy with the design's next ``version``, ``parent_version``
    set to *parent_path*, ``changes`` recording the delta, and a fresh
    timestamp.  The caller should mutate the returned recipe (e.g., update
    part colors) before saving.

    :param parent: The recipe to derive from.
    :param parent_path: Absolute path to the parent recipe file.
    :param changes: Dict of human-readable change descriptions,
        e.g. ``{"portrait.color": "white -> black"}``.
    :param notes: Free-text notes for this version.
    """
    from kiln.design_versions import _library_folder
    from kiln.version_numbers import (
        holds_a_version,
        library_design_id,
        next_version_number,
        numbers_from_library,
        numbers_on_record,
        reserve_version_number,
    )

    new = copy.deepcopy(parent)
    # One past every number the design has given, not one past the parent:
    # a slot that holds no version yet takes no number, so the first version
    # saved into it is 1.
    folder = os.path.dirname(os.path.abspath(parent_path))
    is_version = not os.path.isfile(parent_path) or holds_a_version(parent_path)
    # A recipe from before designs wrote their id inside is the design its
    # folder is named for.
    library_id = library_design_id(folder)
    design_id = parent.design_id or library_id
    taken = [parent.version] if is_version else []

    def recorded() -> set[int]:
        return numbers_on_record(design_id)

    if library_id is not None:
        # Taken for good, with the history record read under the same lock.
        new.version = reserve_version_number(folder, taken, also=recorded)
    else:
        # A recipe kept outside the library: numbered past its design's
        # numbers, those its folder in the library has given included, and
        # nothing written beside it.
        elsewhere = numbers_from_library(folder, _library_folder(design_id)) if design_id else set()
        new.version = next_version_number(folder, [*taken, *recorded(), *elsewhere])
    if library_id is not None and not is_a_piece(new):
        # The design's name goes on: a parent kept without one, or under an
        # older one, never takes it away.
        from kiln.design_names import kept_name

        new.name = kept_name(library_id) or new.name
    new.parent_version = os.path.abspath(parent_path)
    new.changes = changes
    new.created = datetime.now(timezone.utc).isoformat()
    new.notes = notes
    new.final_3mf = None  # invalidate — must be re-merged
    new.stl_path = None  # invalidate — output path changes per version
    # design_id, prompt, generation_provider and the goal link are the
    # design's history and are carried.  Provenance keeps only the facts
    # that follow the part; how the parent was made is the parent's.
    new.provenance = part_facts(parent.provenance)
    return new


#: Provenance keys that tell how ONE version was made, or what its own slice
#: says (:data:`kiln.slicer_estimate.RECORD_KEY`) and was made with
#: (:data:`kiln.print_lineage.SPEED_BY_HEIGHT_KEY`).  A new version states its
#: own or none, and never shows its parent's as its own.
VERSION_STORY_KEYS = (
    "tools_used", "change_summary", "source_files", "edit", SLICER_ESTIMATE_KEY, SPEED_BY_HEIGHT_KEY,
)


#: Provenance keys that describe the part itself: what it is made of, where
#: its geometry came from, what it is shaped to take.  These follow the part
#: from a version to the next one made from it.  Every other key is one
#: version's own (how it was made, what was measured, stamped or filed for
#: it, the splits and the merge it records, and anything a caller stated
#: about it), so a key nobody listed here is never shown as a later
#: version's.
PART_FACT_KEYS = frozenset({
    "arrival",
    "artifact_attestation_id",
    "created_by",
    "decided_against",
    "decoration",
    "designed_hardware",
    "designed_layer",
    "first_layer_height",
    "format_conversion",
    "generator_origin",
    "import_origin",
    "imported_from",
    "imported_mesh_path",
    "layer_height",
    "material",
    "mesh_conversion",
    "origin",
    "original_step",
    "part_color",
    "piece_of",
    "pose",
    "product_type",
    "safety_notes",
    "source_attribution",
    "surface_repair",
    "unit_reading",
})

#: The provenance key that marks a version as one piece of a split of its
#: design: a part of the whole, kept beside it, never the design itself.
PIECE_KEY = "piece_of"


def part_facts(provenance: dict[str, Any] | None) -> dict[str, Any] | None:
    """The keys of *provenance* in :data:`PART_FACT_KEYS`: the facts that
    follow the part itself.  ``None`` when nothing is left."""
    if not isinstance(provenance, dict):
        return None
    kept = {k: copy.deepcopy(v) for k, v in provenance.items() if k in PART_FACT_KEYS}
    return kept or None


def is_a_piece(recipe: Any) -> bool:
    """Whether *recipe* (a :class:`DesignRecipe` or its dict) is one piece
    of a split of its design."""
    provenance = recipe.get("provenance") if isinstance(recipe, dict) else getattr(recipe, "provenance", None)
    return isinstance(provenance, dict) and bool(provenance.get(PIECE_KEY))


def own_parameters(source_scad: str | None) -> dict[str, Any]:
    """The literal parameters *source_scad* sets in its parameter block, by
    name: the values that source makes the part with.  Empty when there is
    no source or nothing in it to read."""
    if not source_scad:
        return {}
    from kiln.parametric import parse_openscad_parameters

    try:
        found = parse_openscad_parameters(source_scad)
    except Exception:  # noqa: BLE001 -- a source Kiln cannot read states no parameters
        return {}
    return {
        p.name: int(p.value) if float(p.value).is_integer() else p.value
        for p in found
        if not p.derived and p.value is not None
    }


def parameters_for_version(
    parent: DesignRecipe | None,
    source_scad: str | None,
    stated: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[str]]:
    """The parameters a new version records, and the stated names it leaves
    out because its own source does not set them.

    The saver's own, when it states any; else its parent's while the source
    is the parent's own; else the ones its own source sets.  A version never
    records parameters another source was made with: when Kiln can read the
    source, a stated name it does not set is left out and named."""
    own = own_parameters(source_scad)
    if stated:
        if not own:
            return dict(stated), []
        left_out = [name for name in stated if name not in own]
        return {k: v for k, v in stated.items() if k in own}, left_out
    if parent is not None and (source_scad or "") == (parent.source_scad or ""):
        return dict(parent.parameters or {}), []
    return own, []


def list_recipe_versions(directory: str) -> list[dict[str, Any]]:
    """List all versioned recipe snapshots in *directory*, sorted by version.

    Returns a list of dicts with ``version``, ``path``, ``created``, and
    ``name`` for each snapshot found, and ``print_time`` for a version that
    keeps the slicer's estimate (:func:`kiln.slicer_estimate.estimate_sentence`).
    """
    from kiln.slicer_estimate import estimate_sentence

    results: list[dict[str, Any]] = []
    if not os.path.isdir(directory):
        return results
    for fname in os.listdir(directory):
        if fname.startswith(".kiln_recipe.v") and fname.endswith(".json"):
            path = os.path.abspath(os.path.join(directory, fname))
            try:
                recipe = load_recipe(path)
                entry = {
                    "version": recipe.version,
                    "path": path,
                    "created": recipe.created,
                    "name": recipe.name,
                    "notes": recipe.notes,
                    "changes": recipe.changes,
                }
                if (print_time := estimate_sentence(recipe.provenance)) is not None:
                    entry["print_time"] = print_time
                results.append(entry)
            except Exception:  # noqa: BLE001
                results.append({"path": path, "error": "Kiln couldn't read this version's record."})
    results.sort(key=lambda r: r["version"] if isinstance(r.get("version"), int) else 0)
    return results
