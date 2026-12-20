"""What a kept version's own record says about its part.

A design kept in this computer's library carries a recipe for every version:
the filament it was saved with, the hardware it is shaped to take, the layer
it was drawn for (:data:`kiln.design_recipe.PART_FACT_KEYS`).  A tool handed
that version never has to ask for those again, and never falls back to a
default while the record sits unread.  This is the one reader every such
tool calls.

* :func:`of_version` reads the record of the version named, or of the newest
  version of the design named; :func:`of_print` also traces a file to the
  kept version it is, for a door handed only the file.  A version this computer does not keep reads
  as one nobody has (``found`` is false and every fact is empty).  Never
  raises, and reads nothing on Kiln's shared servers, where this computer's
  library does not exist.
  A version in several parts reads as naming no filament: one filament is
  never claimed for all of its parts.
* :func:`settle_material` decides which filament a tool works in: the
  caller's word, else the spool a printer reports loaded, else the record,
  else a fallback the tool names, said to be assumed.  The answer says which it was
  (:meth:`Settled.block`), so a person can correct it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

STATED = "stated"
LOADED = "loaded_spool"
FROM_RECORD = "version_record"
ASSUMED = "assumed"
NOT_SAID = "not_said"

#: The key a reply carries :meth:`Settled.block` under.
REPLY_KEY = "material_used"


@dataclass(frozen=True)
class Recorded:
    """One version's own record of its part."""

    found: bool = False
    material: str = ""
    #: The hardware the part is shaped to take: ``{kind, size, count}`` each.
    hardware: tuple[dict[str, Any], ...] = ()
    layer_height: float | None = None
    #: Whose record it is, as a sentence names it.
    named: str = "This version"


@dataclass(frozen=True)
class Settled:
    """The filament a tool worked in, and how Kiln knew."""

    material: str | None
    source: str
    #: What is said beside the answer; empty when there is nothing to add.
    sentence: str = ""

    @property
    def stated(self) -> str | None:
        """The filament the caller named, or ``None`` when they named none."""
        return self.material if self.source == STATED else None

    @property
    def for_the_slice(self) -> str | None:
        """The filament a slice is told to slice in: the one named or the
        one on record.  ``None`` when a loaded spool or a fallback decided,
        which the slice is told its own way."""
        return self.material if self.source in (STATED, FROM_RECORD) else None

    def block(self) -> dict[str, Any]:
        """The :data:`REPLY_KEY` block a reply carries."""
        return {"material": self.material, "source": self.source, "sentence": self.sentence}


def recipe_for_version(version_id: str) -> dict[str, Any] | None:
    """The recipe this computer keeps for *version_id*, or ``None``."""
    from kiln.history_vault import HistoryVault

    vault = HistoryVault()
    try:
        row = vault.version(version_id)
    finally:
        vault.close()
    recipe = row.get("recipe") if isinstance(row, dict) else None
    return recipe if isinstance(recipe, dict) else None


def head_recipe_for_design(design_id: str) -> dict[str, Any] | None:
    """The recipe of the newest version this computer keeps for *design_id*."""
    from kiln.history_vault import HistoryVault

    vault = HistoryVault()
    try:
        return vault.current_recipe(design_id)
    finally:
        vault.close()


def newest_recipe_for_goal(goal_id: str) -> dict[str, Any] | None:
    """The recipe of the newest version this computer keeps for saved goal
    *goal_id*."""
    from kiln.history_vault import HistoryVault

    vault = HistoryVault()
    try:
        return vault.newest_recipe_for_goal(goal_id)
    finally:
        vault.close()


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _hardware(items: Any) -> tuple[dict[str, Any], ...]:
    out = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or not _text(item.get("kind")):
            continue
        try:
            count = max(int(item.get("count") or 1), 1)
        except (TypeError, ValueError):
            count = 1
        out.append({"kind": _text(item.get("kind")), "size": _text(item.get("size")), "count": count})
    return tuple(out)


def _layer(value: Any) -> float | None:
    try:
        layer = float(value)
    except (TypeError, ValueError):
        return None
    return layer if 0 < layer < 5 else None


def of_version(*, design_id: Any = None, version_id: Any = None) -> Recorded:
    """The record of the version named, or of the newest version of the
    design named.  Never raises."""
    design_id, version_id = _text(design_id), _text(version_id)
    if not design_id and not version_id:
        return Recorded()
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return Recorded()
        recipe = recipe_for_version(version_id) if version_id else head_recipe_for_design(design_id)
    except Exception:  # noqa: BLE001 -- a library that cannot be read says nothing
        logger.debug("recorded version: the record was not read", exc_info=True)
        return Recorded()
    return _read(recipe)


