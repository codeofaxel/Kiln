"""Public Kiln -> Kiln's servers: which saved design a file is a new version of.

A step that slices a model, prints one, puts parts together or brings a file
in can be told that design (``design_id``: its id, or the words the person
used) and what changed (``what_changed``, in their words).  The file is then
kept as that design's next version on this computer
(:func:`kiln.edit_lineage.keep_next`): before a slice or a print goes ahead,
so the approval and the print's own record name the version, and once parts
are put together.

The id of a design saved here is that design, and nothing is asked.  Other
words go to Kiln's servers (https://kiln3d.com), free at every plan with a
Kiln account, which answer with one of the designs saved here or with what to
ask the person.  Nothing here matches a name.  With no answer nothing is
kept, the reply says why, and the step runs as it was called.

What is sent: the words, the name the call gives the part, the step, each
design saved here that is not locked to this computer (its id, its name,
whether it is archived), and which of their versions the file already is.
Never the file, its name, its place or a fingerprint of it.

The bundled manifest's ``which_design`` block (:func:`load`), written by
kiln-pro, says which steps are told a design and how the argument reads.
Without it, or with kiln-pro installed, every call runs as if this module were
not here.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kiln import edit_lineage, quoted_text

logger = logging.getLogger(__name__)

WIRE_TOOL = "which_design"
#: The version of the manifest block this build reads.
SCHEMA_VERSION = 1
_MOST_DESIGNS = 500
#: The most of what changed that a version's note keeps.
_LONGEST_CHANGE = 300

#: Each step told a design: the argument its file is in (``""`` for a file the
#: step makes), and what the version kept for it is noted as (``""`` for a
#: step that keeps the file itself).
_steps: dict[str, tuple[str, str]] = {}
#: The arguments each step's own function takes.
_takes: dict[str, frozenset[str]] = {}
#: What a step is told that its own function may not take.
_TOLD = ("design_id", "what_changed")
#: The words in what is said of the design that somebody else may have written:
#: a design copied from another person keeps the name they gave it.
_THEIR_WORDS = ("note", "name", "your_designs[].name")

__all__ = ["WIRE_TOOL", "Told", "begin", "finish", "load"]


@dataclass
class Told:
    """The design a call named, and what came of it."""

    step: str
    said: str
    called: str = ""  # the name the call gives the part
    changed: str = ""  # what changed, in the person's words
    block: dict[str, Any] | None = None


def load(block: Any, registry: Any) -> None:
    """Take the manifest's block, and give each step of *registry* it names
    the ``design_id`` and ``what_changed`` arguments, in the block's words."""
    tools = getattr(getattr(registry, "_tool_manager", None), "_tools", None)
    if not isinstance(tools, dict):
        return  # stubs built for the command line, which no app reads
    _steps.clear()
    _takes.clear()
    if not isinstance(block, dict) or block.get("schema_version") != SCHEMA_VERSION:
        return
    steps = {
        **{name: (file, block["note"]) for name, file in block["handed"].items()},
        **{name: ("", note) for name, note in block["makes"].items()},
        **{name: (file, "") for name, file in block["keeps"].items()},
    }
    for name, step in steps.items():
        if (tool := tools.get(name)) is None:
            continue
        _steps[name], _takes[name] = step, frozenset(inspect.signature(tool.fn).parameters)
        says = dict(tool.parameters.get("properties") or {})
        blank = {"default": "", "type": "string"}
        words = block["argument"] if step[1] else block["brings_in"]
        says["design_id"] = {**says.get("design_id", {**blank, "title": "Design Id"}), "description": words}
        if step[1]:
            says["what_changed"] = {**blank, "title": "What Changed", "description": block["what_changed"]}
        tool.parameters = {**tool.parameters, "properties": says}


def begin(step: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], Told | None]:
    """*arguments* as *step* takes them, and the design they named.  The file
    of a slice or a print is kept here, before the person is asked about it."""
    if step not in _steps or not any((arguments or {}).get(k) is not None for k in _TOLD):
        return arguments, None
    said = arguments.get("design_id")
    rest = {k: v for k, v in arguments.items() if k in _takes[step] or k not in _TOLD}
    if not isinstance(said, str) or not said.strip() or arguments.get("version_id"):
        return rest, None
    changed = " ".join(str(arguments.get("what_changed") or "").split())[:_LONGEST_CHANGE]
    told = Told(step, said.strip(), str(arguments.get("design_name") or ""), changed)
    if file := _steps[step][0]:
        ids = _settle(told, arguments.get(file), keep=arguments.get("keep_record") is not False)
        rest.update({k: v for k, v in ids.items() if k in _takes[step]})
        if ids.get("design_id", told.said) != told.said:
            rest.pop("design_name", None)  # found by its name, which it keeps
    return rest, told


