"""Asking a person away from this computer for a yes to one sliced plate, and
starting that plate on it.

A print in several colors on a printer whose spools each sit in a slot of
their own starts only on a yes to its sliced plate and its spools.  For a print
sent from the web or an AI app, this computer slices, keeps the sliced file
(:mod:`kiln.waiting_plate`), and asks on the person's account with a picture of
that plate and the spools it prints from.  Their yes then starts that file.

What has to hold, all of it, or nothing is started:

* the yes is a person's approval that names the kept plate by its id, was given
  on the card that shows the picture, and the picture is the one this computer
  sent;
* what is started is the kept file and the kept spools, never anything read
  from the yes, and nothing is sliced on a yes;
* the printer's slots are read again and hold what the card said;
* one yes, one start.

A permission with an end that the person gave for this printer also starts such
a print, when :func:`kiln.print_signoff.covered_by_a_permission` says it covers
the sliced plate and the spools loaded now; anything it leaves open is asked.

Asking never starts anything: while a question is being put, the print tool
stops before it sends a file to the printer, whatever it finds
(:func:`needed_here`).
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from kiln import waiting_plate
from kiln.print_consent import PERMISSION_WINDOW
from kiln.waiting_plate import WaitingPlate

logger = logging.getLogger(__name__)

#: On an authority block from servers that know an ask about a sliced plate.
MARKER = "plate_asks"
#: The one door whose yes can cover a sliced plate: the card with its picture.
DOOR = "monitor_card"

NEEDED_CODE = "PLATE_APPROVAL_NEEDED"
NOT_ASKED_CODE = "PLATE_NOT_ASKED"
NOT_SHOWN_CODE = "PLATE_NOT_SHOWN"
RIGHT_NOZZLE_CODE = "RIGHT_NOZZLE_NEEDS_THAT_COMPUTER"

FIRST_ASK = "first_ask"
NO_KEPT_PLATE = "no_kept_plate"
SPOOLS_CHANGED = "spools_changed"
FILE_CHANGED = "file_changed"
CHOICES_CHANGED = "choices_changed"
ANOTHER_YES = "yes_was_not_for_this_plate"

#: The longest name taken for a card, and what makes it a place and not a name.
_NAME_MAX = 200
_A_PLACE = re.compile(r"[/\\~]|\bwww\.|\b\w+:\S|\.[a-z]{2,}(?:\b|$)", re.IGNORECASE)
#: The longest the picture of a plate is waited for.
_PICTURE_WAIT_S = 30.0

Run = Callable[[dict[str, Any]], Any]


# ---------------------------------------------------------------------------
# What the call being served is doing
# ---------------------------------------------------------------------------


@dataclass
class Asking:
    """A question being put, or that may have to be, for the call being served."""

    model_sha256: str
    printer_name: str
    choices: dict[str, Any]
    why: str
    #: What the print is called to the person.
    name: str = ""
    #: Said before the question: what changed since the last one.
    lead: str = ""
    #: The app the person asked in, for the card.
    asked_by: str = ""
    #: ``True`` for a print, which goes on when its slice needs no such yes;
    #: ``False`` when this call only asks.
    may_print: bool = False


_asking: ContextVar[Asking | None] = ContextVar("kiln_plate_asking", default=None)
_starting: ContextVar[WaitingPlate | None] = ContextVar("kiln_plate_starting", default=None)


def plate_to_start() -> WaitingPlate | None:
    """The kept plate this call has the yes for, or ``None``."""
    return _starting.get()


def asks_about_the_bed(printer_name: str | None) -> bool:
    """Whether this call only asks, and its question will also ask if the bed
    is empty: then the part on record does not stop the slice.  The start looks
    at the bed again."""
    asking = _asking.get()
    if asking is None or asking.may_print:
        return False
    from kiln.bridge_client import bed_to_ask_about

    return bed_to_ask_about(printer_name) is not None


def needed_here(adapter: Any, sliced_path: str, *, material: Any = None) -> Asking | dict[str, Any] | None:
    """Asked by the print tool once the file is sliced and before anything is
    sent.  ``None``: go on, the usual way.  An answer: the call ends with it.
    An :class:`Asking`: the call ends with :func:`put`, once the slots are
    known to hold the print."""
    asking = _asking.get()
    if asking is None:
        return None
    needs = adapter._requires_tool_slot_approval(os.path.basename(sliced_path), 1, {"local_file_path": sliced_path})
    if needs is False:
        return None if asking.may_print else {"success": True, "plate_ask": "not_needed"}
    if adapter.keeps_a_hotend_rack():
        return _refused(RIGHT_NOZZLE_CODE, _RIGHT_NOZZLE_SAID)
    if asking.may_print:
        from kiln import server
        from kiln.print_consent import current_consent
        from kiln.print_signoff import SPOOLS_NOT_PLAIN, covered_by_a_permission
        from kiln.several_filaments import ATTENDED_CODE

        # Held to the slots this start will name: any others are asked about here, not refused at the printer.
        routed = server._resolve_use_ams("auto", None, adapter, material=material, file_path=sliced_path)
        covers, code, why = covered_by_a_permission(
            adapter, sliced_path, current_consent(), mapping=routed.get("ams_mapping"),
        )
        if covers:
            return None  # the start step reads the spools and judges the permission again
        if why and code in (SPOOLS_NOT_PLAIN, ATTENDED_CODE):
            asking.lead = f"Your permission for this printer doesn't cover this print: {why}. Nothing was started yet."
        kept = waiting_plate.waiting(asking.model_sha256, asking.printer_name)
        if kept is not None and _words_of(kept.choices) == _words_of(asking.choices) and _state_of(kept)[0] == "waiting":
            return _needed(kept, asking.why, asking.lead)
    return asking


# ---------------------------------------------------------------------------
# A relayed print, and the question on its own
# ---------------------------------------------------------------------------


def understood(block: Any) -> bool:
    """Whether the servers that built the authority *block* know an ask about
    a sliced plate.  From any other, a print is answered as it always was."""
    return isinstance(block, Mapping) and block.get(MARKER) == 1


def choices_of(args: Mapping[str, Any]) -> dict[str, Any]:
    """The words of a call that decide how its plate is sliced."""
    named = args.get("filament_map")
    return {
        **_words_of(args),
        "soft_nozzle_confirmed": args.get("soft_nozzle_confirmed") is True,
        "mixed_nozzle_experiment": args.get("mixed_nozzle_experiment") is True,
        "filament_map": [str(side) for side in named] if isinstance(named, (list, tuple)) else str(named or ""),
    }


def _words_of(said: Mapping[str, Any]) -> dict[str, Any]:
    """The choices a print names itself.  What else the plate was sliced with
    was on the card the person said yes to."""
    hardware = said.get("hardware")
    return {
        "material": str(said.get("material") or "").strip().upper(),
        "color": str(said.get("color") or "").strip().lower(),
        "hardware": (
            [str(h).strip() for h in hardware] if isinstance(hardware, (list, tuple)) else [str(hardware)] if hardware else []
        ),
    }


def may_ask_on(printer_name: Any) -> bool:
    """Whether a print on this printer can need a yes to its sliced plate."""
    from kiln import server

    try:
        return bool(server._resolve_adapter(str(printer_name) if printer_name else None)._starts_several_filaments())
    except Exception:  # noqa: BLE001 -- no such printer, or one with no such slots
        return False


def slice_and_ask(args: dict[str, Any], *, name: str = "", asked_by: str = "", run: Run) -> dict[str, Any]:
    """Slice the model at ``args["input_path"]`` and ask the person about its
    plate, or say that this print needs no such yes.  Starts nothing."""
    if not _may_need_it(args):
        return {"success": True, "plate_ask": "not_needed"}
    answer = _ask(args, why=FIRST_ASK, name=name, asked_by=asked_by, run=run, only_asked=True)
    return {key: value for key, value in answer.items() if key != "approval"}


def relayed_print(block: Mapping[str, Any], consent: Any, args: dict[str, Any], *, run: Run) -> dict[str, Any] | None:
    """The answer for a relayed print that needs a yes to its sliced plate:
    the kept plate started, when *block* is the yes to it, else the question.
    ``None`` for every other print, which goes on the usual way (under
    :func:`stopping_colors`)."""
    names_one = block.get("kind") == "approval" and bool(block.get("plate_id"))
    kept = waiting_plate.waiting(_model_of(args), _printer_of(args))
    if not names_one:
        if consent.permission == PERMISSION_WINDOW:
            return None  # judged on the sliced plate and the spools it finds (needed_here)
        if kept is not None and _words_of(kept.choices) == _words_of(args) and _state_of(kept)[0] == "waiting":
            return _needed(kept, ANOTHER_YES)
        return None
    why = _why_not(block, consent, kept, args)
    lead = name = ""
    if kept is not None:
        name = kept.name
        if not why and not waiting_plate.take(kept):
            why = NO_KEPT_PLATE
        if not why:
            answer = _run_kept(block, consent, kept, args, run)
            why, lead = _changed(answer)
            if not why:
                if _still_stands(answer) and waiting_plate.waiting(kept.model_sha256, kept.printer_name) is None:
                    # Nothing was sent, so the same yes may still start it.
                    waiting_plate.keep(kept)
                return answer
            waiting_plate.remove(kept.path)
    answer = _ask(args, why=why, lead=lead, name=name, run=run)
    if answer.get("success") is not False:
        # Nothing was printed, so the answer of a print never reads as done.
        return {**_refused(NOT_ASKED_CODE, _ONE_COLOR_NOW_SAID), "approval": {"still_stands": False}}
    return {**answer, "approval": {"still_stands": _code_of(answer) != NEEDED_CODE}}


@contextlib.contextmanager
def stopping_colors(block: Any, args: Mapping[str, Any]) -> Iterator[None]:
    """While a relayed print runs the usual way: one that turns out, once
    sliced, to need a yes to its plate asks for it instead of going on."""
    if not understood(block):
        yield
        return
    token = _asking.set(Asking(
        _model_of(args), _printer_of(args), choices_of(args), ANOTHER_YES, name=_name_of(args), may_print=True,
    ))
    try:
        yield
    finally:
        _asking.reset(token)


def _why_not(block: Mapping[str, Any], consent: Any, kept: WaitingPlate | None, args: Mapping[str, Any]) -> str:
    """Why *block* is not the yes to the plate kept here, or ``""`` when it is."""
    from kiln.print_consent import SOURCE_HOSTED_APPROVAL

    if kept is None or block.get("plate_id") != kept.id:
        return NO_KEPT_PLATE
    until = getattr(consent, "expires_at", None)
    if (
        getattr(consent, "source", "") != SOURCE_HOSTED_APPROVAL
        or until is None or time.time() >= until
        or block.get("door") != DOOR
        or not kept.picture_sha256 or block.get("shown_pixels_sha") != kept.picture_sha256
        or str(block.get("file_sha256") or "").lower() != kept.model_sha256
        or str(block.get("printer_name") or "").strip().lower() != kept.printer_name.strip().lower()
    ):
        return ANOTHER_YES
    if _words_of(args) != _words_of(kept.choices):
        return CHOICES_CHANGED
    return "" if kept.intact() else FILE_CHANGED


def _run_kept(block: Mapping[str, Any], consent: Any, kept: WaitingPlate, args: dict[str, Any], run: Run) -> Any:
    """Run the print tool on the plate *kept* under the person's yes to it."""
    from kiln.bridge_client import take_bed_answer
    from kiln.print_consent import reset_consent, set_consent

    take_bed_answer(consent, block, args.get("printer_name"))
    yes = dataclasses.replace(
        consent, file_name=kept.path, file_sha256=kept.sha256, preview_sha256=kept.sha256,
        tool_slot_approval=kept.binding,
    )
    said, starting = set_consent(yes), _starting.set(kept)
    try:
        return run(args)
    finally:
        _starting.reset(starting)
        reset_consent(said)


