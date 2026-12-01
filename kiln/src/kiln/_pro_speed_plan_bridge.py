"""Public Kiln -> Kiln's servers: the speeds Kiln chooses for a part, by height.

A slice asked with ``speed_by_height="kiln"`` has Kiln choose the ranges.
The choosing is kiln-pro's (https://kiln3d.com/pricing).  This module
measures what the choice is made from, on this computer, asks for it, and
hands the answer to :func:`kiln.speed_by_height.sliced` as its planner:

* the part's outlines at a run of heights (:mod:`kiln.part_outlines`);
* what the slice made without any wish commands at each of those heights:
  a layer's time, and for each kind of line its fastest speed, its fullest
  flow and its share of the printing;
* the slice's own flow limit, cooling time, acceleration and infill.

With kiln-pro installed here (Kiln's servers) the answer is read in process
(:func:`_engine`, which imports kiln-pro by name); on a plain install it is
asked of Kiln's servers as :data:`WIRE_TOOL`, through the door every served
tool uses (:func:`kiln.server._pro_api_call`).  The answer is ranges in the
wish's own form, each with its sentence, and nothing else.

A miss (this computer offline, Kiln signed out, the servers silent or
saying no) refuses the slice in the four causes' words: speeds Kiln did not
choose are never sliced in as if it had.  The slicing half raises nothing
but :class:`kiln.speed_by_height.SpeedByHeightError`.

The same ask can be made of a print that is already running
(:func:`live_schedule`, reached through ``run_speed_schedule`` asked with
``"kiln"``).  The same things are measured, from the model and the sliced
file Kiln has on record for the running print, and the answer is a speed for
each stretch of height not printed yet, which this module lays onto the
file's own layers.  A print Kiln cannot measure that way is refused in plain
words (:class:`LivePlanRefused`): nothing is guessed and no schedule starts.
"""

from __future__ import annotations

import bisect
import logging
from collections.abc import Callable, Mapping
from typing import Any

from kiln import plain_words as _plain_words
from kiln.served_answer import Miss, classify_answer, classify_transport_error, local_fault, read_refusal

logger = logging.getLogger(__name__)

#: What a caller passes as ``speed_by_height`` to have Kiln choose.
ASK = "kiln"
#: The served tool that answers the plan for one printer, and the one that
#: answers it for a printer that is one of several the part is sliced for.
WIRE_TOOL = "speed_plan"
FLEET_WIRE_TOOL = "fleet_speed_plan"
#: Where the same answer is read when kiln-pro IS installed here.
LOCAL_MODULE = "kiln_pro.speed_plan.engine"
#: What the sign-in sentence calls the answer asked for.
SIGN_IN_NAME = "the speeds Kiln chooses by height"
#: The door's code for a plan that did not arrive.
NO_PLAN = "SPEED_BY_HEIGHT_NO_PLAN"
#: The live door's codes: a running print Kiln cannot plan for, and a plan
#: that did not arrive.
LIVE_NOT_PLANNABLE = "LIVE_SPEED_PLAN_NOT_POSSIBLE"
LIVE_NO_PLAN = "LIVE_SPEED_PLAN_NO_PLAN"
#: What every plan can do instead, said beside every live refusal.
LIVE_OWN_ROUTE = (
    "Your own speeds still work: give `run_speed_schedule` a list of steps, or set one speed with "
    "`set_speed_profile`."
)
#: Said beside every live plan.
LIVE_COARSER = (
    "A live change moves every line of a layer by the same share, so this is coarser than slicing the "
    'speeds in (`speed_by_height="kiln"` on the next slice).'
)

_NOT_HERE = object()


def read_ask(wish: Any) -> dict[str, Any] | None:
    """*wish* as an ask for Kiln's own speeds (``"kiln"``, or ``{"by":
    "kiln", ...}`` carrying the printer, the material, whether the part
    carries load, and under ``fleet`` every printer the part is being sliced
    for when there are several), or ``None`` when it is the person's own
    ranges."""
    if isinstance(wish, str) and wish.strip().lower() == ASK:
        return {}
    if isinstance(wish, Mapping) and str(wish.get("by", "")).strip().lower() == ASK:
        return {
            key: wish[key] for key in ("printer", "material", "carries_load", "fleet") if wish.get(key) is not None
        }
    return None


