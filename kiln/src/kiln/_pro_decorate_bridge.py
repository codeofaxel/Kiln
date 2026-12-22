"""Public-Kiln -> kiln-pro bridge for what Kiln's servers add to a decoration.

``decorate_surface`` carves an image or a word into a face on this computer.
Kiln's servers (kiln-pro, https://kiln3d.com) add four things to the same
tool: a depth too shallow to show is raised, for everyone; a decoration on
the face that sits on the bed is put in a shallow recess (Kiln Pro); a QR
code is put on the part as one print file in two colors (raised on top:
Kiln Pro); a mark is set flush into the face that sits on the bed, in
its own color (``mode="inlay"``, on every plan, counted as a decoration);
and words are carved in a font of the person's own, which their Kiln account
keeps (Kiln Pro).
A photo set flush is drawn there in plain colors (:func:`photo_to_set_flush`),
and so is a photo asked for in colors cut in or raised (:func:`photo_in_colors`).
A mark raised or cut in that has colors of its own gets its print file there
(:func:`finish_in_colors`).
A drawing (an SVG file) is read there too, on every plan: the call is
sent whole (:func:`drawing_on_servers`), and a miss carves the drawing as
this computer reads it.  So are words that would come out too small to
read on their face (:func:`words_sized_here`), and words for a nozzle other
than the 0.4 mm one this install's own letter size is set for
(:func:`readable_height`), on every plan.
When a call names no style, the servers pick one for the part
(:func:`style_for`), on every plan, and say which colors the mark prints in
for how the part will really be printed, from what the person's own printers
have loaded (:func:`printers_colors`).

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
#: The code on an answer that says the servers were not reached for words in
#: the person's own font.
NO_OWN_FONT_CODE = "OWN_FONT_NOT_CARVED"

__all__ = [
    "LOCAL_MODULE",
    "NO_INLAY_CODE",
    "NO_OWN_FONT_CODE",
    "NO_QR_CODE",
    "WIRE_TOOL",
    "before_carve",
    "distinct_colors",
    "drawing",
    "drawing_at_size",
    "drawing_on_servers",
    "finish_carve",
    "finish_in_colors",
    "finish_inlay",
    "inlay_missed",
    "on_servers",
    "own_font_loan",
    "own_font_missed",
    "photo_in_colors",
    "photo_to_set_flush",
    "placed",
    "plan_includes_recess",
    "printers_colors",
    "qr_missed",
    "qr_on_part",
    "readable_height",
    "sketch_face",
    "style_for",
    "this_printers_two_color",
    "words_sized_here",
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


def photo_to_set_flush(**facts: Any) -> dict[str, Any] | None:
    """The picture a photo is set flush as: ``content`` (a picture file in
    plain colors) and ``done`` (what to say), or ``error`` in words;
    ``None`` on an install where that part is not here."""
    try:
        from kiln_pro.decoration.one_door import photo_to_set_flush as draw
    except ImportError:
        return None
    return draw(**_taken_by(draw, facts))


def photo_in_colors(**facts: Any) -> dict[str, Any] | None:
    """What a photo whose call names a color is cut in or raised as:
    ``content`` (a picture file in plain colors) and ``done`` when the
    words ask for colors, ``warnings`` when they do and it stays as it is,
    and nothing when they do not; ``None`` on an install where that part is
    not here (the caller then asks the servers, :func:`on_servers`)."""
    try:
        from kiln_pro.decoration.one_door import photo_in_colors as draw
    except ImportError:
        return None
    return draw(**_taken_by(draw, facts))


def placed(**facts: Any) -> dict[str, Any] | None:
    """Where a mark nobody placed goes on its face and which way up, from
    Kiln's servers: offsets and a size to carve at, a turn, what to say, or
    ``error`` in words when it fits nowhere.  ``None`` when nothing changes,
    and on an install where that part is not here."""
    try:
        from kiln_pro.decoration.one_door import placed as place
    except ImportError:
        return None
    return place(**_taken_by(place, facts))


def drawing(svg_path: str, work_dir: str, **sizes: Any) -> dict[str, Any]:
    """The record of a drawing to carve: as Kiln's servers read it where
    that part is here, else as this computer reads it."""
    from kiln.image_to_surface import prepare_svg_for_emboss

    info = prepare_svg_for_emboss(svg_path, work_dir, **sizes)
    try:
        from kiln_pro.decoration.one_door import drawing_read as read
    except ImportError:
        return info
    return read(info, svg_path, **_taken_by(read, sizes))


def drawing_at_size(content_info: dict[str, Any], width_mm: float, height_mm: float) -> dict[str, Any]:
    """*content_info* for the box the drawing is carved into; unchanged
    where the servers' reading is not here."""
    try:
        from kiln_pro.decoration.one_door import drawing_read_at_size as read
    except ImportError:
        return content_info
    return read(content_info, width_mm, height_mm)


