"""Level the bed: the one routine every leveling door calls.

Kiln's servers say which command goes next and whether the bed was leveled
(:mod:`kiln._pro_leveling_bridge`); this sends each command, reads each
reply and carries them.  "Leveled" is said only on the servers' verdict.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "BedLevelOutcome",
    "EXIT_CODES",
    "LEVELED",
    "MAX_SENDS",
    "MAX_STEPS",
    "NOT_LEVELED",
    "UNCONFIRMED",
    "SENT_UNCHECKED",
    "SIGN_IN_PARAGRAPH",
    "WATCH_PARAGRAPH",
    "exit_code",
    "level_bed",
    "signin_fields",
]

#: The printer's own bed map shows the bed was leveled.
LEVELED = "leveled"
#: The printer answered, and its answer shows the bed is not leveled.
NOT_LEVELED = "not_leveled"
#: The command was sent, and the printer gave no answer that says how it went.
UNCONFIRMED = "unconfirmed"

#: What a command-line run ends with: 0 leveled, 1 not leveled, 2 sent but
#: not confirmed.
EXIT_CODES = {LEVELED: 0, NOT_LEVELED: 1, UNCONFIRMED: 2}

#: The most steps, and the most commands sent, in one leveling.
MAX_STEPS = 16
MAX_SENDS = 8

DEFAULT_COMMAND = "G29"
HOME_COMMAND = "G28"

_WATCH = "Watch the printer: if the head does not travel over the bed, level it from the printer's own screen."

#: What a leveling Kiln's servers could not check says, in three paragraphs;
#: the middle one only to someone this install has never signed in for.
SENT_UNCHECKED = (
    "I sent your printer the leveling command, but I couldn't check that it worked. "
    'Some printers say "ok" and don\'t level at all.'
)
SIGN_IN_PARAGRAPH = (
    "Sign in to Kiln and I can check for you, and use the right commands for your printer. "
    "A free account is enough."
)
WATCH_PARAGRAPH = (
    "Until then, watch the printer: if the head doesn't travel across the bed, "
    "level it from the printer's own screen."
)


def signin_fields(message: Any) -> dict[str, str]:
    """The fields that let an agent offer a sign-in, when *message* asks for one."""
    if not isinstance(message, str) or SIGN_IN_PARAGRAPH not in message:
        return {}
    from kiln.tiers_and_terms import signin_hint_fields

    return signin_hint_fields()


def exit_code(result: dict[str, Any]) -> int:
    """The exit code for a leveling or calibration reply (``success``, ``verdict``)."""
    if result.get("success"):
        return 0
    return EXIT_CODES.get(str(result.get("verdict")), 1)


@dataclass(frozen=True)
class BedLevelOutcome:
    """What one leveling run sent, and what it can say about the bed."""

    verdict: str
    message: str
    commands_sent: tuple[str, ...] = ()
    mesh_data: dict[str, Any] | None = None
    probed_points: int | None = None
    estimated_points: int | None = None

    @property
    def leveled(self) -> bool:
        return self.verdict == LEVELED

    def to_dict(self) -> dict[str, Any]:
        return {
            "leveled": self.leveled,
            "verdict": self.verdict,
            "message": self.message,
            "commands_sent": list(self.commands_sent),
            "mesh_data": self.mesh_data,
            "probed_points": self.probed_points,
            "estimated_points": self.estimated_points,
        }


def _reraise_a_refusal(exc: BaseException) -> None:
    """Kiln declining this printer is the caller's answer, never a lost reading."""
    refused = None
    with contextlib.suppress(Exception):
        from kiln.printers.engagement import refusal_in_flight

        refused = refusal_in_flight(exc)
    if refused is not None:
        raise exc


def _read(adapter: Any, method: str, *args: Any) -> Any:
    """One read from the printer; ``None`` when it cannot be made."""
    reader = getattr(adapter, method, None)
    if not callable(reader):
        return None
    try:
        return reader(*args)
    except Exception as exc:  # noqa: BLE001 -- a reading Kiln cannot make is one it does not have
        _reraise_a_refusal(exc)
        logger.debug("%s not read: %s", method, exc)
        return None


def _adapter_kind(adapter: Any) -> str:
    name = type(adapter).__name__.lower()
    for tail in ("printeradapter", "adapter"):
        if name.endswith(tail) and name != tail:
            return name[: -len(tail)]
    return name


def _plate_occupied(adapter: Any) -> str | None:
    """What the printer is doing when its plate carries a print, else ``None``."""
    live = None
    with contextlib.suppress(Exception):
        live = adapter.get_state()
    if getattr(live, "is_occupied", False) is True:
        return str(getattr(getattr(live, "effective_state", None), "value", "busy"))
    return None


def _stores_a_map(command: str) -> bool:
    words = command.upper().split(";")[0].split()
    return bool(words) and words[0] == "G29" and "S" in "".join(words[1:])


def _listed(sent: list[str]) -> str:
    return ", ".join(f"`{command}`" for command in sent)


class _Stopped(Exception):
    """A served step Kiln will not carry out."""

    def __init__(self, command: str, why: str) -> None:
        super().__init__(why)
        self.command = command
        self.why = why


