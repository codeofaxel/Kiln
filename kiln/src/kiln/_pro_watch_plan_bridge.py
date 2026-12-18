"""Public Kiln → Kiln's servers: when to look at a print that just started.

At a print start Kiln asks its servers when to look at this print.  It hands
them the file the printer will run and what only this install knows (the
printer's model, whether a camera answers, the length the file states), and
carries the plan that comes back to the start's answer, in the shape every
start already uses for its ``watch`` block.

Nothing here chooses a look or reads anything out of the file: the file goes
as the printer will run it, and the plan is shown as it came.

The print is never held up.  The ask is made after the printer has the job,
it waits a short time (:data:`ASK_BUDGET_S`), and a start is never answered
with an error because no plan arrived.  A miss (offline, signed out, no
answer, refused) keeps the plan Kiln builds on this computer
(:mod:`kiln.watch_plan`) and says once, in one sentence, that it is the
basic one and why; it never reads as a plan made for this part.  A person
who never signed in is told nothing about plans, and neither is anyone
whose servers have no such plan to give.  Nothing here raises.
"""

from __future__ import annotations

import logging
import math
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

from kiln.served_answer import (
    SESSION_EXPIRED_CODE,
    Miss,
    ask_briefly,
    classify_answer,
    fields,
    sentence,
)

logger = logging.getLogger(__name__)

#: The served ask (a wire between Kiln and its servers, not a tool an agent calls).
WIRE_TOOL = "key_moments_plan"
#: The answer and ``known`` layout this module speaks.
SCHEMA = 1
#: How long a start waits for the plan, the file's trip included, before it
#: answers with the plan built here.
ASK_BUDGET_S: float = 20.0
#: How long the ask itself waits once the file is there.
_ASK_TIMEOUT_S: float = 8.0
#: The most G-code text sent at a start.  Every line is passed through the
#: rules for text that leaves this computer first, which takes time a start
#: does not have for a longer file; past this the ask goes without the file
#: and says so.
MAX_TEXT_BYTES = 16 * 1024 * 1024

_GCODE_TYPES = (".gcode", ".gco", ".g")

#: What the served door answers for servers that do not have this plan.
NOT_SERVED_HERE = "NOT_SERVED_HERE"

#: Why no file rides along, in the servers' words for it.
TOO_LARGE, NOT_SENT, NO_FILE = "too_large", "not_sent", "no_file"


def watch_plan_for(
    adapter: Any, *, floor: dict[str, Any] | None, local_file: str | None, estimated_s: float | None = None,
) -> dict[str, Any] | None:
    """The ``watch`` block a start carries: the plan Kiln's servers answered
    with, or *floor* (the plan built on this computer) when none arrived,
    with one sentence saying so.  *floor* comes back untouched on Kiln's own
    servers, for a person who never signed in, and when anything here fails.
    """
    if not isinstance(floor, dict):
        return floor
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return floor  # Kiln's servers answer their own starts
        import kiln.server as _srv

        bearer, expired = _srv._served_bearer()
        if not bearer:
            if expired is None:
                return floor  # never signed in: told nothing about plans
            return _basic(floor, Miss("signed_out", SESSION_EXPIRED_CODE))
        answer, miss = ask_briefly(lambda _wait: _ask_within_budget(adapter, local_file, estimated_s))
        if miss is None:
            if isinstance(answer, dict) and answer.get("code") == NOT_SERVED_HERE:
                return floor  # servers that have no such plan: the one built here is the whole answer
            plan = _plan_in(answer)
            if plan is not None:
                return _carried(floor, plan, answer, estimated_s)
            miss = (classify_answer(answer) if isinstance(answer, dict) else None) or Miss(
                "unanswered", detail="no plan in the answer"
            )
        return _basic(floor, miss)
    except Exception:  # noqa: BLE001 -- the print already started; the plan built here stands
        logger.debug("watch plan not asked for", exc_info=True)
        return floor


# ---------------------------------------------------------------------------
# The ask
# ---------------------------------------------------------------------------


