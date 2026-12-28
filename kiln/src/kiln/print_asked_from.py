"""Which AI app asked for a print, as the print's own row keeps it.

The word is decided once, as the print starts, by the process that starts it,
and is written in the step that makes the row (``asked_from``).  Nothing
changes it later: an ending is often read by another Kiln on the same
computer, driven by another app, and that app did not ask for the print.

* An app's word from :data:`kiln.agent_host.APPS`: the app whose call started
  it; for a print asked for in a chat, the app Kiln's servers say asked
  (:func:`relayed`); for a print that waited in the queue, the app that put it
  there (:func:`of_job`).
* :data:`TERMINAL`: a Kiln command typed in a terminal, with no app saying it
  typed it.
* :data:`QUEUE`: Kiln's queue started it, and the job does not say who put it
  there.
* :data:`WATCHED_FOLDER`: a file landed in a folder a person set Kiln to watch.
* :data:`KILN_PAGE`: the person started it on Kiln's own website.
* :data:`NOT_STARTED_HERE`: this computer has no start of its own for it, such
  as a print started at the printer.
* Nothing: not known.  No app is ever guessed.

Only an app's word goes to the person's account
(:func:`kiln.outcome_courier.account_row`); the others stay here.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
from collections.abc import Iterator
from typing import Any

logger = logging.getLogger(__name__)

TERMINAL = "terminal"
QUEUE = "queue"
WATCHED_FOLDER = "watched_folder"
KILN_PAGE = "kiln_page"
NOT_STARTED_HERE = "not_started_here"
#: The words that name no app, each saying how the print came to start.
NO_APP_ASKED: tuple[str, ...] = (TERMINAL, QUEUE, WATCHED_FOLDER, KILN_PAGE, NOT_STARTED_HERE)

#: The key a queued job keeps who asked for it under.
JOB_KEY = "asked_from"
#: The keys Kiln's servers say it under, in what they send with a start.
RELAYED_APP_KEY = "asking_app"
RELAYED_PAGE_KEY = "on_the_page"

#: Who is asking in the work now being done, where that is not this process's
#: own app: ``None`` when nobody said, ``""`` when it was said not to be known.
_asking: contextvars.ContextVar[str | None] = contextvars.ContextVar("kiln_print_asked_from", default=None)


def app_of(word: Any) -> str:
    """*word* when it is an app's, else ``""``."""
    from kiln.agent_host import APPS

    return word if isinstance(word, str) and word in APPS else ""


def as_kept(word: Any) -> str:
    """*word* when it is one a print's row may keep, else ``""``."""
    return word if isinstance(word, str) and word in NO_APP_ASKED else app_of(word)


def begin(word: Any) -> contextvars.Token:
    """Say who is asking for as long as this work runs.  A word this does not
    know says nobody does, so the app driving this process is not named for
    work that is not its own.  Undo with :func:`end`."""
    return _asking.set(as_kept(word))


def end(began: contextvars.Token) -> None:
    _asking.reset(began)


@contextlib.contextmanager
def asked_by(word: Any) -> Iterator[None]:
    """:func:`begin` and :func:`end` around a block."""
    began = begin(word)
    try:
        yield
    finally:
        end(began)


def now() -> str:
    """Who is asking for a print started, or queued, at this moment: a word
    above, or ``""`` when nothing says.  Never raises."""
    try:
        said = _asking.get()
        if said is not None:
            return said
        from kiln import agent_host

        app = app_of(agent_host.making_app())
        if app:
            return app
        return TERMINAL if agent_host.a_persons_own_command() else ""
    except Exception:  # noqa: BLE001 -- a word is never worth a print
        logger.debug("who asked for a print was not read", exc_info=True)
        return ""


def relayed(block: Any) -> str:
    """Who asked for a print Kiln's servers sent here, as the record they sent
    with it says; ``""`` when it does not say."""
    if not isinstance(block, dict):
        return ""
    return app_of(block.get(RELAYED_APP_KEY)) or (KILN_PAGE if block.get(RELAYED_PAGE_KEY) is True else "")


def of_job(job: Any) -> str:
    """Who asked for the print a queued *job* is, as the job keeps it, else
    :data:`QUEUE`.  Never the app driving the process that runs the queue."""
    return as_kept((getattr(job, "metadata", None) or {}).get(JOB_KEY)) or QUEUE


def for_row(word: Any, *, started: bool) -> str | None:
    """What a new row keeps: *word* for a print Kiln starts (*started*), and
    :data:`NOT_STARTED_HERE` for one it only heard of."""
    return (as_kept(word) or None) if started else NOT_STARTED_HERE
