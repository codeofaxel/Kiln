"""Walk a home or a park on a printer one confirmed step at a time.

Each step is sent only to the model it is set up as, idle, cold and with
an empty plate, carrying only the allowed words, and says what the person
should see.  The printer's own stop, pause and power switch always work.

What Kiln's servers are told about a step: which axes the printer said were
homed just before it and just after it (``"unknown"`` when the printer cannot
say), sent with the next ask, and the person's answer to its question, the
last step's included (:func:`walk_went_right`, :func:`walk_went_wrong`).
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, NamedTuple

from kiln.printers.base import PrinterError, PrinterStatus
from kiln.printers.command_verdict import CommandVerdict
from kiln.served_answer import read_refusal

logger = logging.getLogger(__name__)

__all__ = [
    "COLD_MAX_C", "HOMED_UNKNOWN", "SENDER", "WALK_LARGEST", "WALK_LARGEST_MOTOR", "WALK_M221_SHAPES",
    "WALK_MAKER_LINES", "WALK_NEEDS_ONE_OF", "WALK_REQUIRES", "WALK_VERBS", "WALK_WORDS", "WalkRefused",
    "homed_reading", "walk_offer", "walk_step", "walk_went_right", "walk_went_wrong",
]

#: This module's name in :data:`kiln.outbound_guard.VERSION_FIELDS`.
SENDER = "kiln/printers/motion_walk.py"

SCHEMA = "motion_walk/1"
WALK_VERBS = ("home", "park")

#: The warmest a nozzle or bed may read for a step to be sent, with no
#: heater set at all.
COLD_MAX_C: float = 45.0

#: How long a step is watched for a fault after it is sent, when the step
#: does not ask for longer; and the longest a step may ask for.
STEP_WATCH_S: float = 10.0
STEP_WATCH_MAX_S: float = 60.0

#: A walk nobody has advanced for this long starts again from its first step.
WALK_IDLE_S: float = 30 * 60

#: The only words a walk step may carry, each with the only letters it may
#: carry: ``None`` takes a plain number, a tuple names the only values
#: (``""`` is the letter alone).  Anything else is refused.
_NUMBER = re.compile(r"-?(?:\d{1,5}(?:\.\d{1,4})?)")
#: The largest size a number may have, by word and letter: no desktop
#: printer travels further, moves faster or drives a motor harder.
WALK_LARGEST: dict[str, float] = {"X": 400.0, "Y": 400.0, "Z": 400.0, "F": 30000.0}
WALK_LARGEST_MOTOR: float = 2.0
_WORD = re.compile(r"[A-Z](?:-?\d+(?:\.\d+)?)?")
WALK_WORDS: dict[str, dict[str, tuple[str, ...] | None]] = {
    "G90": {},
    "G91": {},
    "G0": {"X": None, "Y": None, "Z": None, "F": None},
    "G1": {"X": None, "Y": None, "Z": None, "F": None},
    "G28": {"X": ("",), "Y": ("",), "T": ("300",), "R": ("",)},
    "G150.3": {},
    "G380": {"S": ("2", "3"), "Z": None, "F": None},
    "M17": {"X": None, "Y": None, "Z": None},
    "M221": {"S": ("",), "R": ("",), "X": ("0",), "Y": ("0",), "Z": ("0",)},
}
#: Words that must carry at least one of these letters to mean anything here.
WALK_NEEDS_ONE_OF: dict[str, str] = {"G0": "XYZ", "G1": "XYZ", "G28": "XY", "G380": "Z", "M221": "SRXYZ"}
#: ``M221`` in exactly these shapes; with a number after ``S`` it is another command.
WALK_M221_SHAPES = (("S",), ("R",), ("X0", "Y0", "Z0"))
#: Whole lines a printer maker's own firmware defines, taken only exactly as
#: written: no arguments, nothing after them, compared as one string.
WALK_MAKER_LINES: frozenset[str] = frozenset({"BOX_MOVE_TO_SAFE_POS"})
#: What a step may say it needs before it is sent, each checked on the
#: printer right before the step goes.  A step needing anything else is not
#: sent.
WALK_REQUIRES = ("homed_xy",)


def _line_is_allowed(line: Any) -> bool:
    """Whether *line* is one a walk step may carry, written the one way it is
    sent: capitals and single spaces only.  Anything that would make the sent
    line differ from the one read (a number, checksum, comment, control or
    non-ASCII character, lowercase) is refused."""
    if not isinstance(line, str) or not line or len(line) > 64:
        return False
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in line):
        return False
    if line in WALK_MAKER_LINES:
        return True
    words = line.split(" ")
    if any(_WORD.fullmatch(word) is None for word in words):
        return False
    letters = WALK_WORDS.get(words[0])
    if letters is None:
        return False
    seen: set[str] = set()
    for word in words[1:]:
        letter, value = word[0], word[1:]
        if letter not in letters or letter in seen:
            return False
        seen.add(letter)
        takes = letters[letter]
        if takes is None:
            if _NUMBER.fullmatch(value) is None:
                return False
            largest = WALK_LARGEST_MOTOR if words[0] == "M17" else WALK_LARGEST[letter]
            if abs(float(value)) > largest or (letter == "F" and float(value) <= 0):
                return False
        elif value not in takes:
            return False
    needed = WALK_NEEDS_ONE_OF.get(words[0])
    if needed is not None and not seen & set(needed):
        return False
    return not (words[0] == "M221" and tuple(words[1:]) not in WALK_M221_SHAPES)


#: What a walk sends for a homed-axes reading the printer could not give.
HOMED_UNKNOWN = "unknown"
#: The axes a homed-axes reading may name, in the order it names them.
_AXES = ("x", "y", "z")


class _Progress(NamedTuple):
    """Where one walk stands in this process."""

    #: The step the person may ask for next; one past the last once the
    #: last step was sent and their answer to it is awaited.
    next_step: int
    total: int
    at: float
    #: The homed-axes reading of the step sent last, sent with the next ask.
    reading: dict[str, Any]


#: Where each walk stands in this process: ``{(machine, verb): _Progress}``.
_progress: dict[tuple[str, str], _Progress] = {}


class WalkRefused(PrinterError):
    """A walk step was not sent.  ``code`` names why; nothing moved."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# The floor