def _ask_within_budget(adapter: Any, local_file: str | None, estimated_s: float | None) -> Any:
    """Send the file and ask, giving up at :data:`ASK_BUDGET_S`.  A start
    that gives up is answered with ``SERVER_UNREACHABLE``; the work it left
    behind finishes on its own thread and is thrown away."""
    box: dict[str, Any] = {}

    def _work() -> None:
        try:
            box["answer"] = _ask(adapter, local_file, estimated_s)
        except Exception as exc:  # noqa: BLE001
            box["raised"] = exc  # raised again in the caller's thread, never shown

    worker = threading.Thread(target=_work, name="kiln-watch-plan-ask", daemon=True)
    worker.start()
    worker.join(ASK_BUDGET_S)
    if worker.is_alive():
        return {"status": "error", "code": "SERVER_UNREACHABLE", "error": "the plan did not arrive in time"}
    if "raised" in box:
        raise box["raised"]
    return box.get("answer")


def _ask(adapter: Any, local_file: str | None, estimated_s: float | None) -> Any:
    from kiln.server import _pro_api_call

    known = _known(adapter, estimated_s)
    token, name, why = _send_file(local_file)
    kwargs: dict[str, Any] = {}
    if token:
        kwargs["file_tokens"] = {"file_path": {"token": token, "name": name}}
    else:
        known["file"] = {"sent": False, "why": why}
    return _pro_api_call(
        WIRE_TOOL,
        _timeout=_ASK_TIMEOUT_S,
        # Kiln asks this of its own accord when a print starts.
        _asked_by_user=False,
        _feature="Kiln's watch plan",
        known=known,
        **kwargs,
    )


def _known(adapter: Any, estimated_s: float | None) -> dict[str, Any]:
    """What only this install knows, each fact only when it was really read.
    Nothing about the person: the model's catalog id, never a name, a serial
    number or an address."""
    known: dict[str, Any] = {"schema": SCHEMA}
    try:
        from kiln.community_autofire import resolve_adapter_model

        model = resolve_adapter_model(adapter)
        if isinstance(model, str) and model.strip():
            known["printer"] = {"model": model.strip()}
    except Exception:  # noqa: BLE001 -- a model nobody read is not sent
        logger.debug("printer model not read for the watch plan", exc_info=True)
    try:
        source = getattr(adapter, "snapshot_source", None)
        known["camera"] = {"present": bool(source() if callable(source) else source)}
    except Exception:  # noqa: BLE001
        logger.debug("camera not read for the watch plan", exc_info=True)
    if isinstance(estimated_s, (int, float)) and estimated_s > 0:
        known["length"] = {"estimated_s": float(estimated_s)}
    return known


def _send_file(local_file: str | None) -> tuple[str | None, str, str]:
    """``(token, name, "")`` once the file is with Kiln's servers, else
    ``(None, "", why)``.  The G-code goes as the printer will run it, every
    line of it through the rules for text that leaves this computer, under
    its plain base name."""
    if not local_file or not os.path.isfile(local_file):
        return None, "", NO_FILE
    folder: str | None = None
    try:
        text, why = _gcode_text(local_file)
        if text is None:
            return None, "", why
        from kiln.outbound_guard import redact_text
        from kiln.output_paths import kiln_temp_dir
        from kiln.served_makes import _upload_file

        name = _plain_name(local_file)
        folder = tempfile.mkdtemp(prefix="kiln-watch-plan-", dir=kiln_temp_dir())
        copy = Path(folder) / name
        copy.write_text(redact_text(text), encoding="utf-8")
        token, _said = _upload_file(copy)
        return (token, name, "") if token else (None, "", NOT_SENT)
    except Exception:  # noqa: BLE001 -- a file that did not go is said as not sent
        logger.debug("print file not sent for the watch plan", exc_info=True)
        return None, "", NOT_SENT
    finally:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


def _plain_name(local_file: str) -> str:
    stem = os.path.basename(local_file)
    for tail in (".gcode.3mf", ".3mf", *_GCODE_TYPES):
        if stem.lower().endswith(tail):
            stem = stem[: -len(tail)]
            break
    return f"{stem or 'print'}.gcode"


