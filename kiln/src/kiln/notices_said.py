"""Which of a printer's notices this print's reports have already said.

A notice that asks for nothing (``nothing_to_do``) is said in the first report
that carries it and left out of the later reports of that print.  Any other
notice is said in every report for as long as the printer shows it.

Held in memory, one print per printer.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any


@dataclass
class _Said:
    """One print, and the codes its reports have said."""

    file: Any
    percent: float | None = None
    codes: set[str] = field(default_factory=set)

    def is_still(self, file: Any, percent: float | None) -> bool:
        """Whether a reading of *file* at *percent* is this same print: a
        print that starts over goes back."""
        went_back = percent is not None and self.percent is not None and percent < self.percent - 1.0
        return self.file == file and not went_back


_said: dict[str, _Said] = {}
_lock = threading.Lock()


def _printer(adapter: Any) -> str:
    from kiln.registry import machine_fingerprint

    try:
        return machine_fingerprint(adapter)
    except Exception:  # noqa: BLE001 -- a machine with no identity is its own object
        return f"object:{id(adapter):x}"


def still_to_say(adapter: Any, job: Any, notices: Any) -> list[dict[str, Any]]:
    """The *notices* this report says, in their order.  *job* is the print's
    reading (``file_name`` and ``completion``)."""
    entries = [n for n in notices if isinstance(n, dict)] if isinstance(notices, list) else []
    reading = job if isinstance(job, dict) else {}
    percent = reading.get("completion")
    percent = float(percent) if isinstance(percent, (int, float)) and not isinstance(percent, bool) else None
    with _lock:
        printer = _printer(adapter)
        said = _said.get(printer)
        if said is None or not said.is_still(reading.get("file_name"), percent):
            said = _said[printer] = _Said(reading.get("file_name"))
        said.percent = percent if percent is not None else said.percent
        fresh = [n for n in entries if not n.get("nothing_to_do") or str(n.get("code")) not in said.codes]
        said.codes.update(str(n.get("code")) for n in entries if n.get("nothing_to_do"))
    return fresh


def _reset_for_tests() -> None:
    with _lock:
        _said.clear()
