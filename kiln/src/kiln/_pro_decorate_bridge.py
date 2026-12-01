"""Public-Kiln -> kiln-pro bridge for what Kiln's servers add to a decoration.

``decorate_surface`` carves an image or a word into a face on this computer.
Kiln's servers (kiln-pro, https://kiln3d.com) add four things to the same
tool: a depth too shallow to show is raised, for everyone; a decoration on
the face that sits on the bed is put in a shallow recess (Kiln Pro); a QR
code is put on the part as one print file in two colours (raised on top:
Kiln Pro); and a mark is set flush into the face that sits on the bed, in
its own colour (``mode="inlay"``, on every plan, counted as a decoration).
When a call names no style, the servers pick one for the part
(:func:`style_for`), on every plan.

With kiln-pro installed here (Kiln's servers) those run in this process's
care.  On an install without it, a call that needs one of them is sent to
Kiln's servers whole, the same tool runs there, and the files it wrote come
back (:mod:`kiln.served_public`).  A recess is asked for only when the
signed-in plan includes it, so nobody waits on an answer their plan would
refuse.

Signed out, offline, the servers silent or saying no: a carve still runs on
this computer as it always has, and says once why the servers' part did not
come.  A QR code and an inlay have no version on this computer, so nothing
is written and the answer says which of the four it was
(:mod:`kiln.served_answer`).
"""

from __future__ import annotations

from typing import Any

#: The tool Kiln's servers run for an install without kiln-pro.
WIRE_TOOL = "decorate_surface"
#: Where the same work is done when kiln-pro IS installed here.
LOCAL_MODULE = "kiln_pro.decoration.one_door"
#: The code on an answer that says the servers were not reached for a QR.
NO_QR_CODE = "QR_NOT_MADE"
#: The code on an answer that says the servers were not reached for an inlay.
NO_INLAY_CODE = "INLAY_NOT_MADE"

__all__ = [
    "LOCAL_MODULE",
    "NO_INLAY_CODE",
    "NO_QR_CODE",
    "WIRE_TOOL",
    "before_carve",
    "finish_carve",
    "finish_inlay",
    "inlay_missed",
    "on_servers",
    "plan_includes_recess",
    "qr_missed",
    "qr_on_part",
    "sketch_face",
    "style_for",
    "this_printers_two_colour",
]


def before_carve(**facts: Any) -> dict[str, Any] | None:
    """The depth to carve at, a recess to end the carve in, and what to say;
    ``None`` on an install where that part is not here."""
    try:
        from kiln_pro.decoration.one_door import before_carve as prepare
    except ImportError:
        return None
    return prepare(**facts)


def finish_carve(carved_path: str, recess: dict[str, Any]) -> dict[str, Any]:
    """The carved part with its recess cut (``model_path``, ``done``), or
    ``error``.  Called only where :func:`before_carve` answered."""
    try:
        from kiln_pro.decoration.one_door import finish_carve as finish
    except ImportError:
        return {"error": "the recess is cut on Kiln's servers"}
    return finish(carved_path, recess)


def qr_on_part(**asked: Any) -> dict[str, Any] | None:
    """The QR code for a part, or ``None`` on an install where the QR maker
    is not here (the caller then asks the servers, :func:`on_servers`)."""
    try:
        from kiln_pro.decoration.one_door import qr_on_part as make
    except ImportError:
        return None
    return make(**asked)


def finish_inlay(**asked: Any) -> dict[str, Any] | None:
    """The carved part and the piece that fills its carve, as one print file
    in two colours, or ``None`` on an install where that part is not here
    (the caller asked the servers before carving, :func:`on_servers`)."""
    try:
        from kiln_pro.decoration.one_door import finish_inlay as finish
    except ImportError:
        return None
    return finish(**asked)


