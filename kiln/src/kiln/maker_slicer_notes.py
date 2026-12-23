"""What Kiln tells a person whose printer it slices for more than one nozzle
while that printer's maker's slicer is missing or too old on this computer,
and a person whose print is made without the printer's own routines.

Such a print is never refused for it: it is sliced for one nozzle, with
filament swaps (:mod:`kiln.maker_slicer`).  This module owns the words and
how often they are said, so every door says the same thing:

* **The slice** (:func:`after_slice`): every such slice says it was sliced
  for one nozzle and how many filament swaps the sliced file makes, read
  from the file.  The line naming the slicer to install or update is said
  the first time on a printer, then only on a print of
  :data:`SWAPS_WORTH_SAYING` swaps or more.  A slice that prints a plate of
  several colors in one leads with that, and names the slicer every time.
  The first slice for more than one nozzle after a slice for one says
  "Using both nozzles now." once.
* **The print approval** (:func:`colors_row` of :func:`colors_facts`):
  a print of a file sliced that way in fewer colors than its plate says so
  ("one color") in the person's approval.
* **Setting up** (:func:`setup_line`): when a printer is added, or its owner
  records a second nozzle as fitted, one line, once per printer.
* **The checkup** (:func:`doctor_row`): a status row, every run.
* **A print without the printer's own routines** (:func:`after_layer_routines`):
  a slice for one nozzle made by a slicer other than the printer's maker's
  has no time-lapse step.  It says so, with what adds it, the first time on
  a printer and again when what adds it changes.

Kiln never installs a slicer.  It names the maker's page and, on a Mac with
Homebrew, the command (:func:`kiln.maker_slicer.install_words`); an agent may
offer that command and runs it only on the person's yes.  The slicer is free,
so nothing here names a plan.

What was said is kept per printer model in ``~/.kiln/maker_slicer_notes.json``
on the person's own computer.  On Kiln's shared server nothing is read or
written, and the slicer line is never said: a server's slicer is not the
person's to install.  Never raises into a slice: a note never costs one.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: A print with this many filament swaps or more names the slicer that would
#: use every nozzle again, however often it was said before.
SWAPS_WORTH_SAYING = 20

#: Said once, on the first slice for more than one nozzle after a slice for one.
BOTH_NOW = "Using both nozzles now."

_lock = threading.Lock()


def store_path() -> Path:
    # Resolved at call time so a moved HOME (tests, sandboxes) is honored.
    return Path.home() / ".kiln" / "maker_slicer_notes.json"


def _hosted() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- an unknown posture keeps no record
        return True


def _load() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}


def _save(data: Mapping[str, Any]) -> None:
    path = store_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"), sort_keys=True)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _note(printer: str, **changes: Any) -> dict[str, Any]:
    """The kept entry for *printer* before *changes*, with *changes* kept.
    Never raises; nothing is kept on the shared server."""
    if _hosted():
        return {}
    try:
        with _lock:
            data = _load()
            before = dict(data.get(printer) or {})
            if changes:
                data[printer] = {**before, **changes}
                _save(data)
            return before
    except Exception:  # noqa: BLE001 -- a note never costs what it rides on
        logger.debug("maker slicer note not kept for %s", printer, exc_info=True)
        return {}


def _nozzles_words(count: int) -> tuple[str, str, str]:
    """``("two nozzles", "both nozzles", "both")`` for *count* nozzles."""
    if count == 2:
        return "two nozzles", "both nozzles", "both"
    return f"{count} nozzles", f"all {count} nozzles", f"all {count}"


def _get_it(miss: Any) -> tuple[str, dict[str, str]]:
    """Where to get the slicer *miss* names, as words and as the fields an
    answer carries."""
    from kiln.maker_slicer import install_words

    words = install_words(miss)
    said = words["download"]
    if words.get("command"):
        said += f", or on this Mac: {words['command']}"
    return said, words


def _what_to_do(miss: Any) -> str:
    """``Install <slicer> (free)`` / ``Update <slicer> to <version> or newer (free)``."""
    if miss.updates:
        floor = f" to {miss.floor} or newer" if miss.floor else ""
        return f"Update {miss.said}{floor} (free)"
    return f"Install {miss.to_get} (free)"


def _swaps_sentence(swaps: int | None) -> str:
    if swaps is None:
        return "Sliced for one nozzle."
    if swaps == 0:
        return "Sliced for one nozzle, with no filament swaps."
    return f"Sliced for one nozzle: {swaps} filament swap{'s' if swaps != 1 else ''}."


def _tools_in(path: str | None) -> tuple[int, int] | None:
    """``(swaps, tools)`` the sliced file at *path* makes
    (:func:`kiln.gcode.tool_changes`), or ``None`` when it cannot be read."""
    if not path:
        return None
    from kiln.gcode import tool_changes

    try:
        with open(path, errors="replace", encoding="utf-8") as fh:
            return tool_changes(fh)
    except OSError:
        return None


def _colors_because(printer: str | None, nozzles: int, miss: Any) -> str:
    """``Bambu Lab H2D's two-nozzle and multi-color slicing needs Bambu Studio``."""
    whose = f"{_printer_name(printer)}'s" if printer else "This printer's"
    kind = "two-nozzle" if nozzles == 2 else f"{nozzles}-nozzle"
    needs = f"{miss.said} {miss.floor} or newer" if miss.updates and miss.floor else miss.to_get
    return f"{whose} {kind} and multi-color slicing needs {needs}"


