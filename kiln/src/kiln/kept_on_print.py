"""A printed model file from outside Kiln is kept as version 1 of a new design.

Contract
--------
* :func:`keep` is called once per started print, by
  :meth:`kiln.printers.base.PrinterAdapter.start_print` after the printer took
  the job.  It copies the file the print was made from into this computer's
  design library, under the file's own name, and returns the block a reply
  carries (:data:`REPLY_KEY`); ``None`` when nothing was kept.
* A file is kept only when all of these hold: the call named no design; the
  file is on this computer, and is the model this print's own record names;
  no saved design holds it; :func:`_came_from_outside` says it is not one
  Kiln made or changed; and it is a kind and size the design history takes.
* The kept version holds the file's exact bytes.  The person's own file is
  only read.

Safety invariants
-----------------
* The save sends nothing and calls nothing that sends.  Once kept, the file is
  a saved design: the record of its print is handled as any saved design's is.
* The design's id carries no part of the file's name.
* A save never adds to an existing design: every one opens a design of its own.
* Nothing is said to be kept unless it was: a save that fails is undone.
* Nothing here raises, and nothing is kept on Kiln's shared servers.
"""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import shutil
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: The key a reply carries the kept design under.
REPLY_KEY = "kept_design"
#: What a person is told; ``{name}`` is the design's name in quotation marks.
SAID = "Kept on this computer as version 1 of {name}."
#: The same, for a name that cannot be put in a sentence.
SAID_WITHOUT_NAME = "This file is now version 1 of a new design on this computer."

_ID_WORD = "part"
_LONGEST_NAME = 80
_LOCK = ".kept_on_print.lock"
#: The arguments that say which design a call is about.
_NAMES_A_DESIGN = ("design_id", "version_id", "branch_id")


def keep(file_name: str | None, identity: dict[str, Any], start_args: dict[str, Any]) -> dict[str, Any] | None:
    """Keep the model a print that just started was made from, when it is one
    to keep; the reply's block, or ``None``.

    *identity* is what the start worked out about the print
    (:func:`kiln.auto_record_hook.print_identity_at_start`), *start_args* the
    arguments it was started with.  Never raises."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant() or _names_a_design(identity, start_args):
            return None
        found = _model_printed(file_name, identity.get("lineage_id"))
        if found is None:
            return None
        part, shas = found
        if not _fits_the_history(part) or not _came_from_outside(part, shas[0]):
            return None
        return _save(part, shas)
    except Exception:  # noqa: BLE001 -- the print goes on, and nothing is said
        logger.debug("the printed file was not kept", exc_info=True)
        return None


def _names_a_design(identity: dict[str, Any], start_args: dict[str, Any]) -> bool:
    """Whether the call, or this computer's records, already say which design
    the print is of.  The tool call's own arguments are read too: a door may
    not hand on one it could not settle."""
    from kiln.tool_context import current_tool_arguments

    return any(
        isinstance(given.get(key), str) and given[key].strip()
        for given in (identity, start_args, current_tool_arguments())
        for key in _NAMES_A_DESIGN
    )


def _model_printed(file_name: str | None, lineage_id: Any) -> tuple[str, list[str]] | None:
    """The file the print was made from, and the hashes it is known by, its
    own first.  A copy laid out for the plate during this call answers with
    the part it was made from.  ``None`` unless a file here holds the very
    bytes the slice's record names."""
    from kiln.auto_record_hook import _models_in_ledger
    from kiln.held_versions import file_sha256
    from kiln.print_lineage import models_of
    from kiln.print_signoff import copies_on

    sliced = models_of(lineage_id)
    for path in _models_in_ledger(file_name):
        if file_sha256(path) in sliced:
            part = copies_on(path)[0]
            return part, list(dict.fromkeys([file_sha256(part), *sliced]))
    return None


def _fits_the_history(path: str) -> bool:
    """Whether the design history takes a model of this kind and size, and the
    library would hold a copy of its own."""
    from kiln.asset_store import is_durable
    from kiln.history_vault import _MAX_LIBRARY_MESH, _MESH_SUFFIXES

    return (
        Path(path).suffix.lower() in _MESH_SUFFIXES
        and os.path.getsize(path) <= _MAX_LIBRARY_MESH
        and not is_durable(path)
        and not is_durable(os.path.realpath(path))
    )


def _came_from_outside(path: str, sha: str) -> bool:
    """Whether this computer's records say the file at *path* was brought in
    from outside, and is not one Kiln made, resized or converted.  The one
    place this is decided; a record that cannot say is no."""
    from kiln import arrival, made_from

    noted = arrival.read(path)
    if _may_be_converted(Path(path)):
        return False
    if noted is None:
        return (
            not arrival.noted_goal(path)  # only a model made here has a goal and no source
            and not _in_the_temp_folder(path)
            and made_from.written_by_kiln(path, sha) is False
        )
    # The download step writes the file itself; made from another file, it is changed.
    made = made_from.parents(sha)
    return (
        noted.kind == arrival.DOWNLOADED
        and noted.real_size is None  # a size chosen in Kiln is a change
        and not (made and made["from"])
    )


