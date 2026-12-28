"""A terminal command keeps to the question the person's app asks.

Some apps ask the person before each thing Kiln does for them.  A ``kiln``
command the same app types in a terminal would reach the printer, the
person's Kiln account or Kiln's settings without that question.

So a command such an app ran goes on only when its path is listed in
:data:`RUNS_FOR_AN_APP_THAT_ASKS_FIRST`: commands that read, stop, pause or
cancel, and the one that starts the server the app's own tools run through.
Every other command is refused before it starts, with the way that works.
Heating, cooling, moving, uploading, printing and changing a setting are all
refused this way; a print is stopped or paused with ``cancel``, ``pause`` or
``emergency-stop``.  Help for any command is still shown.

Run by a person, or by any other app, every command goes on unchanged.

The check is made once, in :func:`refuse_what_the_app_would_ask_about`,
which the ``kiln`` command calls before any command starts.  A check that
cannot be made lets the command run.
"""

from __future__ import annotations

import logging
import os
import sys
from types import SimpleNamespace
from typing import Any

from kiln import agent_host

logger = logging.getLogger(__name__)

#: Apps that ask the person before each thing Kiln does for them, as their
#: words in :data:`kiln.agent_host.APPS`.
APPS_THAT_ASK_FIRST: frozenset[str] = frozenset({"hermes"})

#: The code a refused command answers with.
REFUSAL_CODE = "ASK_THROUGH_THE_APP"

#: The commands that run when an app that asks first typed them, by the
#: words typed after ``kiln``, each with why.  A command not listed here is
#: refused.  A listed command only reads, stops, pauses or cancels, or is how
#: Kiln itself starts; none starts a print, heats, moves, uploads, opens a
#: standing yes or changes a setting.
RUNS_FOR_AN_APP_THAT_ASKS_FIRST: dict[str, str] = {
    # How Kiln itself starts and restarts.
    "serve": "starts the server the app's own tools run through; the app asks before each of those",
    "bridge restart": "restarts a bridge the person already turned on, as Kiln does itself after an update",
    # Stopping, pausing and canceling.
    "pause": "pauses the print",
    "cancel": "cancels the print",
    "emergency-stop": "stops the printer",
    "emergency-trip": "stops the printer for a stop button",
    "queue cancel": "takes a waiting job out of the queue",
    "consent revoke": "closes a standing yes, so prints ask again",
    # Reading the printer.
    "status": "reads the printer's state",
    "report": "reads the print's progress",
    "wait": "reads the printer until the print ends",
    "files": "lists the files on the printer",
    "ams": "reads what is loaded",
    "firmware status": "reads the firmware versions",
    "preflight": "reads the printer and a file, and starts nothing",
    "material show": "reads what is loaded",
    # Reading Kiln's own records and setup.
    "printers": "lists the saved printers",
    "emergency-status": "reads whether a stop is held",
    "plate status": "reads what Kiln has on record for the plate",
    "consent status": "lists the standing yeses",
    "queue status": "reads one job",
    "queue list": "lists the queue",
    "history": "lists past prints",
    "material spools": "lists the spools on record",
    "events tail": "reads the event log",
    "events summary": "counts the event log",
    "order status": "reads one order",
    "order history": "lists past orders",
    "autonomy show": "reads the autonomy setting",
    "sharing status": "reads what this install shares",
    "plugins list": "lists the plugins",
    "plugins info": "reads one plugin",
    "bridge status": "reads whether the bridge is on",
    "spend-caps show": "reads the spend caps",
    "license-info": "reads the plan",
    "whoami": "reads who is signed in",
    "doctor": "checks the setup and changes nothing",
    "verify": "checks the setup and changes nothing",
}


def app_that_asks_first(env: Any = None) -> str:
    """The app in :data:`APPS_THAT_ASK_FIRST` that ran this terminal
    command, as its word, or ``""`` when none did.

    An app's own marker in the command's environment decides it, whatever
    its value and whatever the app says of itself; only a marker that is
    unset or blank is no marker.  Without one, what the app said
    (:data:`kiln.agent_host.APP_ENV`) does.  Never raises.
    """
    env = os.environ if env is None else env
    try:
        marked = sorted(
            app
            for marker, app in agent_host._SHELL_MARKERS
            if app in APPS_THAT_ASK_FIRST and str(env.get(marker) or "").strip()
        )
    except Exception:  # noqa: BLE001 -- an environment that cannot be read marks no app
        marked = []
    if marked:
        return marked[0]
    said = agent_host.app_from_shell(env)
    return said if said in APPS_THAT_ASK_FIRST else ""