def _ask(
    args: dict[str, Any], *, why: str, run: Run, name: str = "", lead: str = "", asked_by: str = "",
    only_asked: bool = False,
) -> dict[str, Any]:
    """Put the question for this print: the one already waiting when it is
    still about the plate that would print, else a new slice and a new ask.
    One at a time for a model and a printer, so a call that comes while
    another slices the same print is answered with that one's question."""
    with _one_question(_model_of(args), _printer_of(args)):
        return _ask_now(args, why=why, run=run, name=name, lead=lead, asked_by=asked_by, only_asked=only_asked)


_slicing_lock = threading.Lock()
_slicing: dict[tuple[str, str], list[Any]] = {}


@contextlib.contextmanager
def _one_question(model_sha256: str, printer_name: str) -> Iterator[None]:
    """Hold the only question about this model on this printer."""
    key = (model_sha256, printer_name.strip().lower())
    with _slicing_lock:
        held = _slicing.setdefault(key, [threading.Lock(), 0])
        held[1] += 1
    try:
        with held[0]:
            yield
    finally:
        with _slicing_lock:
            held[1] -= 1
            if not held[1]:
                _slicing.pop(key, None)


def _ask_now(
    args: dict[str, Any], *, why: str, run: Run, name: str, lead: str, asked_by: str, only_asked: bool,
) -> dict[str, Any]:
    from kiln.print_consent import reset_consent, set_consent

    kept = waiting_plate.waiting(_model_of(args), _printer_of(args))
    if kept is not None:
        name = name or kept.name
        same = kept.choices == choices_of(args) if only_asked else _words_of(kept.choices) == _words_of(args)
        if not same:
            why = why if why == FIRST_ASK else CHOICES_CHANGED
        elif why in (FIRST_ASK, NO_KEPT_PLATE, ANOTHER_YES):
            state, changed = _state_of(kept)
            if state == "approved" and only_asked:
                return {"success": True, "plate_ask": "approved", "plate_id": kept.id}
            if state == "waiting":
                return _needed(kept, why)
            if changed:
                why, lead = SPOOLS_CHANGED, changed
        waiting_plate.drop(kept)
    asking = Asking(
        _model_of(args), _printer_of(args), choices_of(args), why, name=name or _name_of(args), lead=lead,
        asked_by=asked_by,
    )
    token, said = _asking.set(asking), set_consent(None)
    try:
        answer = run(args)
    finally:
        reset_consent(said)
        _asking.reset(token)
    return answer if isinstance(answer, dict) else _not_asked()


