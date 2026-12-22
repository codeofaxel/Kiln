"""Which door showed the person the thing they are signing off on.

The print gate accepts a preview token as proof that a preview happened;
this module records which KIND of preview it was, so the preference order
below is enforced:

* ``stage`` — the inline MCP Apps panel.  Evidence: this machine served a
  viewer payload for the file's bytes (the panel fetched it, or the
  geometry rode the result to a host that draws it).
* ``url`` — a hosted stage link the person can open.  Evidence: a link was
  issued for the file's bytes and has not expired.
* ``png`` — static renders.  The floor.  Evidence: a render happened, AND
  the stage was unavailable for a reason the server can name, AND the
  link door refused for a reason it recorded itself.

Every fact here is written by the door that did the thing (the panel's
fetch verb, the link issuer, the renderer), never by the caller of
``issue_preview_token``.  A caller says which door it used; this module
checks that claim against the record and refuses a claim the record does
not support.

The server that served the stage may not be the one issuing the token,
so the record lives under ``~/.kiln`` where every Kiln server on this
machine reads it, keyed by the file's content hash, so a re-sliced file
does not inherit the old sign-off.

A look counts only where it was shown.  Looks shown in an AI app count at
the app's doors; a look shown at a terminal counts for that terminal
command alone (:func:`shown_at_the_terminal`), and neither counts at the
other.

On the hosted deploy nothing is recorded and nothing is read: every door
reads as "no evidence", the same as a fresh install.

Evidence recorded for a design mesh counts for a slice made from it, via
the slice ledger (:mod:`kiln.monitor_twin`), and for nothing else.
Which file the stage draws for a given file is one answer,
:func:`stage_file_for`.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from kiln.drawable_mesh import DRAWABLE_MESH_SUFFIXES

logger = logging.getLogger(__name__)

DOOR_STAGE = "stage"
DOOR_URL = "url"
DOOR_PNG = "png"
DOORS: tuple[str, ...] = (DOOR_STAGE, DOOR_URL, DOOR_PNG)

#: How long a record vouches for a file.  A stage opened this morning does
#: not sign off a print started this evening; opening it again costs one
#: tool call, and the person gets to look at what is actually about to
#: print.  Longer than the token TTL on purpose: the token is the yes, the
#: evidence is what the yes was about.
EVIDENCE_TTL_S = 3600.0

#: The renderers whose still is the stage's own look — photographed from
#: the stage document, or painted to match it.  A raw OpenSCAD render is a
#: different picture (flat background, no plate, no stage lighting, and
#: not the part's own colors), so a person could approve a white part
#: from one that prints black.  Only these sign off; the rest are for
#: inspection.
STAGE_RENDERERS: tuple[str, ...] = ("stage", "stage_paint")

#: Per-door refusal codes, so an agent can branch without parsing prose.
CODE_UNKNOWN_DOOR = "PREVIEW_DOOR_UNKNOWN"
CODE_NOT_USED = "PREVIEW_DOOR_NOT_USED"
CODE_SKIPPED = "PREVIEW_DOOR_SKIPPED"
CODE_NOT_STAGEABLE = "NOT_STAGEABLE"

# The stage payload for a sliced file drawn from its own printed lines.
TOOLPATH_PAYLOAD_KIND = "kiln.toolpath.v1"
# What a stage document carries when it tells Kiln it drew a sliced file.
_STAGE_SAYS_DRAWN = "drawn_layers"

# What a person is told when a print file has no picture Kiln can show.
# One sentence, said the same at the stage door and at the gate.
NO_MODEL_REMEDY = (
    "Kiln can't show a sliced file this computer didn't slice yet. Give Kiln the "
    "model it came from, or slice it through Kiln here, and it can be shown and printed"
)

_MAX_ENTRIES = 256
_mem: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()

#: Where a look is shown: in an AI app, or at a terminal.
SHOWN_IN_APP = "app"
SHOWN_AT_TERMINAL = "terminal"
#: This program, so a terminal command counts only the looks it showed.
_THIS_PROGRAM = uuid.uuid4().hex
_shown_at: contextvars.ContextVar[str] = contextvars.ContextVar("kiln_look_shown_at", default=SHOWN_IN_APP)


@contextlib.contextmanager
def shown_at_the_terminal() -> Iterator[None]:
    """Inside this block, looks are recorded and counted as this terminal
    command's own: a look shown anywhere else does not count here, and one
    shown here counts nowhere else."""
    token = _shown_at.set(SHOWN_AT_TERMINAL)
    try:
        yield
    finally:
        _shown_at.reset(token)


def _door_key(door: str, where: str | None = None) -> str:
    """The key a look through *door* is kept under, for where it is shown."""
    return door if (where or _shown_at.get()) == SHOWN_IN_APP else f"{door}@{SHOWN_AT_TERMINAL}"


def _counts_here(facts: dict[str, Any] | None, where: str) -> dict[str, Any] | None:
    """*facts*, a look kept under *where*'s key, when it may count there."""
    if where == SHOWN_AT_TERMINAL and isinstance(facts, dict) and facts.get("program") != _THIS_PROGRAM:
        return None
    return facts