def with_context(wish: Any, *, printer: Any = None, material: Any = None, fleet: Any = None) -> Any:
    """*wish* unchanged, unless it asks for Kiln's own speeds: then the ask
    carrying the printer and material a door knows, where it names none,
    and under ``fleet`` every printer the part is being sliced for: the
    ask's own printers first, then any of *fleet* it does not name."""
    ask = read_ask(wish)
    if ask is None:
        return wish
    for key, value in (("printer", printer), ("material", material)):
        if value and not ask.get(key):
            ask[key] = str(value)
    if fleet:
        named = [str(p) for p in (ask.get("fleet") or []) if p]
        named += [str(p) for p in fleet if p and str(p) not in named]
        ask["fleet"] = list(dict.fromkeys(named))
    return {"by": ASK, **ask}


def _first(value: Any) -> float | None:
    from kiln.speed_by_height import _first_positive

    return _first_positive(None if value is None else str(value))


def sliced_facts(part: Mapping[str, Any], plain: Any) -> dict[str, Any]:
    """What the slice read as *plain* commands at each level of *part*."""
    from kiln.speed_by_height import _JUDGED_MOVE_MM

    heights = [level["z_mm"] for level in part["levels"]]
    edges = [(low + high) / 2.0 for low, high in zip(heights, heights[1:], strict=False)]
    gathered: list[list[Any]] = [[] for _ in heights]
    for layer in plain.layers:
        if layer.moves:
            gathered[bisect.bisect_right(edges, layer.middle)].append(layer)
    levels: list[dict[str, Any] | None] = []
    for layers in gathered:
        moves = [move for layer in layers for move in layer.moves]
        length = sum(move[1] for move in moves)
        kinds: dict[str, dict[str, float]] = {}
        for speed, run, flow, kind in moves:
            row = kinds.setdefault(kind.strip().lower(), {"fastest_mm_s": 0.0, "flow_mm3_s": 0.0, "share": 0.0})
            row["share"] += run / length
            if run >= _JUDGED_MOVE_MM:
                row["fastest_mm_s"] = max(row["fastest_mm_s"], speed)
                row["flow_mm3_s"] = max(row["flow_mm3_s"], flow or 0.0)
        kinds = {name: row for name, row in kinds.items() if row["fastest_mm_s"] > 0}
        if not kinds:
            levels.append(None)
            continue
        levels.append({
            "layer_s": round(sum(layer.seconds for layer in layers) / len(layers), 2),
            "kinds": {
                name: {key: round(value, 3 if key == "share" else 2) for key, value in row.items()}
                for name, row in kinds.items()
            },
        })
    settings = plain.settings
    hardest = [layer.hardest_acceleration for layer in plain.layers if layer.hardest_acceleration]
    infill = _first(str(settings.get("fill_density") or settings.get("sparse_infill_density") or "").rstrip("%"))
    return {
        "layer_mm": _first(settings.get("layer_height")),
        "flow_limit_mm3_s": plain.flow_limit(),
        "cooling_s": plain.cooling_seconds(),
        "acceleration_mm_s2": max(hardest) if hardest else _first(settings.get("default_acceleration")),
        "infill_share": None if infill is None else min(infill / 100.0, 1.0),
        "nozzle_mm": _first(settings.get("nozzle_diameter")),
        "levels": levels,
    }