def _state_of(kept: WaitingPlate) -> tuple[str, str]:
    """``(state, what changed)`` of the ask about *kept*: ``waiting`` or
    ``approved`` while it is still the question to answer, else ``""``."""
    from kiln import bridge_client, server

    with contextlib.suppress(Exception):  # a printer that cannot be read is read again at the start
        adapter = server._resolve_adapter(kept.printer_name)
        now = adapter.tool_slot_approval(kept.path, kept.binding["plate"], kept.mapping)
        if now and now["slots"] != kept.binding["slots"]:
            return "", _spools_changed(kept.binding["slots"], now["slots"])
    if not kept.intact():
        return "", ""
    said = bridge_client.read_the_account(file_sha256=kept.model_sha256, printer_name=kept.printer_name)
    if said is None:
        return ("waiting" if (kept.ask.get("expires_at") or 0) > time.time() else ""), ""
    if said.pending_id != kept.ask.get("id"):
        return "", ""
    if said.pending_state == "waiting":
        return "waiting", ""
    return ("approved" if said.allowed and said.kind == "approval" else ""), ""


# ---------------------------------------------------------------------------
# Putting the question
# ---------------------------------------------------------------------------


def put(asking: Asking, adapter: Any, sliced_path: str, *, mapping: Any, reply: dict[str, Any]) -> dict[str, Any]:
    """Keep the plate at *sliced_path* and ask the person about it.  The
    call's answer: that they have been asked, or why nobody was."""
    from kiln import bridge_client, server

    if not waiting_plate.keeps_here():
        return _not_asked()
    binding = adapter.tool_slot_approval(sliced_path, 1, mapping if isinstance(mapping, list) else None)
    if binding and {"hotends", "mapping"} & set(binding):
        return _refused(RIGHT_NOZZLE_CODE, _RIGHT_NOZZLE_SAID)
    if (
        not binding or not isinstance(mapping, list)
        or {tray for tray in mapping if tray != -1} != {row[0] for row in binding["slots"]}
    ):
        return _not_ready(adapter, sliced_path, mapping)
    if not bridge_client.account_bearer():
        return _not_asked()
    kept_path = waiting_plate.copy_of(sliced_path)
    kept = None
    scratch = tempfile.mkdtemp(prefix="kiln-plate-still-")
    try:
        card = _card(asking, kept_path, printer_id=str(reply.get("printer_id") or ""))
        if card is None:
            return _not_asked()
        picture = _picture(kept_path, mapping, binding, scratch)
        if bridge_client.picture_for_ask(picture) is None:
            return _refused(NOT_SHOWN_CODE, _NO_PICTURE_SAID)
        bridge_client.forget_ask(asking.model_sha256, asking.printer_name)
        ask = bridge_client.ask_the_account(
            file_sha256=asking.model_sha256, file_name=os.path.basename(kept_path), named=asking.name,
            printer_name=asking.printer_name, picture_path=picture, shown_door="",
            card=card, local_path=kept_path,
            sliced_plate=_facts(adapter, binding),
        )
        if ask is None or ask.refused or not ask.id:
            return _not_asked()
        if not ask.plate_id:
            # Held as some other ask: a yes to it could not start this plate.
            bridge_client.withdraw_ask(asking.model_sha256, asking.printer_name)
            return _not_asked()
        ends = ask.expires_at or time.time() + bridge_client.ASK_LIFETIME_S
        plate = WaitingPlate(
            id=ask.plate_id, path=kept_path, binding=binding, mapping=list(mapping),
            picture_sha256=ask.shown_pixels_sha, model_sha256=asking.model_sha256, printer_name=asking.printer_name,
            choices=asking.choices, name=asking.name,
            ask={"id": ask.id, "expires_at": ends, "alert_devices": ask.alert_devices},
            # A yes given in the ask's last minute lives as long as any other.
            ends_at=ends + bridge_client.ASK_LIFETIME_S, machine=_machine_of(adapter), reply=reply,
        )
        # The copy is what will be started, so it has to be the plate shown.
        if not plate.intact() or not waiting_plate.keep(plate):
            bridge_client.withdraw_ask(asking.model_sha256, asking.printer_name)
            return _not_asked()
        kept = plate
        server._audit("slice_and_print", "consent_pending_posted", details={
            "file": asking.name, "printer": asking.printer_name, "pending": ask.id, "picture_sent": True,
            "plate": ask.plate_id, "card": list(ask.card_sent),
        })
        return _needed(kept, asking.why, asking.lead)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if kept is None:
            waiting_plate.remove(kept_path)