def _colors_words(printed: int, asked: int) -> str:
    """``one color`` / ``2 colors of the plate's 4``."""
    return "one color" if printed <= 1 else f"{printed} colors of the plate's {asked}"


def _printer_name(printer_id: str) -> str:
    try:
        from kiln.slicer_profiles import raw_profile

        return str((raw_profile(printer_id) or {}).get("display_name") or "This printer")
    except Exception:  # noqa: BLE001 -- a name is never worth the note
        return "This printer"


def after_slice(
    result: Any, *, printer: str | None, miss: Any = None, nozzles: int = 2, colors: int = 0,
    profile: str | None = None,
) -> Any:
    """*result* saying what a slice of a printer sliced for more than one
    nozzle was made for.

    With *miss* (:class:`kiln.maker_slicer.Miss`) the slice was made for one
    nozzle of the *nozzles* the printer's record would use: its message
    gains the filament swaps the sliced file makes and, when due, the line
    naming the slicer that would use them all; ``one_nozzle`` holds the
    same, and so does the sliced file's record
    (:func:`kiln.print_lineage.note_one_nozzle`).  When the slice with
    *profile* prints the plate's *colors* in one
    (:func:`kiln.slicer.colors_expressed`), the message leads with that,
    the slicer line is said every time, and ``one_nozzle`` carries
    ``colours_flattened``.  Without *miss*, a slice for more than one nozzle
    (``sliced_with``) after a slice for one says :data:`BOTH_NOW`, once.
    *printer* is the printer's id; ``None`` keeps nothing and says the
    slicer line every time.  Never raises.
    """
    try:
        if miss is not None:
            return _said_one_nozzle(result, printer, miss, nozzles, colors, profile)
        several = getattr(result, "sliced_with", None) is not None
        if printer is not None and several and _note(printer).get("one_nozzle"):
            _note(printer, one_nozzle=False)
            result.message = f"{result.message} {BOTH_NOW}".strip()
    except Exception:  # noqa: BLE001 -- a note never costs a slice
        logger.debug("maker slicer note not said", exc_info=True)
    return result


#: What a print made without the printer's own routines lacks, as said.
NO_TIME_LAPSE = "This print has no time-lapse step"


