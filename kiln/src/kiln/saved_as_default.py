"""A printer saved under ``default``, Kiln's own word for the active printer.

``default`` reaches whichever printer is active.  A printer saved under
that word, beside another printer that is the active one, is a different
machine from the one the word reaches, so nothing lists it and no call can
name it.  This module is the one place that case is read and settled:

* :func:`hidden` -- the saved entry, when it is another machine than the
  active printer.  Decided by the machines the two sets of settings point
  at (:func:`kiln.registry.saved_machine_key`), never by a name.
* :func:`name_it_at_start` -- gives that printer a name of its own, through
  the rename door (:func:`kiln.printer_rename.rename_printer`), under a lock
  one process holds at a time.  Whatever the door refuses is left exactly as
  it was.
* :func:`listing` -- what every reader that lists the person's printers
  adds: the printer still saved under the word, marked as needing a name,
  with the sentence that says so; and, once on each surface, the sentence
  that says Kiln named one.

A printer saved as ``default`` that IS the active printer is left as it is,
and nothing here speaks of it: its rename carries its records and can close
a standing permission, which is the person's to choose
(:mod:`kiln.printer_rename`).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Any

from kiln.cli_command import kiln_command
from kiln.printer_names import RESERVED_NAME

logger = logging.getLogger(__name__)

__all__ = ["hidden", "listing", "name_it_at_start", "needs_a_name_sentence", "row_for"]

#: Where the one-time sentence about a printer Kiln named waits, beside the
#: saved printers, and the lock that guards the naming.
_SAID_FILE = "printer_named.json"
_LOCK_FILE = "config.yaml.lock"

#: The surfaces that each say the one-time sentence once.
SURFACES = ("reply", "terminal")

#: How many numbered names are tried when the door finds a name taken.
_NAMES_TRIED = 5

#: The config files this process has already asked the rename door about.
_asked_here: set[str] = set()


def _config_path() -> Path:
    from kiln.cli.config import get_config_path

    return get_config_path()


def _saved(path: Path) -> dict[str, Any]:
    from kiln.cli.config import _read_config_file

    printers = _read_config_file(path).get("printers") or {}
    return printers if isinstance(printers, dict) else {}


def hidden(*, config_path: Path | None = None) -> dict[str, Any] | None:
    """The saved entry named ``default`` when it is a different machine
    from the active printer; ``None`` otherwise, and whenever either
    machine cannot be told.  Never on Kiln's servers.  Never raises."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return None
        entry = _saved(config_path or _config_path()).get(RESERVED_NAME)
        if not isinstance(entry, dict):
            return None
        from kiln import server as _srv

        own, active = _srv._saved_entry_machine_key(entry), _srv._default_machine_key()
        return dict(entry) if own and active and own != active else None
    except Exception:  # noqa: BLE001 -- a printer that cannot be read is not judged
        logger.debug("the printer saved as %r was not read", RESERVED_NAME, exc_info=True)
        return None


def _model_said(entry: dict[str, Any]) -> str:
    """The saved model as a person reads it, else ``printer``."""
    model = str(entry.get("printer_model") or "").strip()
    if not model:
        return "printer"
    try:
        from kiln.printers.bed_fit import catalog_printer_id, get_printer_display_name

        return get_printer_display_name(catalog_printer_id(model, typos=False)) or model
    except Exception:  # noqa: BLE001 -- the model as saved
        return model