def _facts(adapter: Any, binding: Mapping[str, Any]) -> dict[str, Any]:
    """The plate and its spools as the account is told them."""
    from kiln.printers.bambu import model_of_serial
    from kiln.several_filaments import FINISHED_ON, finished_one

    model = model_of_serial(adapter._serial) or str(adapter.declared_printer_model() or "").strip().lower()
    return {
        "kind": adapter._own_tool_box().kind, "sha256": binding["sha256"], "plate": binding["plate"],
        "slots": binding["slots"], "first_here": model not in FINISHED_ON and not finished_one(adapter),
    }


def _picture(sliced_path: str, mapping: list[int], binding: Mapping[str, Any], scratch: str) -> str | None:
    """A picture of the sliced plate in the colors loaded to print it, or
    ``None`` when none is made in :data:`_PICTURE_WAIT_S`."""
    from kiln import server, stage_cache
    from kiln.several_filaments import job_of_file

    job = job_of_file(sliced_path, binding["plate"])
    if job is None:
        return None
    loaded = {row[0]: row[1] for row in binding["slots"]}
    recolor = {}
    for filament, tray in zip(job.filaments, mapping, strict=False):
        if filament.hex6 and loaded.get(tray):
            recolor[filament.hex6] = loaded[tray]
    made: list[str | None] = []

    def paint() -> None:
        with contextlib.suppress(Exception):
            if stage_cache.document() is None:
                # The bridge may be the only Kiln that runs here, and the
                # painter draws nothing without the stage's look.
                stage_cache.refresh()
            made.append(server._paint_still_for_ask(sliced_path, scratch, binding["plate"], recolor=recolor)[0])

    worker = threading.Thread(target=paint, name="kiln-plate-still", daemon=True)
    worker.start()
    worker.join(_PICTURE_WAIT_S)
    return made[0] if made else None