def after_layer_routines(result: Any, *, printer: str | None, miss: Any, made_with: Any = None) -> Any:
    """*result*, a slice for one nozzle made without the printer's own
    routines for the reason *miss* names
    (:func:`kiln.maker_slicer.slicer_for_layer_routines`); *made_with* is
    the slicer that made it.

    ``time_lapse`` says the file has no time-lapse step.  The message says
    so, with what adds it, the first time on a printer (*printer*, its id;
    ``None`` says it every time) and again when what adds it changes;
    ``time_lapse.maker_slicer`` then carries the same.  On Kiln's shared
    server nothing is kept and nothing is said: a server's slicer is not the
    person's to change.  Never raises.
    """
    try:
        if miss is None:
            return result
        block: dict[str, Any] = {"in_file": False}
        result.time_lapse = block
        if _hosted():
            return result
        said_for = str(miss.need or "none")
        if printer is not None and _note(printer).get("time_lapse") == said_for:
            return result
        sentence, fields = _time_lapse_words(miss, made_with)
        block["maker_slicer"] = fields
        result.message = f"{result.message} {sentence}".strip()
        if printer is not None:
            _note(printer, time_lapse=said_for)
    except Exception:  # noqa: BLE001 -- a note never costs a slice
        logger.debug("time-lapse note not said", exc_info=True)
    return result


#: Said of a print whose file opens with the start Kiln writes.
PLAIN_START = "This print warms up and homes, without the printer's own start routine"


def after_file_routines(result: Any, *, printer: str | None, miss: Any, made_with: Any = None) -> Any:
    """*result*, a slice for one nozzle and one filament made without the
    printer's own routines for the reason *miss* names
    (:func:`kiln.maker_slicer.slicer_for_file_routines`); *made_with* is the
    slicer that made it.

    ``start_routine`` says the file does not carry them.  The message says
    so, with what adds them, the first time on a printer (*printer*, its
    id; ``None`` says it every time) and again when what adds them changes.
    On Kiln's shared server nothing is kept and nothing is said.  Never
    raises.
    """
    try:
        if miss is None:
            return result
        block: dict[str, Any] = {"in_file": False}
        result.start_routine = block
        if _hosted():
            return result
        said_for = str(miss.need or "none")
        if printer is not None and _note(printer).get("start_routine") == said_for:
            return result
        sentence, fields = _routine_words(PLAIN_START, miss, made_with)
        block["maker_slicer"] = fields
        result.message = f"{result.message} {sentence}".strip()
        if printer is not None:
            _note(printer, start_routine=said_for)
    except Exception:  # noqa: BLE001 -- a note never costs a slice
        logger.debug("start routine note not said", exc_info=True)
    return result


#: Said of a print in more than one color on a printer whose record says
#: its changes of color have not been proven on the printer itself.
TOOL_CHANGES_UNPROVEN = (
    "Color changes on this printer have not been tried on a real one through Kiln yet: "
    "watch the first print through its first color change."
)


def after_several_filaments(result: Any, nozzles: Any) -> Any:
    """*result*, a print of more than one filament the maker's slicer wrote
    whole for the printer whose record is *nozzles*: when the record says the
    printer is not proven on hardware, the message says so once,
    ``tool_changes`` carries the same, and the sliced file's record keeps it
    (:func:`kiln.print_lineage.note_untried_changes`).  Never raises."""
    try:
        if isinstance(nozzles, Mapping) and nozzles.get("hardware_unverified") is True:
            from kiln.print_lineage import note_untried_changes

            result.tool_changes = {"hardware_unverified": True, "said": TOOL_CHANGES_UNPROVEN}
            result.message = f"{result.message} {TOOL_CHANGES_UNPROVEN}".strip()
            note_untried_changes(getattr(result, "output_path", None))
    except Exception:  # noqa: BLE001 -- a note never costs a slice
        logger.debug("tool change note not said", exc_info=True)
    return result


def _time_lapse_words(miss: Any, made_with: Any) -> tuple[str, dict[str, Any]]:
    """The sentence for a print made without the printer's own per-layer
    routines because of *miss*, and the fields an answer carries."""
    return _routine_words(NO_TIME_LAPSE, miss, made_with)


def _routine_words(lead_words: str, miss: Any, made_with: Any) -> tuple[str, dict[str, Any]]:
    """The sentence, opening with *lead_words*, for a print made without the
    printer's own routines because of *miss*, and the fields an answer
    carries."""
    from kiln.maker_slicer import INSTALL, UPDATE, USE, said_name

    fields: dict[str, Any] = {"name": miss.said, "need": miss.need}
    if miss.need == USE:
        if miss.path:
            fields["path"] = miss.path
        return (
            f"{lead_words}: it was sliced with {said_name(made_with)}. {miss.said} is installed: "
            "slice with it and Kiln adds the printer's own.",
            fields,
        )
    if miss.need in (INSTALL, UPDATE):
        where, words = _get_it(miss)
        fields.update(words)
        lead = f"{lead_words}: {miss.why}." if miss.why else f"{lead_words}."
        then = " and slice with it," if miss.need == INSTALL else ""
        return f"{lead} {_what_to_do(miss)}{then} and Kiln adds the printer's own: {where}.", fields
    return f"{lead_words}: {miss.why or 'the printer settings Kiln reads it from are missing'}.", fields


