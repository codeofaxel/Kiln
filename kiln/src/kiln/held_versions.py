"""Which saved design version a model is, read from every place Kiln keeps one.

A design saved on this computer can be in three places, and no one of them
holds every design:

* the design library (``~/.kiln/designs/<design_id>/``), which every save
  writes: a recipe file per version and the version's model beside it;
* the design history (:class:`kiln.history_vault.HistoryVault`), which takes a
  design in when something first asks for its history;
* the version store (:class:`kiln.design_versions.DesignVersionStore`), which
  holds the ids of versions whose library file carries none.

The questions "which version is this model",
"which design is this version of" and "what does this design's newest version
say" are answered here and nowhere else, from all three
(``tests/test_every_reader_sees_every_saved_design.py`` holds every other
module to that).

* :func:`holding` -- every saved version whose model is exactly these bytes.
* :func:`identity` -- the one version, the one design, or nothing.
* :func:`traced` -- the same for a file made from a saved version's model.
* :func:`version` / :func:`design_of` -- a version by its id.
* :func:`versions_of` -- every version of one design, each once.
* :func:`search` -- every version whose name, prompt or notes hold some words.
* :func:`newest_recipe` / :func:`newest_recipe_for_goal` -- what a design's,
  or a saved goal's, newest version records.

Exact or not at all: a model is matched by the SHA-256 of its bytes, never by
a file name.  Nothing here writes, except :func:`identity` when it is asked to
settle the id of a version saved before versions carried one.  Nothing raises:
a place that cannot be read holds nothing.  On Kiln's shared servers, where
these places are nobody's, every answer is empty.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from kiln import unread_records

logger = logging.getLogger(__name__)

RECIPE_HEAD = ".kiln_recipe.json"
RECIPE_FILES = ".kiln_recipe*.json"

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
#: A model a save filed in its design's folder carries the start of its hash.
_NAMED_BY_HASH = re.compile(r"^mesh[.-]([0-9a-f]{16})(?:\.|$)")

#: A file's hash, kept while its size and time stand: ``{path: (size, mtime_ns, sha)}``.
_hashes: dict[str, tuple[int, int, str]] = {}
_MAX_HASHES = 4096


@dataclass(frozen=True)
class HeldVersion:
    """One saved version, wherever it was found."""

    design_id: str
    #: Empty when no place records an id for it.
    version_id: str = ""
    number: int = 0
    name: str = ""
    recipe: dict[str, Any] = field(default_factory=dict, compare=False)
    #: Its file in the library, or ``None`` when it was found elsewhere.
    recipe_path: Path | None = field(default=None, compare=False)
    #: Whether the library's own copy of the newest version is this one.
    is_head: bool = field(default=False, compare=False)

    #: The version it was made from, when its record says.
    parent_version_id: str = field(default="", compare=False)
    #: When it was saved, as its own record says.
    created_at: float = field(default=0.0, compare=False)

    @property
    def source(self) -> str | None:
        """Its OpenSCAD source; ``None`` for a version saved as a model only."""
        source = self.recipe.get("source_scad")
        return source if isinstance(source, str) and source else None

    @property
    def key(self) -> tuple[str, str]:
        return (self.design_id, self.version_id or f"v{self.number}")


def _here() -> bool:
    """Whether this process may read this computer's designs at all."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return not is_hosted_multitenant()
    except Exception:  # noqa: BLE001 -- an unknown posture reads nothing
        return False