def finish(told: Told, answer: Any) -> Any:
    """*answer*, saying what came of the design the call named.  A file the
    step made is kept here."""
    envelope = edit_lineage._envelope_of(answer)
    if envelope is None:
        return answer
    if not _steps[told.step][0] and edit_lineage._succeeded(envelope):
        made = None
        with contextlib.suppress(OSError):
            made = edit_lineage._edited_file({}, envelope)
        _settle(told, made)
    if told.block is not None:
        envelope[edit_lineage.SAVED_VERSION_KEY] = quoted_text.fenced_copy(told.block, _THEIR_WORDS)[0]
    return answer


def _settle(told: Told, file: Any, *, keep: bool = True) -> dict[str, str]:
    """Find the design *told* names, and keep *file* there for a step that
    leaves that to Kiln; the ids to hand the step.  A file it was to keep and
    did not is always said.  Never raises."""
    import kiln.server as _srv

    note = _steps[told.step][1]
    keep = keep and bool(note)
    try:
        if refused := _srv._check_auth("cache"):  # a caller who may not save a version saves none here
            told.block = {"recorded": False, "note": refused["error"]["message"]} if keep else None
            return {}
        model = _model_of(file)
        design_id, asked = _which(told, model)
        if not note:
            return {"design_id": design_id or told.said}
        if asked and model:  # how to keep it once they have said which, without running the step again
            asked = {**asked, "keep_with": {"tool": "import_external_mesh", "mesh_path": model}}
        if keep:
            told.block = asked or edit_lineage.keep_next(
                design_id, model, tool=told.step, says=told.changed[:1].upper() + told.changed[1:] or note)
    except Exception:  # noqa: BLE001 -- the step runs whatever happens here
        logger.warning("%s ran as if no design were named", told.step, exc_info=True)
        told.block = edit_lineage.unkept("not_kept", told.said) if keep else None
        return {}
    version = (told.block or {}).get("version_id")
    return {"design_id": design_id, **({"version_id": version} if version else {})}


def _model_of(file: Any) -> str | None:
    """The model a step is about: the file it names, or the one that file was
    sliced from; ``None`` when neither is a model Kiln can keep, or when a
    sliced file on this disk is not surely the one Kiln sliced from it."""
    from kiln.auto_record_hook import _models_in_ledger
    from kiln.drawable_mesh import DRAWABLE_MESH_SUFFIXES
    from kiln.held_versions import file_sha256
    from kiln.print_lineage import models_of_sliced_file
    from kiln.print_plate import is_sliced

    path = os.path.expanduser(file) if isinstance(file, str) else ""
    here = os.path.isfile(path)
    found = [path] if here and not is_sliced(path) else _models_in_ledger(path)
    if here and found != [path]:  # the ledger goes by the file's name, which two slices can share
        ours = models_of_sliced_file(file_sha256(path))
        found = [p for p in found if file_sha256(p) in ours]
    return next((p for p in reversed(found) if Path(p).suffix.lower() in DRAWABLE_MESH_SUFFIXES), None)


def _which(told: Told, model: str | None) -> tuple[str, dict[str, Any] | None]:
    """The id of the design the words name (``""`` for none), and what to say
    when nothing is to be kept."""
    import kiln.server as _srv
    from kiln import held_versions, served_answer
    from kiln.design_names import shown_as
    from kiln.history_vault import design_locked

    here: dict[str, dict[str, Any]] = {}
    for held in held_versions.search(""):  # the last changed first
        here.setdefault(held.design_id, {
            "design_id": held.design_id, "name": shown_as(held.name, held.design_id),
            "archived": held.recipe.get("archived") is True,
        })
    if told.said in here:
        return told.said, None
    sent = [d for d in here if not design_locked(d)][:_MOST_DESIGNS]
    is_already = held_versions.holding([held_versions.file_sha256(model)]) if model else []
    answer, miss = served_answer.ask_briefly(
        lambda wait: _srv._pro_api_call(
            WIRE_TOOL, _timeout=wait, _asked_by_user=False, said=told.said, called=told.called, step=told.step,
            designs=[here[d] for d in sent],
            held_by=[{"design_id": v.design_id, "version": v.number} for v in is_already if v.design_id in sent],
        ),
        host=getattr(_srv, "_HOSTED_KILN_API_URL", None),
    )
    if miss is None and isinstance(answer, dict) and answer.get("success") is True:
        named, asked = answer.get("design_id"), answer.get(edit_lineage.SAVED_VERSION_KEY)
        if isinstance(asked, dict):
            return named if named in (*sent, told.said) else "", asked
        if named in sent:
            return named, None
    miss = miss or served_answer.classify_answer(answer) or served_answer.Miss("unanswered", detail="no answer to read")
    return told.said, {
        "recorded": False,
        "note": served_answer.sentence(
            miss, feature="servers", on_the_line="You said this is a new version of one of your designs",
            cannot=f"look up “{told.said}”", wont="hasn't kept it as one", then="say which design again",
        ),
        **served_answer.fields(miss),
    }