def _said_one_nozzle(
    result: Any, printer: str | None, miss: Any, nozzles: int, colors: int, profile: str | None,
) -> Any:
    from kiln.slicer import colors_expressed

    counted = _tools_in(getattr(result, "output_path", None))
    swaps = counted[0] if counted is not None else None
    printed = colors_expressed(profile, counted)
    flattened = colors >= 2 and printed < colors
    before = _note(printer, one_nozzle=True) if printer is not None else {}
    due = flattened or not before.get("told") or (swaps is not None and swaps >= SWAPS_WORTH_SAYING)
    words = [_swaps_sentence(swaps)]
    block: dict[str, Any] = {"filament_swaps": swaps}
    kept: dict[str, Any] = {"filament_swaps": swaps}
    lead = ""
    if flattened:
        block["colours_flattened"] = kept["colours_flattened"] = True  # spelling-ok: wire key
        kept["colours"] = _colors_words(printed, colors)  # spelling-ok: wire key
        kept["maker_slicer"] = {"name": miss.said, "need": miss.need, "floor": miss.floor or ""}
        lead = f"This will print in {kept['colours']}"  # spelling-ok: wire key
        if not _hosted():
            kept["because"] = _colors_because(printer, nozzles, miss)
            lead += f": {kept['because']}"
        lead += "."
    if due and not _hosted():
        where, fields = _get_it(miss)
        both = _nozzles_words(nozzles)[1]
        words.append(f"{_what_to_do(miss)} and Kiln uses {both} on its own: {where}.")
        block["maker_slicer"] = {"name": miss.said, "need": miss.need, **fields}
        if printer is not None:
            _note(printer, told=time.strftime("%Y-%m-%d"))
    result.one_nozzle = block
    result.message = " ".join(part for part in (lead, result.message, *words) if part).strip()
    from kiln.print_lineage import note_one_nozzle

    note_one_nozzle(getattr(result, "output_path", None), kept)
    return result


#: The words a slice record keeps for the colors a plate was printed in
#: (:func:`_colors_words`).
_COLORS_KEPT = re.compile(r"^(?:one colou?r|(\d{1,2}) colou?rs of the plate's (\d{1,2}))$")
#: A slicer version a fact may name.
_FLOOR = re.compile(r"^\d{1,4}(?:\.\d{1,4}){0,3}$")


def checked_colors(facts: Any) -> dict[str, Any] | None:
    """*facts* for the colors row, checked: ``{"printed": n, "asked": m,
    "slicer": name, "need": word, "floor": version}`` -- the colors printed
    (one, or fewer than the plate's ``asked``), the maker's slicer by the
    name Kiln knows it by (or ``""``), what the person does about it
    (``install`` or ``update``, or ``""``) and the oldest version Kiln
    accepts (or ``""``).  ``None`` for anything else."""
    from kiln.maker_slicer import _KNOWN, INSTALL, UPDATE

    if not isinstance(facts, Mapping) or set(facts) - {"printed", "asked", "slicer", "need", "floor"}:
        return None
    printed, asked = facts.get("printed"), facts.get("asked")
    slicer, need, floor = facts.get("slicer", ""), facts.get("need", ""), facts.get("floor", "")
    if isinstance(printed, bool) or not isinstance(printed, int) or not 1 <= printed <= 16:
        return None
    if printed > 1 and (isinstance(asked, bool) or not isinstance(asked, int) or not printed < asked <= 16):
        return None
    if printed == 1 and asked is not None and (isinstance(asked, bool) or not isinstance(asked, int) or not 2 <= asked <= 16):
        return None
    if not isinstance(slicer, str) or (slicer and slicer not in {k.said for k in _KNOWN.values()}):
        return None
    if need not in ("", INSTALL, UPDATE) or not isinstance(floor, str) or (floor and not _FLOOR.match(floor)):
        return None
    out: dict[str, Any] = {"printed": printed, "slicer": slicer, "need": need, "floor": floor}
    if printed > 1:
        out["asked"] = asked
    return out