_MESH_SUFFIXES = DRAWABLE_MESH_SUFFIXES

#: Print files that carry no model at all, only toolpaths.
_GCODE_SUFFIXES = frozenset({".gcode", ".gco", ".bgcode"})


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def _ledger_path() -> Path:
    home = Path(os.environ.get("KILN_HOME", "").strip() or (Path.home() / ".kiln"))
    return home / "preview_evidence.json"


def _shared_disk() -> bool:
    """True on the hosted multi-tenant deploy, where the ledger is skipped.

    Called at each door's entry, outside the best-effort ``try`` blocks, so
    the skip is a decision the door makes and never something a broad
    handler swallows.
    """
    from kiln.runtime_env import is_hosted_multitenant

    return is_hosted_multitenant()


def _file_hash(path: str | os.PathLike[str] | None) -> str | None:
    """The gate's own content hash, or ``None`` for a file that is not there."""
    if not path:
        return None
    try:
        from kiln.preview_gate import hash_file

        digest = hash_file(str(path))
    except Exception:  # noqa: BLE001
        return None
    return None if digest.startswith("NO_FILE:") else digest


def _look_hash(path: str | os.PathLike[str] | None, plate_number: int | None = None) -> str | None:
    """What a look at *path* is kept under.  A look covers what it showed:
    the file's bytes, or, for an archive that holds several plates, the bytes
    of the one plate (:mod:`kiln.print_plate`).  A look nobody named a plate
    for counts for the plate a start prints when it names none, and for no
    other.  ``None`` for a file, or a plate, that is not there."""
    if not path:
        return None
    from kiln.print_plate import plate_file, plate_that_prints

    plate = plate_that_prints(path, plate_number)
    return _file_hash(path if plate is None else plate_file(path, plate))


def _read_ledger() -> dict[str, dict[str, Any]]:
    try:
        entries = json.loads(_ledger_path().read_text(encoding="utf-8"))
        return entries if isinstance(entries, dict) else {}
    except Exception:  # noqa: BLE001 — a corrupt ledger is an empty ledger
        return {}


