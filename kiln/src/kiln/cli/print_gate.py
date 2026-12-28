"""A person at a terminal, shown the print and asked — the CLI's no-token path.

``cli_gate`` takes a preview token the way the tools do.  A person typing
``kiln print part.3mf`` at their own terminal has no token and no agent to
fetch one; what they have is the ability to look and answer.  This is that
path: render the print through the best door a terminal can open (a viewer
link, else the renders), open it, ask on the terminal, and on a yes grant
the same clearance a token grants, with the door it came through.

It is deliberately not a flag.  A flag anyone can type is not consent: an
agent that wants to skip the question only has to add it.  What is checked
is that a person is present — stdin AND stdout are terminals — so ``yes |
kiln print`` and an agent's subprocess get the token refusal, not a
question nobody will read.

A file that lives only on the printer, or one Kiln cannot draw, is
described and asked about; the clearance then records ``described`` as its
door.  What this never does is claim a picture it did not draw.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any

import click

from kiln import run_program
from kiln.cli.output import format_error
from kiln.drawable_mesh import DRAWABLE_MESH_SUFFIXES
from kiln.print_consent import (
    SOURCE_CI_BYPASS,
    SOURCE_STANDING_OPT_IN,
    SOURCE_TERMINAL,
    PrintConsent,
    set_consent,
)

logger = logging.getLogger(__name__)

#: Formats the visualizer can draw.  Everything else is described, not shown.
_RENDERABLE = (*sorted(DRAWABLE_MESH_SUFFIXES), ".scad", ".gcode", ".gco", ".bgcode")

#: The pictures a print file is shown in at a terminal.
_PRINT_FILE_ANGLES = ("isometric", "front", "top")

#: How long a person at a terminal waits for the browser link to the part.
_LINK_WAIT_S = 30.0

#: How long what the terminal showed stands for this command's start.
_SHOWN_FOR_S = 3600


def _person_is_present() -> bool:
    """A terminal with a person at both ends of it — the same test the
    standing-window command uses, so "a person" means one thing."""
    from kiln.consent_windows import person_at_terminal

    return person_at_terminal()


def _sha256_of_local(path: str) -> str:
    """The sha256 of the local file a terminal yes is given for, or ``""``."""
    try:
        from kiln.resume_provenance import file_sha256

        return file_sha256(path) or ""
    except Exception:  # noqa: BLE001 -- unreadable bytes are named by no yes
        return ""


def _audit(tool: str, action: str, details: dict[str, Any]) -> None:
    """Same audit table the tools write to, so the trail reads as one."""
    try:
        from kiln.persistence import get_db

        get_db().log_audit(tool_name=tool, safety_level="confirm", action=action, details=details)
    except Exception:  # noqa: BLE001 — bookkeeping never blocks or starts a print
        logger.debug("audit write failed for %s/%s", tool, action)


def _opened(target: str) -> bool:
    """Whether *target* was opened on this screen: the opener reported
    success.  A window held back, a failed open or an error is ``False``."""
    try:
        return run_program.show(target, click.launch) == 0
    except Exception as exc:  # noqa: BLE001 — a failed open is a picture not shown
        logger.debug("could not open %s: %s", target, exc)
        return False


def show_or_ask_for_a_look(target: str, what: str, *, tool: str = "") -> None:
    """Open *target*, the picture or link of *what*, before the start
    question.  When it was not opened, say where it is and that Kiln did not
    open it, and ask the person whether they opened it and looked; a no, an
    interrupt, the end of input or an error ends the command with nothing
    sent to the printer."""
    if _opened(target):
        return
    click.echo(f"Kiln did not open {what}. It is here: {target}")
    try:
        looked = click.confirm(f"Have you opened {what} and looked at it?", default=False)
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 — an interrupt, end of input or error is no look
        looked = False
    if looked:
        return
    if tool:
        _audit(tool, "consent_refused", {"target": target, "action": "not_looked"})
    click.echo(f"Nothing was sent to the printer. Open {what}, then run the same command again.")
    sys.exit(1)


def render_for_terminal(file_path: str) -> tuple[list[str], str | None]:
    """``(image paths, viewer link)`` for a local file; ``([], None)`` otherwise.

    The pictures and the link :func:`show_at_terminal` shows.  Never raises.
    """
    shown = show_at_terminal(file_path, issue=False)
    return shown.images, shown.viewer_url


@dataclass
class Shown:
    """What the terminal showed the person, before it asks."""

    images: list[str] = field(default_factory=list)
    viewer_url: str | None = None
    #: The preview token for what was shown, issued before the question so a
    #: yes always meets a preview that counts; ``None`` when it was described.
    token: str | None = None
    #: ``url``, ``png`` or ``stage`` when the showing counts as a look at
    #: this part; ``described`` when it does not.
    door: str = "described"
    #: What the person is told about what was shown, one line each.
    lines: list[str] = field(default_factory=list)
    #: The pictures are plain ones: opened for the person, and no look at the
    #: print, so nobody is asked whether they looked.
    plain: bool = False


def _is_print_file(file_path: str) -> bool:
    """A sliced file: G-code, or an archive holding a sliced plate."""
    lower = file_path.lower()
    if lower.endswith((".gcode", ".gco", ".bgcode")):
        return True
    if not lower.endswith(".3mf"):
        return False
    from kiln.model_visualizer import _holds_plates

    return _holds_plates(file_path) > 0


def _live_link_on_record(file_path: str, plate_number: int = 1) -> tuple[str, float] | None:
    """``(link, expires at)``: a browser link an AI app on this computer
    already issued for this print that is still good."""
    try:
        import time

        from kiln.preview_evidence import DOOR_URL, SHOWN_IN_APP, evidence_for

        link = evidence_for(file_path, plate_number, shown_at=SHOWN_IN_APP).get(DOOR_URL) or {}
        url = link.get("viewer_url")
        expires = link.get("expires_at")
        if isinstance(url, str) and url and isinstance(expires, (int, float)) and expires > time.time() + 60:
            return url, float(expires)
    except Exception:  # noqa: BLE001 -- no link on record
        logger.debug("no link on record for %s", file_path, exc_info=True)
    return None


def show_at_terminal(
    file_path: str, *, issue: bool = True, printer_name: str | None = None, plate_number: int = 1,
    start: Any = None,
) -> Shown:
    """Show the person at this terminal the part *file_path* prints, the way
    Kiln shows everything: the browser link to Kiln's 3D stage when one can be
    issued, and pictures in the stage's own look.  Settled BEFORE the
    question: which of them counts as a look at this part, with the preview
    token for it (*issue*), or that it is described.  An archive of several
    plates is shown as plate *plate_number*, the one that prints.  *start*
    (:class:`kiln.shown_color.Start`) is the start the look is for: the part,
    or the model it will be sliced from, is drawn in the spool that start
    prints it from.  A look shown anywhere else is no look here: what the
    terminal counts is only what it shows now.  Never raises."""
    from kiln import preview_evidence

    with preview_evidence.shown_at_the_terminal():
        return _show_here(file_path, issue=issue, printer_name=printer_name, plate_number=plate_number, start=start)


def _show_here(file_path: str, *, issue: bool, printer_name: str | None, plate_number: int, start: Any) -> Shown:
    """:func:`show_at_terminal`, inside the terminal's own looks."""
    name = os.path.basename(file_path or "") or (file_path or "this file")
    described = (
        f"No preview could be rendered for {name} — Kiln is describing this "
        "job, not showing it. Approve only if you know what this file is."
    )
    if not file_path or not os.path.isfile(file_path) or not file_path.lower().endswith(_RENDERABLE):
        return Shown(lines=[described])
    from kiln import preview_evidence
    from kiln.model_visualizer import visualize_model
    from kiln.runtime_env import is_hosted_multitenant
    from kiln.shown_color import for_print

    is_print = _is_print_file(file_path)
    shown_in = (
        for_print(file_path, printer_name, plate_number=plate_number, start=start) if is_print or start else None
    )
    try:
        result = visualize_model(
            file_path, share_link=False, shown_in=shown_in, patient=True, plate_number=plate_number,
            **({"angles": list(_PRINT_FILE_ANGLES)} if is_print else {}),
        )
    except Exception as exc:  # noqa: BLE001 -- described, not shown
        logger.debug("preview render failed for %s: %s", file_path, exc)
        result = {}
    images = [str(v["path"]) for v in result.get("views") or [] if v.get("path")] if result.get("success") else []
    renderer = str(result.get("renderer") or "")
    viewer_url = None
    refused_why = ""
    if not is_hosted_multitenant():
        from kiln.print_plate import plate_file, plate_that_prints
        from kiln.stage_link import last_refusal, refusal_sentence, stage_link_for

        plate = plate_that_prints(file_path, plate_number)
        if plate is not None:
            target = plate_file(file_path, plate)
        else:
            target = preview_evidence.stage_file_for(file_path)[0] or file_path
        if target is None:
            refused_why = f"{name} holds no plate {plate}"
        else:
            link = stage_link_for(target, wait_s=_LINK_WAIT_S)
            viewer_url = (link or {}).get("viewer_url")
            earlier_link = None if viewer_url else _live_link_on_record(file_path, plate_number)
            if earlier_link:
                # An app's link, opened here before the question: shown here.
                viewer_url = earlier_link[0]
                preview_evidence.record(
                    preview_evidence.DOOR_URL, target, viewer_url=viewer_url, expires_at=earlier_link[1],
                )
            if not viewer_url:
                refused_why = refusal_sentence(last_refusal(target))
    earlier = None
    if not images and not viewer_url:
        # Nothing drawn here: a still an AI app showed is opened here before
        # the question, or the job is described.
        earlier = preview_evidence.still_shown_in_an_app(file_path, plate_number)
        if earlier:
            images, renderer = [str(earlier["picture"])], str(earlier["renderer"])
            preview_evidence.record(
                preview_evidence.DOOR_PNG, file_path, plate_number=plate_number, renderer=renderer, views=1,
                picture=images[0], shown_sha=earlier.get("shown_sha"),
            )
    shown = Shown(images=images, viewer_url=viewer_url)
    if issue:
        doors = ((preview_evidence.DOOR_URL,) if viewer_url else ()) + (preview_evidence.DOOR_PNG,)
        for door in doors:
            refusal, _verdict = preview_evidence.judge(
                file_path, door, host_renders=False, panel_proven=False, plate_number=plate_number,
            )
            if refusal is not None:
                continue
            from kiln.server import issue_preview_token

            issued = issue_preview_token(file_path, door=door, ttl_seconds=_SHOWN_FOR_S, plate_number=plate_number)
            if issued.get("success"):
                shown.token, shown.door = issued["token"], door
                break
    elif viewer_url or renderer in preview_evidence.STAGE_RENDERERS:
        shown.door = preview_evidence.DOOR_URL if viewer_url else preview_evidence.DOOR_PNG
    shown.plain = bool(
        images and not viewer_url and shown.door == "described" and renderer not in preview_evidence.STAGE_RENDERERS
    )
    lines = shown.lines
    if viewer_url:
        lines.append(f"Kiln's 3D view of {name}, to turn over in your browser: {viewer_url}")
    elif refused_why:
        lines.append(f"No 3D view in your browser: {refused_why}.")
    if earlier and shown.door != "described":
        lines.append(f"A picture of {name} made earlier on this computer, as Kiln's 3D stage draws it:")
    elif images and shown.door != "described" and renderer in preview_evidence.STAGE_RENDERERS:
        lines.append(f"Pictures of {name} as Kiln's 3D stage draws it:")
    elif images and renderer == "slicer_thumbnails":
        lines.append(str(result.get("not_drawn") or result.get("message") or ""))
    elif images:
        lines.append(f"Pictures of {name}:")
    lines.extend(f"  {path}" for path in images)
    if images and result.get("drawn"):
        lines.append(f"The pictures are {result['drawn']}.")
    if images and result.get("shown_in") and renderer != "slicer_thumbnails":
        lines.append(f"Colors: {result['shown_in']}.")
    if shown.plain:
        lines.append(
            f"These are plain pictures of {name}, not Kiln's 3D view, so they do not count as its preview. "
            f"Approve only if you know what {name} is."
        )
    elif shown.door == "described":
        if not images and result.get("error"):
            lines.append(str(result["error"]))
        lines.append(
            f"Kiln is describing this job, not showing it. Approve only if you know what {name} is."
            if images or result.get("error") else described
        )
    return shown