def suggested_name(entry: dict[str, Any], taken: set[str]) -> str:
    """The name Kiln offers the printer saved as *entry*: its model's clean
    name (:func:`kiln.printer_names.default_printer_name`), numbered when a
    name in *taken* (lowercase) already has it."""
    from kiln.printer_names import default_printer_name

    base = default_printer_name(
        "", printer_type=str(entry.get("type") or entry.get("printer_type") or ""),
        printer_model=str(entry.get("printer_model") or "") or None,
    )
    name, n = base, 2
    while name.lower() in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def needs_a_name_sentence(entry: dict[str, Any], *, config_path: Path | None = None) -> str:
    """What a person is told about a printer still saved under the word."""
    taken = {str(n).lower() for n in _saved(config_path or _config_path())}
    command = kiln_command("rename-printer", RESERVED_NAME, suggested_name(entry, taken))
    return (
        f"Your {_model_said(entry)} is saved here under the name `{RESERVED_NAME}`. `{RESERVED_NAME}` is Kiln's "
        f"word for whichever printer is active, so this printer needs a name of its own: run `{command}`, "
        "with any name you like in place of the last word."
    )


def _named_sentence(note: dict[str, Any]) -> str:
    command = kiln_command("rename-printer", str(note.get("name") or ""), "NEW-NAME")
    return (
        f"Kiln gave your {note.get('model') or 'printer'}, which was saved under the name `{RESERVED_NAME}`, a "
        f"name of its own: `{note.get('name')}`. `{RESERVED_NAME}` is Kiln's word for whichever printer is "
        f"active. To give it another name, run `{command}`."
    )


def row_for(entry: dict[str, Any], *, config_path: Path | None = None) -> dict[str, Any]:
    """The row a list of printers carries for one still saved under the word."""
    row: dict[str, Any] = {"name": RESERVED_NAME, "needs_a_name": True}
    model = str(entry.get("printer_model") or "").strip()
    if model:
        row["printer_model"] = model
    row["note"] = needs_a_name_sentence(entry, config_path=config_path)
    return row


def listing(surface: str = "reply", *, config_path: Path | None = None) -> dict[str, Any]:
    """What a reader that lists the person's printers adds.

    ``{"rows": [...], "notes": [...], "named": ...}``: the row of a printer
    still saved under the word (:func:`row_for`), with its sentence in
    ``notes``, every time; and the sentence that says Kiln named a printer,
    in ``notes`` and with the printer's new name as ``named``
    (``{"name", "note"}``), the first time *surface* (one of
    :data:`SURFACES`) asks, and never again there.  Empty otherwise.  Never
    raises.
    """
    out: dict[str, Any] = {"rows": [], "notes": [], "named": None}
    try:
        path = config_path or _config_path()
        entry = hidden(config_path=path)
        if entry is not None:
            row = row_for(entry, config_path=path)
            out["rows"].append(row)
            out["notes"].append(row["note"])
        said = _say_once(path, surface)
        if said:
            out["notes"].append(said[1])
            out["named"] = {"name": said[0], "note": said[1]}
    except Exception:  # noqa: BLE001 -- a note never fails a list
        logger.debug("the note about a printer saved as %r was not built", RESERVED_NAME, exc_info=True)
    return out


# ---------------------------------------------------------------------------
# The one-time sentence, and the lock
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _locked(path: Path) -> Any:
    """Hold the naming lock beside the config file *path* for the block."""
    from kiln.file_lock import exclusive_file_lock

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(_LOCK_FILE), "a+b") as fh, exclusive_file_lock(fh):  # noqa: PTH123
        yield