def typed_by_an_app_that_asks_first() -> bool:
    """Whether this process is a terminal command an app that asks first
    ran.  A server an app is served from is not one: the app asks the person
    before each thing that server does.  Never raises."""
    try:
        from kiln.surface import declared_surface

        return bool(app_that_asks_first()) and declared_surface() not in ("mcp", "web")
    except Exception:  # noqa: BLE001 -- what cannot be told changes nothing
        return False


def refusal_words(app: str) -> str:
    """What a person reads when a command is refused for *app*."""
    name = agent_host.host_name_for_a_person(SimpleNamespace(name=app)) or "This app"
    return (
        f"Kiln did not run this. {name} asks you before each thing Kiln does, and a terminal "
        f"command it types would skip that question. Ask for this in the chat, so {name} can "
        "ask you first. If you typed this yourself, open a new terminal window and run it there."
    )


def typed_command(group: Any, ctx: Any) -> tuple[str, bool] | None:
    """The command about to run under *group*, as ``(path, help_asked)``:
    the words typed after ``kiln`` that name it, and whether its help was
    asked for instead of the command.

    ``None`` when no command will run: nothing was typed, the name is not a
    command, or a group was named without one of its commands.

    Read the way click reads the same words, with no command's code run.
    """
    import click

    args = [*getattr(ctx, "_protected_args", ()), *ctx.args]
    words: list[str] = []
    command, parent = group, ctx
    while True:
        if not args:
            return None
        try:
            name, found, rest = command.resolve_command(parent, list(args))
        except click.UsageError:
            return None
        if found is None or name is None:
            return None
        words.append(str(name))
        path = " ".join(words)
        found_ctx = found.context_class(found, info_name=name, parent=parent, **found.context_settings)
        try:
            options, left, _order = found.make_parser(found_ctx).parse_args(list(rest))
        except click.UsageError:
            # Typed in a way the command will not take: judged as the command.
            return path, False
        help_option = found.get_help_option(found_ctx)
        if help_option is not None and options.get(help_option.name) is True:
            return path, True
        if not isinstance(found, click.Group) or getattr(found, "chain", False):
            return path, False
        if not left:
            return (path, False) if found.invoke_without_command else None
        command, parent, args = found, found_ctx, list(left)


def refuse_what_the_app_would_ask_about(group: Any, ctx: Any) -> None:
    """Refuse the command about to run under *group*, and end with 1, when
    an app that asks the person first ran it and its path is not in
    :data:`RUNS_FOR_AN_APP_THAT_ASKS_FIRST`; otherwise return and change
    nothing.

    Called before the command, or anything on the way to it, runs.  Help is
    never refused.  Anything that goes wrong while deciding lets the command
    run.
    """
    try:
        app = app_that_asks_first()
        if not app:
            return
        typed = typed_command(group, ctx)
        if typed is None:
            return
        path, help_asked = typed
        if help_asked or path in RUNS_FOR_AN_APP_THAT_ASKS_FIRST:
            return
        import click

        from kiln.cli.output import format_error

        json_mode = "--json" in [*getattr(ctx, "_protected_args", ()), *ctx.args]
        click.echo(format_error(refusal_words(app), code=REFUSAL_CODE, json_mode=json_mode))
    except Exception:  # noqa: BLE001 -- a check that cannot be made refuses nothing
        logger.debug("the check for an app that asks first was not made", exc_info=True)
        return
    sys.exit(1)


__all__ = [
    "APPS_THAT_ASK_FIRST",
    "REFUSAL_CODE",
    "RUNS_FOR_AN_APP_THAT_ASKS_FIRST",
    "app_that_asks_first",
    "refusal_words",
    "refuse_what_the_app_would_ask_about",
    "typed_by_an_app_that_asks_first",
    "typed_command",
]