def _in_the_temp_folder(path: str) -> bool:
    """Whether *path* is where Kiln writes what nobody named a place for."""
    import tempfile

    from kiln.found_models import _inside
    from kiln.output_paths import kiln_temp_dir

    return any(_inside(path, Path(folder)) for folder in (kiln_temp_dir(), tempfile.gettempdir()))


def _may_be_converted(path: Path) -> bool:
    """Whether the file at *path* may be the STL a download was turned into
    (:func:`kiln.format_conversion.convert_on_arrival`): it opens with Kiln's
    own STL header, or stands where one made from a file beside it would."""
    from kiln.format_conversion import ARRIVAL_CONVERSIONS

    if path.suffix.lower() != ".stl":
        return False
    with open(path, "rb") as fh:
        if fh.read(80).startswith(b"Created by Kiln"):
            return True
    made_of = {f".{kind}" for kind in ARRIVAL_CONVERSIONS}
    if Path(path.stem).suffix.lower() in made_of:
        return True
    return any(
        other.suffix.lower() in made_of and other.stem.casefold() == path.stem.casefold()
        for other in path.parent.iterdir()
    )


def _save(part: str, shas: list[str]) -> dict[str, Any] | None:
    """Keep *part* as version 1 of a new design, unless a design holds it by
    now; the reply's block."""
    from kiln.design_recipe import create_recipe, save_recipe
    from kiln.held_versions import file_sha256, holding, identity
    from kiln.plugins.version_tools import _design_dir, _ensure_design_dir
    from kiln.version_numbers import numbers_lock, reserve_version_number

    with _one_at_a_time():
        if holding(shas):
            return None
        design_id = f"{_ID_WORD}-{secrets.token_hex(5)}"
        while os.path.lexists(_design_dir(design_id)):
            design_id = f"{_ID_WORD}-{secrets.token_hex(5)}"
        name = _name_of(part)
        provenance = _record_of(part)
        folder = _ensure_design_dir(design_id)
        try:
            recipe = create_recipe(name=name, parts=[])
            recipe.design_id = design_id
            recipe.stl_path = part
            recipe.provenance = provenance
            # Held from taking the version's number until its file is
            # written, and let go before a failed save's folder is removed.
            with numbers_lock(folder):
                recipe.version = reserve_version_number(folder)
                save_recipe(recipe, folder)
            if file_sha256(recipe.stl_path) != shas[0]:
                raise OSError("the file changed while it was being kept")
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        # The design's history gives the version its id, so the print's own
        # record can name it when the print ends.
        identity(shas[:1], settle=True)
    return _block(design_id, name, recipe.version)


@contextlib.contextmanager
def _one_at_a_time() -> Iterator[None]:
    """Held from asking whether a design holds the file until one does, so two
    prints of one file started together keep it once."""
    from kiln.file_lock import exclusive_file_lock
    from kiln.plugins.version_tools import _designs_root

    root = _designs_root()
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, _LOCK), "a+b") as fh, exclusive_file_lock(fh, timeout=10.0):
        yield


def _name_of(part: str) -> str:
    """The file's name without its ending, on one line, with nothing in it
    that cannot be seen."""
    spaced = "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in Path(part).stem)
    seen = "".join(ch for ch in spaced if not unicodedata.category(ch).startswith("C"))
    return " ".join(seen.split())[:_LONGEST_NAME].strip() or "Part"


def _record_of(part: str) -> dict[str, Any]:
    """What the version records about the file: that it was brought in, where
    from, and the turn Kiln gave it when it arrived, if any."""
    from kiln import arrival, arrival_pose

    record: dict[str, Any] = {"import_origin": True}
    if came_from := arrival.goal_record(part):
        record["arrival"] = came_from
    pose = arrival.read_pose(part)
    if pose is not None and pose.get("status") == arrival_pose.TURNED:
        record["pose"] = pose
    return record


def _block(design_id: str, name: str, version: int) -> dict[str, Any]:
    from kiln.print_consent import saved_version_words
    from kiln.quoted_text import fence

    words = saved_version_words(name)
    return {
        "design_id": design_id,
        # A name that reads as anything but a name is marked as quoted.
        "name": name if words else fence(name),
        "version": version,
        "where": "computer",
        "said": SAID.format(name=words) if words else SAID_WITHOUT_NAME,
        "remove_with": {
            "tool": "delete_design",
            "arguments": {"design_id": design_id, "permanent": True, "where": "computer"},
        },
    }