def planner(
    part_path: str,
    *,
    slicer_id: str,
    ask: Mapping[str, Any],
) -> Callable[[Any], Mapping[str, Any]]:
    """The planner :func:`kiln.speed_by_height.sliced` calls with the plain
    slice's reading: Kiln's ranges for the part at *part_path*, or the
    refusal that says why there are none."""
    from kiln.speed_by_height import SpeedByHeightError

    def _plan(plain: Any) -> Mapping[str, Any]:
        from kiln.part_outlines import PartOutlinesError, outlines_by_height
        from kiln.step_import import resolve_mesh_input

        try:
            # A CAD file is measured as the mesh every mesh tool makes of it.
            mesh_path, _conversion, refused = resolve_mesh_input(part_path)
            if refused:
                raise PartOutlinesError(str(refused.get("error") or refused.get("message") or "no converter"))
            part = outlines_by_height(mesh_path)
        except PartOutlinesError as exc:
            raise SpeedByHeightError(
                f"Kiln could not read this part's shape, so it chose no speeds and nothing was sliced: {_plain_words.said(exc)}",
                code=NO_PLAN,
            ) from exc
        facts = sliced_facts(part, plain)
        nozzle = facts.pop("nozzle_mm", None)
        printer: dict[str, Any] = {
            "printer": str(ask.get("printer") or ""), "material": str(ask.get("material") or ""),
            "slicer": slicer_id, "sliced": facts,
        }
        if nozzle:
            printer["nozzle_mm"] = nozzle
        fields: dict[str, Any] = {"part": part, "printers": [printer]}
        if ask.get("carries_load") is not None:
            fields["carries_load"] = "yes" if ask["carries_load"] in (True, "yes") else "no"
        fleet = ask.get("fleet")
        several = isinstance(fleet, (list, tuple)) and len(set(map(str, fleet))) > 1
        answer, miss = _ask(fields, several=several)
        if miss is not None:
            raise SpeedByHeightError(_refusal(miss), code=NO_PLAN)
        plan = answer["plans"][0]
        return {"ranges": plan.get("ranges") or [], "said": plan.get("said") or [], "ask": answer.get("ask")}

    return _plan


def _refusal(miss: Miss) -> str:
    from kiln import served_answer

    return served_answer.sentence(
        miss, feature="servers",
        on_the_line="Kiln chooses these speeds from the part's shape on its servers",
        cannot="choose them", wont="sliced nothing",
        safe_remedy="Slice without speed_by_height, or give your own ranges",
        # No note that a free account is enough: this answer is part of a paid plan.
        then="slice again",
    )


def _ask(fields: dict[str, Any], *, several: bool = False) -> tuple[dict[str, Any] | None, Miss | None]:
    local = _local(fields, several)
    if isinstance(local, Miss):
        return None, local
    if local is not _NOT_HERE:
        return _read(local)
    return _served(fields, several)


def _read(answer: Any) -> tuple[dict[str, Any] | None, Miss | None]:
    if isinstance(answer, dict) and answer.get("success") is True and answer.get("status") == "ok":
        plans = answer.get("plans")
        if isinstance(plans, list) and plans and isinstance(plans[0], dict):
            return answer, None
        return None, Miss("unanswered", detail="an answer with no plan in it")
    refused = read_refusal(answer)
    if isinstance(answer, dict) and answer.get("success") is False and refused.given:
        return None, classify_answer(answer) or Miss("refused", str(answer.get("code") or ""), refused.words())
    return None, classify_answer(answer) or Miss("unanswered", detail="an answer that did not say it succeeded")


def _engine() -> Any:
    """kiln-pro's own answer on this computer, or ``None`` when kiln-pro is
    not installed here."""
    try:
        from kiln_pro.speed_plan.engine import answer_for_caller
    except ImportError:
        return None
    return answer_for_caller


def _local(fields: dict[str, Any], several: bool = False) -> Any:
    answer = _engine()
    if answer is None:
        return _NOT_HERE
    try:
        return answer(**fields, several=several)
    except Exception as exc:  # noqa: BLE001 -- a local fault is a miss to word, never a traceback
        return local_fault(exc, where="Kiln's speeds by height")


