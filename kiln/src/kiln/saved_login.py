"""What a printer answered to the code, key or password just saved for it.

Every door that saves a printer calls :func:`after_save` once the save is
written (``kiln auth``, ``kiln setup``, the first-printer step of ``kiln
bridge enable``, the ``register_printer`` tool) and says what comes back.
The printer is saved whichever answer it gives:

``accepted``
    It answered and let Kiln in.
``refused``
    It answered and turned the credential down.  The line says where to find
    the right one, and a door says it first.
``unchecked``
    It gave no answer Kiln could use, so nothing is known about the
    credential, and the line calls it unchecked.

The printer is asked once: a door that has already read its status passes
the reading, or the error the read raised, and the reading comes back for
whatever the door does next.  An address that did not answer the save's own
probe is not asked again.

A machine has one credential, so every other name the machine is saved under
is given the one just saved (:func:`kiln.cli.config.share_credential`) and is
named in the reply.  One the printer refused is never copied over another.

A Kiln that is already running signs in with the new credential from its next
call.  When a saved one changed and a Kiln too old to do that runs on this
computer, the reply says to restart it.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from kiln import plain_words as _plain_words
from kiln.cli_command import kiln_command
from kiln.printer_backends import ConnectionNeed, backend_for
from kiln.printers.base import (
    CAUSE_CONNECTION_LIMIT,
    CAUSE_SILENT,
    CAUSE_WRONG_ACCESS_CODE,
    PrinterStatus,
    diagnose_read_failure,
    nothing_behind,
)

if TYPE_CHECKING:
    from kiln.cli.config import OtherName, PrinterSaveResult
    from kiln.printers.base import PrinterState

logger = logging.getLogger(__name__)

ACCEPTED = "accepted"
REFUSED = "refused"
UNCHECKED = "unchecked"

#: The fields :meth:`AfterSave.fields` adds to a door's reply.
LOGIN_KEY = "login_check"
OTHER_NAMES_KEY = "also_saved_as"
OTHER_NAMES_NOTE_KEY = "also_saved_as_note"
RESTART_KEY = "restart_note"
FIELDS = (LOGIN_KEY, OTHER_NAMES_KEY, OTHER_NAMES_NOTE_KEY, RESTART_KEY)

#: The keys a credential is saved under (:mod:`kiln.printer_backends`).
_CREDENTIAL_KEYS = ("access_code", "api_key")

#: How each reason for no usable answer opens the line.
_NO_ANSWER = {
    CAUSE_CONNECTION_LIMIT: "The printer has no connection free for Kiln right now",
    CAUSE_SILENT: "The printer is on the network but sent Kiln nothing",
}

__all__ = ["ACCEPTED", "FIELDS", "REFUSED", "UNCHECKED", "AfterSave", "Login", "after_save", "read_login", "said_with"]


@dataclass(frozen=True)
class Login:
    """What the printer answered, and the line a person reads about it."""

    answer: str
    line: str
    #: What a person calls the credential, or ``""`` for a printer with none.
    credential: str = ""
    #: The reading's cause, the word a status carries in ``printer.cause``.
    cause: str = ""
    #: The status read that settled it, for a door that goes on to use one.
    state: PrinterState | None = field(default=None, compare=False)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"answer": self.answer, "line": self.line}
        if self.credential:
            out["credential"] = self.credential
        if self.cause:
            out["cause"] = self.cause
        return out


@dataclass(frozen=True)
class AfterSave:
    """Everything a door says once a printer is saved."""

    login: Login
    other_names: tuple[OtherName, ...] = ()
    other_names_note: str = ""
    restart_note: str = ""

    @property
    def lines(self) -> list[str]:
        """The lines a person reads, what the printer answered first."""
        return [line for line in (self.login.line, self.other_names_note, self.restart_note) if line]

    def fields(self) -> dict[str, Any]:
        """The same, as fields a door adds to its reply."""
        out: dict[str, Any] = {LOGIN_KEY: self.login.to_dict()}
        if self.other_names:
            out[OTHER_NAMES_KEY] = [other.name for other in self.other_names]
            out[OTHER_NAMES_NOTE_KEY] = self.other_names_note
        if self.restart_note:
            out[RESTART_KEY] = self.restart_note
        return out


# ---------------------------------------------------------------------------
# What the printer answered
# ---------------------------------------------------------------------------


def _need(printer_type: str) -> ConnectionNeed | None:
    """The credential a printer of *printer_type* is signed in to with."""
    backend = backend_for(printer_type)
    for need in backend.needs if backend is not None else ():
        if need.key in _CREDENTIAL_KEYS:
            return need
    return None


def _reads_as_refused(exc: BaseException) -> bool:
    """Whether *exc* is the printer's own answer that the login is wrong."""
    if getattr(exc, "http_status", None) in (401, 403):
        return True
    from kiln.printer_reach import REFUSED_ACCESS, miss_of

    miss = miss_of(exc)
    return miss is not None and miss.code == REFUSED_ACCESS