# ---------------------------------------------------------------------------


def _machine_reports(adapter: Any) -> str:
    """The catalogue model the printer's own report names, when every way it
    reports itself agrees with the model it is set up as; else refuse."""
    from kiln.printer_model_check import _row, check_printer_model, move_refusal

    disagreement = move_refusal(adapter)
    if disagreement:
        raise WalkRefused("PRINTER_MODEL_DISAGREES", disagreement)
    check = check_printer_model(adapter)
    channels_of = getattr(adapter, "get_identity_channels", None)
    channels = channels_of() if callable(channels_of) else {}
    agree = (
        check.status == "match" and bool(check.declared_row) and bool(channels)
        and all(_row(claim) == check.declared_row for claim in channels.values())
    )
    if not agree:
        raise WalkRefused(
            "PRINTER_MODEL_UNPROVEN",
            "Nothing was sent. Kiln could not confirm from the printer's own serial number and firmware name "
            "that it is the model it is set up as, and a walk is sent only to a printer that proves it.",
        )
    return str(check.declared_row)


def _who_it_is(adapter: Any, *, for_offer: bool = False) -> tuple[str, dict[str, Any] | None]:
    """``(model, proof)``: the catalogue model and, when the machine cannot
    prove it, the owner's-word proof the request carries (``None`` for the
    machine's own report).  Refuses when neither is there; *for_offer*
    accepts a printer whose owner has not been asked yet, since an offer
    moves nothing."""
    from kiln.printers import owner_model

    try:
        return _machine_reports(adapter), None
    except WalkRefused as refused:
        if refused.code != "PRINTER_MODEL_UNPROVEN":
            raise
        unproven = refused
    state = owner_model.state_of(adapter)
    if state.kind == owner_model.KIND_CONFIRMED or (for_offer and state.kind == owner_model.KIND_TO_CONFIRM):
        return str(state.row), state.proof()
    if state.kind == owner_model.KIND_TO_CONFIRM:
        raise WalkRefused(
            "PRINTER_MODEL_UNPROVEN",
            "Nothing was sent. This printer does not say which model it is, so Kiln asks you first, in a "
            "question your assistant cannot answer. Start the walk again from an app that can show Kiln's "
            "own questions to you (such as Claude Desktop), and answer it there.",
        )
    if state.refusal and callable(getattr(adapter, "factory_bed_size_mm", None)):
        raise WalkRefused("PRINTER_MODEL_UNPROVEN", f"Nothing was sent. {state.refusal}")
    raise unproven


