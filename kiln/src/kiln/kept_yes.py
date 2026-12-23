"""A person's yes to one print, kept while nothing has been sent.

A person says yes to one print once.  A start can still be refused after
that: the plate holds a part, the printer is not ready, a spool is missing.
Nothing was sent to the printer, so the yes has started nothing, and it is
kept here for the next start of that same print.

*The same print* is the file, the printer and what the person was told
(:data:`Terms`): the plate of the file, the plastic and its color, what the
part on the bed is, the settings the call slices it with.  A start that
differs in any of them does not take the yes, and the person is asked about
it (:func:`same_print`).

A kept yes keeps the time the person gave it and runs out
:data:`KEPT_FOR_S` after that, however often it is kept.  It is taken by one
start at a time, and a yes that has started a print
(:func:`kiln.print_signoff.approval_spent`) is never kept or handed out.
Memory only: nothing here is written to disk.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from kiln.spool_pick import same_spool

logger = logging.getLogger(__name__)

#: How long after a person's yes it can still start its print: as long as a
#: code typed from the screen can be used (:data:`kiln.screen_code.CODE_TTL_S`).
KEPT_FOR_S = 600.0

#: What the person was told, and what else makes it this print: plain data,
#: built by the server for each call (:func:`terms`).
Terms = dict[str, Any]


@dataclass(frozen=True)
class KeptYes:
    """One yes and what it was given for."""

    #: The yes itself (:class:`kiln.print_consent.PrintConsent`).
    consent: Any
    file_name: str
    #: The printer the start was aimed at, named or the default one.
    printer_name: str
    terms: Terms
    #: When the person said it, and when it runs out.
    given_at: float
    until: float

    def live(self, now: float | None = None) -> bool:
        return (time.time() if now is None else now) < self.until


_lock = threading.Lock()
_kept: dict[tuple[str, str], KeptYes] = {}


def _key(file_name: Any, printer_name: Any) -> tuple[str, str]:
    name = os.path.basename(str(file_name or "").strip().replace("\\", "/")).lower()
    return name, str(printer_name or "").strip().lower()


def runs_out(given_at: float, limit: float | None = None) -> float:
    """When a yes given at *given_at* can no longer start its print; *limit*
    is the yes's own end, when it has an earlier one."""
    until = given_at + KEPT_FOR_S
    return min(until, limit) if isinstance(limit, (int, float)) and limit > 0 else until


def _said(told: str, now: str) -> bool:
    """Whether a word the person was told still holds: the same word, or no
    word was said."""
    return not told or told == now


def same_print(told: Terms, now: Terms) -> bool:
    """Whether a start whose facts are *now* is the print the person was
    told about in *told*.

    A color or plastic that was not said is not held against the start; one
    that was said has to be what prints, and a fact Kiln can no longer read
    is not a match.  A line of warning the person was not shown is a
    different print."""
    for fact in ("kind", "plate", "copies", "bed", "swaps", "slice", "tool_slot_approval"):
        if told.get(fact) != now.get(fact):
            return False
    if (told.get("machine") or "") != (now.get("machine") or ""):
        return False
    if not same_spool(told.get("spool"), now.get("spool")):
        return False
    if not _said(told.get("material") or "", now.get("material") or ""):
        return False
    was, are = told.get("filaments") or [], now.get("filaments") or []
    if was and len(was) != len(are):
        return False
    named = True
    for (color, material, slot), (color_now, material_now, slot_now) in zip(was, are, strict=False):
        if not _said(color, color_now) or not _said(material, material_now):
            return False
        if not color and slot and slot != slot_now:
            return False
        named = named and bool(color)
    if not (was and named) and told.get("feeds") != now.get("feeds"):
        # Which spool feeds it was never put into words, so the start has to
        # ask for the same ones.
        return False
    if any(line not in (told.get("missing") or []) for line in now.get("missing") or []):
        return False
    if now.get("on_plate") and now.get("on_plate") != told.get("on_plate"):
        return False
    if now.get("confirm_bed") and now["confirm_bed"] != told.get("confirm_bed"):
        # They said the bed is not clear since: only a yes to a question that
        # says so takes that back.
        return False
    if now.get("check_bed") and not told.get("check_bed"):
        # Nobody could see the bed for this start, and the person was not
        # asked to check it when they said yes.
        return False
    rows, rows_now = told.get("rows") or {}, now.get("rows") or {}
    return all(rows.get(name) == line for name, line in rows_now.items())


def keep(yes: KeptYes) -> bool:
    """Keep *yes* for the next start of its print.  False when it has run
    out or has started a print, and always on the hosted server, where one
    process serves every account."""
    from kiln.print_signoff import approval_spent
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant() or not yes.live() or approval_spent(yes.consent.approval_id):
        return False
    with _lock:
        _kept[_key(yes.file_name, yes.printer_name)] = yes
    logger.info("the person's yes is kept: nothing was sent to the printer")
    return True


def take(
    file_name: str, printer_name: str | None, now: Terms, *, same_bytes: Callable[[str], bool] | None = None,
) -> KeptYes | None:
    """The kept yes for this print on this printer, handed to this start
    alone, or ``None``.  *now* is what the start would print;
    *same_bytes* says whether the file the yes named (its sha256) is still
    the file.  A yes for another print is left where it is."""
    from kiln.print_signoff import approval_spent

    key = _key(file_name, printer_name)
    with _lock:
        yes = _kept.get(key)
        if yes is None:
            return None
        if not yes.live() or approval_spent(yes.consent.approval_id):
            del _kept[key]
            return None
    if not same_print(yes.terms, now) or (same_bytes is not None and not same_bytes(yes.consent.file_sha256)):
        return None
    with _lock:
        return _kept.pop(key) if _kept.get(key) is yes else None


def waiting() -> list[dict[str, Any]]:
    """The yeses kept now, for a status line: file, printer, seconds left."""
    now = time.time()
    with _lock:
        return [
            {
                "file": os.path.basename(str(y.file_name or "")), "printer": y.printer_name,
                "source": y.consent.source, "expires_in": int(y.until - now),
            }
            for y in _kept.values() if y.live(now)
        ]


def _reset_for_tests() -> None:
    with _lock:
        _kept.clear()
