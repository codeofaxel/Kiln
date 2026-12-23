"""The exact design version a print video is about, as this computer keeps it.

A saved version is found wherever this computer keeps it
(:mod:`kiln.held_versions`), and only the version asked for: a video of
version 1 never borrows version 2's number or model.

A print's record can name a version that is not the shape that printed: the
part was changed after that version was saved, and the change was printed.
:func:`printed_another_shape` tells the two apart by the files themselves.
Reads only.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["design_name", "kept_models", "kept_recipe", "printed_another_shape"]


def _names_a_design(design_id: Any) -> bool:
    """Whether *design_id* can name a design here.  A shared server's refusal
    to read anyone's library is raised, never answered as "no such design"."""
    from kiln.history_vault import _design_folder

    return _design_folder(design_id) is not None


def _held(design_id: Any, version_id: Any) -> Any:
    """The version *version_id*, wherever it is kept; ``None`` when it is not
    kept here.  A print's record that names a design too must name this
    version's own: another design's id, or one that names no design, finds
    nothing."""
    from kiln import held_versions

    if not isinstance(version_id, str) or not version_id:
        return None
    if design_id and not _names_a_design(design_id):
        return None
    held = held_versions.version(version_id)
    if held is None or (design_id and held.design_id != design_id):
        return None
    return held


def kept_recipe(design_id: Any, version_id: Any) -> dict[str, Any]:
    """The recipe kept for exactly *version_id*, or ``{}``."""
    held = _held(design_id, version_id)
    return dict(held.recipe) if held is not None else {}


def design_name(design_id: Any) -> str:
    """The design's name as its newest kept version says it, or ``""``."""
    from kiln import held_versions

    if not _names_a_design(design_id):
        return ""
    for held in held_versions.versions_of(design_id):
        name = held.recipe.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return ""


def kept_models(design_id: Any, version_id: Any) -> list[Path]:
    """The model files kept for exactly *version_id*, the best first
    (:func:`kiln.held_versions.model_files`).  Only files that are there."""
    from kiln import held_versions

    return held_versions.model_files(version_id) if _held(design_id, version_id) is not None else []


def _sha256(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def printed_another_shape(record: dict[str, Any]) -> bool:
    """Whether the print *record* is about was sliced from a file that is not
    the version it names.  Only a clear no counts: ``False`` when either file
    is not known on this computer.  Never raises."""
    try:
        kept = kept_models(record.get("design_id"), record.get("version_id"))
        row_id = record.get("row_id")
        if not kept or not isinstance(row_id, int) or isinstance(row_id, bool):
            return False
        from kiln import print_lineage
        from kiln.persistence import get_db

        sliced = print_lineage.models_of((get_db().print_outcome_row(row_id) or {}).get("lineage_id"))
        return bool(sliced) and not set(sliced) & {_sha256(path) for path in kept}
    except Exception:  # noqa: BLE001 -- what cannot be read is not a clear no
        logger.debug("print video: the printed file was not compared with its version", exc_info=True)
        return False