def homed_reading(adapter: Any) -> list[str] | str:
    """Which axes the printer says are homed, read off it now: the ones it
    names of ``x``, ``y`` and ``z``, in that order, or :data:`HOMED_UNKNOWN`
    when it cannot say.  Never a guess; never raises."""
    reader = getattr(adapter, "homed_axes_now", None)
    try:
        axes = reader() if callable(reader) else None
    except Exception:  # noqa: BLE001 -- a reading that fails proves nothing
        logger.debug("walk: homed axes unreadable", exc_info=True)
        axes = None
    if not isinstance(axes, (set, frozenset, list, tuple)) or not all(isinstance(a, str) for a in axes):
        return HOMED_UNKNOWN
    named = {a.strip().lower() for a in axes}
    return [axis for axis in _AXES if axis in named]


def _homed_xy(adapter: Any) -> list[str]:
    """Refuse unless X and Y are homed, read off the printer now; the
    reading it took."""
    axes = homed_reading(adapter)
    if axes == HOMED_UNKNOWN:
        raise WalkRefused(
            "HOMED_UNKNOWN",
            "Nothing was sent. Kiln could not read whether the printer knows where its head is, and this step "
            "runs only once it does. Check the printer is connected, then try again.",
        )
    if not {"x", "y"} <= set(axes):
        raise WalkRefused(
            "PRINTER_NOT_HOMED",
            "Nothing was sent. The printer has not found its home position since it was switched on, and this "
            "step runs only once it has. Kiln does not home it for this step, because homing touches the plate: "
            "home it from the printer's own screen with the plate empty, then try again.",
        )
    return list(axes)


def _reading(adapter: Any) -> dict[str, float]:
    """The printer's state as a walk needs it: idle, no heater set, cold."""
    state = adapter.get_state()
    if state.state is not PrinterStatus.IDLE:
        raise WalkRefused(
            "PRINTER_NOT_IDLE",
            f"Nothing was sent. The printer is {state.state.value}; a walk runs only on an idle printer.",
        )
    reading: dict[str, float] = {}
    for what, actual, target in (
        ("nozzle", state.tool_temp_actual, state.tool_temp_target),
        ("bed", state.bed_temp_actual, state.bed_temp_target),
    ):
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (actual, target)):
            raise WalkRefused(
                "NOT_COLD",
                f"Nothing was sent. Kiln could not read the {what}'s temperature and target, and a walk step "
                "is sent only to a printer it can see is cold.",
            )
        if target > 0:
            raise WalkRefused(
                "NOT_COLD",
                f"Nothing was sent. The {what} is set to heat to {target:g} °C; a walk is done cold. Switch "
                "the heater off, let it cool, then try again.",
            )
        if actual > COLD_MAX_C:
            raise WalkRefused(
                "NOT_COLD",
                f"Nothing was sent. The {what} reads {actual:g} °C; a walk is done cold, at or below "
                f"{COLD_MAX_C:g} °C. Let it cool, then try again.",
            )
        reading[f"{what}_c"] = float(actual)
        reading[f"{what}_target_c"] = float(target)
    return reading