def _card(asking: Asking, sliced_path: str, *, printer_id: str = "") -> Any:
    """What the person's card says beside the plate, its spools and picture.
    Every word of the owner's own the plate was sliced on is on it, or there
    is no card: ``None``."""
    from kiln import server
    from kiln.experimental_print import asked_facts, file_owner_words
    from kiln.print_consent import what_the_print_states

    figures = server._figures_for_ask(sliced_path, 1)
    states: dict[str, Any] = {}
    with contextlib.suppress(Exception):  # the rows below hold the ask; these make it fuller
        states = what_the_print_states(
            sliced_path, sliced_path, printer_id=printer_id,
            material=str(asking.choices["material"] or ""),
        )
    try:
        words = {
            **asked_facts(
                soft_nozzle_confirmed=asking.choices["soft_nozzle_confirmed"],
                mixed_nozzle_experiment=asking.choices["mixed_nozzle_experiment"],
                material=asking.choices["material"],
            ),
            **file_owner_words(sliced_path),
        }
        if words:
            states["owner_words"] = words
        card = _card_of(asking, figures, states)
        if set(card.fields().get("owner_words") or {}) != set(words):
            return None
    except Exception:  # noqa: BLE001 -- a card that may leave something out is not sent
        logger.debug("the owner's words for the plate were not read", exc_info=True)
        return None
    return card