def _read_said(path: Path) -> dict[str, Any] | None:
    try:
        note = json.loads(path.with_name(_SAID_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return note if isinstance(note, dict) and note.get("name") else None


def _write_said(path: Path, note: dict[str, Any]) -> None:
    target = path.with_name(_SAID_FILE)
    beside = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    beside.write_text(json.dumps(note), encoding="utf-8")
    os.replace(beside, target)


def _say_once(path: Path, surface: str) -> tuple[str, str] | None:
    """``(new name, sentence)`` about a printer Kiln named, the first time
    *surface* asks."""
    note = _read_said(path)
    if note is None or surface in (note.get("said") or []):
        return None
    with _locked(path):
        note = _read_said(path)
        if note is None or surface in (note.get("said") or []):
            return None
        note["said"] = [*(note.get("said") or []), surface]
        _write_said(path, note)
    return str(note["name"]), _named_sentence(note)


# ---------------------------------------------------------------------------
# Naming it at start
# ---------------------------------------------------------------------------


def _taken_names(path: Path) -> set[str]:
    names = {str(n).lower() for n in _saved(path)}
    with contextlib.suppress(Exception):
        from kiln import server as _srv

        names |= {str(n).lower() for n in _srv._get_registry().list_names()}
    return names


def _the_door_moves_only_the_entry(entry: dict[str, Any], path: Path) -> bool:
    """Whether the rename door would treat this printer as sharing the word
    with another: then it moves the saved entry alone, and carries no record
    and closes no permission."""
    if sum(isinstance(e, dict) for e in _saved(path).values()) > 1:
        return True
    from kiln.printer_rename import _another_machine_holds_the_word

    return _another_machine_holds_the_word(entry)


def _a_stop_stands_under_the_word() -> bool:
    """Whether an emergency stop is in force under :data:`RESERVED_NAME`.
    A stop record that cannot be read counts as one standing."""
    try:
        from kiln.emergency import StopReading, get_emergency_coordinator

        return get_emergency_coordinator().read_stop(RESERVED_NAME) is not StopReading.NOT_STOPPED
    except Exception:  # noqa: BLE001 -- unread is not the same as clear
        return True


def name_it_at_start(*, config_path: Path | None = None) -> dict[str, Any] | None:
    """Give the printer :func:`hidden` finds a name of its own, once.

    Runs under the naming lock, and reads the saved printers again once it
    holds it: a process that finds the printer already named does nothing.
    The rename itself is the rename door's, asked as an agent asks it, with
    the name :func:`suggested_name` gives and, when the door finds that name
    taken, the next numbered one.  The door's report on success, with
    ``said`` waiting for :func:`listing`; ``None`` when there was nothing to
    name or the door refused, in which case nothing was changed and
    :func:`listing` goes on showing the printer as needing a name.  While an
    emergency stop stands under the word, or the stop record cannot be read,
    the door is not asked at all.  Never raises.
    """
    try:
        path = config_path or _config_path()
        if str(path) in _asked_here or hidden(config_path=path) is None:
            return None
        # Once for each process: a door that refused is asked again at the
        # next start, never on every refresh of a running one.
        _asked_here.add(str(path))
        from kiln.printer_rename import RenameRefused, rename_printer
        from kiln.printers.engagement import internal_read

        # The door asks the printer whether it is printing.  That is Kiln's
        # own read at a start, never a person pointing Kiln at that printer,
        # so it is made as one and takes up nothing of what Kiln works with.
        with _locked(path), internal_read():
            entry = hidden(config_path=path)
            if entry is None or not _the_door_moves_only_the_entry(entry, path):
                return None
            if _a_stop_stands_under_the_word():
                # A stop filed under the word may be about this printer, and
                # stays under the word; a new name would step out from under it.
                logger.info("the printer saved as %r keeps that name: a stop stands under it, or may", RESERVED_NAME)
                return None
            taken = _taken_names(path)
            for _ in range(_NAMES_TRIED):
                name = suggested_name(entry, taken)
                try:
                    report = rename_printer(RESERVED_NAME, name, source="agent", config_path=path)
                except RenameRefused as refused:
                    if refused.code not in ("NAME_TAKEN", "NAME_FORMER"):
                        logger.info("the printer saved as %r keeps that name for now: %s", RESERVED_NAME, refused.message)
                        return None
                    taken.add(name.lower())
                    continue
                _write_said(path, {"name": name, "model": _model_said(entry), "said": []})
                logger.info("the printer saved as %r is now %r", RESERVED_NAME, name)
                return report
            return None
    except Exception:  # noqa: BLE001 -- a start never fails over a name
        logger.warning("naming the printer saved as %r did not finish", RESERVED_NAME, exc_info=True)
        return None
