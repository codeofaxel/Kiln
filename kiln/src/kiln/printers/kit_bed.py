"""Which of its maker's sizes a printer built in several sizes is.

Kept on the printer's own saved entry (config.yaml), read off its own
configuration or chosen by its owner.  On Kiln's servers the caller's
printers stand in (:mod:`kiln.callers_printers`).  Every bed door reads it here.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
from collections.abc import Callable, Iterator
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["bed_of", "config_name_of", "judging", "learn_from_printer", "remember", "serving_account"]

#: The saved printer a check is being made for, when the check names only its model.
_judged: contextvars.ContextVar[str | None] = contextvars.ContextVar("kiln_kit_bed_judged", default=None)


@contextlib.contextmanager
def judging(name: str | None) -> Iterator[None]:
    """Hold the saved printer *name* for the block, so a check that names
    only the model is judged by this printer's own size."""
    token = _judged.set(name or None)
    try:
        yield
    finally:
        _judged.reset(token)

#: On Kiln's servers, for a call that carries no printers of the caller's:
#: what reads their account's recorded sizes, ``{model: [{"bed_mm", "source"}]}``.
_account: contextvars.ContextVar[Callable[[], dict[str, Any]] | None] = contextvars.ContextVar(
    "kiln_kit_bed_account", default=None,
)


@contextlib.contextmanager
def serving_account(read: Callable[[], dict[str, Any]]) -> Iterator[None]:
    """Hold *read* for the block: called once, the first time a size is asked."""
    memo: list[dict[str, Any]] = []

    def once() -> dict[str, Any]:
        if not memo:
            try:
                found = read()
            except Exception:  # noqa: BLE001 -- an account that cannot be read gives no size
                logger.debug("kit bed: the account's sizes were not read", exc_info=True)
                found = {}
            memo.append(found if isinstance(found, dict) else {})
        return memo[0]

    token = _account.set(once)
    try:
        yield
    finally:
        _account.reset(token)

#: Beds a stated size may have, each side in millimetres.
_SIDE_MM = (10.0, 5000.0)


def _bed(value: Any) -> tuple[float, float, float] | None:
    try:
        bed = tuple(float(side) for side in value)
    except (TypeError, ValueError):
        return None
    if len(bed) != 3 or not all(_SIDE_MM[0] <= side <= _SIDE_MM[1] for side in bed):
        return None
    return bed  # type: ignore[return-value]


def _row_of(model: Any) -> str | None:
    from kiln.printers.bed_fit import catalogue_printer_id

    return catalogue_printer_id(str(model or ""), typos=False) if model else None


def _from(entry: Any, row: str) -> tuple[tuple[float, float, float], str, str] | None:
    """The size *entry* (a saved printer, or a caller's printer fact) holds for *row*."""
    if not isinstance(entry, dict) or _row_of(entry.get("printer_model") or entry.get("model")) != row:
        return None
    bed = _bed(entry.get("kit_bed_mm"))
    if bed is None:
        return None
    from kiln.printers.bed_fit import kit_bed_named
    from kiln.safety_profiles import BED_FROM_OWNER, BED_FROM_PRINTER, BED_SOURCE_KINDS

    kind = str(entry.get("kit_bed_source") or "")
    kind = kind if kind in BED_SOURCE_KINDS else BED_FROM_OWNER
    if kind != BED_FROM_PRINTER:
        bed = kit_bed_named(row, bed)
        if bed is None:
            return None
    return bed, kind, str(entry.get("kit_bed_where") or "")


def _one(found: list[tuple[tuple[float, float, float], str, str] | None]) -> tuple[tuple[float, float, float], str, str] | None:
    """The size every printer of the model agrees on, or ``None`` when one of
    them has none, or two differ: another printer's size never stands in."""
    if not found or any(size is None for size in found):
        return None
    return found[0] if len({size[0] for size in found if size}) == 1 else None


def bed_of(asked: str | None, row: str) -> tuple[tuple[float, float, float], str, str] | None:
    """``(bed, kind, where)`` for the printer *asked* names (a saved printer's
    name, or the model *row*), or ``None`` when no size is known.  A printer
    named is its own size; a model, the size every such printer agrees on.
    On Kiln's servers only the caller's printers are read.  Never raises."""
    try:
        from kiln import callers_printers

        asked = _judged.get() or asked
        if callers_printers.known():
            named = callers_printers.printer(asked)
            if named is not None and _row_of(named.get("model")) == row:
                return _from(named, row)
            return _one([_from(p, row) for p in callers_printers.printers() if _row_of(p.get("model")) == row])
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            read = _account.get()
            held = read() if read is not None else {}
            return _one([_from({"model": model, "kit_bed_mm": size.get("bed_mm"), "kit_bed_source": size.get("source")},
                               row)
                         for model, sizes in held.items() if _row_of(model) == row
                         for size in sizes or [] if isinstance(size, dict)])
        from kiln.printer_model_resolver import _load_yaml_config

        saved = (_load_yaml_config() or {}).get("printers") or {}
        if not isinstance(saved, dict):
            return None
        if asked and isinstance(saved.get(asked), dict):
            return _from(saved[asked], row)
        return _one([_from(entry, row) for entry in saved.values()
                     if isinstance(entry, dict) and _row_of(entry.get("printer_model")) == row])
    except Exception:  # noqa: BLE001 -- a size that cannot be read is one Kiln does not know
        logger.debug("kit bed: size unreadable", exc_info=True)
        return None


def config_name_of(adapter: Any) -> str | None:
    """The name *adapter* is saved under in config.yaml, or ``None``."""
    try:
        import kiln.server as server

        saved = server._read_config_printers() or {}
        names = [name for name, held in server._get_registry().list_all().items() if held is adapter]
    except Exception:  # noqa: BLE001 -- an adapter Kiln cannot place keeps nothing
        return None
    return next((name for name in names if name in saved), None)


def remember(name: str, bed: Any, *, kind: str, where: str = "") -> None:
    """Keep *bed* on the saved printer *name*.  Raises :class:`ValueError`."""
    from kiln.cli.config import set_printer_kit_bed
    from kiln.printer_model_resolver import invalidate_cache

    set_printer_kit_bed(name, bed, source=kind, where=where)
    invalidate_cache()


def learn_from_printer(adapter: Any, row: str) -> tuple[tuple[float, float, float], str, str] | None:
    """Read the size off *adapter*'s own configuration and keep it on its
    saved entry.  The size kept, or ``None`` when it could not be read or
    the printer is not saved here.  Never raises."""
    name = config_name_of(adapter)
    if not name:
        return None
    try:
        limits = adapter.read_machine_limits()
        bed = _bed(((limits or {}).get("profile") or {}).get("build_volume"))
        if bed is None:
            return None
        from kiln.safety_profiles import BED_FROM_PRINTER

        where = str(((limits or {}).get("read") or {}).get("build_volume") or "")
        remember(name, bed, kind=BED_FROM_PRINTER, where=where)
        return bed, BED_FROM_PRINTER, where
    except Exception:  # noqa: BLE001 -- a size not read is a size still unknown
        logger.debug("kit bed: not read off the printer", exc_info=True)
        return None