def style_for(**facts: Any) -> dict[str, Any] | None:
    """How a mark goes on when the call named no style: ``mode`` and what to
    say (``said``), or ``None`` on an install where that part is not here
    (the caller then asks the servers, :func:`on_servers`)."""
    try:
        from kiln_pro.decoration.one_door import style_for as choose
    except ImportError:
        return None
    return choose(**facts)


def this_printers_two_colour() -> str:
    """Whether the printer on this computer prints two colours in one print:
    ``"yes"``, ``"no"``, or ``"unknown"`` when there is no one printer to
    ask or it did not say.  Never raises."""
    try:
        from kiln import callers_printers
        from kiln import server as _server
        from kiln.multi_material import multi_material_status

        if callers_printers.known():
            return "unknown"
        name = _server._resolve_effective_printer_name(None)
        adapter = _server._get_registry().get(name) if name else None
        if adapter is None:
            return "unknown"
        status = multi_material_status(adapter)
        if getattr(status, "kind", "") == "unknown":
            return "unknown"
        return "yes" if status.detected else "no"
    except Exception:  # noqa: BLE001 -- a printer that did not say is not a no
        return "unknown"


def sketch_face(model_path: str, face: str) -> dict[str, Any] | None:
    """A sketch-built part's own wall name as the face that reaches it, or
    ``None`` when the name is not one or that reader is not here."""
    try:
        from kiln_pro.decoration.one_door import sketch_face as resolve
    except ImportError:
        return None
    return resolve(model_path, face)


def plan_includes_recess() -> bool:
    """Whether this install's signed-in plan includes the bottom recess."""
    try:
        from kiln.licensing import LicenseTier, get_tier

        return get_tier() >= LicenseTier.PRO
    except Exception:  # noqa: BLE001 -- an unread plan asks for nothing
        return False


def on_servers(arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, Any]:
    """Run this same call on Kiln's servers: ``(answer, None)`` with its
    files saved here, or ``(None, miss)`` saying why not."""
    from kiln import served_public

    return served_public.answer_or_missed(WIRE_TOOL, arguments)


def qr_missed(miss: Any, model_name: str, *, face: str = "top") -> dict[str, Any]:
    """The answer for a QR code the servers did not make, in words.

    A code raised on top is Kiln Pro; one set flush into the bottom is on
    every plan, so only the first names a plan."""
    if (face or "").strip().lower() == "bottom":
        return _missed(
            miss, model_name,
            on_the_line="Kiln sets a QR code flush into a part on its servers",
            cannot=f"set a QR code into {model_name}",
            code=NO_QR_CODE,
        )
    return _missed(
        miss, model_name,
        on_the_line="Kiln makes a QR code for a part on its servers, with Kiln Pro",
        cannot=f"make a QR code for {model_name}",
        code=NO_QR_CODE,
        plan="pro",
    )


def inlay_missed(miss: Any, model_name: str) -> dict[str, Any]:
    """The answer for a flush colour inlay the servers did not make, in words."""
    return _missed(
        miss, model_name,
        on_the_line="Kiln sets a mark flush into a part, in its own colour, on its servers",
        cannot=f"set the mark into {model_name}",
        code=NO_INLAY_CODE,
    )


def _missed(
    miss: Any, model_name: str, *, on_the_line: str, cannot: str, code: str, plan: str | None = None,
) -> dict[str, Any]:
    """A miss of the servers for something with no version on this computer:
    nothing written, and which of the four it was."""
    from kiln.served_answer import fields, sentence

    out: dict[str, Any] = {
        "status": "error",
        "success": False,
        "error": sentence(
            miss,
            feature="servers",
            on_the_line=on_the_line,
            cannot=cannot,
            wont=f"wrote nothing and left {model_name} as it was",
            safe_remedy="",
        ),
        "code": miss.code or code,
        "retryable": miss.no_answer,
        **fields(miss),
    }
    if miss.cause == "signed_out":
        from kiln.tiers_and_terms import paywall_fields, signin_hint_fields

        out.update(signin_hint_fields())
        if plan:
            out.update(paywall_fields(plan))
    return out