def file_sha256(path: str | os.PathLike[str]) -> str:
    """The SHA-256 of a file's bytes.  Raises :class:`OSError` when unreadable."""
    real = os.path.realpath(os.fspath(path))
    stat = os.stat(real)
    known = _hashes.get(real)
    if known is not None and known[:2] == (stat.st_size, stat.st_mtime_ns):
        return known[2]
    digest = hashlib.sha256()
    with open(real, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    if len(_hashes) >= _MAX_HASHES:
        _hashes.clear()
    _hashes[real] = (stat.st_size, stat.st_mtime_ns, digest.hexdigest())
    return digest.hexdigest()


def _wanted(shas: Iterable[Any]) -> frozenset[str]:
    return frozenset(s for s in (str(sha or "").strip().lower() for sha in shas) if _SHA256.match(s))


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# The library
# ---------------------------------------------------------------------------


def _folders() -> list[Path]:
    from kiln import history_vault

    root = history_vault._designs_root()
    try:
        return sorted(p for p in root.iterdir() if p.is_dir())
    except OSError as exc:
        unread_records.note(root, exc)
        return []


#: The library as one pass over many questions read it (:func:`one_reading`).
_reading: ContextVar[list[tuple[Path, list[HeldVersion]]] | None] = ContextVar("kiln_library_reading", default=None)


@contextmanager
def one_reading() -> Iterator[None]:
    """Read the library once for every question asked inside."""
    token = _reading.set([(folder, _outline(folder)) for folder in _folders()] if _here() else [])
    try:
        yield
    finally:
        _reading.reset(token)


def _library() -> Iterator[tuple[Path, list[HeldVersion]]]:
    """Every library folder with its versions, each carrying only what finds
    it (:data:`_FINDS_IT`): :func:`_whole` reads the rest of the ones found."""
    read = _reading.get()
    yield from read if read is not None else ((folder, _outline(folder)) for folder in _folders())


#: What a version is looked for by.  Its source and provenance are most of a
#: library's bytes and find nothing, so they are not kept between questions.
_FINDS_IT = ("name", "version", "version_id", "created", "stl_path", "brief_id")
_outlines: dict[str, tuple[int, int, HeldVersion | None]] = {}


def _outline(folder: Path) -> list[HeldVersion]:
    found: list[HeldVersion] = []
    try:
        entries = [e for e in os.scandir(folder) if e.name.startswith(".kiln_recipe") and e.name.endswith(".json")]
    except OSError as exc:
        unread_records.note(folder, exc, design_id=folder.name)
        return found
    for entry in entries:
        try:
            stat = entry.stat()
        except OSError as exc:
            unread_records.note(entry.path, exc, design_id=folder.name)
            continue
        known = _outlines.get(entry.path)
        if known is None or known[:2] != (stat.st_size, stat.st_mtime_ns):
            path = Path(entry.path)
            recipe = _read(path)
            held = _from_library(folder, path, {k: recipe[k] for k in _FINDS_IT if k in recipe}) if recipe else None
            known = (stat.st_size, stat.st_mtime_ns, held)
            _outlines[entry.path] = known
        if known[2] is not None:
            found.append(known[2])
        else:
            unread_records.note(entry.path, design_id=folder.name)
    return sorted(found, key=lambda v: (v.is_head, v.number))


def _whole(held: HeldVersion) -> HeldVersion:
    """A version found in the library, with everything its file records."""
    return replace(held, recipe=_read(held.recipe_path)) if held.recipe_path is not None else held


def _from_library(folder: Path, path: Path, recipe: dict[str, Any]) -> HeldVersion:
    from kiln.history_vault import _created_at

    number = recipe.get("version")
    version_id = recipe.get("version_id")
    return HeldVersion(
        design_id=folder.name,
        version_id=version_id if isinstance(version_id, str) else "",
        number=number if isinstance(number, int) and not isinstance(number, bool) else 0,
        name=str(recipe.get("name") or folder.name),
        recipe=recipe,
        recipe_path=path,
        is_head=path.name == RECIPE_HEAD,
        parent_version_id=str(recipe.get("parent_version_id") or ""),
        created_at=_created_at(recipe, path),
    )


def library_versions(folder: Path) -> list[HeldVersion]:
    """The versions one library folder keeps, its head copy last."""
    found = [_from_library(folder, p, _read(p)) for p in sorted(folder.glob(RECIPE_FILES))]
    return sorted((v for v in found if v.recipe), key=lambda v: (v.is_head, v.number))


def _names_a_model(held: HeldVersion) -> bool:
    """Whether a library version's own record says it has a model."""
    named = held.recipe.get("stl_path")
    return held.recipe_path is not None and isinstance(named, str) and bool(named)


def model_of(held: HeldVersion) -> Path | None:
    """The model file a library version names, or ``None`` when it is gone or no longer that model."""
    if not _names_a_model(held):
        return None
    named, folder = held.recipe["stl_path"], held.recipe_path.parent
    path = Path(named) if os.path.isabs(named) else folder / named
    try:
        if not path.is_file():
            path = folder / re.split(r"[\\/]", named)[-1]
        if not path.is_file():
            return None
        outside = os.path.dirname(os.path.realpath(path)) != os.path.realpath(folder)
        # A second of slack: some file systems keep whole seconds.
        if outside and path.stat().st_mtime > held.created_at + 1.0:
            return None
    except OSError as exc:
        unread_records.note(path, exc, design_id=held.design_id)
        return None
    return path


def model_files(version_id: Any) -> list[Path]:
    """The model files kept for exactly *version_id*, the best first.  Only
    files that are there."""
    wanted = str(version_id or "").strip()
    if not wanted or not _here():
        return []
    found: list[Path | None] = []
    named: list[tuple[Any, Path | None]] = []
    try:
        vault = _history()
        if vault is not None:
            try:
                row = vault.version(wanted) or {}
                found.append(vault.mesh_path(row.get("mesh_sha256")))
            finally:
                vault.close()
            recipe = row.get("recipe")
            if isinstance(recipe, dict):
                named.append((recipe.get("stl_path"), None))
    except Exception:  # noqa: BLE001 -- one place unread never hides the other
        logger.debug("design history not read", exc_info=True)
    try:
        for folder, versions in _library():
            named.extend((_whole(h).recipe.get("stl_path"), folder) for h in versions if h.version_id == wanted)
    except Exception:  # noqa: BLE001
        logger.debug("design library not read", exc_info=True)
    for name, folder in named:
        if isinstance(name, str) and name:
            found.append(Path(name))
            if folder is not None:
                found.append(folder / re.split(r"[\\/]", name)[-1])
    models: list[Path] = []
    for path in found:
        if path is not None and path.is_file() and path not in models:
            models.append(path)
    return models


def _could_be(path: Path, wanted: frozenset[str], size: int | None) -> bool:
    """Whether *path* is worth hashing."""
    named = _NAMED_BY_HASH.match(path.name)
    if named is not None:
        return any(sha.startswith(named.group(1)) for sha in wanted)
    return size is None or path.stat().st_size == size


def in_library(shas: Iterable[str], *, size: int | None = None) -> list[HeldVersion]:
    """The library's versions whose model is exactly one of *shas* (*size*
    bytes long, when known).  A head copy is left out when the version it
    copies was found, and marked on that version instead."""
    wanted = _wanted(shas)
    out: list[HeldVersion] = []
    if not wanted or not _here():
        return out
    gone: list[tuple[str, str]] = []
    for _folder, versions in _library():
        kept: list[HeldVersion] = []
        for held in versions:
            path = model_of(held)
            if path is None and _names_a_model(held):
                # A head copy may carry no id: the version it copies does.
                own = held.version_id or next((h.version_id for h in versions if h.number == held.number and h.version_id), "")
                gone.append((held.design_id, own))
            try:
                if path is None or not _could_be(path, wanted, size) or file_sha256(path) not in wanted:
                    continue
            except OSError as exc:
                unread_records.note(path, exc, design_id=held.design_id)
                continue
            twin = next((i for i, k in enumerate(kept) if held.is_head and k.number == held.number), None)
            if twin is None:
                kept.append(_whole(held))
            else:
                kept[twin] = replace(kept[twin], is_head=True)
        out.extend(kept)
    _note_gone(gone)
    return out


def _note_gone(gone: list[tuple[str, str]]) -> None:
    """Say which of *gone*, the ``(design_id, version_id)`` of versions whose
    own model is not there to compare, the history kept no hash of: such a
    one may be of any model.  The history answers for the others."""
    if not gone or not unread_records.asked():
        return
    kept: set[str] = set()
    try:
        vault = _history()
        if vault is not None:
            try:
                kept = vault.versions_with_a_hash()
            finally:
                vault.close()
    except Exception as exc:  # noqa: BLE001 -- unread, it answers for none of them
        unread_records.note("the design history", exc)
    for design_id, version_id in gone:
        if version_id not in kept:
            unread_records.note(f"the model of a version of {design_id}", design_id=design_id)


def filed_as(start: str | None) -> list[str]:
    """The full hash of the library model filed under the hash that begins
    with *start* (a save names the model by it); ``[]`` for none."""
    if not start or not _here():
        return []
    found: set[str] = set()
    for _folder, versions in _library():
        for held in versions:
            path = model_of(held)
            named = _NAMED_BY_HASH.match(path.name) if path is not None else None
            if path is not None and named is not None and named.group(1) == start:
                try:
                    found.add(file_sha256(path))
                except OSError:
                    continue
    return sorted(sha for sha in found if sha.startswith(start))


# ---------------------------------------------------------------------------
# The history, and the version store
# ---------------------------------------------------------------------------


def _history() -> Any:
    """This computer's design history, when it has one; ``None`` otherwise.
    Asking a question never makes one."""
    from kiln import history_vault

    if not (history_vault._kiln_home() / "history_vault.db").is_file():
        return None
    return history_vault.HistoryVault()


def _from_history(row: dict[str, Any]) -> HeldVersion:
    recipe = row.get("recipe") if isinstance(row.get("recipe"), dict) else {}
    number = recipe.get("version")
    return HeldVersion(
        design_id=str(row["design_id"]),
        version_id=str(row["version_id"]),
        number=number if isinstance(number, int) and not isinstance(number, bool) else 0,
        name=str(recipe.get("name") or row["design_id"]),
        recipe=recipe,
        parent_version_id=str(row.get("parent_version_id") or ""),
        created_at=float(row.get("created_at") or 0.0),
    )


def _in_history(wanted: frozenset[str]) -> list[HeldVersion]:
    vault = _history()
    if vault is None:
        return []
    try:
        ids = {row["version_id"] for sha in wanted for row in vault.versions_with_mesh(sha)}
        return [_from_history(row) for row in (vault.version(i) for i in sorted(ids)) if row]
    finally:
        vault.close()


def _says_the_same(stored: Any, recipe: dict[str, Any]) -> bool:
    """Whether a version-store row and a library recipe record the same version."""
    source, own = getattr(stored, "scad_source", None), recipe.get("source_scad")
    if isinstance(source, str) and source and isinstance(own, str) and own:
        return source == own
    print_of = getattr(stored, "mesh_fingerprint", None)
    provenance = recipe.get("provenance")
    own_print = provenance.get("mesh_fingerprint") if isinstance(provenance, dict) else None
    return isinstance(print_of, dict) and bool(print_of) and print_of == own_print


def id_on_record(design_id: str, recipe: dict[str, Any]) -> str | None:
    """The id the version store gave the version *recipe* records, for a
    library file that carries none; ``None`` when no row is surely it."""
    from kiln.history_vault import _open_version_store

    number = recipe.get("version")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    try:
        store = _open_version_store()
        if store is None:
            return None
        try:
            for stored in store.list_versions(design_id, limit=1000):
                if stored.version_number == number and _says_the_same(stored, recipe):
                    return str(stored.version_id)
        finally:
            store.close()
    except Exception:  # noqa: BLE001 -- an unreadable store records no id
        logger.debug("version store not read for %s", design_id, exc_info=True)
    return None


# ---------------------------------------------------------------------------
# The questions
# ---------------------------------------------------------------------------


def holding(shas: Iterable[str], *, size: int | None = None) -> list[HeldVersion]:
    """Every version saved on this computer whose model is exactly one of
    *shas*, whichever place keeps it, each once."""
    wanted = _wanted(shas)
    if not wanted or not _here():
        return []
    found: dict[tuple[str, str], HeldVersion] = {}
    try:
        for held in in_library(wanted, size=size):
            if not held.version_id:
                held = replace(held, version_id=id_on_record(held.design_id, held.recipe) or "")
            found[held.key] = held
    except Exception as exc:  # noqa: BLE001 -- one place unread never hides the other
        unread_records.note("the design library", exc)
        logger.debug("design library not read", exc_info=True)
    try:
        for held in _in_history(wanted):
            found.pop((held.design_id, f"v{held.number}"), None)
            found.setdefault(held.key, held)
    except Exception as exc:  # noqa: BLE001
        unread_records.note("the design history", exc)
        logger.debug("design history not read", exc_info=True)
    return list(found.values())


def _named_by_folder(designs: set[str], paths: Iterable[Any]) -> set[str]:
    """The one of *designs* whose own library folder a file in *paths* is in."""
    folders = {os.path.realpath(f): f.name for f in _folders() if f.name in designs}
    named = {
        folders[parent] for path in paths
        if isinstance(path, str) and path
        and (parent := os.path.dirname(os.path.realpath(path))) in folders
    }
    return named if len(named) == 1 else designs


def identity(
    shas: Iterable[str], *, size: int | None = None, paths: Iterable[Any] = (), settle: bool = False,
) -> dict[str, str]:
    """``{"version_id", "design_id"}`` of the one saved version whose model is
    exactly one of *shas*.

    Several versions of one design sharing that model name the design and no
    version.  Several designs sharing it name nothing, unless one of *paths*
    (the files themselves) sits in one design's own folder.  *settle* records
    a version that has no id yet in the design's history, which gives it one:
    for a caller that is about to write the answer down.
    """
    wanted = _wanted(shas)
    found = holding(wanted, size=size)
    designs = {held.design_id for held in found}
    if len(designs) > 1:
        designs = _named_by_folder(designs, paths)
    if len(designs) != 1:
        return {}
    (design_id,) = designs
    versions = {held.key: held for held in found if held.design_id == design_id}
    if len(versions) != 1:
        return {"design_id": design_id}
    (held,) = versions.values()
    if not held.version_id and settle and _settle(design_id):
        return identity(wanted, size=size, paths=paths)
    return {"design_id": design_id, **({"version_id": held.version_id} if held.version_id else {})}


#: How many steps back from a printed file its saved version is looked for.
_MAX_STEPS = 12


def traced(
    shas: Iterable[str], *, paths: Iterable[Any] = (), settle: bool = False, changed: bool = True,
) -> dict[str, str]:
    """:func:`identity`, following a file no version holds back to the files
    it was made from (:mod:`kiln.made_from`).

    A copy only moved, turned or written in another format is its part, so it
    names the part's version.  A copy that changed the part, or that joined it
    to something else, is a print of that design and of no version of it;
    *changed* ``False`` leaves those out.  Pieces of two designs name neither.
    """
    paths = tuple(paths)
    given = [s for s in dict.fromkeys(str(x or "").strip().lower() for x in shas) if _SHA256.match(s)]
    found = identity(given, paths=paths, settle=settle)
    if found or not given or not _here():
        return found
    from kiln.made_from import parents

    named: list[tuple[dict[str, str], bool]] = []
    seen, steps = set(given), [(sha, True) for sha in given]
    for _step in range(_MAX_STEPS):
        further: list[tuple[str, bool]] = []
        for sha, same in steps:
            line = parents(sha)
            if line is None:
                continue
            whole = same and line["same"] and len(line["from"]) == 1
            for parent in line["from"]:
                if parent in seen:
                    continue
                seen.add(parent)
                known = identity([parent], paths=paths, settle=settle)
                if known:
                    named.append((known, whole))
                else:
                    further.append((parent, whole))
        steps = further
        if not steps:
            break
    if len({known["design_id"] for known, _whole in named}) != 1:
        return {}
    first = named[0][0]
    if all(whole and known == first for known, whole in named):
        return first
    return {"design_id": first["design_id"]} if changed else {}


def designs_behind(shas: Iterable[str]) -> set[str]:
    """Every design on this computer a file with one of *shas* may be of: each
    one that holds that model, and each that holds a file it was made from
    (:mod:`kiln.made_from`).  For a question about any of them; which one it
    is, is :func:`traced`'s."""
    from kiln.made_from import parents

    designs: set[str] = set()
    step = _wanted(shas)
    seen = set(step)
    for _step in range(_MAX_STEPS):
        if not step or not _here():
            break
        designs |= {held.design_id for held in holding(step)}
        step = _wanted(parent for sha in step for parent in (parents(sha) or {}).get("from", ())) - seen
        seen |= step
    return designs


def _settle(design_id: str) -> bool:
    """Record *design_id*'s library versions in its history, which gives each
    one without an id its id.  ``False`` when nothing was added."""
    try:
        from kiln.history_vault import HistoryVault

        vault = HistoryVault()
        try:
            return vault.sync_from_library(design_id) > 0
        finally:
            vault.close()
    except Exception:  # noqa: BLE001 -- the design is still named
        logger.debug("history did not take %s", design_id, exc_info=True)
        return False


def version(version_id: Any) -> HeldVersion | None:
    """The saved version with this id, whichever place keeps it."""
    wanted = str(version_id or "").strip()
    if not wanted or not _here():
        return None
    try:
        vault = _history()
        if vault is not None:
            try:
                row = vault.version(wanted)
            finally:
                vault.close()
            if row:
                return _from_history(row)
    except Exception:  # noqa: BLE001 -- one place unread never hides the other
        logger.debug("design history not read", exc_info=True)
    try:
        for _folder, versions in _library():
            for held in versions:
                if held.version_id == wanted:
                    return _whole(held)
        return _from_version_store(wanted)
    except Exception as exc:  # noqa: BLE001
        unread_records.note("the design library", exc)
        logger.debug("design library not read", exc_info=True)
        return None


def _from_version_store(version_id: str) -> HeldVersion | None:
    from kiln.history_vault import _design_folder, _open_version_store

    store = _open_version_store()
    if store is None:
        return None
    try:
        stored = store.get_version(version_id)
    finally:
        store.close()
    if stored is None:
        return None
    folder = _design_folder(stored.design_id)
    for held in library_versions(folder) if folder is not None and folder.is_dir() else []:
        if held.number == stored.version_number and _says_the_same(stored, held.recipe):
            return replace(held, version_id=version_id)
    return _from_stored(stored)


def _from_stored(stored: Any) -> HeldVersion:
    """A version only the version store keeps: its source and notes, no model."""
    return HeldVersion(
        design_id=str(stored.design_id), version_id=str(stored.version_id), number=stored.version_number,
        name=str(stored.design_id),
        recipe={
            "design_id": stored.design_id, "version": stored.version_number, "version_id": stored.version_id,
            "source_scad": stored.scad_source or "", "prompt": stored.prompt, "notes": stored.notes,
            "parameters": stored.parameters,
        },
        parent_version_id=str(stored.parent_version_id or ""),
        created_at=float(stored.created_at or 0.0),
    )


def name_on_this_computer(design_id: str) -> str | None:
    """The newest real name any version of *design_id* kept here carries
    (:func:`kiln.design_names.newest_name`): its library folder's versions
    first, then its history's.  ``None`` for a design with no name."""
    if not _here():
        return None
    from kiln.design_names import newest_name
    from kiln.history_vault import _design_folder

    try:
        folder = _design_folder(design_id)
        name = newest_name(library_versions(folder), design_id) if folder is not None and folder.is_dir() else None
        if name is not None:
            return name
    except Exception:  # noqa: BLE001 -- one place unread never hides the other
        logger.debug("design library not read", exc_info=True)
    try:
        vault = _history()
        if vault is None:
            return None
        try:
            rows = [vault.version(v) for v in vault.version_ids(design_id)]
        finally:
            vault.close()
        return newest_name([_from_history(row) for row in rows if row], design_id)
    except Exception:  # noqa: BLE001
        logger.debug("design history not read", exc_info=True)
        return None


def _under_its_name(versions: list[HeldVersion]) -> list[HeldVersion]:
    """*versions* with each one that was kept without a name carrying its
    design's, where the design has one."""
    from kiln.design_names import newest_name, own_name
    from kiln.design_recipe import is_a_piece

    of: dict[str, list[HeldVersion]] = {}
    for held in versions:
        of.setdefault(held.design_id, []).append(held)
    names = {design_id: newest_name(own, design_id) for design_id, own in of.items()}
    return [
        replace(held, name=names[held.design_id])
        if names[held.design_id] and own_name(held.name, held.design_id) is None and not is_a_piece(held.recipe)
        else held
        for held in versions
    ]


def _each_once(versions: Iterable[HeldVersion]) -> list[HeldVersion]:
    """*versions* with each kept once, the first place that has it answering.
    A design gives each number once, so one number of a design is one version."""
    ids: set[str] = set()
    numbers: set[tuple[str, int]] = set()
    kept: list[HeldVersion] = []
    for held in versions:
        if (held.version_id and held.version_id in ids) or (held.number and (held.design_id, held.number) in numbers):
            continue
        kept.append(held)
        if held.version_id:
            ids.add(held.version_id)
        if held.number:
            numbers.add((held.design_id, held.number))
    return kept


def versions_of(design_id: Any) -> list[HeldVersion]:
    """Every version of *design_id* kept on this computer, newest number
    first and each once, whichever places keep it."""
    if not isinstance(design_id, str) or not design_id.strip() or not _here():
        return []
    from kiln.history_vault import _design_folder, _open_version_store

    found: list[HeldVersion] = []
    try:
        folder = _design_folder(design_id)
        for held in library_versions(folder) if folder is not None and folder.is_dir() else []:
            found.append(
                held if held.version_id else replace(held, version_id=id_on_record(design_id, held.recipe) or "")
            )
    except Exception:  # noqa: BLE001 -- one place unread never hides the others
        logger.debug("design library not read", exc_info=True)
    try:
        vault = _history()
        if vault is not None:
            try:
                rows = (vault.version(v) for v in vault.version_ids(design_id))
                found.extend(_from_history(row) for row in rows if row)
            finally:
                vault.close()
    except Exception:  # noqa: BLE001
        logger.debug("design history not read", exc_info=True)
    try:
        store = _open_version_store()
        if store is not None:
            try:
                found.extend(_from_stored(v) for v in store.list_versions(design_id, limit=_EVERY))
            finally:
                store.close()
    except Exception:  # noqa: BLE001
        logger.debug("version store not read", exc_info=True)
    return sorted(_under_its_name(_each_once(found)), key=lambda h: (h.number, h.created_at), reverse=True)


#: More versions than any computer keeps: a read with a limit, asked for all.
_EVERY = 1_000_000


def search(words: str) -> list[HeldVersion]:
    """Every version on this computer whose name, prompt or notes hold
    *words*, any case, newest first and each once.  A design with no name is
    found by the words of its id too."""
    if not _here():
        return []
    from kiln.design_names import shown_as
    from kiln.history_vault import _open_version_store

    found: list[HeldVersion] = []
    try:
        for folder in _folders():
            found.extend(library_versions(folder))
    except Exception:  # noqa: BLE001 -- one place unread never hides the others
        logger.debug("design library not read", exc_info=True)
    try:
        vault = _history()
        if vault is not None:
            try:
                found.extend(_from_history(row) for row in vault.every_version())
            finally:
                vault.close()
    except Exception:  # noqa: BLE001
        logger.debug("design history not read", exc_info=True)
    try:
        store = _open_version_store()
        if store is not None:
            try:
                found.extend(_from_stored(v) for v in store.search_versions("", limit=_EVERY))
            finally:
                store.close()
    except Exception:  # noqa: BLE001
        logger.debug("version store not read", exc_info=True)
    wanted = str(words or "").lower()
    said = (
        h for h in _under_its_name(_each_once(found))
        if wanted in " ".join(str(t) for t in (h.name, shown_as(h.name, h.design_id), h.recipe.get("prompt"), h.recipe.get("notes")) if t).lower()
    )
    return sorted(said, key=lambda h: h.created_at, reverse=True)


def by_ref(ref: str) -> HeldVersion | None:
    """The version *ref* names: its id, or ``<design_id>:<number>``."""
    held = version(ref)
    if held is not None:
        return held
    design_id, colon, number = str(ref or "").rpartition(":")
    if not colon or not number.isdigit():
        return None
    return next((h for h in versions_of(design_id) if h.number == int(number)), None)


def design_of(version_id: Any) -> str | None:
    """The design a version belongs to, or ``None`` when no place knows it."""
    held = version(version_id)
    return held.design_id if held is not None else None


def newest_recipe(design_id: Any) -> dict[str, Any] | None:
    """What the newest version of *design_id* on this computer records: the
    design itself, never a piece of a split of it."""
    from kiln.design_recipe import is_a_piece

    whole = [h for h in versions_of(design_id) if h.recipe and not is_a_piece(h.recipe)]
    return max(whole, key=lambda h: (h.created_at, h.number)).recipe if whole else None


def newest_recipe_for_goal(goal_id: Any) -> dict[str, Any] | None:
    """The newest version saved for goal *goal_id*, whichever place keeps it."""
    if not isinstance(goal_id, str) or not goal_id.strip() or not _here():
        return None
    found: list[tuple[float, dict[str, Any]]] = []
    try:
        for _folder, versions in _library():
            found.extend((h.created_at, _whole(h).recipe) for h in versions if h.recipe.get("brief_id") == goal_id)
    except Exception:  # noqa: BLE001 -- one place unread never hides the other
        logger.debug("design library not read", exc_info=True)
    try:
        vault = _history()
        if vault is not None:
            try:
                recorded = vault.newest_recipe_for_goal(goal_id)
            finally:
                vault.close()
            if recorded:
                from kiln.history_vault import _created_at

                dated = _created_at(recorded, Path(os.devnull)) if recorded.get("created") else 0.0
                found.append((dated, recorded))
    except Exception:  # noqa: BLE001
        logger.debug("design history not read", exc_info=True)
    return max(found, key=lambda pair: pair[0])[1] if found else None