def show_the_bed(printer_name: str | None, *, queued: bool = False, tool: str = "") -> None:
    """Show the person at this terminal the bed the print would start on, or
    say why Kiln cannot, and that checking it is theirs, before the question.
    Nobody but them judges the picture here.  Says nothing for a printer that
    is not ready to start a print, a bed they have just said is clear, or a
    *queued* job that waits for its plate to be cleared.  A picture of the
    bed goes through :func:`show_or_ask_for_a_look` for *tool*.  Raises
    nothing; a no to that look question ends the command."""
    try:
        from kiln import camera_addon, consent_windows, plate_state
        from kiln.print_consent import BED_ROW, note_asked_look, row_label
        from kiln.server import _resolve_adapter, _resolve_effective_printer_name

        aimed = printer_name or _resolve_effective_printer_name(None)
        said_no = None if queued else plate_state.not_clear_hold(_resolve_adapter(aimed))
        if said_no is not None:
            # They are here: this question is where they take it back.
            look = plate_state.ask_them_to_confirm(said_no)
            note_asked_look(aimed, look)
            click.echo(f"{row_label(BED_ROW)}: {plate_state.bed_row(look)}.")
            return
        with camera_addon.seen_through(click.echo):
            look = consent_windows.look_before_an_asked_start(
                aimed, queued=queued,
                before_the_camera=lambda: click.echo(
                    "Looking at the bed through the camera. The first picture can take about 15 seconds.",
                ),
            )
        if look is None:
            return
        note_asked_look(aimed, look)
        if look.frame and look.verdict in (plate_state.LOOK_NEEDED, plate_state.LOOK_UNSURE):
            click.echo(f"{row_label(BED_ROW)}: here it is now: {look.frame}. Check that it is empty before you say yes.")
            show_or_ask_for_a_look(look.frame, "the picture of the bed", tool=tool)
        elif said := plate_state.bed_row(look):
            click.echo(f"{row_label(BED_ROW)}: {said}.")
    except Exception as exc:  # noqa: BLE001 -- the question is asked either way
        logger.debug("the bed was not shown: %s", exc)