def _refused(printer_type: str, has_credential: bool, remedy: str = "", state: Any = None) -> Login:
    need = _need(printer_type)
    what = need.name if need is not None else "access code"
    if remedy:
        line = remedy
    elif has_credential:
        line = f"The printer answered and turned down the {what} Kiln has saved. {_where(need)}Save the right one in Kiln again."
    else:
        line = f"The printer answered and asked for its {what}, which Kiln does not have. {_where(need)}Save it in Kiln."
    return Login(REFUSED, line, credential=what, cause=CAUSE_WRONG_ACCESS_CODE, state=state)


def _where(need: ConnectionNeed | None) -> str:
    return f"The {need.name} is {need.where}. " if need is not None and need.where else ""


def _unchecked(printer_type: str, has_credential: bool, *, why: str, cause: str = "", then: str = "",
               state: Any = None) -> Login:
    need = _need(printer_type)
    what = need.name if need is not None and has_credential else ""
    line = f"{why}, so its {what or 'address'} is saved but not checked."
    return Login(UNCHECKED, " ".join(p for p in (line, then.strip()) if p), credential=what, cause=cause, state=state)


def _from_state(printer_type: str, has_credential: bool, state: Any) -> Login:
    status = getattr(state, "state", None)
    cause, remedy = getattr(state, "cause", None) or "", getattr(state, "remedy", None) or ""
    if status is PrinterStatus.UNAUTHORIZED:
        return _refused(printer_type, has_credential, remedy, state)
    if nothing_behind(state):
        # The printer's own program took the credential and answers for the printer behind it.
        need = _need(printer_type)
        return Login(
            ACCEPTED, f"The printer's own program answered and let Kiln in. {remedy}".strip(),
            credential=need.name if need is not None and has_credential else "", state=state,
        )
    if not getattr(state, "connected", False) or status in (PrinterStatus.STALE, PrinterStatus.CONNECTION_LIMIT):
        if not remedy:
            silent = diagnose_read_failure("", reachable=False)
            cause, remedy = silent.cause, silent.remedy
        return _unchecked(
            printer_type, has_credential,
            why=_NO_ANSWER.get(cause, "The printer did not answer"), cause=cause, then=remedy, state=state,
        )
    need = _need(printer_type)
    line = "The printer answered and let Kiln in."
    if printer_type == "bambu" and status is PrinterStatus.UNKNOWN:
        # The login goes by the code alone; the status goes by the serial.
        line += (
            " It has not sent its status yet. If that does not change, check the serial number saved for it"
            f"{_serial_place()}."
        )
    return Login(ACCEPTED, line, credential=need.name if need is not None and has_credential else "", state=state)


def _serial_place() -> str:
    from kiln.printer_backends import need_where

    where = need_where("bambu", "serial")
    return f": it is {where}" if where else ""


