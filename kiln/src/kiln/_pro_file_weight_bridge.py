"""Public-Kiln -> kiln-pro bridge for one question: what does a G-code file
from another slicer weigh?

The weight of a file Kiln did not slice comes from Kiln's servers
(https://kiln3d.com), free with a Kiln account.  This sends the filament
length each extruder pushes, the filament diameter, and the material, all
read from the file or the printer, and hands back the grams.

A call with no weight -- the material not known, offline, signed out, the
servers silent or saying no -- leaves the file without one and says why in
one line.  Nothing is refused for it, and nothing is kept on this computer.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass

from kiln.cli_command import kiln_command

logger = logging.getLogger(__name__)

#: The hosted door.
WIRE_TOOL = "weigh_print_file"
#: How long an upload waits for the weight, in seconds.  The person is
#: waiting on the upload and the weight only fills a line on the printer's
#: screen, so a slow answer costs the weight, never the upload.
TIMEOUT_S = 3.0
#: After Kiln's servers did not answer, how long uploads go without asking.
SERVICE_BACKOFF_S = 300.0

_service_down_until = 0.0

#: Said when the material is not known: no weight is guessed.
MATERIAL_UNKNOWN = "Kiln left the filament weight out because it doesn't know which filament this file is for"

#: Said to an install that has never signed in.
FREE_ACCOUNT_ADDS = (
    "Kiln left the filament weight out: a free Kiln account adds an accurate weight to files "
    f"from other slicers (sign in with the `kiln_signin` tool, or `{kiln_command('signin')}` in a terminal)"
)

#: The densities a maker's figure may have, g/cm3; anything else is no answer.
DENSITY_RANGE = (0.8, 2.5)

__all__ = ["FREE_ACCOUNT_ADDS", "MATERIAL_UNKNOWN", "WIRE_TOOL", "Weight", "maker_density", "weigh"]


@dataclass(frozen=True)
class Weight:
    """The grams each extruder's filament weighs, or ``None`` and the one
    line that says why there is no weight.  ``figure`` is what the grams were
    worked out from (:func:`kiln.material_used.figure_of_served`), ``None``
    with no grams."""

    grams: tuple[float, ...] | None
    said: str = ""
    figure: str | None = None


def weigh(
    lengths_mm: Sequence[float], *, diameter_mm: float | None, materials: Sequence[str], brand: str = "",
) -> Weight:
    """The weight of the filament in *lengths_mm* (one length per extruder).

    *materials* is one material word for every extruder, or one each; empty
    when the material is not known, and then nothing is asked.  *brand* is
    the words naming the filament's maker, when known.  Asked once, for at
    most :data:`TIMEOUT_S`; after an ask that got no answer, uploads go
    without asking for :data:`SERVICE_BACKOFF_S`.  Never raises.
    """
    global _service_down_until
    if not materials:
        return Weight(None, MATERIAL_UNKNOWN)
    from kiln import served_answer

    if time.monotonic() < _service_down_until:
        return _missed(served_answer.Miss("unanswered", "SERVER_UNREACHABLE", retry_after_s=_service_down_until - time.monotonic()))

    lengths = [round(float(length), 2) for length in lengths_mm]
    try:
        import kiln.server as _srv

        answer = _srv._pro_api_call(
            WIRE_TOOL,
            _timeout=TIMEOUT_S,
            _asked_by_user=False,
            lengths_mm=lengths,
            diameter_mm=diameter_mm,
            material=list(materials),
            brand=brand or None,
        )
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("%s request failed", WIRE_TOOL, exc_info=True)
        import kiln.server as _srv

        miss = served_answer.classify_transport_error(exc, host=getattr(_srv, "_HOSTED_KILN_API_URL", None))
        if miss.no_answer:
            _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        return _missed(miss)
    if isinstance(answer, dict) and answer.get("success") is True:
        grams = answer.get("grams")
        if (
            answer.get("known") is True
            and isinstance(grams, list)
            and len(grams) == len(lengths)
            and all(isinstance(g, (int, float)) and not isinstance(g, bool) and g >= 0 for g in grams)
        ):
            from kiln.material_used import figure_of_served

            return Weight(tuple(float(g) for g in grams), figure=figure_of_served(answer.get("basis")))
        if answer.get("known") is False:
            why = str(answer.get("why") or "").strip().rstrip(".")
            return Weight(None, f"Kiln left the filament weight out because {why}" if why else MATERIAL_UNKNOWN)
    miss = served_answer.classify_answer(answer) or served_answer.Miss("unanswered", detail="no weight in the answer")
    if miss.no_answer:
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
    return _missed(miss)


def maker_density(material: str, brand: str = "") -> float | None:
    """The density Kiln's servers hold for a known maker's *material*, to
    the step they round it to, for Kiln's own slice of it; ``None`` when no
    maker's figure is known or nothing answered, and the slice keeps the
    material's general figure.  Asked once, for at most :data:`TIMEOUT_S`,
    never while uploads go without asking.  Never raises."""
    global _service_down_until
    if not material or time.monotonic() < _service_down_until:
        return None
    try:
        import kiln.server as _srv

        answer = _srv._pro_api_call(
            WIRE_TOOL, _timeout=TIMEOUT_S, _asked_by_user=False,
            material=[material], brand=brand or None, purpose="slice",
        )
    except Exception:  # noqa: BLE001 -- a slice never waits on, or fails for, a figure
        logger.debug("%s slice figure not asked", WIRE_TOOL, exc_info=True)
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        return None
    density = answer.get("density_g_cm3") if isinstance(answer, dict) and answer.get("known") is True else None
    low, high = DENSITY_RANGE
    if isinstance(density, (int, float)) and not isinstance(density, bool) and low <= density <= high:
        return float(density)
    from kiln import served_answer

    miss = served_answer.classify_answer(answer) if isinstance(answer, dict) and answer.get("success") is not True else None
    if miss is not None and miss.no_answer:
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
    return None


def _missed(miss: object) -> Weight:
    from kiln import served_answer

    if served_answer.free_account_note(miss):  # type: ignore[arg-type]
        return Weight(None, FREE_ACCOUNT_ADDS)
    return Weight(None, "Kiln left the filament weight out. " + served_answer.clause(
        miss,  # type: ignore[arg-type]
        feature="the weight of files from other slicers",
        cannot="weigh this file",
        then="send it again",
    ))
