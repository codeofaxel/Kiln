"""The one question a firmware resume puts to the person before Kiln moves the printer.

A firmware resume sets a printer's height from Kiln's own record of where a
print stopped (:mod:`kiln.known_stop`).  It goes ahead only once the person
at the printer has looked at the part and said it matches that record.

* :func:`look_first` words the question: which print, on which printer, when
  it stopped and how far up the whole part, in everyday words with the layer
  and the heights in brackets, and what the printer's own history could not
  settle.  It asks for a look, never for a measurement.
* The answer comes from the connected app's own dialog
  (:func:`kiln.mcp_compat.ask_user_yes_or_no`), kept for that one call
  (:class:`ThisCall`), or from the code Kiln shows on this computer's screen
  (:mod:`kiln.screen_code`).  Nothing a caller passes to a tool is an answer.
* An answer is for one question (:attr:`LookFirst.key`): that stop, on that
  printer, in those words.  A question that changed is asked again.

Pinned by ``tests/test_the_person_looks_before_a_firmware_resume.py``.
"""

from __future__ import annotations

import calendar
import contextlib
import hashlib
import json
import time
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from kiln.known_stop import KnownStop
from kiln.quoted_text import fence

#: How far up a part a print stopped, by the share of the part's height
#: nearest to it: the share, how the stop is said, and how the part looks.
_SHARES: tuple[tuple[float, str, str], ...] = (
    (0.0, "just after it started", "only just started"),
    (1 / 4, "about a quarter of the way up", "about a quarter finished"),
    (1 / 3, "about a third of the way up", "about a third finished"),
    (1 / 2, "about halfway up", "about half finished"),
    (2 / 3, "about two thirds of the way up", "about two thirds finished"),
    (3 / 4, "about three quarters of the way up", "about three quarters finished"),
    (1.0, "when it was nearly done", "nearly finished"),
)
#: What the dialog calls itself, and its answer that is not a yes.
DIALOG_TITLE = "DoesThePartMatch"
NO_WORDS = "No, or I'm not sure"


@dataclass(frozen=True)
class LookFirst:
    """The question for one stop on one printer.

    *for_the_person* is the whole question as the person reads it;
    *for_the_agent* the same question with the print's file name marked as
    someone else's words; *in_short* the question on one line and *beside_it*
    the line under it, for a notification; *yes* the answer that goes on.
    *filed_as* names the stop on the code's own record; *key* is the
    question's identity."""

    for_the_person: str
    for_the_agent: str
    in_short: str
    beside_it: str
    yes: str
    filed_as: str
    key: str


def how_far(z_mm: float, whole_mm: float) -> tuple[str, str]:
    """A stop *z_mm* up a part *whole_mm* tall, in words: how the stop is
    said, and how the part then looks."""
    share = min(max(z_mm / whole_mm, 0.0), 1.0)
    _nearest, stopped, looks = min(_SHARES, key=lambda one: abs(one[0] - share))
    return stopped, looks


def _when(moment: float | None) -> str:
    """``December 20 at 2:32 PM`` on this computer's clock, with the year when
    it is not this one, or ``""``."""
    if moment is None:
        return ""
    then = time.localtime(moment)
    year = "" if then.tm_year == time.localtime().tm_year else f", {then.tm_year}"
    hour, half = then.tm_hour % 12 or 12, "AM" if then.tm_hour < 12 else "PM"
    return f"{calendar.month_name[then.tm_mon]} {then.tm_mday}{year} at {hour}:{then.tm_min:02d} {half}"


def _named_for_a_person(job: str) -> str:
    """What the person calls the print *job* names on the printer, in quotes
    (:func:`kiln.print_consent.display_name`); a name that reads as a
    sentence or an instruction is not shown."""
    from kiln.print_consent import UNNAMED_PART, display_name, is_kiln_label, saved_version_words

    named = display_name(job.replace("\\", "/").rsplit("/", 1)[-1])
    return named if is_kiln_label(named) else saved_version_words(named) or UNNAMED_PART


def _figure(value: float) -> str:
    return f"{round(value, 2):g}"