def confirm_print_at_terminal(
    *,
    tool: str,
    file_path: str,
    printer_name: str | None = None,
    json_mode: bool = False,
    preview_token: str | None = None,
    material: str | None = None,
    spools: dict[str, Any] | None = None,
    copies: tuple[int, int] = (1, 1),
    says: tuple[int, int] | None = None,
) -> bool:
    """Ask the person at this terminal.  ``True`` on a yes (clearance granted),
    ``False`` when nobody is here to ask.  Exits the command on a no.

    The yes is the person's — the SAID GO half.  The SAW half is still
    judged: a rendered file gets a token through the same judge the tools
    face (a link shown here first, else the pictures shown here, link or no
    link anywhere else); a token handed in on the command line is the
    saw half already and is not re-rendered; a file nothing can draw is
    described, the person is told so, and the record says ``described``.
    Both halves then go through the one gate every door uses.  *spools* are
    the feed and trays the command names, for the color the question says.
    *copies* is how many of the part one plate of the command holds
    (:data:`kiln.print_consent.Copies`), said first in the question; *says*
    is the number it says where the slice counts them another way.
    """
    if not _person_is_present():
        return False

    from kiln import print_signoff
    from kiln.consent_windows import local_identity

    name = os.path.basename(file_path) or file_path
    where = f" on {printer_name}" if printer_name else ""
    # What the print itself is, as the approval dialog says it.
    from kiln.print_consent import (
        COPIES_ROW,
        copies_row,
        display_name,
        missing_words,
        row_label,
        slice_facts_words,
        slots_words,
        start_question,
        what_the_print_is,
    )
    from kiln.server import _approval_judged_for, _slice_facts

    # The part is named by the rule every approval names it by, with what
    # the print takes and prints in.
    said_copies = says or copies
    asked = start_question(display_name(file_path), where, said_copies)
    facts = _slice_facts(tool, file_path, printer_name, spools)
    missing = missing_words(facts)
    if missing:
        click.echo(missing)
    if filled := copies_row(said_copies, one_plate=True):
        click.echo(f"{row_label(COPIES_ROW)}: {filled}")

    judged = _approval_judged_for({"material": material or ""}, printer_name)
    for row, said in what_the_print_is(name, file_path, **judged).items():
        click.echo(f"{row_label(row)}: {said}")
    # A recovery onto the part still on the plate: what to check, and the
    # plate as the camera sees it now, before the question.
    from kiln.plate_state import recovery_look

    recovery = recovery_look(name, printer_name=printer_name)
    if recovery is not None:
        click.echo(f"{row_label('part_on_the_plate')}: {recovery.for_the_person()}")
        if recovery.offer.snapshot_path:
            show_or_ask_for_a_look(recovery.offer.snapshot_path, "the picture of the plate", tool=tool)
    else:
        show_the_bed(printer_name, queued="queue" in tool, tool=tool)
    token = preview_token
    named = (spools or {}).get("plate_number")
    plate_number = named if isinstance(named, int) and named >= 1 else 1
    shown: Shown | None = None
    if token:
        # A token is a look only when this program holds it: a token another
        # Kiln program issued (an AI app's) is in that program's keeping.
        from kiln.preview_gate import get_preview_gate, reason_in_words

        usable, reason, _held = get_preview_gate().validate_detail(
            token, os.path.abspath(file_path) if os.path.isfile(file_path) else file_path,
            printer_id=None, consume=False, plate_number=plate_number,
        )
        if usable:
            click.echo(f"The preview shown for {name} counts for this print.")
        else:
            click.echo(
                f"The preview token given here can't be used at this terminal ({reason_in_words(reason)}), "
                f"so Kiln shows {name} here."
            )
            token = None
    if not token:
        from kiln.shown_color import Start

        shown = show_at_terminal(
            file_path, printer_name=printer_name, start=Start(tool, dict(spools or {})), plate_number=plate_number,
        )
        for line in shown.lines:
            if line:
                click.echo(line)
        opened = shown.viewer_url or (shown.images[0] if shown.images else None)
        if opened and shown.plain:
            _opened(opened)
        elif opened:
            show_or_ask_for_a_look(opened, f"the preview of {name}", tool=tool)
        token = shown.token
    question = asked
    said = slice_facts_words(facts, slots=True)
    if said:
        click.echo(said)
    if slots_words(facts):
        click.echo(f"Slots: {slots_words(facts)}")
    if facts.tool_slot_approval:
        click.echo(f"Plate {facts.tool_slot_approval['plate']}")

    if not click.confirm(question, default=False):
        _audit(tool, "consent_refused", {"file": file_path, "action": "decline"})
        click.echo("Nothing was sent to the printer.")
        sys.exit(1)

    from kiln.server import _resolve_effective_printer_name, _their_yes_says_it_is_clear

    _their_yes_says_it_is_clear(printer_name or _resolve_effective_printer_name(None))
    door = "" if token else "described"

    # Recorded where the tools' gate reads, so a command that goes on to
    # call a gated tool (queue submit -> submit_job) is not asked twice.
    # The yes is for this one print on the printer it is aimed at.
    set_consent(
        PrintConsent(
            tool=tool, file_name=file_path, printer_name=printer_name,
            source=SOURCE_TERMINAL, door=door, identity=local_identity(),
            file_sha256=(
                facts.tool_slot_approval["sha256"] if facts.tool_slot_approval else _sha256_of_local(file_path)
            ),
            tool_slot_approval=facts.tool_slot_approval,
            spool=facts.spool,
            approval_id=print_signoff.new_approval_id() if facts.tool_slot_approval else "",
            copies=copies,
        )
    )
    from kiln.server import _plate_yes_for, _preview_gate_error

    block = _preview_gate_error(
        tool, file_path, token, printer_name=printer_name, plate_number=plate_number, copies=copies,
    )
    if block is not None:
        refusal = block.get("error") if isinstance(block.get("error"), dict) else {}
        logger.debug("terminal start refused after a yes: %s", refusal or block)
        plate_missed = not facts.tool_slot_approval and _plate_yes_for(file_path) is not None
        click.echo(click.style(_refused_after_a_yes(refusal, name, plate_missed=plate_missed), fg="red"))
        sys.exit(1)
    cleared = print_signoff.current()
    _audit(
        tool,
        "consent_granted",
        {
            "file": file_path, "by": "user", "consent": SOURCE_TERMINAL,
            "door": (cleared.door if cleared else door) or door, "identity": local_identity(),
        },
    )
    return True