def _card_of(asking: Asking, figures: Mapping[str, Any], states: dict[str, Any]) -> Any:
    from kiln import bridge_client, server

    return bridge_client.AskCard(
        printer_label=_printer_said(asking.printer_name), print_time_s=figures.get("print_time_s"),
        filament_g=figures.get("filament_g"), material=figures.get("material") or "",
        printer_state=server._printer_state_for_ask(asking.printer_name), facts=states,
        bed=bridge_client.bed_to_ask_about(asking.printer_name), asked_by=asking.asked_by,
    )


# ---------------------------------------------------------------------------
# Starting the kept plate
# ---------------------------------------------------------------------------


def start(kept: WaitingPlate, *, printer_name: str | None, call: Mapping[str, Any]) -> dict[str, Any]:
    """Send the kept plate to the printer and start it, for the print tool.
    Nothing is sliced here.  Every gate a start meets is met again, and spools
    or a file that changed since the card start nothing."""
    from kiln import plate_state, print_keeping, server
    from kiln.print_start_verdict import resolve_print_start
    from kiln.several_filaments import APPROVAL_CODE
    from kiln.tool_results import unwrap_tool_result

    adapter = server._resolve_adapter(printer_name)
    if _machine_of(adapter) != kept.machine:
        # The name now belongs to another printer.
        return _changed_answer(NO_KEPT_PLATE, "")
    name = os.path.basename(kept.path)
    if not kept.intact():
        return _changed_answer(FILE_CHANGED, _FILE_CHANGED_SAID)
    now = adapter.tool_slot_approval(kept.path, kept.binding["plate"], kept.mapping)
    if not now:
        return _not_ready(adapter, kept.path, kept.mapping)
    if now["slots"] != kept.binding["slots"]:
        return _changed_answer(SPOOLS_CHANGED, _spools_changed(kept.binding["slots"], now["slots"]))
    if block := plate_state.start_refusal(adapter, local_path=kept.path):
        return block
    if block := server._no_yes_before_sending("slice_and_print", kept.path, None, printer_name=printer_name):
        return block
    effective = server._resolve_effective_printer_name(printer_name)
    if block := server._emergency_latch_error("slice_and_print", effective):
        return block
    upload = adapter.upload_file(kept.path)
    file_name = upload.file_name or name
    if block := server._emergency_latch_error("slice_and_print", effective):
        return block
    ready = unwrap_tool_result(server.preflight_check(printer_name=printer_name, start_door_gates_plate=True))
    if not ready.get("ready", False):
        return server._error_dict(ready.get("summary", "Pre-flight checks failed"), code="PREFLIGHT_FAILED")
    if block := server._preview_gate_error("slice_and_print", kept.path, None, printer_name=printer_name):
        return block
    sent_at = time.monotonic()
    result = adapter.start_print(
        file_name, use_ams=True, ams_mapping=list(kept.mapping), local_file_path=kept.path, **call,
    )
    server._note_print_started(adapter, result)
    verdict = resolve_print_start(adapter, result, sent_at=sent_at, file_name=name, print_file=kept.path)
    if not verdict.ok and (verdict.error or {}).get("code") == APPROVAL_CODE:
        return _changed_answer(
            SPOOLS_CHANGED, "The spools or the file changed just as Kiln was starting the print. Nothing was started.",
        )
    said = kept.name or "the print"
    if verdict.confirmed:
        message = f"Sent the plate you approved and started printing {said}."
    elif verdict.ok:
        message = (
            f"Sent the plate you approved and the print command for {said}. The printer has not confirmed it is "
            "running yet: call `printer_status` to watch it start."
        )
    else:
        message = f"Kiln sent the plate you approved, but the printer did not start it. {verdict.message}"
    answer: dict[str, Any] = {
        "success": verdict.ok, "print_start": verdict.state, "upload": upload.to_dict(), "print": verdict.to_dict(),
        "plate_id": kept.id, "message": message, **kept.reply, **print_keeping.reply_fields(result),
    }
    if verdict.error is not None:
        answer["error"] = verdict.error
    if verdict.what_you_will_see:
        answer["what_you_will_see"] = list(verdict.what_you_will_see)
    return answer