def _from_error(printer_type: str, has_credential: bool, exc: BaseException) -> Login:
    from kiln.printers.engagement import refusal_in_flight, refusal_words

    held = refusal_in_flight(exc)
    if held is not None:
        # Kiln works with one printer at a time and is on another: not asked.
        return _unchecked(printer_type, has_credential, why="Kiln did not ask the printer", then=refusal_words(held))
    if _reads_as_refused(exc):
        return _refused(printer_type, has_credential)
    if printer_type == "octoprint" and getattr(exc, "http_status", None) == 409:
        # OctoPrint took the key and answers for the printer behind it.
        need = _need(printer_type)
        return Login(
            ACCEPTED, f"OctoPrint answered and let Kiln in. {_plain_words.sentence(exc)}",
            credential=need.name if need is not None else "",
        )
    return _unchecked(
        printer_type, has_credential, why="Kiln got no answer it could use from the printer",
        then=_plain_words.sentence(exc),
    )


def read_login(
    printer_type: str,
    *,
    has_credential: bool,
    open_printer: Callable[[], Any] | None = None,
    state: Any = None,
    raised: BaseException | None = None,
    answered: bool | None = None,
) -> Login | None:
    """What a printer answers to the credential Kiln has for it.

    *state* is a status the door has already read and *raised* what that read
    raised; with neither, the printer *open_printer* returns is asked, unless
    *answered* says its address already did not answer.  ``None`` for a USB
    printer, which has no login and is not opened to ask: opening the port
    resets many boards.  Never raises.
    """
    if printer_type == "usb":
        return None
    try:
        if answered is False or (state is None and raised is None and open_printer is None):
            silent = diagnose_read_failure("", reachable=False)
            return _unchecked(
                printer_type, has_credential, why="The printer did not answer",
                cause=silent.cause, then=silent.remedy,
            )
        if state is None and raised is None:
            from kiln.printers.engagement import internal_read

            try:
                with internal_read():
                    state = open_printer().get_state()
            except Exception as exc:  # noqa: BLE001 -- the failure is the answer
                raised = exc
        if raised is not None:
            return _from_error(printer_type, has_credential, raised)
        return _from_state(printer_type, has_credential, state)
    except Exception:  # noqa: BLE001 -- the printer is saved; reading its answer never undoes that
        logger.debug("login answer could not be read", exc_info=True)
        return _unchecked(printer_type, has_credential, why="Kiln could not ask the printer")


# ---------------------------------------------------------------------------
# Its other names, and the Kiln already running
# ---------------------------------------------------------------------------


def _quoted(names: list[str]) -> str:
    shown = [f"'{name}'" for name in names]
    return shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} and {shown[-1]}"


def _other_names_note(others: tuple[OtherName, ...], credential: str) -> str:
    """Which other names the machine has, what became of their credential,
    and how to remove one."""
    if not others:
        return ""
    names = [other.name for other in others]
    note = f"This printer is also saved as {_quoted(names)}"
    changed = [other.name for other in others if other.changed]
    left = [other.name for other in others if other.differs]
    if changed:
        note += (", which now has the same " if len(changed) == len(names) else f", and {_quoted(changed)} now has the same ")
        note += f"{credential or 'login'}"
    elif left:
        note += f". Kiln left the {credential or 'login'} saved under {_quoted(left)} as it was, because the printer turned this one down"
    note += "."
    for other in others:
        if not other.same_address:
            note += f" '{other.name}' is saved at another address ({other.host}), so Kiln may not reach the printer by that name."
    removal = kiln_command("remove", names[0])
    return f"{note} To keep only one name, remove the other in a terminal: `{removal}`."


def _running_kilns_too_old() -> tuple[bool, bool]:
    """Whether Kiln's bridge, and a Kiln an AI app started, run on this
    computer now and are too old to sign in with what was just saved
    (:data:`kiln.serve_siblings.TAKES_SAVED_LOGINS`)."""
    own = {os.getpid(), os.getppid()}
    bridge = server = False
    try:
        from kiln.bridge_client import read_bridge_state
        from kiln.proc_alive import pid_alive
        from kiln.serve_siblings import TAKES_SAVED_LOGINS

        state = read_bridge_state()
        pid = state.get("pid")
        bridge = not state.get(TAKES_SAVED_LOGINS) and pid not in own and pid_alive(pid, unknown=False)
    except Exception:  # noqa: BLE001 -- a bridge Kiln cannot see is not named
        logger.debug("bridge state unreadable after a save", exc_info=True)
    try:
        from kiln.serve_siblings import check_serve_siblings, takes_saved_logins

        server = any(pid not in own and not takes_saved_logins(pid) for pid in check_serve_siblings()["pids"])
    except Exception:  # noqa: BLE001 -- a server Kiln cannot see is not named
        logger.debug("running servers unreadable after a save", exc_info=True)
    return bridge, server