def _plate_is_empty(adapter: Any, plate_clear: Any) -> None:
    from kiln.plate_state import plate_occupancy

    if not plate_occupancy(adapter).clear:
        raise WalkRefused(
            "PLATE_NOT_CLEAR",
            "Nothing was sent. Kiln's own record does not say this printer's plate is empty, and a walk runs "
            "only on an empty one. Take everything off the plate, tell Kiln it is clear, then try again.",
        )
    if plate_clear is not True:
        raise WalkRefused(
            "PLATE_CLEAR_REQUIRED",
            "Nothing was sent. Look at the plate now: a walk runs only once you have said it is empty "
            "(plate_clear=true).",
        )


def _firmware(adapter: Any) -> str:
    reader = getattr(adapter, "reported_firmware_version", None)
    version = reader() if callable(reader) else None
    if not isinstance(version, str) or not version.strip():
        raise WalkRefused(
            "FIRMWARE_UNKNOWN",
            "Nothing was sent. The printer has not stated its firmware version, and a walk counts only for "
            "the version it ran on. Check the printer is connected, then try again.",
        )
    return version.strip()


def _machine(adapter: Any) -> str:
    from kiln.plate_state import machine_id

    return machine_id(adapter) or f"object-{id(adapter)}"


def _in_order(adapter: Any, verb: str, step: int, saw_previous: Any) -> None:
    if isinstance(step, bool) or not isinstance(step, int) or step < 1:
        raise WalkRefused("INVALID_ARGUMENT", "Nothing was sent. A walk step is asked for by its number, from 1.")
    if step == 1:
        return
    key = (_machine(adapter), verb)
    held = _progress.get(key)
    expected, when = (held.next_step, held.at) if held is not None else (0, 0.0)
    if expected != step or time.monotonic() - when > WALK_IDLE_S:
        _progress.pop(key, None)
        raise WalkRefused(
            "STEP_OUT_OF_ORDER",
            f"Nothing was sent. Step {step} follows step {step - 1}, sent a short while before it; start the "
            "walk again from step 1.",
        )
    if saw_previous is not True:
        raise WalkRefused(
            "STEP_NOT_CONFIRMED",
            f"Nothing was sent. Step {step} is sent only after you have said step {step - 1} did what it "
            "described (saw_previous=true). If it did not, say so with walk_went_wrong.",
        )


def _refuse_a_line_not_allowed(lines: list[str]) -> None:
    for line in lines:
        if not _line_is_allowed(line):
            raise WalkRefused(
                "LINE_REFUSED",
                "Nothing was sent. The step handed over carried a line a walk does not send: a walk moves "
                "the head and the bed, and never heats, extrudes or runs anything else.",
            )


# ---------------------------------------------------------------------------
# The asks
# ---------------------------------------------------------------------------


def _ask(adapter: Any, verb: str, walk: dict[str, Any], *, asked_by_person: bool) -> Any:
    """One ask of the served door.  What this install read off the machine
    goes through the outbound guard here, with the firmware version declared
    as one; no serial number is sent."""
    from kiln.outbound_guard import VERSION_FIELDS, scrub
    from kiln.server import _pro_api_call

    model = str(getattr(adapter, "_printer_model", "") or "").strip().lower()
    return _pro_api_call(
        "motion_plan", _asked_by_user=asked_by_person,
        printer_id=model, verb=verb, walk=scrub(walk, version_keys=VERSION_FIELDS[SENDER]),
    )


def _refusal_of(answer: Any) -> tuple[str, str] | None:
    if isinstance(answer, dict) and isinstance(answer.get("walk"), dict):
        return None
    if isinstance(answer, dict):
        return str(answer.get("code") or "NO_ANSWER"), read_refusal(answer).words("Kiln's servers gave no walk step.")
    return "NO_ANSWER", "Kiln's servers gave no walk step."