# ---------------------------------------------------------------------------
# Words and answers
# ---------------------------------------------------------------------------

_RIGHT_NOZZLE_SAID = (
    "This print uses the printer's right nozzle, and only the computer Kiln runs on can show you which nozzle it will "
    "be. Start it from an app on that computer and say yes there. Nothing was sent to the printer."
)
_NO_PICTURE_SAID = (
    "Kiln couldn't make a picture of this print in its colors, so it can't be approved from a phone. Start it from an "
    "app on the computer Kiln runs on and say yes there. Nothing was sent to the printer."
)
_ONE_COLOR_NOW_SAID = (
    "The plate you approved is no longer waiting on that computer, and sliced again this prints in one color. Nothing "
    "was started. Ask to print it again."
)
_FILE_CHANGED_SAID = "The sliced file you approved is not the one on this computer any more. Nothing was started."
_LEADS = {
    NO_KEPT_PLATE: "The plate you approved is no longer waiting on that computer, so nothing was started.",
    CHOICES_CHANGED: "This print was asked for differently than the one you approved, so nothing was started.",
    FILE_CHANGED: _FILE_CHANGED_SAID,
    ANOTHER_YES: "A print in several colors needs a yes to its own plate and spools, so nothing was started yet.",
}


def spools_said(slots: Any) -> str:
    """The spools of a plate in words: ``red PLA from slot 5 and white PLA from slot 2``."""
    from kiln.ams_routing import _color_name, _listed

    return _listed([
        f"{_color_name(color)} {material} from {where}" if color
        else f"{material} from {where} (color not set on the printer)"
        for _tray, color, material, where in slots
    ])


def _spools_changed(was: Any, now: Any) -> str:
    """What the slots hold now, beside what the person approved."""
    from kiln.ams_routing import _color_name

    said = []
    for (_t, color, material, where), (_n, color_now, material_now, _w) in zip(was, now, strict=False):
        slot = f"{where[:1].upper()}{where[1:]}"
        before, after = _color_name(color) if color else "", _color_name(color_now) if color_now else ""
        if material != material_now:
            said.append(f"{slot} now holds {material_now}, not the {material} you approved.")
        elif color == color_now:
            continue
        elif not after:
            said.append(f"{slot} no longer has a color set on the printer; you approved {before}.")
        elif not before:
            said.append(f"{slot} now holds {after}; it had no color set when you approved it.")
        elif after == before:
            said.append(f"{slot} now holds another shade of {after} than the one you approved.")
        else:
            said.append(f"{slot} now holds {after}, not the {before} you approved.")
    return " ".join([*(said or ["The loaded spools are not the ones you approved."]), "Nothing was started."])


def _needed(kept: WaitingPlate, why: str, lead: str = "") -> dict[str, Any]:
    """The answer while the person is being asked about *kept*."""
    lead = lead or _LEADS.get(why, "")
    question = (
        f"Kiln is asking you about {kept.name or 'this print'} on {_printer_said(kept.printer_name)}, on your phone or "
        f"at kiln3d.com/monitor: it shows the plate and its spools, {spools_said(kept.binding['slots'])}. "
        "It starts only after you say yes there."
    )
    return {
        "success": False, "error": {"code": NEEDED_CODE, "message": f"{lead} {question}".strip()},
        "why": why, "name": kept.name, "printer_name": kept.printer_name, "plate_id": kept.id,
        "pending": {key: value for key, value in kept.ask.items() if value is not None},
        "approval": {"still_stands": why == ANOTHER_YES},
    }