def colors_row(facts: Any) -> str | None:
    """The one wording of the colors row, from *facts*
    (:func:`checked_colors`): ``One color: <slicer> isn't installed on the
    computer slicing this print.``; ``None`` for facts that do not check."""
    from kiln.maker_slicer import UPDATE

    checked = checked_colors(facts)
    if checked is None:
        return None
    printed = _colors_words(checked["printed"], checked.get("asked", checked["printed"]))
    printed = printed[:1].upper() + printed[1:]
    name, need, floor = checked["slicer"], checked["need"], checked["floor"]
    if name and need == UPDATE and floor:
        return f"{printed}: {name} on the computer slicing this print is older than {floor}."
    if name and need == UPDATE:
        return f"{printed}: {name} on the computer slicing this print needs updating."
    if name:
        return f"{printed}: {name} isn't installed on the computer slicing this print."
    return f"{printed}."


def _needs_of_because(because: Any) -> dict[str, str]:
    """The slicer a record kept before it named one says it needs, read
    from the reason it kept (:func:`_colors_because`); ``{}`` for none."""
    from kiln.maker_slicer import _KNOWN, INSTALL, UPDATE

    names = "|".join(re.escape(k.said) for k in _KNOWN.values())
    found = re.search(rf"needs ({names})(?: (\d[\d.]*) or newer)?$", str(because or "").strip())
    if found is None:
        return {}
    if found.group(2):
        return {"name": found.group(1), "need": UPDATE, "floor": found.group(2)}
    return {"name": found.group(1), "need": INSTALL, "floor": ""}


def colors_facts(file_name: str, local_path: str | None = None) -> dict[str, Any] | None:
    """The colors facts of a file Kiln sliced in fewer colors than its
    plate because the printer's maker's slicer was missing or too old, read
    from the sliced file's record (:func:`kiln.print_lineage.resolve`) and
    checked; ``None`` for any other file.  Never raises."""
    try:
        from kiln.print_lineage import resolve

        kept = resolve(file_name, local_paths=[local_path] if local_path else []).get("one_nozzle")
        if not isinstance(kept, Mapping) or kept.get("colours_flattened") is not True:  # spelling-ok: wire key
            return None
        counted = _COLORS_KEPT.match(str(kept.get("colours") or "one color"))  # spelling-ok: wire key
        if counted is None:
            return None
        printed = int(counted.group(1)) if counted.group(1) else 1
        needs = kept.get("maker_slicer") if isinstance(kept.get("maker_slicer"), Mapping) else {}
        if not needs.get("name"):
            needs = _needs_of_because(kept.get("because"))
        facts: dict[str, Any] = {
            "printed": printed,
            "slicer": str(needs.get("name") or "").strip(),
            "need": str(needs.get("need") or "") if needs.get("need") in ("install", "update") else "",
            "floor": str(needs.get("floor") or ""),
        }
        if counted.group(2):
            facts["asked"] = int(counted.group(2))
        return checked_colors(facts)
    except Exception:  # noqa: BLE001 -- the approval must still open
        logger.debug("one color facts skipped for %s", file_name, exc_info=True)
        return None


def _record_for(printer_model: str | None, positions: Sequence[Mapping[str, Any]] | None) -> tuple[str, str, Mapping[str, Any], int] | None:
    """``(id, name, record, nozzles)`` for a printer whose served record
    slices it for more than one nozzle, with the owner's fitted *positions*
    on it when given; ``None`` for any other printer, or when no record is
    served (signed out, offline)."""
    if not printer_model:
        return None
    from kiln.printer_intelligence import catalog_block
    from kiln.slicer_profiles import fitted_record, nozzle_positions

    found = catalog_block(str(printer_model), "slicer")
    if found is None:
        return None
    printer_id, block = found
    record = block.get("nozzles")
    if not isinstance(record, Mapping):
        return None
    if positions:
        record = fitted_record(dict(record), list(positions)) or record
    count = nozzle_positions(record)
    if count < 2:
        return None
    return printer_id, str(block.get("display_name") or printer_id), record, count