def _report(adapter: Any, verb: str, step: int, kind: str, code: str, reports: str | None, firmware: str | None,
            proof: dict[str, Any] | None = None, reading: dict[str, Any] | None = None) -> bool:
    try:
        answer = _ask(adapter, verb, {
            "op": "report", "machine_reports": reports or "", "firmware": firmware or "",
            "problem": {"step": int(step), "kind": kind, "code": code},
            **({"reading": reading} if reading else {}),
            **({"model_proof": proof} if proof else {}),
        }, asked_by_person=True)
    except Exception:  # noqa: BLE001 -- the report is owed; its failure is said, never raised over a fault
        logger.warning("walk: the report could not be sent", exc_info=True)
        return False
    return isinstance(answer, dict) and isinstance(answer.get("walk"), dict) and bool(answer["walk"].get("reported"))


def _where_it_stopped(adapter: Any, verb: str, step: int, reports: str, firmware: str,
                      proof: dict[str, Any] | None, token: Any) -> dict[str, Any]:
    """After the walk's last step, when Kiln's servers asked for it: read
    where the printer says the head is and ask whether that is where the move
    should have ended.  Returns ``{"checked": bool, "where_expected": bool |
    None, "withdrawn": bool, "learning": bool, "message": str}`` and never
    raises.  ``learning``: Kiln's servers kept the move on despite a stop
    elsewhere, and the person's answer to the step's question decides."""
    unchecked = {"checked": False, "where_expected": None, "withdrawn": False, "learning": False}
    reader = getattr(adapter, "get_tool_position", None)
    try:
        position = reader() if callable(reader) else None
    except Exception:  # noqa: BLE001 -- a reading that fails proves nothing
        logger.debug("walk: head position unreadable", exc_info=True)
        position = None
    x = position.get("x") if isinstance(position, dict) else None
    y = position.get("y") if isinstance(position, dict) else None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v == v for v in (x, y)):
        return {**unchecked, "message": "Kiln could not read where the head stopped, so it could not check the spot."}
    try:
        answer = _ask(adapter, verb, {
            "op": "arrived", "machine_reports": reports, "firmware": firmware, "step": int(step),
            "stop_token": str(token or ""),
            "stopped_at": {"x": round(float(x), 1), "y": round(float(y), 1)},
            **({"model_proof": proof} if proof else {}),
        }, asked_by_person=True)
    except Exception:  # noqa: BLE001 -- the check is extra; its failure is said, never raised over a move that ended
        logger.warning("walk: where the head stopped could not be sent", exc_info=True)
        answer = None
    out = answer.get("walk") if isinstance(answer, dict) and isinstance(answer.get("walk"), dict) else None
    if out is None or out.get("checked") is not True:
        return {**unchecked, "message": "Kiln could not check where the head stopped just now."}
    return {
        "checked": True, "where_expected": out.get("where_expected") is True,
        "withdrawn": out.get("withdrawn") is True,
        "learning": out.get("learning") is True,
        "message": str(out.get("message") or ""),
    }


def walk_offer(adapter: Any, verb: str) -> dict[str, Any]:
    """Whether a walk of *verb* is on offer for *adapter*'s printer.

    ``{"offered": True, "verb", "steps_total"}`` (plus ``owner_to_confirm``
    when the owner must still answer Kiln's question about the model) or
    ``{"offered": False}``.  Sends nothing to the printer; never raises.
    """
    try:
        if verb not in WALK_VERBS:
            return {"offered": False}
        reports, proof = _who_it_is(adapter, for_offer=True)
        answer = _ask(adapter, verb, {"op": "offer", "machine_reports": reports,
                                      **({"model_proof": proof} if proof else {})}, asked_by_person=False)
        walk = answer.get("walk") if isinstance(answer, dict) else None
        if isinstance(walk, dict) and walk.get("offered") is True:
            from kiln.printers.owner_model import KIND_TO_CONFIRM

            out: dict[str, Any] = {"offered": True, "verb": verb, "steps_total": int(walk.get("steps_total") or 0)}
            if proof and proof.get("kind") == KIND_TO_CONFIRM:
                out["owner_to_confirm"] = True
            return out
    except Exception:  # noqa: BLE001 -- an offer is a courtesy
        logger.debug("walk: no offer", exc_info=True)
    return {"offered": False}