def _refused(code: str, message: str) -> dict[str, Any]:
    return {"success": False, "error": {"code": code, "message": message}, "approval": {"still_stands": True}}


def _not_asked() -> dict[str, Any]:
    return _refused(NOT_ASKED_CODE, (
        "Kiln on your computer couldn't put this print to your Kiln account to ask you about it. Check that Kiln is "
        "signed in there, then ask again. Nothing was sent to the printer."
    ))


def _not_ready(adapter: Any, path: str, mapping: Any) -> dict[str, Any]:
    """Why the printer's slots cannot print the plate at *path* now."""
    from kiln.several_filaments import SLOT_CODE

    held = adapter._tool_slot_hold(
        os.path.basename(path), 1, {"local_file_path": path, "ams_mapping": mapping, "use_ams": True},
    )
    if held is not None:
        return _refused(str(getattr(held, "code", "") or SLOT_CODE), held.message)
    return _refused(SLOT_CODE, (
        "The printer hasn't said what is in its filament slots, so nothing was started. Check that it is on, then try "
        "again."
    ))


def _changed_answer(why: str, said: str) -> dict[str, Any]:
    return {
        "success": False, "error": {"code": NEEDED_CODE, "message": said}, "why": why,
        "approval": {"still_stands": False},
    }


def _code_of(answer: Any) -> str:
    error = answer.get("error") if isinstance(answer, dict) else None
    return str(error.get("code") or "") if isinstance(error, dict) else ""


def _changed(answer: Any) -> tuple[str, str]:
    """``(why, what is said)`` when the kept plate was not started because it,
    or its spools, changed; ``("", "")`` for any other answer."""
    if _code_of(answer) != NEEDED_CODE:
        return "", ""
    return str(answer.get("why") or FILE_CHANGED), str(answer["error"].get("message") or "")


def _still_stands(answer: Any) -> bool:
    said = answer.get("approval") if isinstance(answer, dict) else None
    return isinstance(said, dict) and said.get("still_stands") is True


def title_of(name: Any) -> str:
    """*name*, handed over for a card, as a quoted title (``“gear ornament, v2”``),
    or ``""`` for anything that is not a plain name: what
    :func:`kiln.print_consent.saved_version_words` refuses, a path or a link."""
    from kiln.print_consent import saved_version_words

    if not isinstance(name, str) or len(name) > _NAME_MAX or _A_PLACE.search(name):
        return ""
    return saved_version_words(name)


def _machine_of(adapter: Any) -> str:
    from kiln.registry import stable_machine_fingerprint

    return stable_machine_fingerprint(adapter) or ""


def _printer_said(printer_name: str) -> str:
    from kiln import server

    return server._printer_label_for_a_person(printer_name)


def _printer_of(args: Mapping[str, Any]) -> str:
    from kiln import server

    return str(args.get("printer_name") or "").strip() or server._resolve_effective_printer_name(None)


def _model_of(args: Mapping[str, Any]) -> str:
    from kiln.resume_provenance import file_sha256

    return file_sha256(args.get("input_path")) or ""


def _name_of(args: Mapping[str, Any]) -> str:
    """The saved version Kiln's records say the model is, or ``""``: never the
    name of a downloaded copy."""
    with contextlib.suppress(Exception):
        from kiln.print_consent import display_name, is_saved_version_name

        shown = display_name(str(args.get("input_path") or ""), file_sha256=_model_of(args))
        return shown if is_saved_version_name(shown) else ""
    return ""


def _may_need_it(args: Mapping[str, Any]) -> bool:
    """Whether this model may print in several colors from slots of their own
    on its printer, read from the model and the printer before anything is
    sliced.  The sliced file has the last word (:func:`needed_here`)."""
    from kiln.several_filaments import job_of_model

    if not may_ask_on(args.get("printer_name")):
        return False
    path = str(args.get("input_path") or "")
    return path.lower().endswith((".glb", ".gltf")) or job_of_model(path) is not None