def drawing_on_servers(arguments: dict[str, Any]) -> tuple[dict[str, Any] | None, Any]:
    """A call that carves a drawing, run on Kiln's servers: ``(answer,
    None)``, or ``(None, miss)`` saying why not.  ``(None, None)`` where the
    servers' reading is in this process, and the call runs here."""
    try:
        from kiln_pro.decoration.one_door import drawing_read  # noqa: F401
    except ImportError:
        return on_servers(arguments)
    return None, None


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
    in two colors, or ``None`` on an install where that part is not here
    (the caller asked the servers before carving, :func:`on_servers`)."""
    try:
        from kiln_pro.decoration.one_door import finish_inlay as finish
    except ImportError:
        return None
    return finish(**_taken_by(finish, asked))


def finish_in_colors(**asked: Any) -> dict[str, Any] | None:
    """What a mark raised or cut in adds to its reply when it has colors of
    its own: each key of the answer goes on the reply as it is (a print
    file with a piece per color, and how to print it), and a key answered
    with nothing comes off the reply.  ``None`` when there is nothing to
    add, and on an install where that part is not here."""
    try:
        from kiln_pro.decoration.one_door import finish_in_colors as finish
    except ImportError:
        return None
    return finish(**_taken_by(finish, asked))


def _taken_by(fn: Any, facts: dict[str, Any]) -> dict[str, Any]:
    """*facts* cut to the arguments *fn* takes: the half of Kiln it lives in
    may be older than this one, and then what it does not know is left out."""
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return facts
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return facts
    return {key: value for key, value in facts.items() if key in params}


def style_for(**facts: Any) -> dict[str, Any] | None:
    """How a mark goes on and in which colors: ``mode``, what to say
    (``said``) and the colors it prints in (``colors``), or ``None`` on an
    install where that part is not here (the caller then asks the servers,
    :func:`on_servers`).  The printers the call is about are read here when
    the facts do not carry them (:func:`printers_colors`)."""
    try:
        from kiln_pro.decoration.one_door import style_for as choose
    except ImportError:
        return None
    if "printers" not in facts:
        asked = [c for c in (facts.get("mark_color"), facts.get("part_color")) if c]
        facts["printers"] = printers_colors(asked, facts.get("material"))
    return choose(**_taken_by(choose, facts))


def printers_colors(colors: list[str] | None = None, material: str | None = None) -> list[dict[str, Any]] | None:
    """The printers this call is about, each as read: what multi-material
    unit it has and the color in each loaded slot, and for *colors*
    whether each is loaded there, a spool on record, or neither
    (:func:`kiln.color_availability.color_availability`).

    On Kiln's servers these are what the caller's own install read and
    sent with the call (:mod:`kiln.callers_printers`); anywhere else this
    computer's own printers, read the same way (:mod:`kiln.served_steps`).
    ``None`` when there is no printer to read.  Never raises.  Each::

        {"name": ..., "model": ..., "default": bool, "read": bool,
         "unit": "ams" | "none" | ..., "driven": bool,
         "loaded": [{"slot": "A1", "color": "#RRGGBB" | None, "material": "PLA"}],
         "availability": {...} | None}
    """
    try:
        from kiln import callers_printers

        if callers_printers.known():
            facts = {"printers": callers_printers.printers()}
        else:
            from kiln.runtime_env import is_hosted_multitenant

            if is_hosted_multitenant():
                return None
            from kiln import served_steps

            asked = {"colours": list(colors or []), "material": material}  # spelling-ok: wire key
            read, refusal = served_steps.read_first(
                WIRE_TOOL,
                [{"kind": "printer_facts", "want": ["every_loaded_spools"],
                  "colours_from": "colours", "material_from": "material"}],  # spelling-ok: wire key
                printer_name="",
                call=asked,
            )
            if refusal is not None:
                return None
            facts = (read.get("printer_facts") or {}).get("data") or {}
        out = [_printer_colors(p) for p in facts.get("printers") or [] if isinstance(p, dict)]
        out = [p for p in out if p is not None]
        return out or None
    except Exception:  # noqa: BLE001 -- no reading is "not known", never a no
        return None


def _printer_colors(fact: dict[str, Any]) -> dict[str, Any] | None:
    """One printer's fact as :func:`printers_colors` gives it."""
    if fact.get("same_machine_as"):
        return None
    from kiln.multi_material import status_from_dict

    status = status_from_dict(fact.get("loaded_spools"))
    loaded = []
    for slot in (status.slots if status is not None else ()):
        loaded.append({
            "slot": slot.where,
            "color": f"#{slot.hex6}" if slot.hex6 else None,
            "material": None if slot.material in ("", "UNKNOWN") else slot.material,
        })
    availability = fact.get("colour_availability")  # spelling-ok: wire key
    return {
        "name": str(fact.get("name") or ""),
        "model": str(fact.get("model") or ""),
        "default": bool(fact.get("is_default")),
        "read": status is not None and status.kind != "unknown",
        "unit": status.kind if status is not None else "unknown",
        "driven": bool(status is not None and status.driven_by_kiln),
        "loaded": loaded,
        "availability": availability if isinstance(availability, dict) else None,
    }