def walk_step(adapter: Any, verb: str, step: int, *, plate_clear: Any = None, saw_previous: Any = None) -> dict[str, Any]:
    """Send step *step* of the walk of *verb* and describe it.  *plate_clear*
    is the person's word that the plate is empty (every step); *saw_previous*
    that the last step did what it said (from step 2).  Raises
    :class:`WalkRefused` with nothing sent when the floor or Kiln's servers
    say no; a fault during the step ends the walk (``success: False``)."""
    from kiln.printers import motion_plan as _exec

    if verb not in WALK_VERBS:
        raise WalkRefused("INVALID_ARGUMENT", f"Nothing was sent. A walk is for one of: {', '.join(WALK_VERBS)}.")
    reports, proof = _who_it_is(adapter)
    reading = _reading(adapter)
    _plate_is_empty(adapter, plate_clear)
    firmware = _firmware(adapter)
    _in_order(adapter, verb, step, saw_previous)
    key = (_machine(adapter), verb)
    held = _progress.get(key)
    # The step before this one: what the printer said about its homed axes
    # around it, sent with the person's yes to it.
    previous = held.reading if held is not None and step > 1 and held.reading.get("step") == step - 1 else None
    answer = _ask(adapter, verb, {
        "op": "step", "machine_reports": reports, "firmware": firmware, "step": step,
        "confirmed_previous": saw_previous is True, "plate_record_clear": True,
        "plate_person_clear": plate_clear is True, **reading,
        **({"reading": previous} if previous else {}),
        **({"model_proof": proof} if proof else {}),
    }, asked_by_person=True)
    refusal = _refusal_of(answer)
    if refusal is not None:
        _exec.note_motion_outcome(adapter, verb, "refused", "walk_not_served")
        raise WalkRefused(refusal[0], f"Nothing was sent. {refusal[1]}")
    walk = answer["walk"]
    served = walk.get("step") if isinstance(walk.get("step"), dict) else {}
    lines = served.get("gcode")
    total = walk.get("steps_total")
    well_formed = (
        walk.get("schema") == SCHEMA and walk.get("verb") == verb and served.get("number") == step
        and walk.get("review") == "reviewed" and isinstance(walk.get("sequence"), str) and walk["sequence"]
        and isinstance(lines, list) and lines and all(isinstance(line, str) and line.strip() for line in lines)
        and isinstance(total, int) and not isinstance(total, bool) and step <= total
    )
    if not well_formed:
        raise WalkRefused("MALFORMED_STEP", "Nothing was sent. The step handed over was not one step of this walk.")
    _refuse_a_line_not_allowed(lines)
    if proof is not None and not all(line in WALK_MAKER_LINES for line in lines):
        raise WalkRefused(
            "PRINTER_MODEL_UNPROVEN",
            "Nothing was sent. On a printer that does not say which model it is, a walk sends only the maker's "
            "own named moves, and this step carried another line.",
        )
    requires = served.get("requires", [])
    if not isinstance(requires, list) or any(word not in WALK_REQUIRES for word in requires):
        raise WalkRefused(
            "STEP_NEEDS_UNKNOWN",
            "Nothing was sent. This step needs a check this version of Kiln cannot make. Update Kiln, then try "
            "again.",
        )
    before = _homed_xy(adapter) if "homed_xy" in requires else homed_reading(adapter)
    _progress.pop(key, None)
    snapshot = getattr(adapter, "_snapshot_faults", None)
    faults_before = set(snapshot()) if callable(snapshot) else None
    verdict = CommandVerdict.coerce(adapter.send_gcode(list(lines)), what=verb)
    asked = served.get("watch_seconds")
    watch = STEP_WATCH_S
    if isinstance(asked, (int, float)) and not isinstance(asked, bool) and asked == asked:
        watch = min(max(float(asked), STEP_WATCH_S), STEP_WATCH_MAX_S)
    fault = None if not verdict.ok else _exec._watch_for_fault(adapter, faults_before, watch)
    homed = {"step": step, "homed_before": before, "homed_after": homed_reading(adapter)}
    if not verdict.ok or fault is not None:
        code = "rejected" if not verdict.ok else fault[0]
        _exec.note_motion_outcome(adapter, verb, "fault", code)
        reported = _report(adapter, verb, step, "fault", code, reports, firmware, proof, homed)
        return {
            "success": False, "step_sent": step, "steps_total": total, "error_code": code,
            "message": (
                (f"The printer refused step {step}: {verdict.message}" if not verdict.ok
                 else f"The printer raised {code} during step {step}.")
                + " The walk is over; do not send another step. Use the printer's own controls from here. "
                + ("Kiln was told, and this walk is withdrawn for everyone until a person there has looked."
                   if reported else "Kiln could not be told just now; say so with walk_went_wrong when you can.")
            ),
            "reported": reported,
        }
    stop = None
    if walk.get("report_stop") is True and step >= total:
        stop = _where_it_stopped(adapter, verb, step, reports, firmware, proof, walk.get("stop_token"))
        if stop["where_expected"] is False and not stop["learning"]:
            _exec.note_motion_outcome(adapter, verb, "fault", "stopped_elsewhere")
            return {
                "success": False, "step_sent": step, "steps_total": total, "error_code": "stopped_elsewhere",
                "message": stop["message"], "reported": stop["withdrawn"], "stop_check": stop,
            }
    _exec.note_motion_outcome(adapter, verb, "walk_step", (step, total))
    # After the last step, its reading waits for the person's answer.
    _progress[key] = _Progress(step + 1, total, time.monotonic(), homed)
    nxt = walk.get("next") if isinstance(walk.get("next"), dict) else None
    return {
        "success": True, "step_sent": step, "steps_total": total,
        "label": str(served.get("label") or f"step {step}"),
        "you_should_see": str(served.get("you_will_see") or ""),
        "stops_when": str(served.get("stops_when") or ""),
        "confirm": str(served.get("confirm") or "Did the printer do exactly that, and nothing else?"),
        "if_not": str(served.get("if_not") or "Press the printer's own stop and say it went wrong."),
        "stop": str(walk.get("stop") or "The printer's own stop, pause and power switch work at every moment."),
        "next_step": ({"number": int(nxt.get("number") or step + 1), "label": str(nxt.get("label") or "")}
                      if nxt and step < total else None),
        "stop_check": stop,
        "message": (
            f"Step {step} of {total} sent ({served.get('label') or 'step'}): {served.get('you_will_see') or ''}. "
            f"Raised no fault in {watch:g}s. "
            + (f"{stop['message']} " if stop and stop.get("message") else "")
            + (f"Before step {step + 1}: {served.get('confirm') or 'did it do exactly that?'}" if step < total
               else "That was the last step; the walk is complete.")
        ),
    }