def _gcode_text(local_file: str) -> tuple[str | None, str]:
    """``(text, "")``: the G-code *local_file* prints, whole, or ``(None,
    why)``.  A sliced 3MF gives the G-code of its one plate."""
    lower = local_file.lower()
    if lower.endswith(_GCODE_TYPES):
        if os.path.getsize(local_file) > MAX_TEXT_BYTES:
            return None, TOO_LARGE
        with open(local_file, encoding="utf-8", errors="replace") as fh:
            return fh.read(), ""
    if lower.endswith(".3mf"):
        from kiln.gcode_metadata import plate_gcode_member, read_member_text
        from kiln.untrusted_zip import UntrustedZipFile

        with UntrustedZipFile(local_file) as zf:
            member = plate_gcode_member(zf, None)
            if member is None:
                return None, NO_FILE
            if zf.getinfo(member).file_size > MAX_TEXT_BYTES:
                return None, TOO_LARGE
            try:
                return read_member_text(zf, member, MAX_TEXT_BYTES), ""
            except ValueError:
                return None, TOO_LARGE
    return None, NO_FILE


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------


def _plan_in(answer: Any) -> dict[str, Any] | None:
    """The plan in a served answer, or ``None`` when it holds none this
    module can carry."""
    if not isinstance(answer, dict) or answer.get("success") is not True or answer.get("schema") != SCHEMA:
        return None
    plan = answer.get("plan")
    if not isinstance(plan, dict) or not isinstance(plan.get("looks"), list) or not plan["looks"]:
        return None
    if not isinstance(plan.get("say_once"), str) or not plan["say_once"].strip():
        return None
    return plan


def _text(value: Any, limit: int = 400) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, str) else ""


def _texts(value: Any) -> list[str]:
    return [t for t in (_text(v) for v in value) if t] if isinstance(value, list) else []


def _number(value: Any) -> float | int | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def _checkpoint(look: Any) -> dict[str, Any] | None:
    """One look as a checkpoint of the start's ``watch`` block.  Only these
    fields are read, so nothing else an answer carried reaches the session."""
    if not isinstance(look, dict) or not _text(look.get("why")):
        return None
    when = look.get("when") if isinstance(look.get("when"), dict) else {}
    seen = look.get("camera_can_see") if isinstance(look.get("camera_can_see"), dict) else {}
    point: dict[str, Any] = {
        "id": _text(look.get("id"), 64),
        "at_s": _number(when.get("seconds")),
        "relative_to": _text(when.get("relative_to"), 40) or "start",
        "look": _text(look["why"]),
        "camera": seen.get("answer") is True,
    }
    if isinstance(when.get("layer"), int) and not isinstance(when.get("layer"), bool) and when["layer"] > 0:
        point["layer"] = when["layer"]
    if when.get("approximate") is True:
        point["approximate"] = True
    if _number(when.get("height_mm")) is not None:
        point["height_mm"] = when["height_mm"]
    if _text(look.get("about"), 40):
        point["about"] = _text(look["about"], 40)
    for key in ("also", "check", "bad"):
        said = _texts(look.get(key))
        if said:
            point[key] = said
    if _text(seen.get("why")):
        point["camera_note"] = _text(seen["why"])
    return point


def _said_block(value: Any, also: tuple[str, ...] = ()) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not _text(value.get("says")):
        return None
    out: dict[str, Any] = {"says": _text(value["says"])}
    for key in also:
        if isinstance(value.get(key), (str, int, float, bool)):
            out[key] = value[key]
    return out