def this_printers_two_color() -> str:
    """Whether the printer this call is about prints two colors in one
    print, from what is loaded on it: ``"yes"`` with two different colors
    loaded, ``"no"`` with no unit or fewer than two, ``"unknown"`` when it
    could not be read or a loaded slot did not say its color.  A unit
    attached with one spool in it prints one color.  Never raises."""
    try:
        printers = printers_colors() or []
        chosen = [p for p in printers if p["default"]] or (printers if len(printers) == 1 else [])
        if len(chosen) != 1 or not chosen[0]["read"]:
            return "unknown"
        printer = chosen[0]
        if printer["unit"] == "none":
            return "no"
        codes = [s["color"] for s in printer["loaded"]]
        distinct = distinct_colors([c for c in codes if c])
        if len(distinct) >= 2:
            return "yes"
        return "unknown" if any(c is None for c in codes) else "no"
    except Exception:  # noqa: BLE001 -- a printer that did not say is not a no
        return "unknown"


def distinct_colors(codes: list[str]) -> list[str]:
    """*codes* with colors the print gate would treat as one
    (:data:`kiln.ams_routing.MATCH_DELTA_E` apart or closer) kept once, in
    order."""
    from kiln.ams_routing import MATCH_DELTA_E
    from kiln.color_distance import delta_e_76, hex_to_lab, normalize_hex

    kept: list[str] = []
    for raw in codes:
        hex6 = normalize_hex(raw)
        if hex6 and all(delta_e_76(hex_to_lab(hex6), hex_to_lab(k)) > MATCH_DELTA_E for k in kept):
            kept.append(hex6)
    return [f"#{k}" for k in kept]


def sketch_face(model_path: str, face: str) -> dict[str, Any] | None:
    """A sketch-built part's own wall name as the face that reaches it, or
    ``None`` when the name is not one or that reader is not here."""
    try:
        from kiln_pro.decoration.one_door import sketch_face as resolve
    except ImportError:
        return None
    return resolve(model_path, face)


def own_font_loan(font_id: str, words: str) -> tuple[dict[str, Any] | None, Any] | None:
    """``(refusal, carve)`` for carving *words* in the person's own font
    *font_id*: a refusal in words, or ``carve(call)``, which carves the call
    as it was made in that font and answers as this tool does.  ``None`` on
    an install where fonts are not kept: there Kiln's servers carve the
    words."""
    try:
        from kiln_pro.decoration.own_fonts import loan_for_carve
    except ImportError:
        return None
    return loan_for_carve(font_id, words)


def words_sized_here() -> bool:
    """Whether words too small to read are sized to their face on this
    install (Kiln's servers).  Elsewhere such a call is sent there whole
    (:func:`on_servers`)."""
    try:
        from kiln_pro.decoration.one_door import placed as _here  # noqa: F401
    except ImportError:
        return False
    return True


def readable_height(nozzle_mm: float) -> dict[str, Any] | None:
    """The smallest letter that prints cleanly on a *nozzle_mm* nozzle, as
    Kiln's servers hold it: ``min_height_mm`` and ``said`` (the sentence
    naming the nozzle).  ``None`` on an install where that part is not here;
    such an install knows the figure for a 0.4 mm nozzle only, and sends a
    call for any other nozzle to the servers whole (:func:`on_servers`)."""
    try:
        from kiln_pro.decoration.readable_size import readable_floor
    except ImportError:
        return None
    return readable_floor(None, nozzle_mm=nozzle_mm)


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
    """The answer for a flush color inlay the servers did not make, in words."""
    return _missed(
        miss, model_name,
        on_the_line="Kiln sets a mark flush into a part, in its own color, on its servers",
        cannot=f"set the mark into {model_name}",
        code=NO_INLAY_CODE,
    )


def own_font_missed(miss: Any, model_name: str) -> dict[str, Any]:
    """The answer for words in the person's own font the servers did not
    carve, in words.  Nothing is carved in another font in their place."""
    return _missed(
        miss, model_name,
        on_the_line="Kiln keeps your own fonts in your Kiln account and carves with them on its servers, with Kiln Pro",
        cannot=f"carve the words into {model_name} in your font",
        code=NO_OWN_FONT_CODE,
        plan="pro",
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