def look_first(stop: KnownStop, *, printer: str, machine: str, unchecked: str = "") -> LookFirst:
    """The question for *stop*, a record with its height and the whole part's.

    *printer* is what the person calls the printer, *machine* its lasting
    identity, and *unchecked* what the printer's own history leaves open
    (:func:`kiln.known_stop.judge_history`), or ``""``."""
    z_mm, whole_mm = float(stop.z_mm or 0.0), float(stop.top_z_mm or stop.z_mm or 1.0)
    stopped, looks = how_far(z_mm, whole_mm)
    when = _when(stop.stop_seen_at)
    counted = f"layer {stop.layer}" + (f" of {stop.layers}" if stop.layers else "")

    def said(name: str) -> tuple[str, ...]:
        return (
            f"Kiln's notes say {name} on {printer} stopped {stopped}{f', on {when}' if when else ''} "
            f"({counted}, {_figure(z_mm)} mm of {_figure(whole_mm)} mm).",
            f"Does the part on the printer look {looks}?",
            "Say no if this file was printed again after that, or if you're not sure."
            + (f" {unchecked}" if unchecked else ""),
            "A yes lets Kiln heat the printer and lift its nozzle, ready to carry on from there. Nothing has "
            "moved yet.",
        )

    person = "\n\n".join(said(_named_for_a_person(stop.job)))
    in_short = f"Does the part on {printer} look {looks}?"
    if len(in_short) > 100:
        in_short = f"Does the part on your printer look {looks}?"
    facts = [
        machine, stop.job, stop.layer, stop.layers, stop.z_mm, stop.next_z_mm, stop.top_z_mm, stop.seen_at,
        stop.stop_seen_at, person,
    ]
    return LookFirst(
        for_the_person=person,
        for_the_agent=" ".join(said(fence(stop.job))),
        in_short=in_short,
        beside_it=f"Not if this file was printed again{f' since {when}' if when else ''}."
        + (f" {unchecked}" if unchecked else ""),
        yes=f"Yes, {looks}",
        filed_as=f"print stopped{f' {when}' if when else ''} in layer {stop.layer}",
        key=hashlib.sha256(json.dumps(facts).encode("utf-8")).hexdigest(),
    )


# ---------------------------------------------------------------------------
# The dialog's answer, for the one call it was given in
# ---------------------------------------------------------------------------


class ThisCall:
    """One firmware resume call: whether its app can draw a dialog, the
    question the tool left for the person, and what they answered."""

    def __init__(self, *, dialog: bool) -> None:
        self.dialog = dialog
        self.question: LookFirst | None = None
        self._answers: dict[str, bool] = {}

    def answered(self, question: LookFirst, *, yes: bool) -> None:
        self._answers[question.key] = yes

    def answer_to(self, question: LookFirst) -> bool | None:
        """``True`` for a yes to this very question, ``False`` for a no, and
        ``None`` when it was not answered."""
        return self._answers.get(question.key)


_call: ContextVar[ThisCall | None] = ContextVar("kiln_look_first_call", default=None)


@contextlib.contextmanager
def one_call(*, dialog: bool) -> Iterator[ThisCall]:
    """The call being served: its question and answer live inside this block."""
    call = ThisCall(dialog=dialog)
    token = _call.set(call)
    try:
        yield call
    finally:
        _call.reset(token)


def this_call() -> ThisCall | None:
    """The call being served, or ``None`` when nothing carries its answers."""
    return _call.get()


def facts_of(stop: KnownStop) -> dict[str, Any]:
    """Where a record says the print stopped, for a reply: the layer it
    reached of how many, that layer's height and the whole part's, and the
    file those are counted in."""
    return {
        "layer": stop.layer, "layers": stop.layers, "z_mm": stop.z_mm, "part_height_mm": stop.top_z_mm,
        "file": stop.job, "read_from": stop.whose(),
    }


__all__ = [
    "DIALOG_TITLE",
    "NO_WORDS",
    "LookFirst",
    "ThisCall",
    "facts_of",
    "how_far",
    "look_first",
    "one_call",
    "this_call",
]