def _restart_note(credential: str) -> str:
    bridge, server = _running_kilns_too_old()
    what = credential or "login"
    out = []
    if bridge:
        out.append(
            f"Kiln's bridge is still running an older Kiln, which keeps the old {what} until it restarts. "
            f"Restart it in a terminal: `{kiln_command('bridge restart')}`."
        )
    if server:
        out.append(
            f"An AI app on this computer is {'also ' if bridge else ''}still running an older Kiln, which keeps "
            f"the old {what} until it restarts. Ask that app to restart Kiln, or close the app and open it again."
        )
    return " ".join(out)


# ---------------------------------------------------------------------------
# The one call every door makes
# ---------------------------------------------------------------------------


def after_save(
    saved: PrinterSaveResult,
    *,
    open_printer: Callable[[dict[str, Any]], Any] | None = None,
    login: Login | None = None,
    state: Any = None,
    raised: BaseException | None = None,
    terminal: bool = False,
) -> AfterSave | None:
    """What to say about the printer *saved* just wrote; ``None`` for a USB
    printer, which has no login.

    *open_printer* is handed the saved printer's settings and returns the
    adapter to ask; *state* or *raised* is a read the door has already made,
    and *login* one it has already judged with :func:`read_login`.  With
    *terminal* a refused credential's line ends with the command that saves
    another one.  Never raises.
    """
    from kiln.cli.config import saved_credential, saved_printer_config, share_credential

    try:
        cfg = saved_printer_config(saved.name, config_path=saved.path)
    except Exception:  # noqa: BLE001 -- the file changed since it was written; the answer still stands
        logger.debug("the saved printer could not be read back", exc_info=True)
        return AfterSave(login) if login is not None else None
    printer_type = str(cfg.get("type") or "")
    has_credential = bool(saved_credential(cfg))
    if login is None:
        login = read_login(
            printer_type, has_credential=has_credential,
            open_printer=(lambda: open_printer(cfg)) if open_printer is not None else None,
            state=state, raised=raised, answered=saved.answered,
        )
    if login is None:
        return None
    if terminal and login.answer == REFUSED:
        login = Login(
            REFUSED, f"{login.line} The command: `{_auth_command(saved.name, cfg)}`.",
            credential=login.credential, cause=login.cause, state=login.state,
        )
    refused = login.answer == REFUSED
    try:
        others = share_credential(saved.name, share=not refused, config_path=saved.path)
    except Exception:  # noqa: BLE001 -- the printer asked for is saved; its other names are said as they are
        logger.warning("The other names of printer %r could not be given its new credential", saved.name, exc_info=True)
        others = ()
    changed = saved.credential_changed or any(other.changed for other in others)
    return AfterSave(
        login=login,
        other_names=others,
        other_names_note=_other_names_note(others, login.credential),
        restart_note=_restart_note(login.credential) if changed and not refused else "",
    )


def said_with(after: AfterSave, message: str) -> str:
    """*message*, a door's own sentence about the save, with what the printer
    answered: a credential it turned down is said before anything else."""
    first, *rest = after.lines
    parts = [first, message, *rest] if after.login.answer == REFUSED else [message, first, *rest]
    return " ".join(parts)


def _auth_command(name: str, cfg: dict[str, Any]) -> str:
    """The terminal command that saves another credential for this printer,
    with the credential left for the person to fill in."""
    from kiln.cli.config import credential_key

    kind = str(cfg.get("type") or "")
    need = _need(kind)
    stands_for = need.name.split()[-1] if need is not None else "key"
    return f"{kiln_command('auth --name', name)} --{credential_key(kind).replace('_', '-')} <{stands_for}>"