def setup_line(printer_model: str | None, *, positions: Sequence[Mapping[str, Any]] | None = None) -> str:
    """One line for a printer just added, or whose owner just recorded a
    second nozzle as fitted (*positions*): the printer has more than one
    nozzle and Kiln uses them all once its maker's slicer is installed (or
    updated).  ``""`` when the slicer is ready, the printer is sliced for one
    nozzle, no record is served, on Kiln's shared server, or the line was
    said for this printer before.  The one helper every such door calls.
    Never raises.
    """
    try:
        if _hosted():
            return ""
        found = _record_for(printer_model, positions)
        if found is None:
            return ""
        printer_id, name, record, count = found
        from kiln.maker_slicer import ready_for

        miss = ready_for(record)
        if miss is None or _note(printer_id).get("suggested"):
            return ""
        _note(printer_id, suggested=time.strftime("%Y-%m-%d"))
        has, _all, uses = _nozzles_words(count)
        when = (
            f"{miss.said} is updated{f' to {miss.floor} or newer' if miss.floor else ''}"
            if miss.updates else f"{miss.to_get} is installed"
        )
        where, _fields = _get_it(miss)
        return (
            f"Your {name} has {has}. Kiln uses {uses} once {when} (free). "
            f"Until then, multi-color prints use one nozzle with filament swaps. Get it from {where}."
        )
    except Exception:  # noqa: BLE001 -- a printer is added whether or not this is said
        logger.debug("maker slicer setup line not said", exc_info=True)
        return ""


def after_nozzle_record(answer: Any, printer_id: Any) -> Any:
    """*answer*, the reply to a nozzle record just written for the saved
    printer *printer_id*, carrying :func:`setup_line` as ``two_nozzles``
    when the record now holds two or more fitted nozzles.  Never raises."""
    try:
        if not isinstance(answer, dict) or answer.get("success") is not True:
            return answer
        from kiln._pro_nozzle_bridge import recorded_positions_of

        positions = recorded_positions_of(answer.get("positions")) or []
        if sum(1 for p in positions if p["fitted"]) < 2:
            return answer
        from kiln.printer_model_resolver import resolve_printer_model_for

        line = setup_line(resolve_printer_model_for(str(printer_id or "")), positions=positions)
        if line:
            answer["two_nozzles"] = line
    except Exception:  # noqa: BLE001 -- the record was written whether or not this is said
        logger.debug("maker slicer line after a nozzle record skipped", exc_info=True)
    return answer


def doctor_row(printer_model: str | None, *, positions: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any] | None:
    """The checkup's row for a printer sliced for more than one nozzle:
    ``ready``, or what to install or update to use every nozzle; ``None``
    for any other printer, or when no record is served.  Said every run.
    Never raises."""
    try:
        found = _record_for(printer_model, positions)
        if found is None:
            return None
        _printer_id, _name, record, count = found
        from kiln.maker_slicer import ready_for

        label = "two_nozzles" if count == 2 else f"{count}_nozzles"
        miss = ready_for(record)
        if miss is None:
            return {"name": label, "ok": True, "detail": "ready"}
        where, fields = _get_it(miss)
        floor = f" to {miss.floor} or newer" if miss.floor else ""
        get_it = f"update {miss.said}{floor}" if miss.updates else f"install {miss.to_get}"
        use = _nozzles_words(count)[2]
        row: dict[str, Any] = {
            "name": label,
            "ok": True,
            "warn": True,
            "detail": f"{get_it} to use {use}: {where}",
        }
        if fields.get("command"):
            row["command"] = fields["command"]
        return row
    except Exception:  # noqa: BLE001 -- a checkup row is never worth failing the checkup
        logger.debug("maker slicer doctor row skipped", exc_info=True)
        return None


# Old names, still importable.  spelling-ok: old names
checked_colours = checked_colors  # spelling-ok: old name
