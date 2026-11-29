"""The owner's word that a printer is the model it is set up as.

For a printer that never says which model it is, a walk may rest on its
owner's yes to Kiln's own question, in a dialog the assistant cannot answer,
while its own settings state the catalogue's bed size for that model.  The
yes is kept per machine and asked again when either changes."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "ANSWER_NO", "ANSWER_UNAVAILABLE", "ANSWER_UNSURE", "ANSWER_YES",
    "KIND_CONFIRMED", "KIND_TO_CONFIRM", "SOURCE_DIALOG", "OwnerModel",
    "answer_noted", "catalogue_bed_mm", "forget", "note_answer", "proof_for", "question", "record_confirmation",
    "state_of",
]

#: The two kinds of owner proof a walk request can carry.
KIND_CONFIRMED = "owner_confirmed"
KIND_TO_CONFIRM = "owner_to_confirm"
#: How a confirmation was given: Kiln's own dialog, drawn by the app.
SOURCE_DIALOG = "user_elicited"

#: What the person answered on this call, noted by the server for the tool.
ANSWER_YES = "yes"
ANSWER_NO = "no"
ANSWER_UNSURE = "unsure"
ANSWER_UNAVAILABLE = "unavailable"
_answer: ContextVar[str] = ContextVar("kiln_owner_model_answer", default="")

_STORE_NAME = "model_confirmations.json"
_SCHEMA_VERSION = 1
#: Two bed sizes agree when every side is within this many millimetres.
_BED_TOLERANCE_MM = 0.5


# ---------------------------------------------------------------------------
# What the catalogue and the printer say
# ---------------------------------------------------------------------------


def catalogue_bed_mm(row: str | None) -> tuple[float, float, float] | None:
    """The bed size the catalogue gives for *row*, or ``None``."""
    if not row:
        return None
    try:
        from kiln.printers.bed_fit import _load_printer_intelligence

        entry = (_load_printer_intelligence() or {}).get(row)
        sizes = (entry or {}).get("rated_build_volume_mm")
        if isinstance(sizes, list) and len(sizes) == 3 and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in sizes
        ):
            return (float(sizes[0]), float(sizes[1]), float(sizes[2]))
    except Exception:  # noqa: BLE001 -- no catalogue reading is no match
        logger.debug("owner model: catalogue bed unreadable", exc_info=True)
    return None


def _display(row: str | None) -> str:
    from kiln.printers.bed_fit import get_printer_display_name

    return (get_printer_display_name(row) if row else None) or str(row or "printer")


def _bed_text(bed: tuple[float, float, float]) -> str:
    return " x ".join(f"{v:g}" for v in bed) + " mm"


def _same_bed(one: Any, other: Any) -> bool:
    try:
        return len(one) == 3 and len(other) == 3 and all(
            abs(float(a) - float(b)) <= _BED_TOLERANCE_MM for a, b in zip(one, other, strict=True)
        )
    except (TypeError, ValueError):
        return False


def _factory_bed(adapter: Any) -> tuple[float, float, float] | None:
    reader = getattr(adapter, "factory_bed_size_mm", None)
    if not callable(reader):
        return None
    try:
        found = reader()
    except Exception:  # noqa: BLE001 -- a read that fails is no reading
        logger.debug("owner model: factory bed unreadable", exc_info=True)
        return None
    return tuple(float(v) for v in found) if found is not None and len(found) == 3 else None  # type: ignore[return-value]


def _row_of(adapter: Any) -> str | None:
    from kiln.plate_state import declared_model_of
    from kiln.printer_model_check import _row

    return _row(declared_model_of(adapter))


def _others_with_bed(bed: tuple[float, float, float], row: str) -> str | None:
    """The other models by the same maker whose catalogue bed is *bed*, for the
    refusal sentence: every one of them, joined with "or", or ``None`` when
    there is none.  A single model is never picked from several that share it."""
    try:
        from kiln.printers.bed_fit import _load_printer_intelligence

        maker = _display(row).partition(" ")[0]
        names = sorted(
            str(entry.get("display_name") or other)
            for other, entry in (_load_printer_intelligence() or {}).items()
            if other != row and isinstance(entry, dict)
            and _same_bed(entry.get("rated_build_volume_mm") or (), bed)
            and str(entry.get("display_name") or "").partition(" ")[0] == maker
        )
    except Exception:  # noqa: BLE001 -- a name is help
        logger.debug("owner model: no other model named", exc_info=True)
        return None
    return " or ".join(names) if names else None


# ---------------------------------------------------------------------------
# The question
# ---------------------------------------------------------------------------


def question(row: str) -> dict[str, str]:
    """The dialog for *row*: ``{"message", "yes", "no", "unsure"}``.

    The maker is the first word of the catalogue's name for the model, the
    model the rest of it: one question for every printer that needs it.
    """
    full = _display(row)
    maker, _, short = full.partition(" ")
    short = short or full
    return {
        "message": (f"{maker} printers don't tell Kiln which model they are. Is this printer a {full}? "
                    f"A move meant for a {short} could go wrong on a different printer."),
        "yes": f"Yes, it's a {short}",
        "no": "No",
        "unsure": "Not sure",
    }


# ---------------------------------------------------------------------------
# Where the answer is kept
# ---------------------------------------------------------------------------


def _store_path() -> Path:
    home = Path(os.environ.get("KILN_HOME", "").strip() or (Path.home() / ".kiln"))
    home.mkdir(parents=True, exist_ok=True)
    return home / _STORE_NAME


def _read() -> dict[str, Any]:
    try:
        data = json.loads(_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict) or data.get("version") != _SCHEMA_VERSION or not isinstance(data.get("machines"), dict):
        return {}
    return data


def _write(data: dict[str, Any]) -> None:
    data["version"] = _SCHEMA_VERSION
    tmp: str | None = None
    try:
        path = _store_path()
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
        with os.fdopen(fd, "w") as handle:
            handle.write(json.dumps(data, indent=2, sort_keys=True))
        os.replace(tmp, path)
        tmp = None
    except (OSError, ValueError, TypeError):
        logger.debug("owner model: the answer could not be kept", exc_info=True)
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _machine(adapter: Any) -> str:
    from kiln.plate_state import machine_id

    return machine_id(adapter)


def note_answer(answer: str) -> None:
    """Note, for the call being served, what the person answered Kiln's own
    question about the model (``""`` forgets it)."""
    _answer.set(str(answer or ""))


def answer_noted() -> str:
    """What the person answered on this call, or ``""`` when nobody was asked."""
    return _answer.get()


def record_confirmation(adapter: Any, *, how: str) -> bool:
    """Keep the person's yes for *adapter*'s machine, with the model it is
    set up as and the bed size its settings state now.  *how* must be
    :data:`SOURCE_DIALOG`.  Returns whether it was kept."""
    if how != SOURCE_DIALOG:
        return False
    machine, row, bed = _machine(adapter), _row_of(adapter), _factory_bed(adapter)
    if not machine or row is None or bed is None or not _same_bed(bed, catalogue_bed_mm(row)):
        return False
    data = _read() or {"machines": {}}
    data.setdefault("machines", {})[machine] = {
        "model": row, "bed_mm": list(bed), "how": how,
        "confirmed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    _write(data)
    return True


def forget(adapter: Any) -> None:
    """Drop the answer kept for *adapter*'s machine (a no, or a not sure)."""
    machine = _machine(adapter)
    data = _read()
    if machine and data and machine in data["machines"]:
        del data["machines"][machine]
        _write(data)