def _write_ledger(entries: dict[str, dict[str, Any]]) -> None:
    """Atomic, private, bounded.  Never raises: evidence that cannot be
    written is a refused token later, not a failed preview now."""
    try:
        import tempfile

        path = _ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        while len(entries) > _MAX_ENTRIES:
            oldest = min(entries, key=lambda k: entries[k].get("touched", 0.0))
            entries.pop(oldest, None)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".preview_evidence_")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(entries, fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except Exception:  # noqa: BLE001
        logger.debug("preview evidence ledger write skipped", exc_info=True)


def _entry(digest: str) -> dict[str, Any] | None:
    """The record for these bytes: this process's copy first, then the
    ledger a sibling server may have written."""
    with _lock:
        hit = _mem.get(digest)
    if hit is not None:
        return hit
    hit = _read_ledger().get(digest)
    if isinstance(hit, dict):
        with _lock:
            _mem[digest] = hit
        return hit
    return None


def _update(digest: str, path: str, key: str, facts: dict[str, Any]) -> None:
    with _lock:
        entries = _read_ledger()
        entry = dict(entries.get(digest) or _mem.get(digest) or {})
        entry["path"] = os.path.abspath(path)
        entry["touched"] = time.time()
        entry[key] = facts
        entries[digest] = entry
        _mem[digest] = entry
        _write_ledger(entries)


# ---------------------------------------------------------------------------
# Recording — called by the doors, never by the caller
# ---------------------------------------------------------------------------


def record(
    door: str, file_path: str | os.PathLike[str], *, plate_number: int | None = None, **facts: Any,
) -> str | None:
    """Note that *door* actually showed *file_path*, or plate *plate_number*
    of an archive that holds several.  Returns the hash it was recorded
    under, or ``None`` when the file could not be hashed.
    Never raises.  Records nothing on the hosted deploy."""
    if _shared_disk():
        return None
    try:
        if door not in DOORS:
            return None
        digest = _look_hash(file_path, plate_number)
        if not digest:
            return None
        where = _shown_at.get()
        mark = {"program": _THIS_PROGRAM} if where == SHOWN_AT_TERMINAL else {}
        _update(digest, str(file_path), _door_key(door, where), {"at": time.time(), **facts, **mark})
        return digest
    except Exception:  # noqa: BLE001
        logger.debug("preview evidence not recorded", exc_info=True)
        return None


def withdraw(
    door: str, file_path: str | os.PathLike[str], *, token: str, plate_number: int | None = None,
) -> bool:
    """Take back the look *door* recorded for *file_path* under the panel
    *token*: the panel says it never drew it.  A look recorded since, by
    another panel or another door, stands.  Never raises."""
    if _shared_disk():
        return False
    try:
        digest = _look_hash(file_path, plate_number)
        key = _door_key(door)
        with _lock:
            entries = _read_ledger()
            entry = dict(entries.get(digest) or _mem.get(digest) or {}) if digest else {}
            if not token or (entry.get(key) or {}).get("token") != token:
                return False
            del entry[key]
            entries[digest] = _mem[digest] = entry
            _write_ledger(entries)
        return True
    except Exception:  # noqa: BLE001
        logger.debug("preview evidence not withdrawn", exc_info=True)
        return False


def record_url_refusal(
    file_path: str | os.PathLike[str], reason: str, *, plate_number: int | None = None,
) -> None:
    """The link door tried and could not: say why, in its own words.

    This is what lets a PNG-only sign-off be honest — the caller cannot
    assert "the link failed"; the link door has to have said so."""
    if _shared_disk():
        return
    try:
        digest = _look_hash(file_path, plate_number)
        if digest:
            _update(digest, str(file_path), "url_refusal", {"at": time.time(), "reason": reason})
    except Exception:  # noqa: BLE001
        logger.debug("preview link refusal not recorded", exc_info=True)


#: The key a person's "I could not see it" is kept under, per file.
NOT_SEEN = "stage_not_seen"


def record_not_seen(file_path: str | os.PathLike[str], *, plate_number: int | None = None) -> None:
    """The person said the inline panel did not show *file_path*.

    While this stands (as long as any record, :data:`EVIDENCE_TTL_S`) a
    panel's fetch does not count as a look at these bytes: a panel can
    fetch and still show the person nothing.  The browser link or the still
    is the door.  Never raises.  Records nothing on the hosted deploy."""
    if _shared_disk():
        return
    try:
        digest = _look_hash(file_path, plate_number)
        if digest:
            _update(digest, str(file_path), NOT_SEEN, {"at": time.time()})
    except Exception:  # noqa: BLE001
        logger.debug("not-seen word not recorded", exc_info=True)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def design_mesh_for(file_path: str | os.PathLike[str]) -> str | None:
    """The mesh this machine sliced *file_path* from, if the slice ledger
    knows one and it is still on disk.  ``None`` for a mesh itself, a file
    Kiln did not slice, or the hosted server (whose ledger is nobody's)."""
    return design_entry_for(file_path)[0]


def design_entry_for(file_path: str | os.PathLike[str]) -> tuple[str | None, str | None]:
    """``(mesh, cad_file)``: :func:`design_mesh_for`'s mesh, and -- when
    that mesh is Kiln's mesh of a STEP file the slicer read -- that STEP
    file.  Each is ``None`` when the ledger has none or it is no longer on
    disk."""
    if _shared_disk():
        return None, None
    try:
        from kiln.monitor_twin import sliced_entry_for

        entry = sliced_entry_for(os.path.basename(str(file_path)))
        if not entry:
            return None, None
        here = os.path.abspath(str(file_path))

        def _on_disk(value: Any) -> str | None:
            if not (isinstance(value, str) and value and os.path.isfile(value)):
                return None
            found = os.path.abspath(value)
            return found if found != here else None

        return _on_disk(entry.get("input")), _on_disk(entry.get("source"))
    except Exception:  # noqa: BLE001
        logger.debug("design mesh not resolved", exc_info=True)
    return None, None


def _extras_clause(staged: str) -> str:
    """Whether the stage will lay the slice's own additions around the
    drawn file, as the tail of a :func:`stage_file_for` clause.  Asked of
    the plate door that attaches them, never assumed."""
    try:
        from kiln.stage_plate import resolve_sliced_gcode

        if resolve_sliced_gcode(staged):
            return ", with the slicer's skirt, brim and prime tower under EXTRAS"
    except Exception:  # noqa: BLE001 — a sentence, never a failure
        logger.debug("slice extras not resolved", exc_info=True)
    return "; its skirt, brim and prime tower aren't drawn, because this machine has no record of that slice"


def stage_draws_sliced_files() -> bool:
    """Whether the stage on this computer can draw a sliced file from its
    own printed lines.

    Read from the stage document this computer holds: a file is only ever
    called shown by a stage that can draw it.  Never raises.
    """
    try:
        from kiln import local_stage, stage_cache

        if not local_stage.enabled():
            return False
        document = stage_cache.document()
        return bool(document) and TOOLPATH_PAYLOAD_KIND in document and _STAGE_SAYS_DRAWN in document
    except Exception:  # noqa: BLE001 -- no stage is the ordinary case
        return False


_PRINTING_MOVE = re.compile(
    r"^\s*G0*[123]\b(?=[^;]*\b[XY]-?[\d.])[^;]*\bE(?!-)(?!0*\.?0*(?:\s|;|$))[\d.]",
    re.IGNORECASE,
)


def sliced_file_prints_something(file_path: str | os.PathLike[str]) -> bool:
    """Whether the sliced file at *file_path* lays down any plastic: at least
    two moves that travel and feed.  A file that only heats or homes, and a
    file that is not G-code at all, has no print to show.  Never raises."""
    try:
        from kiln import binary_gcode

        with binary_gcode.text_file(file_path) as text_path:
            if not text_path:
                return False
            found = 0
            with open(text_path, encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if _PRINTING_MOVE.match(line):
                        found += 1
                        if found >= 2:
                            return True
        return False
    except Exception:  # noqa: BLE001 -- an unreadable file shows nothing
        return False


def _lines_readable(path: str | os.PathLike[str], suffix: str) -> bool:
    """Whether the printed lines of the file at *path* can be read in full:
    always tried for G-code; an archive with several plates, a plate packed
    in a way Kiln does not unpack, or one past the size Kiln reads, cannot
    be, and is refused as carrying no model of its own."""
    if suffix != ".3mf":
        return True
    from kiln import binary_gcode

    with binary_gcode.text_file(path) as text_path:
        return bool(text_path)


def _drawn_from_lines(path: str | os.PathLike[str]) -> bool:
    from kiln.stage_link import drawn_from_lines

    return drawn_from_lines(path)


def stage_file_for(
    file_path: str | os.PathLike[str], plate_number: int | None = None,
) -> tuple[str | None, str]:
    """Which file Kiln's stage draws for *file_path*, and what that is, in a
    clause — or ``None`` and why the stage cannot draw it.

    * A mesh — an STL, an OBJ, a 3MF with no print inside — is drawn as
      itself.
    * A sliced print archive (``.gcode.3mf``) is drawn as the model it
      carries; the still door and the link door show the same object.
    * An archive whose model is only Kiln's placeholder, and a raw G-code
      file, are drawn as the mesh this machine sliced them from, while the
      slice ledger still knows it (:func:`design_mesh_for`), never as the
      placeholder.
    * A raw G-code file with no mesh on record, and an archive whose model
      is only a placeholder with none on record, are drawn from their
      printed lines, where this computer's stage can draw those
      (:func:`stage_draws_sliced_files`).
    * An archive of several plates is drawn as the plate that prints
      (*plate_number*, else plate 1), from that plate's printed lines.

    Staging the STL that ``extract_model_from_3mf`` wrote is not evidence
    for the print file; staging the archive itself signs it off.
    """
    staged, why, _no_model = _resolve_stage_file(file_path, plate_number)
    return staged, why


def _resolve_stage_file(
    file_path: str | os.PathLike[str], plate_number: int | None = None,
) -> tuple[str | None, str, bool]:
    """:func:`stage_file_for`'s answer, plus whether the refusal is the one
    for a print file with no model and no record of the mesh behind it."""
    path = os.path.abspath(str(file_path))
    name = os.path.basename(path)
    if not os.path.isfile(path):
        return None, f"{name} is not on this machine", False
    from kiln.print_plate import plate_file, plate_that_prints, plate_words, plates_in

    plate = plate_that_prints(path, plate_number)
    if plate is not None:
        own = plate_file(path, plate)
        if own is None:
            return None, f"{name} holds {len(plates_in(path))} plates and no plate {plate}", False
        which = plate_words(path, plate)
        if not sliced_file_prints_something(own):
            return None, f"{which} lays down no plastic, so there is no print to show", False
        if not stage_draws_sliced_files():
            return None, f"{which} is drawn from its printed lines, which the stage on this computer can't draw", False
        return own, f"{which}, drawn from its printed lines", False
    suffix = Path(path).suffix.lower()
    from kiln.printers.bambu_3mf import carries_placeholder_model

    if suffix in _MESH_SUFFIXES and not (suffix == ".3mf" and _drawn_from_lines(path)):
        if name.lower().endswith(".gcode.3mf"):
            return path, f"the model inside {name}, the file going to the printer" + _extras_clause(path), False
        return path, f"{name} itself", False
    if suffix == ".3mf" and not carries_placeholder_model(path):
        carried = "a model that is not what its plate prints"
    elif suffix == ".3mf":
        carried = (
            "no model of its own (Kiln writes a 1 mm placeholder cube there when it "
            "wraps G-code sliced from an STL)"
        )
    elif suffix in _GCODE_SUFFIXES:
        carried = "no model, only toolpaths"
    elif suffix == ".scad":
        return None, (
            f"{name} is OpenSCAD source, which the stage draws once it is compiled: "
            "compile_scad opens the stage on the result"
        ), False
    else:
        return None, f"the stage draws STL, OBJ, 3MF, glTF and PLY files, and print files Kiln sliced, not {name}", False
    mesh, source = design_entry_for(path)
    if mesh and Path(mesh).suffix.lower() in _MESH_SUFFIXES:
        drawn = (
            f"Kiln's mesh of {os.path.basename(source)}, the CAD file this machine sliced {name} from"
            if source
            else f"{os.path.basename(mesh)}, the mesh this machine sliced {name} from"
        )
        return mesh, f"{drawn} ({name} carries {carried})" + _extras_clause(mesh), False
    if _drawn_from_lines(path) and stage_draws_sliced_files() and _lines_readable(path, suffix):
        if not sliced_file_prints_something(path):
            return None, f"{name} lays down no plastic, so there is no print to show", False
        drawn_from = "the G-code inside it" if suffix == ".3mf" else "the sliced file itself"
        return path, f"the printed lines of {name}, layer by layer, drawn from {drawn_from}", False
    return None, (
        f"{name} carries {carried}, and this machine has no record of the mesh it was "
        f"sliced from. {NO_MODEL_REMEDY}"
    ), True


def name_stage_file(response: dict[str, Any], *, print_file: str | None = None) -> dict[str, Any]:
    """Point a slice door's result at what the stage draws for the file it
    wrote, in place, and return it.

    One resolver decides for every door (:func:`stage_file_for`): the
    print file when it carries the model, the design mesh the ledger joins
    it to when it does not, and what the runner named when neither.
    """
    target = print_file or response.get("output_path")
    if isinstance(target, str) and target:
        staged, _why = stage_file_for(target)
        if staged:
            response["stage_mesh_path"] = staged
    return response


def _fresh(facts: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(facts, dict):
        return None
    at = facts.get("at")
    if not isinstance(at, (int, float)) or time.time() - at > EVIDENCE_TTL_S:
        return None
    return facts


def evidence_for(
    file_path: str | os.PathLike[str], plate_number: int | None = None, *, shown_at: str | None = None,
) -> dict[str, Any]:
    """Everything on record for *file_path*, its design mesh included; for an
    archive of several plates, what is on record for the plate that prints
    (*plate_number*, else plate 1).

    Each door key holds the freshest record from the file itself or from
    the mesh it was sliced from, or ``None``.  Stale records read as
    absent — see :data:`EVIDENCE_TTL_S`.  The looks are those shown where
    this is asked (*shown_at*, else :func:`shown_at_the_terminal` or an app).
    """
    where = shown_at or _shown_at.get()
    from kiln.print_plate import FIRST_PLATE, plate_that_prints

    path = str(file_path)
    design_mesh, design_source = design_entry_for(path)
    if plate_that_prints(path, plate_number) not in (None, FIRST_PLATE):
        # A mesh on record says nothing about another plate of the archive.
        design_mesh = design_source = None
    out: dict[str, Any] = {
        "file": os.path.basename(path),
        "file_hash": _file_hash(path),
        "design_mesh": design_mesh,
        DOOR_STAGE: None,
        DOOR_URL: None,
        DOOR_PNG: None,
        "url_refusal": None,
        NOT_SEEN: None,
    }
    if _shared_disk():
        return out
    sources: list[dict[str, Any]] = []
    shown = _look_hash(path, plate_number)
    own = _entry(shown) if shown else None
    if own:
        sources.append(own)
    # The STEP file a slice was read from counts as well as Kiln's mesh of
    # it: a look at either was a look at the part.
    for design in (design_mesh, design_source):
        if not design:
            continue
        design_hash = _file_hash(design)
        design_entry = _entry(design_hash) if design_hash else None
        if design_entry:
            sources.append(design_entry)
    for key in (DOOR_STAGE, DOOR_URL, DOOR_PNG, "url_refusal"):
        kept = key if key == "url_refusal" else _door_key(key, where)
        for src in sources:
            facts = _fresh(src.get(kept))
            if kept != key:
                facts = _counts_here(facts, where)
            if facts and (out[key] is None or facts["at"] > out[key]["at"]):
                out[key] = facts
    for src in sources:
        said = _fresh(src.get(NOT_SEEN))
        if said and (out[NOT_SEEN] is None or said["at"] > out[NOT_SEEN]["at"]):
            out[NOT_SEEN] = said
    if out[NOT_SEEN] is not None:
        # The person's word outranks the panel's fetch, whichever came last:
        # the panel a result opens fetches again by itself.
        out[DOOR_STAGE] = None
    return out


def still_shown_in_an_app(file_path: str | os.PathLike[str], plate_number: int | None = None) -> dict[str, Any] | None:
    """The freshest still in the stage's own look that an AI app on this
    computer showed of *file_path* (or its plate *plate_number*), whose
    picture is still here, or ``None``.  At a terminal it is no look until
    the terminal has shown it."""
    facts = evidence_for(file_path, plate_number, shown_at=SHOWN_IN_APP).get(DOOR_PNG)
    if isinstance(facts, dict) and facts.get("renderer") in STAGE_RENDERERS and os.path.isfile(
        str(facts.get("picture") or "")
    ):
        return facts
    return None


def stage_unavailable_reason(
    file_path: str | os.PathLike[str], *, host_renders: bool | None,
    panel_proven: bool | None = None, plate_number: int | None = None,
) -> str | None:
    """Why the inline stage cannot show *file_path* right now — or ``None``
    when it can, which is the answer that refuses a PNG-only sign-off.

    *host_renders* is what the connected host declared (or proved by
    reading the stage document).  ``None`` means nobody asked — a CLI
    process, say — and reads as "no panel", because there is none.

    *panel_proven* is whether a panel has actually fetched geometry from
    this server since it started (:func:`kiln.local_stage.panel_proven`).
    ``False`` reads as no panel, whatever the host declared; ``None``
    means the caller did not look, and the declaration stands.

    Whether the stage can draw the file at all is :func:`stage_file_for`'s
    answer, the one the stage door itself acts on.
    """
    try:
        from kiln import local_stage

        if not local_stage.enabled():
            return "the inline stage is switched off on this install (KILN_NO_LOCAL_STAGE)"
    except Exception:  # noqa: BLE001
        return "the inline stage is not installed here"
    if not host_renders:
        return "this host draws no MCP Apps panel"
    if panel_proven is False:
        return (
            "this host declared the MCP Apps panel, but no panel has fetched "
            "geometry from this server since it started — a host holding a "
            "tool list cached before a restart_server draws none; reconnect "
            "the Kiln MCP server in the host, or open a new chat"
        )
    if evidence_for(file_path, plate_number).get(NOT_SEEN) is not None:
        return (
            f"the person said this app's panel did not show {os.path.basename(str(file_path))}"
        )
    staged, why = stage_file_for(file_path, plate_number)
    return None if staged else why


# ---------------------------------------------------------------------------
# Judging a claim
# ---------------------------------------------------------------------------


def _refusal(message: str, code: str) -> dict[str, str]:
    return {"message": message, "code": code}


def _age(facts: dict[str, Any]) -> str:
    return f"{int(time.time() - facts['at'])}s ago"


def judge(
    file_path: str | os.PathLike[str], door: str, *, host_renders: bool | None,
    panel_proven: bool | None = None, plate_number: int | None = None,
) -> tuple[dict[str, str] | None, dict[str, Any]]:
    """Check a caller's claim that *door* previewed *file_path*, or plate
    *plate_number* of an archive that holds several.

    Returns ``(refusal, verdict)``.  ``refusal`` is ``None`` when the claim
    holds; otherwise a ``{message, code}`` whose message tells an agent,
    in one sentence, what to do next.  ``verdict`` carries the door, the
    evidence relied on, and — for a PNG sign-off — why each better door
    was unavailable, in the server's words.
    """
    path = str(file_path)
    name = os.path.basename(path) or path
    verdict: dict[str, Any] = {"door": door, "evidence": {}, "skipped": {}}
    if door not in DOORS:
        return _refusal(
            "issue_preview_token needs door='stage', 'url' or 'png': the inline stage "
            "first, the viewer link (url) if this host draws no panel, and PNG renders "
            "only when neither is possible.",
            CODE_UNKNOWN_DOOR,
        ), verdict

    from kiln.print_plate import FIRST_PLATE, plate_that_prints, plates_in

    plate = plate_that_prints(path, plate_number)
    ev = evidence_for(path, plate)
    verdict["evidence"] = {
        "file_hash": ev["file_hash"],
        "design_mesh": ev["design_mesh"],
    }
    if ev["file_hash"] is None:
        return _refusal(
            f"{name} is not on this machine, so nothing can be verified about its preview; "
            "issue the token from the local file that was shown.",
            CODE_NOT_USED,
        ), verdict

    # Every sentence below names the plate, and the call that shows it.
    of_plate = f", plate_number={plate}" if plate not in (None, FIRST_PLATE) else ""
    with_plate = f"plate_number={plate} and " if of_plate else ""
    if plate is not None:
        if plate not in plates_in(path):
            return _refusal(f"{name} holds {len(plates_in(path))} plates and no plate {plate}.", CODE_NOT_USED), verdict
        verdict["plate_number"] = plate
        name = f"plate {plate} of {name}"

    # A print file with no model, sliced somewhere else, has no picture at
    # any door: the stage refuses it and the still door does not read it.
    # Said here, so no door's refusal points at one that refuses in turn.
    _staged, _why, no_model = _resolve_stage_file(path, plate)
    if no_model and ev[DOOR_STAGE] is None and ev[DOOR_URL] is None and ev[DOOR_PNG] is None:
        return _refusal(f"{name} can't be approved for printing: {NO_MODEL_REMEDY}.", CODE_NOT_STAGEABLE), verdict

    # A sliced file drawn from its own lines is shown on the panel, through
    # the browser link, or in a photograph of the stage.  Where this host
    # draws no panel, the link was refused and no photograph was taken, no
    # door is left: said once, with what works, in place of a sentence that
    # names a door that cannot open.
    if (
        (_staged is not None and plate is not None or _staged == os.path.abspath(path) and _drawn_from_lines(path))
        and ev[DOOR_STAGE] is None
        and (ev[DOOR_PNG] is None or ev[DOOR_PNG].get("renderer") not in STAGE_RENDERERS)
        and ev["url_refusal"] is not None
        and not _live_link(ev[DOOR_URL])
        and stage_unavailable_reason(
            path, host_renders=host_renders, panel_proven=panel_proven, plate_number=plate,
        ) is not None
    ):
        from kiln.stage_link import refusal_sentence

        return _refusal(
            f"{name} can't be shown here: this app draws no 3D panel, and no browser link "
            f"could be issued: {refusal_sentence(ev['url_refusal'].get('reason'))}. Open it in an "
            "app that draws Kiln's 3D stage, give Kiln the model it came from, or slice it "
            "through Kiln here.",
            CODE_NOT_STAGEABLE,
        ), verdict

    # The door is named: an existing file reaches the stage only through
    # show_on_stage, and a sentence that says "open the stage" without
    # saying how sends an agent to the link door.
    stage_line = (
        f"call show_on_stage(file_path{of_plate}) on {name} so Kiln's inline 3D stage opens and "
        f"the panel fetches its geometry, then call issue_preview_token again with {with_plate}"
        "door='stage'"
    )
    # The link door is the stage's own result: show_on_stage carries a
    # viewer_url on a host that draws no panel, while this machine is
    # signed in.  The MCP visualize_model takes no share_link argument, so
    # naming that spelling sends an agent into an "unknown argument"
    # refusal.
    url_line = (
        f"call show_on_stage(file_path{of_plate}) on {name} — on a host that draws no panel its "
        "result carries a viewer_url while this machine is signed in — hand the user "
        f"that link, then call issue_preview_token again with {with_plate}door='url'; on a host "
        f"whose panel the person cannot see, show_on_stage(file_path{of_plate}, browser_link=True) "
        "hands a fresh link"
    )
    not_seen_line = (
        f"the person said this app's panel did not show {name}, so a panel's fetch does "
        f"not count for it for now: call show_on_stage(file_path{of_plate}, browser_link=True), hand "
        f"the user its viewer_url, then call issue_preview_token again with {with_plate}door='url'"
    )

    if door == DOOR_STAGE:
        if ev[NOT_SEEN] is not None:
            return _refusal(f"{not_seen_line[0].upper()}{not_seen_line[1:]}.", CODE_NOT_USED), verdict
        if ev[DOOR_STAGE] is None:
            stale = _stale_note(path, DOOR_STAGE, plate)
            return _refusal(
                f"No inline stage payload has been served for {name}{stale}: {stage_line}; "
                "if this host draws no panel, issue the link instead (door='url').",
                CODE_NOT_USED,
            ), verdict
        verdict["evidence"][DOOR_STAGE] = ev[DOOR_STAGE]
        return None, verdict

    if door == DOOR_URL:
        link = ev[DOOR_URL]
        if link is None:
            stale = _stale_note(path, DOOR_URL, plate)
            return _refusal(f"No viewer link has been issued for {name}{stale}: {url_line}.", CODE_NOT_USED), verdict
        expires_at = link.get("expires_at")
        if isinstance(expires_at, (int, float)) and expires_at <= time.time():
            return _refusal(
                f"The viewer link for {name} has expired: issue a fresh one — {url_line}.",
                CODE_NOT_USED,
            ), verdict
        verdict["evidence"][DOOR_URL] = link
        return None, verdict

    # door == DOOR_PNG — the floor, and only when the floor is all there is.
    if ev[DOOR_STAGE] is not None:
        return _refusal(
            f"The inline stage was already served for {name} ({_age(ev[DOOR_STAGE])}); "
            f"call issue_preview_token again with {with_plate}door='stage' — PNG renders are the "
            "fallback, not the record. If the person could not see the panel, call "
            f"show_on_stage(file_path{of_plate}, browser_link=True) instead: it hands a browser link "
            "and the panel's fetch stops counting for this file.",
            CODE_SKIPPED,
        ), verdict
    link = ev[DOOR_URL]
    if link is not None and (
        not isinstance(link.get("expires_at"), (int, float)) or link["expires_at"] > time.time()
    ):
        return _refusal(
            f"A viewer link is live for {name}; hand the user its viewer_url and call "
            f"issue_preview_token again with {with_plate}door='url'.",
            CODE_SKIPPED,
        ), verdict
    no_stage = stage_unavailable_reason(
        path, host_renders=host_renders, panel_proven=panel_proven, plate_number=plate,
    )
    if no_stage is None:
        return _refusal(
            f"PNG renders are the last resort and the inline 3D stage is available on this "
            f"host: {stage_line}.",
            CODE_SKIPPED,
        ), verdict
    refusal = ev["url_refusal"]
    if refusal is None:
        return _refusal(
            f"No link attempt is on record for {name}: {url_line}; when it returns no "
            "viewer_url the reason is recorded and door='png' is then accepted.",
            CODE_SKIPPED,
        ), verdict
    if ev[DOOR_PNG] is None:
        return _refusal(
            f"No PNG render is on record for {name}: call visualize_model(file_path{of_plate}) and "
            f"show the user the renders, then call issue_preview_token again with {with_plate}door='png'.",
            CODE_NOT_USED,
        ), verdict
    if ev[DOOR_PNG].get("renderer") not in STAGE_RENDERERS:
        return _refusal(
            f"The render on record for {name} is the raw {ev[DOOR_PNG].get('renderer') or 'unknown'} "
            "render, which is inspection-only: the sign-off still is the stage's own look, so "
            "re-run visualize_model where the stage document is cached and a browser or the "
            "painter is available, or hand the user a link (door='url').",
            CODE_NOT_USED,
        ), verdict
    from kiln.stage_link import refusal_sentence

    verdict["skipped"] = {
        DOOR_STAGE: no_stage,
        DOOR_URL: refusal_sentence(refusal.get("reason")),
    }
    verdict["evidence"][DOOR_PNG] = ev[DOOR_PNG]
    return None, verdict


def _live_link(link: dict[str, Any] | None) -> bool:
    """Whether a viewer link on record can still be opened."""
    if link is None:
        return False
    expires_at = link.get("expires_at")
    return not isinstance(expires_at, (int, float)) or expires_at > time.time()


def _stale_note(path: str, door: str, plate_number: int | None = None) -> str:
    """" (last served Ns ago)" when a record exists but has aged out, so
    the refusal says re-open rather than implying nothing ever happened."""
    digest = _look_hash(path, plate_number)
    entry = _entry(digest) if digest else None
    where = _shown_at.get()
    facts = _counts_here((entry or {}).get(_door_key(door, where)), where)
    if isinstance(facts, dict) and isinstance(facts.get("at"), (int, float)):
        return f" in the last hour (last {_age(facts)})"
    return ""


def _reset_for_tests() -> None:
    with _lock:
        _mem.clear()