def of_file(file_path: Any) -> Recorded:
    """The record of the one kept version *file_path* is: a model file by
    its own bytes, a print file through what this computer sliced it from
    (:func:`kiln.auto_record_hook.version_of_print_file`).  A file that is
    no kept version, or more than one, reads as one nobody has.  Never
    raises."""
    path = _text(file_path)
    if not path:
        return Recorded()
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return Recorded()
        from kiln.auto_record_hook import version_of_print_file

        version_id = version_of_print_file(path)
    except Exception:  # noqa: BLE001 -- a file that cannot be traced says nothing
        logger.debug("recorded version: the file was not traced to a version", exc_info=True)
        return Recorded()
    return of_version(version_id=version_id) if version_id else Recorded()


def of_print(*, design_id: Any = None, version_id: Any = None, file_path: Any = None) -> Recorded:
    """The record behind one print: the version the caller named, else the
    version the file itself is (:func:`of_file`).  Every door that slices or
    prints a part asks this, so a saved version is never printed in a
    default filament while its record sits unread.  Never raises."""
    named = of_version(design_id=design_id, version_id=version_id)
    if named.found or not _text(file_path):
        return named
    return of_file(file_path)


def of_goal(goal_id: Any) -> Recorded:
    """The record of the newest version this computer keeps for the saved
    goal named: what the goal's part was last saved as.  Never raises."""
    goal_id = _text(goal_id)
    if not goal_id:
        return Recorded()
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return Recorded()
        recipe = newest_recipe_for_goal(goal_id)
    except Exception:  # noqa: BLE001 -- a library that cannot be read says nothing
        logger.debug("recorded version: the goal's newest version was not read", exc_info=True)
        return Recorded()
    return _read(recipe, named="The last version kept for this goal")


def _read(recipe: Any, *, named: str = "This version") -> Recorded:
    if not isinstance(recipe, dict):
        return Recorded()
    provenance = recipe.get("provenance") if isinstance(recipe.get("provenance"), dict) else {}
    # A version in several parts names no one filament for all of them: each
    # part may print in its own, so none is claimed here.
    parts = recipe.get("parts")
    several = isinstance(parts, list) and len(parts) > 1
    return Recorded(
        found=True,
        material="" if several else _text(recipe.get("material")) or _text(provenance.get("material")),
        hardware=_hardware(provenance.get("designed_hardware")),
        layer_height=_layer(provenance.get("layer_height")),
        named=named,
    )


def say(reply: Any, made_of: "Settled") -> Any:
    """*reply* with the :data:`REPLY_KEY` block, when there is something to
    say and the reply is a mapping without one."""
    if isinstance(reply, dict) and made_of.sentence and REPLY_KEY not in reply:
        reply[REPLY_KEY] = made_of.block()
    return reply


def _same(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def settle_material(stated: Any, recorded: Recorded, *, loaded: Any = None, fallback: Any = None) -> Settled:
    """The filament a tool works in: the caller's word, else the spool a
    printer reports loaded (*loaded*, for a tool about to print), else the
    version's record, else *fallback*, said to be assumed, else nothing.  A
    record that names another filament than the one used is said beside the
    answer."""
    said, spool, kept = _text(stated), _text(loaded), recorded.material
    saved_as = f" {recorded.named} was saved as {kept.upper()}." if kept else ""
    if said:
        differs = bool(kept) and not _same(said, kept)
        return Settled(said, STATED, f"This used {said.upper()}, as you said.{saved_as}" if differs else "")
    if spool:
        differs = bool(kept) and not _same(spool, kept)
        return Settled(spool, LOADED, (
            f"No filament was named, so this used {spool.upper()}, the spool the printer reports loaded."
            f"{saved_as}" if differs else ""))
    if kept:
        return Settled(kept, FROM_RECORD, (
            f"No filament was named, so this used {kept.upper()}: {recorded.named.lower()} was saved as "
            "that. Name another with `material` to change it."))
    assumed = _text(fallback)
    if assumed:
        return Settled(assumed, ASSUMED, (
            f"No filament was named and none is on record, so this assumed {assumed.upper()}. "
            "Name one with `material` to change it."))
    return Settled(None, NOT_SAID)


__all__ = ["ASSUMED", "FROM_RECORD", "LOADED", "NOT_SAID", "REPLY_KEY", "Recorded", "STATED", "Settled",
           "head_recipe_for_design", "newest_recipe_for_goal", "of_file", "of_goal", "of_print", "of_version", "recipe_for_version", "say",
           "settle_material"]