def _carry_out(adapter: Any, step: dict[str, Any], *, printer_id: str | None, sent: list[str]) -> dict[str, Any]:
    """Do one served step and return it with what the printer said."""
    from kiln.bed_leveling import leveling_command_refusal

    do = step["do"]
    if do == "mesh":
        mesh = _read(adapter, "get_bed_mesh")
        return {"do": do, "mesh": mesh if isinstance(mesh, dict) else None}
    command = " ".join(str(step.get("command") or "").split())
    refused = leveling_command_refusal(command, printer_id)
    if refused is None and _stores_a_map(command):
        refused = "Kiln never saves over a bed map stored on the printer."
    if refused is None and do == "ask" and not command.upper().startswith("M"):
        refused = "a question to the printer never moves it."
    if refused is not None:
        raise _Stopped(command, refused)
    if do == "ask":
        reply = _read(adapter, "ask_printer", command)
        return {"do": do, "command": command, "reply": reply if isinstance(reply, str) else None}
    if len(sent) >= MAX_SENDS:
        raise _Stopped(command, f"A leveling sends at most {MAX_SENDS} commands.")
    adapter.send_gcode([command])
    sent.append(command)
    return {"do": do, "command": command}


def _floor(adapter: Any, *, chosen: str, home_first: bool, printer_id: str | None, sent: list[str]) -> None:
    """Send what a leveling sends with no answer from Kiln's servers."""
    from kiln.bed_leveling import leveling_command_refusal

    plan = ([HOME_COMMAND] if home_first and HOME_COMMAND not in sent else []) + [chosen]
    for command in plan:
        refused = leveling_command_refusal(command, printer_id)
        if refused is not None:
            raise _Stopped(command, refused)
        adapter.send_gcode([command])
        sent.append(command)


def _unchecked(miss: Any, *, lost: bool, sent: list[str], if_lost: str) -> BedLevelOutcome:
    from kiln import served_answer

    why = served_answer.clause(
        miss, feature="bed leveling check", cannot="check whether the bed was leveled", then="level the bed again",
    )
    if lost:
        said = f"Kiln sent {_listed(sent)} and then stopped before the leveling finished: {why}. {if_lost}".rstrip()
    elif served_answer.free_account_note(miss):
        said = f"{SENT_UNCHECKED}\n\n{SIGN_IN_PARAGRAPH}\n\n{WATCH_PARAGRAPH}"
    else:
        said = f"{SENT_UNCHECKED}\n\n{why[:1].upper()}{why[1:]}.\n\n{WATCH_PARAGRAPH}"
    return BedLevelOutcome(verdict=UNCONFIRMED, message=said, commands_sent=tuple(sent))


def _stopped(stop: _Stopped | str, *, sent: list[str], if_lost: str) -> BedLevelOutcome:
    said = stop if isinstance(stop, str) else f"Kiln did not send `{stop.command}`: {stop.why}"
    if not sent:
        return BedLevelOutcome(verdict=NOT_LEVELED, message=f"{said} Nothing was sent to the printer.")
    return BedLevelOutcome(
        verdict=UNCONFIRMED,
        message=f"{said} It had already sent {_listed(sent)}. {if_lost or _WATCH}".rstrip(),
        commands_sent=tuple(sent),
    )


def level_bed(
    adapter: Any,
    *,
    command: str | None = None,
    home_first: bool = False,
    printer_id: str | None = None,
) -> BedLevelOutcome:
    """Level the bed on *adapter* and say only what Kiln's servers confirmed.

    ``command`` is the owner's own leveling command; ``home_first`` homes
    first; ``printer_id`` names the model whose command rules apply.  A
    command that could not be sent raises: that is the caller's failure.
    """
    from kiln import _pro_leveling_bridge as bridge
    from kiln.gcode import print_in_flight, unread_refusal

    owner = " ".join((command or "").split())
    busy = _plate_occupied(adapter)
    if busy is not None:
        return BedLevelOutcome(
            verdict=NOT_LEVELED,
            message=(
                f"Kiln did not level the bed: the printer is {busy} and the plate carries "
                "a print. Nothing was sent. Level after the job finishes and the plate is clear."
            ),
        )
    if print_in_flight(adapter) == "unread":
        return BedLevelOutcome(
            verdict=NOT_LEVELED,
            message=unread_refusal("level the bed: leveling drives the nozzle down to the plate"),
        )

    kind = _adapter_kind(adapter)
    steps: list[dict[str, Any]] = []
    sent: list[str] = []
    if_lost = ""
    try:
        for _ in range(MAX_STEPS):
            answer, miss = bridge.next_step(adapter_kind=kind, owner_command=owner, home_first=home_first, steps=steps)
            if miss is not None or answer is None:
                if all(done == HOME_COMMAND for done in sent):
                    _floor(adapter, chosen=owner or DEFAULT_COMMAND, home_first=home_first, printer_id=printer_id, sent=sent)
                    return _unchecked(miss, lost=False, sent=sent, if_lost=if_lost)
                return _unchecked(miss, lost=True, sent=sent, if_lost=if_lost)
            if "verdict" in answer:
                return BedLevelOutcome(
                    verdict=answer["verdict"],
                    message=answer["message"],
                    commands_sent=tuple(sent),
                    mesh_data=answer.get("mesh_data"),
                    probed_points=answer.get("probed_points"),
                    estimated_points=answer.get("estimated_points"),
                )
            if_lost = answer.get("if_lost") or ""
            steps.append(_carry_out(adapter, answer["next"], printer_id=printer_id, sent=sent))
    except _Stopped as stop:
        return _stopped(stop, sent=sent, if_lost=if_lost)
    return _stopped(f"Kiln stopped the leveling after {MAX_STEPS} steps.", sent=sent, if_lost=if_lost)