def _served(fields: dict[str, Any], several: bool = False) -> tuple[dict[str, Any] | None, Miss | None]:
    try:
        from kiln.server import _pro_api_call
    except Exception as exc:  # noqa: BLE001 -- no served door on this install is a miss
        return None, local_fault(exc, where="the served door on this computer")
    try:
        # The person's own ask: this runs only when a slice is asked for
        # with Kiln's speeds, which is what this fetches.
        answer = _pro_api_call(
            FLEET_WIRE_TOOL if several else WIRE_TOOL, _asked_by_user=True, _feature=SIGN_IN_NAME, **fields,
        )
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("speed plan not served", exc_info=True)
        return None, classify_transport_error(exc)
    return _read(answer)


# ---------------------------------------------------------------------------
# A print that is already running
# ---------------------------------------------------------------------------


class LivePlanRefused(Exception):
    """Kiln chose no live speeds for the running print; the message says why
    in plain words and what still works."""

    def __init__(self, message: str, *, code: str = LIVE_NOT_PLANNABLE) -> None:
        super().__init__(message)
        self.code = code


#: Why a running print cannot be planned for, each said with what was not done.
_LIVE_WHY = {
    "idle": "Nothing is printing on this printer, so there is no print to choose speeds for.",
    "not_sliced_here": (
        "Kiln can choose live speeds only for a print it sliced itself on this computer, because it reads the "
        "part's shape from the model it sliced. It has no such record for the print running now, so it chose "
        "no speeds and left the printer as it is."
    ),
    "edited": (
        "This print carried on from a file changed after it started, so the model Kiln sliced is no longer "
        "what is printing. Kiln chose no speeds and left the printer as it is."
    ),
    "no_layer": (
        "This printer does not report which layer it is on, so Kiln cannot tell which heights are still to "
        "print. It chose no speeds and left the printer as it is."
    ),
    "layers_unread": (
        "Kiln could not match this print's layers to their heights in its file, so it chose no speeds and "
        "left the printer as it is."
    ),
    "not_this_model": (
        "The file printing is {printed:g} mm tall and the model Kiln has for it is {model:g} mm, so the "
        "model's shape cannot be read against the print. Kiln chose no speeds and left the printer as it is."
    ),
    "no_material": (
        "The print's file does not say which material it was sliced for, so Kiln chose no speeds and left "
        "the printer as it is."
    ),
    "shape_unread": (
        "Kiln could not read this part's shape, so it chose no speeds and left the printer as it is: {why}."
    ),
    "at_the_end": "This print is on its last layer, so there is no height left to choose speeds for.",
}
#: Reasons on a print's record that mean the file running is not the one sliced.
_NOT_THE_SLICED_FILE = frozenset({"edited", "resumed", "start_file_edited"})
_SLICER_NAMES = (("bambu", "bambu_studio"), ("orca", "orcaslicer"), ("prusa", "prusaslicer"))


def _live_refused(key: str, **fields: Any) -> LivePlanRefused:
    return LivePlanRefused(f"{_LIVE_WHY[key].format(**fields)} {LIVE_OWN_ROUTE}")


def _carried_on(adapter: Any) -> bool:
    """Whether the running print's record says it carried on from a file
    other than the one it was sliced as."""
    kinds: set[str] = set()
    try:
        from kiln import ran_as_sliced

        kinds |= {kind for kind, _seen_by in ran_as_sliced._noted(adapter)}
        from kiln.learned_print_time import _machine
        from kiln.persistence import get_db
        from kiln.printers.base import outcome_printer_name

        printer = outcome_printer_name(adapter)
        row = get_db().running_print_estimate(*_machine(printer)) if printer else None
        kinds |= {reason["kind"] for reason in ran_as_sliced.reasons_of(row) or []}
    except Exception:  # noqa: BLE001 -- a record that cannot be read names no reason
        logger.debug("the running print's record was not read", exc_info=True)
    return bool(kinds & _NOT_THE_SLICED_FILE)