def _carried(floor: dict[str, Any], plan: dict[str, Any], answer: dict[str, Any], estimated_s: float | None) -> dict[str, Any]:
    """The start's ``watch`` block for a plan from Kiln's servers: this
    door's own facts (how it waits, what a wait costs, the stop words) with
    the plan's looks and words as they came."""
    checkpoints = [c for c in (_checkpoint(look) for look in plan["looks"]) if c is not None]
    if not checkpoints:
        return _basic(floor, Miss("unanswered", detail="no look in the plan"))
    until = _number(plan.get("watch_until_s"))
    wait_with, wait_s = floor.get("wait_with"), int(floor.get("wait_s") or 1)
    background = bool(floor.get("background"))
    cost = dict(floor.get("cost") or {})
    cost["wakeups"] = len(checkpoints) if background else (int(math.ceil(until / wait_s)) if until else None)
    watch: dict[str, Any] = {
        "default": floor.get("default", "on"),
        "mode": "to_the_end",
        "wait_with": wait_with,
        "wait_s": wait_s,
        "background": background,
        "watch_until_s": until,
        "estimated_s": int(estimated_s) if isinstance(estimated_s, (int, float)) and estimated_s > 0 else None,
        "checkpoints": checkpoints,
        "cost": cost,
        "say_once": _text(plan["say_once"], 1200),
        "how": _how(wait_with, wait_s, background, floor.get("stop_phrase")),
        "stop_phrase": floor.get("stop_phrase"),
        "key_moments": {"schema": SCHEMA},
    }
    between = plan.get("between")
    if isinstance(between, dict):
        kept = {k: between[k] for k in ("every_s", "then_every_s", "until_s") if _number(between.get(k)) is not None}
        if isinstance(between.get("listed"), bool):
            kept["listed"] = between["listed"]
        if _text(between.get("says")):
            kept["says"] = _text(between["says"])
        if kept:
            watch["between"] = kept
    finish = _said_block(plan.get("finish"), also=("look",))
    if finish:
        watch["finish"] = finish
    cooled = _said_block(plan.get("cooled"), also=("bed_below_c",))
    if cooled:
        watch["cooled"] = cooled
    notes = _texts(plan.get("notes"))
    if notes:
        watch["notes"] = notes
    gated = answer.get("this_part_gated")
    if isinstance(gated, dict) and _text(gated.get("says")):
        link = _text(gated.get("upgrade_url"), 200)
        watch["upgrade_hint"] = f"{_text(gated['says'])} {link}".strip() if _own_link(link) else _text(gated["says"])
    return watch


def _own_link(link: str) -> bool:
    return link.startswith(("https://kiln3d.com/", "https://www.kiln3d.com/", "https://app.kiln3d.com/"))


def _how(wait_with: Any, wait_s: int, background: bool, stop_phrase: Any) -> str:
    waiting = (
        f"call {wait_with} with a timeout of the seconds until the next checkpoint and carry on: your app runs it "
        "in the background and tells you when it returns, early when something changes."
        if background
        else f"keep calling {wait_with} with a wait of at most {wait_s} seconds; it returns early when something "
        "changes. Between checkpoints say nothing and wait again."
    )
    return (
        f"Say say_once once, then upgrade_hint once when there is one, and show the live monitor once, now "
        f"(monitor_print). Then {waiting} Watch to the end. Hold to notes throughout. Look at "
        "each checkpoint: at its at_s, or, when it is approximate or names no time, when the printer's reading "
        "reaches its layer; after a stop go by the layer. Check what the checkpoint lists, and when camera is "
        "false say what camera_note says instead of judging the picture. After the listed checkpoints follow "
        "`between`. Speak only at a checkpoint, on a change or fault, and at the end; when the wait says the "
        f"print has ended, tell the person how it ended. \"{stop_phrase}\" ends the watch."
    )


def _basic(floor: dict[str, Any], miss: Miss) -> dict[str, Any]:
    """*floor* with one sentence saying it is the basic plan and why."""
    said = sentence(
        miss,
        feature="servers",
        on_the_line="The moments to look at this print come from Kiln's servers",
        cannot="say when to look at this print",
        wont="is using its basic watch plan, the same for every print, and has not read this part for it",
        safe_remedy="look in on the print yourself at the moments that matter to you",
        then="Kiln asks again at the next print",
    )
    out = dict(floor)
    out["notes"] = [*(floor.get("notes") or []), said]
    out["say_once"] = f"{floor.get('say_once') or ''} {said}".strip()
    out["basic_plan"] = {"said": said, **fields(miss)}
    return out