#: What the terminal does in place of a tool a refusal names: the words after
#: "call" or "use", after "with" or "through", and standing on their own.
_ASK_AGAIN = ("run the same command again", "by running the same command again", "the same command")
_LOOK = ("look at the plate", "by looking at the plate", "a look at the plate")
_IN_AN_APP = ("use your AI app", "through your AI app", "your AI app")
_TERMINAL_STEPS = {"show_on_stage": _ASK_AGAIN, "issue_preview_token": _ASK_AGAIN, "look_at_plate": _LOOK}


def _tools_named(message: str) -> re.Pattern[str] | None:
    """The real tools *message* names, each with its verb, arguments and
    backticks, as one pattern; ``None`` when it names none.  A setting or a
    file whose name only looks like a tool's is not one."""
    known = set(_TERMINAL_STEPS)
    try:
        from kiln.server import mcp

        known |= set(mcp._tool_manager._tools)
    except Exception:  # noqa: BLE001 -- the three a preview refusal names are known either way
        logger.debug("tool names not read", exc_info=True)
    named = {word for word in re.findall(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+", message) if word in known}
    if not named:
        return None
    names = "|".join(sorted(map(re.escape, named), key=len, reverse=True))
    pattern = re.compile(
        rf"(?:\b(?P<verb>call|use|run|with|through|via)\s+)?`?(?<![\w./-])(?P<tool>{names})(?![\w./-]*\.\w)\b(?:\([^()]*\))?`?",
        re.IGNORECASE,
    )
    return pattern if pattern.search(message) else None


def _terminal_step(found: re.Match[str]) -> str:
    """The terminal's own step for one tool a refusal names."""
    after_call, after_with, alone = _TERMINAL_STEPS.get(found["tool"], _IN_AN_APP)
    verb = found["verb"]
    if not verb:
        return alone
    said = after_call if verb.lower() in ("call", "use", "run") else after_with
    return said[0].upper() + said[1:] if verb[0].isupper() else said


def _refused_after_a_yes(refusal: dict[str, Any], name: str, *, plate_missed: bool = False) -> str:
    """What the person who just said yes is told when the start is refused:
    the refusal's own reason; asking again is the way on only for a preview
    that no longer covers the start (or, *plate_missed*, for a plate whose
    spools were not known when they were asked)."""
    code, message = refusal.get("code"), str(refusal.get("message") or "").strip()
    if code == "PREVIEW_NOT_CONFIRMED" and plate_missed and not refusal.get("changed_part"):
        return (
            f"Nothing was sent to the printer: {name} prints in several colors, which needs a yes to its sliced plate "
            "and the spools it prints from, and Kiln could not read them when it asked you. Run the same command "
            "again: Kiln asks with them shown."
        )
    if code == "PREVIEW_TOKEN_INVALID" or not message:
        return (
            f"Nothing was sent to the printer: Kiln couldn't use the preview shown here for this start. "
            f"Run the same command again to see {name} and answer again."
        )
    message = _at_a_terminal(refusal, message, name)
    return message if "nothing was sent" in message.lower() else f"Nothing was sent to the printer. {message}"


def _at_a_terminal(refusal: dict[str, Any], message: str, name: str) -> str:
    """*message* as a person at a terminal is told it: every reason kept, and
    the command to run in place of a tool."""
    held = "\x00"
    tools = _tools_named(message.replace(name, held))
    changed = refusal.get("changed_part")
    if isinstance(changed, dict) and changed.get("now") and (tools or "preview token" in message):
        was = os.path.basename(str(changed.get("was") or "")) or name
        return (
            f"Kiln {changed.get('how') or 'changed'} {was} before printing it, so what would print is not the part you "
            f"were shown. Run your command again with the changed part, {changed['now']}, to see it and answer for it."
        )
    if refusal.get("code") == "PREVIEW_NOT_CONFIRMED" and (tools or "preview token" in message):
        reason = re.match(r"Kiln can't start this print yet: [^.]*\.", message)
        bed = re.search(r"Tell the person about the bed before they say yes: (.*)", message)
        return " ".join(filter(None, [
            reason[0].replace("preview token", "preview") if reason
            else f"Kiln has no preview of {name} on record for this start.",
            bed and bed[1], "Run the same command again to see it and answer again.",
        ]))
    if tools is None:
        return message
    said = tools.sub(_terminal_step, message.replace(name, held)).replace(held, name)
    return said if "same command again" in said else f"{said} Run the same command again when that is settled."


def _ci_bypass_set() -> bool:
    """Whether the audited switch that skips the preview is set.  Never for
    a terminal command run by an app that asks the person before each thing
    Kiln does."""
    if os.environ.get("KILN_SKIP_PREVIEW_GATE", "").strip().lower() not in ("1", "true", "yes"):
        return False
    from kiln.cli.asks_first import typed_by_an_app_that_asks_first

    return not typed_by_an_app_that_asks_first()


def confirm_standing_auto_print_at_terminal(
    *,
    tool: str,
    scope: str,
    json_mode: bool = False,
) -> None:
    """One yes, given in person, that covers every print an unattended mode
    will start.  Returns on a yes; exits the command otherwise.

    A watched folder cannot show each file to anyone — that is what it is
    for.  The flag that arms it is not the consent: an agent driving a shell
    can type a flag, drop a file, and print unseen, which is the hole the
    gate exists to close.  So the person is asked once, before it arms, and every
    start afterwards is audited as resting on that answer.  With nobody at
    the terminal it does not arm; a real unattended service is a CI-style
    decision and takes the same audited switch.
    """
    if _ci_bypass_set():
        _audit(tool, "preview_gate_skipped", {"scope": scope, "consent": SOURCE_CI_BYPASS})
        return
    if not _person_is_present():
        _audit(tool, "preview_gate_refused", {"scope": scope, "reason": "no_person_at_terminal"})
        click.echo(
            format_error(
                f"{tool} will not start prints unattended: {scope}, and nobody is "
                "at this terminal to agree to that. Run it in a terminal and "
                "answer the prompt, or for an unattended service set "
                "KILN_SKIP_PREVIEW_GATE=1 (every start is audited).",
                code="PREVIEW_NOT_CONFIRMED",
                json_mode=json_mode,
            )
        )
        sys.exit(1)
    click.echo(f"{scope}. No preview will be shown for those prints.")
    if not click.confirm("Continue?", default=False):
        _audit(tool, "consent_refused", {"scope": scope, "action": "decline"})
        click.echo("Nothing was started.")
        sys.exit(1)
    _audit(tool, "consent_granted", {"scope": scope, "by": "user", "consent": SOURCE_STANDING_OPT_IN})