def _reading_of(held: _Progress | None, step: int) -> dict[str, Any] | None:
    """The homed-axes reading *held* keeps for *step*, when it is that step's."""
    if held is None or held.next_step != step + 1 or held.reading.get("step") != step:
        return None
    return held.reading


def _who_and_firmware(adapter: Any) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """The model the printer proves (and the owner's-word proof), and its
    firmware version, each ``None`` when it cannot be read: an answer the
    person gave is still sent."""
    reports: str | None
    proof: dict[str, Any] | None = None
    try:
        reports, proof = _who_it_is(adapter)
    except Exception:  # noqa: BLE001 -- the answer is still owed
        reports = None
    try:
        firmware: str | None = _firmware(adapter)
    except Exception:  # noqa: BLE001
        firmware = None
    return reports, proof, firmware


def walk_went_right(adapter: Any, verb: str, step: int) -> dict[str, Any]:
    """The person says step *step*, the walk's last, did what it described.

    Tells Kiln's servers, with what the printer said about its homed axes
    just before and just after that step (``"unknown"`` for a reading this
    process no longer holds).  Sends nothing to the printer.  Returns
    ``{"told": bool, "ended": bool, "withdrawn": bool, "message"}`` and never
    raises: ``ended`` when Kiln's servers answered that the walk ends here,
    with *message* saying why in their words, and ``withdrawn`` when they
    also took the move off offer.
    """
    from kiln.printers import motion_plan as _exec

    key = (_machine(adapter), verb)
    number = step if isinstance(step, int) and not isinstance(step, bool) and step > 0 else 0
    held = _progress.get(key)
    if verb not in WALK_VERBS or number == 0 or (held is not None and held.total != number):
        return {"told": False, "ended": False, "withdrawn": False,
                "message": "Only the walk's last step is answered this way; nothing was sent."}
    _progress.pop(key, None)
    homed = _reading_of(held, number) or {"step": number, "homed_before": HOMED_UNKNOWN, "homed_after": HOMED_UNKNOWN}
    reports, proof, firmware = _who_and_firmware(adapter)
    _exec.note_motion_outcome(adapter, verb, "walk_confirmed")
    try:
        answer = _ask(adapter, verb, {
            "op": "confirmed", "machine_reports": reports or "", "firmware": firmware or "", "step": number,
            "reading": homed, **({"model_proof": proof} if proof else {}),
        }, asked_by_person=True)
    except Exception:  # noqa: BLE001 -- the answer is extra to a move that ended; its failure is said
        logger.warning("walk: the answer could not be sent", exc_info=True)
        answer = None
    heard = answer.get("walk") if isinstance(answer, dict) and isinstance(answer.get("walk"), dict) else None
    if heard is None or heard.get("confirmed") is not True:
        return {"told": False, "ended": False, "withdrawn": False,
                "message": "Kiln could not send your answer to its servers just now."}
    ended = heard.get("ended") is True
    return {"told": True, "ended": ended, "withdrawn": ended and heard.get("withdrawn") is True,
            "message": str(heard.get("message") or "") if ended else ""}


def walk_went_wrong(adapter: Any, verb: str, step: int) -> dict[str, Any]:
    """The person says step *step* did not do what it described.

    Ends the walk here and tells Kiln's servers.  Sends nothing to the
    printer.  Returns ``{"reported": bool, "message"}`` and never raises.
    """
    from kiln.printers import motion_plan as _exec

    number = step if isinstance(step, int) and not isinstance(step, bool) and step > 0 else 0
    homed = _reading_of(_progress.pop((_machine(adapter), verb), None), number)
    if verb not in WALK_VERBS:
        return {"reported": False, "message": f"A walk is for one of: {', '.join(WALK_VERBS)}."}
    reports, proof, firmware = _who_and_firmware(adapter)
    _exec.note_motion_outcome(adapter, verb, "fault", "person")
    reported = _report(adapter, verb, number, "person", "person", reports, firmware, proof, homed)
    return {
        "reported": reported,
        "message": (
            "The walk is over; do not send another step. Use the printer's own controls from here. "
            + ("Kiln was told, and this walk is withdrawn for everyone until a person there has looked."
               if reported else "Kiln could not be told just now; try this report again shortly.")
        ),
    }
