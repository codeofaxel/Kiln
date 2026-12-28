"""A terminal command keeps to the question the person's app asks.

Some apps ask the person before each thing Kiln does for them.  A ``kiln``
command the same app types in a terminal reaches the printer, or the
person's Kiln account, without that question.  The commands that heat,
move, feed or resume a printer, or send a design to the account, call
:func:`refuse_when_the_app_asks_first` before anything else: run by such an
app they are refused, with the way that works.  Run by a person, or by any
other app, they go on unchanged.

Commands that stop, pause, cool or only read never call it.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import click

from kiln import agent_host
from kiln.cli.output import format_error

#: Apps that ask the person before each thing Kiln does for them, as their
#: words in :data:`kiln.agent_host.APPS`.
APPS_THAT_ASK_FIRST: frozenset[str] = frozenset({"hermes"})

#: The code a refused command answers with.
REFUSAL_CODE = "ASK_THROUGH_THE_APP"


def app_that_asks_first(env: Any = None) -> str:
    """The app in :data:`APPS_THAT_ASK_FIRST` that ran this terminal
    command, as its word, or ``""`` when none did.

    An app's own marker in the command's environment decides it whatever
    the app says of itself; without a marker, what the app said
    (:data:`kiln.agent_host.APP_ENV`) does.  Never raises.
    """
    marked = agent_host.apps_marked_in_shell(env) & APPS_THAT_ASK_FIRST
    if marked:
        return sorted(marked)[0]
    said = agent_host.app_from_shell(env)
    return said if said in APPS_THAT_ASK_FIRST else ""


def refusal_words(app: str) -> str:
    """What a person reads when a command is refused for *app*."""
    name = agent_host.host_name_for_a_person(SimpleNamespace(name=app)) or "This app"
    return (
        f"Kiln did not run this. {name} asks you before each thing Kiln does, and a terminal "
        f"command it types would skip that question. Ask for this in the chat, so {name} can "
        "ask you first, or type the command yourself in your own terminal."
    )


def refuse_when_the_app_asks_first(json_mode: bool = False) -> None:
    """Refuse this command, and end with 1, when an app that asks the
    person first ran it; otherwise return and change nothing.

    Called before the command reads a printer, sends anything to one, or
    reaches the network.
    """
    app = app_that_asks_first()
    if not app:
        return
    click.echo(format_error(refusal_words(app), code=REFUSAL_CODE, json_mode=json_mode))
    sys.exit(1)


__all__ = [
    "APPS_THAT_ASK_FIRST",
    "REFUSAL_CODE",
    "app_that_asks_first",
    "refusal_words",
    "refuse_when_the_app_asks_first",
]