# ---------------------------------------------------------------------------
# What a walk may rest on
# ---------------------------------------------------------------------------


class OwnerModel:
    """Where a printer stands for the owner's-word proof: ``kind`` is
    :data:`KIND_CONFIRMED`, :data:`KIND_TO_CONFIRM` (the bed agrees and the
    person has not answered for this model and bed), or ``""``, with
    ``refusal`` the plain sentence why."""

    def __init__(self, kind: str, row: str | None, bed: tuple[float, float, float] | None,
                 confirmed_at: str = "", refusal: str = "") -> None:
        self.kind, self.row, self.bed, self.confirmed_at, self.refusal = kind, row, bed, confirmed_at, refusal

    def proof(self) -> dict[str, Any]:
        """The ``model_proof`` block a walk request carries."""
        out: dict[str, Any] = {"kind": self.kind, "bed_mm": list(self.bed or ())}
        if self.kind == KIND_CONFIRMED:
            out["confirmed_at"] = self.confirmed_at
        return out


def state_of(adapter: Any) -> OwnerModel:
    """Where *adapter*'s printer stands for the owner's-word proof.  Never raises."""
    try:
        if not callable(getattr(adapter, "factory_bed_size_mm", None)):
            return OwnerModel("", None, None, refusal=(
                "Kiln could not confirm from the printer's own serial number and firmware name that it is the "
                "model it is set up as, and a walk is sent only to a printer that proves it."))
        row = _row_of(adapter)
        if row is None:
            return OwnerModel("", None, None, refusal=(
                "This printer is not set up as a model Kiln knows, so Kiln cannot tell which moves are its own. "
                "Set its model with set_printer_model, then try again."))
        wanted, bed = catalogue_bed_mm(row), _factory_bed(adapter)
        if bed is None:
            return OwnerModel("", row, None, refusal=(
                f"Kiln could not read the bed size from this printer's own settings, and a walk on a "
                f"{_display(row)} needs the printer's settings to agree that it is one. Check the printer is "
                "connected, then try again."))
        if wanted is None or not _same_bed(bed, wanted):
            other = _others_with_bed(bed, row)
            which = f", the bed of a {other}" if other else ""
            return OwnerModel("", row, bed, refusal=(
                f"This printer's own settings say its bed is {_bed_text(bed)}{which}, and a {_display(row)} has "
                f"a {_bed_text(wanted) if wanted else 'different'} bed. Moves meant for one model can go wrong on "
                "another, so Kiln will not walk them here. If the model is set up wrong, set it with "
                "set_printer_model."))
        kept = _read().get("machines", {}).get(_machine(adapter)) if _machine(adapter) else None
        if (isinstance(kept, dict) and kept.get("how") == SOURCE_DIALOG and kept.get("model") == row
                and _same_bed(kept.get("bed_mm") or (), bed)):
            return OwnerModel(KIND_CONFIRMED, row, bed, confirmed_at=str(kept.get("confirmed_at") or ""))
        return OwnerModel(KIND_TO_CONFIRM, row, bed)
    except Exception:  # noqa: BLE001 -- a state that cannot be read proves nothing
        logger.debug("owner model: state unreadable", exc_info=True)
        return OwnerModel("", None, None, refusal=(
            "Kiln could not check which model this printer is, and a walk is sent only to a printer it can "
            "check. Nothing was sent."))


def proof_for(adapter: Any) -> dict[str, Any] | None:
    """The confirmed proof for *adapter*'s printer, or ``None``."""
    state = state_of(adapter)
    return state.proof() if state.kind == KIND_CONFIRMED else None