def _printed_files(names: list[str]) -> tuple[str, str] | None:
    """``(gcode, model)`` Kiln has on record for the print going by one of
    *names*: the G-code it sliced and the model that was sliced."""
    from kiln.monitor_twin import printed_files_for

    for name in names:
        files = printed_files_for(name)
        if not files:
            continue
        model = next((m for m in files.get("models") or [] if not str(m).lower().endswith(".gcode.3mf")), None)
        if files.get("gcode") and model:
            return str(files["gcode"]), str(model)
    return None


def _file_says(gcode: str, plain: Any) -> tuple[str, str | None]:
    """The slicer that wrote *gcode* and the material it was sliced for, as
    the file says them."""
    from kiln.gcode import slicer_filament_types, slicer_made_by
    from kiln.speed_by_height import BAMBU, PRUSA, SPEED_KEYS

    with open(gcode, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    made_by = slicer_made_by(text)
    name = (made_by.name if made_by else "").lower()
    slicer = next((known for word, known in _SLICER_NAMES if word in name), None)
    if slicer is None:
        # An unsigned file is named by the way it spells its speeds, as a
        # slice of it would be.
        only_bambu = set(SPEED_KEYS[BAMBU]) - set(SPEED_KEYS[PRUSA])
        slicer = "orcaslicer" if any(key in plain.settings for key in only_bambu) else "prusaslicer"
    material = next((slot for slot in slicer_filament_types(text) if slot), None)
    return slicer, material


def layer_steps(tops: list[float], after_layer: int, steps: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """*steps* (a speed for a stretch of height) as the layers of a file
    whose layers end at *tops*, for the layers after *after_layer* only.
    A layer belongs to the stretch its middle is in.  Layers between two
    stretches, and after the last, go back to the sliced speed; layers
    before the first are left as they are."""
    out: list[dict[str, Any]] = []
    for number in range(after_layer + 1, len(tops) + 1):
        low = tops[number - 2] if number >= 2 else 0.0
        middle = (low + tops[number - 1]) / 2.0
        found = next(
            (
                step for step in steps
                if float(step["from_mm"]) <= middle and (step.get("to_mm") is None or middle < float(step["to_mm"]))
            ),
            None,
        )
        if found is None and not out:
            continue
        percent = int(found["speed_percent"]) if found is not None else 100
        if not 10 <= percent <= 100:
            raise ValueError("a live step outside what a gentle stretch may ask")
        why = str(found.get("why") or "") if found is not None else ""
        last = out[-1] if out else None
        if last is not None and last["speed_percent"] == percent and last.get("why", "") == why:
            last["to_layer"] = number
            continue
        one: dict[str, Any] = {"from_layer": number, "to_layer": number, "speed_percent": percent}
        if why:
            one["why"] = why
        out.append(one)
    return out


def live_schedule(adapter: Any) -> dict[str, Any]:
    """Kiln's speeds for the heights the print running on *adapter* has not
    printed yet, as a schedule ``run_speed_schedule`` runs.

    ``{"schedule": [...], "steps": [...], "said": [...]}``: *schedule* is
    ``from_layer`` / ``to_layer`` / ``speed_percent`` segments (empty when
    no height left wants a different speed), *steps* the same segments with
    their heights and the sentence that says each, *said* the lines that
    hold for the whole print.  No step is above the sliced speed.  Raises
    :class:`LivePlanRefused` for a print it cannot plan for and for a plan
    that did not arrive.
    """
    from kiln.live_speed_floor import flow_of_file, running_print_names
    from kiln.part_outlines import PartOutlinesError, outlines_by_height
    from kiln.printers.base import upload_scan_target
    from kiln.speed_by_height import read_gcode
    from kiln.speed_schedule_runner import takes_presets
    from kiln.step_import import resolve_mesh_input

    names, _record, job, why_not = running_print_names(adapter)
    if why_not:
        raise _live_refused("idle")
    files = _printed_files(names)
    if files is None:
        raise _live_refused("not_sliced_here")
    if _carried_on(adapter):
        raise _live_refused("edited")
    layer = getattr(job, "current_layer", None)
    if isinstance(layer, bool) or not isinstance(layer, int) or layer < 0:
        raise _live_refused("no_layer")
    gcode, model = files
    plain = read_gcode(gcode)
    flow = flow_of_file(gcode)
    tops = [one.z for one in plain.layers]
    # The printer counts the file's layer marks; the heights are read apart
    # from them.  A file where the two do not agree is not planned for.
    if not tops or flow is None or len(flow.layers) != len(tops):
        raise _live_refused("layers_unread")
    after = max(1, layer)
    if after >= len(tops):
        raise _live_refused("at_the_end")
    try:
        mesh_path, _conversion, refused = resolve_mesh_input(model)
        if refused:
            raise PartOutlinesError(str(refused.get("error") or refused.get("message") or "no converter"))
        part = outlines_by_height(mesh_path)
    except PartOutlinesError as exc:
        raise _live_refused("shape_unread", why=_plain_words.said(exc)) from exc
    of_the_part = [one for one in plain.layers if one.moves]
    printed = of_the_part[-1].z if of_the_part else tops[-1]
    tall = float(part.get("height_mm") or 0.0)
    usual = max((one.height for one in of_the_part), default=0.0)
    if abs(tall - printed) > max(2.0 * usual, 0.02 * printed):
        raise _live_refused("not_this_model", printed=round(printed, 1), model=round(tall, 1))
    slicer, material = _file_says(gcode, plain)
    if not material:
        raise _live_refused("no_material")
    facts = sliced_facts(part, plain)
    nozzle = facts.pop("nozzle_mm", None)
    printer: dict[str, Any] = {
        "printer": str(upload_scan_target(adapter) or ""), "material": material, "slicer": slicer, "sliced": facts,
    }
    if nozzle:
        printer["nozzle_mm"] = nozzle
    fields: dict[str, Any] = {
        "part": part, "printers": [printer],
        "live": {"from_mm": round(tops[after - 1], 3), "presets_only": bool(takes_presets(adapter))},
    }
    answer, miss = _ask(fields)
    if miss is not None:
        raise LivePlanRefused(_live_refusal(miss), code=LIVE_NO_PLAN)
    live = answer["plans"][0].get("live")
    steps = live.get("steps") if isinstance(live, dict) else None
    unread = LivePlanRefused(
        _live_refusal(Miss("unanswered", detail="an answer with no live plan Kiln could read in it")),
        code=LIVE_NO_PLAN,
    )
    if not isinstance(steps, list):
        raise unread
    try:
        laid = layer_steps(tops, after, steps)
    except (KeyError, TypeError, ValueError, AttributeError):
        logger.debug("a live speed plan that could not be read", exc_info=True)
        raise unread from None
    for one in laid:
        one["from_mm"] = round(tops[one["from_layer"] - 2], 2) if one["from_layer"] >= 2 else 0.0
        one["to_mm"] = round(tops[one["to_layer"] - 1], 2)
    changed = any(one["speed_percent"] != 100 for one in laid)
    return {
        "schedule": [
            {key: one[key] for key in ("from_layer", "to_layer", "speed_percent")} for one in laid
        ] if changed else [],
        "steps": laid if changed else [],
        "said": [str(line) for line in live.get("said") or [] if line],
    }


def _live_refusal(miss: Miss) -> str:
    from kiln import served_answer

    return served_answer.sentence(
        miss, feature="servers",
        on_the_line="Kiln chooses these speeds from the part's shape on its servers",
        cannot="choose them", wont="started no schedule and left the printer as it is",
        safe_remedy="Give `run_speed_schedule` your own steps",
        # No note that a free account is enough: this answer is part of a paid plan.
        then="ask again",
    )


__all__ = [
    "ASK", "FLEET_WIRE_TOOL", "LIVE_COARSER", "LIVE_NOT_PLANNABLE", "LIVE_NO_PLAN", "LOCAL_MODULE",
    "LivePlanRefused", "NO_PLAN", "WIRE_TOOL", "layer_steps", "live_schedule", "planner", "read_ask",
    "sliced_facts", "with_context",
]
