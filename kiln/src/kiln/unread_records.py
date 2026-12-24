"""What this computer's records could not say, for a question that must know.

A reader of the design library, the design history or the slice records answers
with nothing when one of them cannot be read, so one bad file never hides the
rest.  "There is none" and "it could not be read" then look the same.  A
question that has to tell them apart asks inside :func:`noticed`, and each
reader on its way says what it could not read with :func:`note`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

#: ``(what, design_id)`` for each record found unreadable since
#: :func:`noticed` began, or ``None`` when nobody is asking.
_missed: ContextVar[list[tuple[str, str]] | None] = ContextVar("kiln_unread_records", default=None)


@contextmanager
def noticed() -> Iterator[list[tuple[str, str]]]:
    """The records that could not be read while the block ran, each with the
    design it belongs to, or ``""`` for one that may be about any design."""
    missed: list[tuple[str, str]] = []
    token = _missed.set(missed)
    try:
        yield missed
    finally:
        _missed.reset(token)


def asked() -> bool:
    """Whether anybody is asking, for a reader that would have to look
    further to say."""
    return _missed.get() is not None


def note(what: Any, why: BaseException | None = None, *, design_id: str = "") -> None:
    """Say that *what* could not be read, because of *why*.  A file that is
    not there is no unread record.  Costs nothing when nobody is asking."""
    missed = _missed.get()
    if missed is not None and not isinstance(why, FileNotFoundError):
        missed.append((str(what), design_id))
