"""Repair-guide plugin -- the maker's own maintenance guide, one step at a time.

``repair_guide`` walks a person through the printer maker's published
procedure (a cutter blade, a nozzle, a PTFE tube) the way ``home_axes``
walks a homing sequence: ``plan_only`` returns the header and the step
titles, ``step=N`` returns ONE step -- the maker's words, every one of the
maker's pictures for it with attribution, the maker's own check where the
page has one, and what the next step is.  Kiln's own words appear only where
the picture cannot say it.

Step 0 is ALWAYS the word about power: the maker's power-off warning,
verbatim, or Kiln's own note, marked as Kiln's, where the maker's page has
none.  Every step after it requires ``power_off_confirmed=True`` -- a
PERSON's statement that the printer is off and unplugged, never set on their
behalf.  A step asked for without it is refused, and the refusal itself
carries step 0, so the warning is served before anything is unscrewed
however the door was knocked on.  A page that says nothing about power is
never read as the maker working with the printer on.  Only a job people do
with the printer on (an update, a leveling, a cold pull) has nothing to
confirm: Kiln's note leads its cautions and rides with every step.

The guides live in kiln-pro (``kiln._pro_guide_bridge``), read in-process
where kiln-pro is installed and asked of Kiln's servers one step at a time
everywhere else; public Kiln keeps the mechanism and a tiny map of each
maker's public maintenance index per model, so an install that cannot ask
still answers honestly: the maker's own index page where Kiln knows it,
and why Kiln could not ask.  "Your maker publishes no guide Kiln can step
through" is said only when the table was read and has none.  A step's
pictures travel under ``pictures_to_show`` (:mod:`kiln.pictures_to_show`):
on the person's own computer each is fetched from the maker's site as the
answer leaves and shown in the chat with its credit, never written to disk
or kept, and the maker's URL stays in the answer.  A picture the maker took
of a sibling model says so.  Before a step is
shown, Kiln asks the maker's server whether the picture is still there
(one HEAD request, a short timeout, remembered for the process): a
picture that is gone is not offered with confidence -- the step says so
and points at the maker's page instead -- and a server Kiln cannot reach
right now leaves the picture in place, marked unverified.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins`.  The
tool body is a module-level function so ``kiln machine repair-guide`` runs the very same
code the MCP tool runs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from kiln import pictures_to_show as _pictures
from kiln import plain_words as _plain_words
from kiln.cli_command import kiln_command

_logger = logging.getLogger(__name__)

#: Each maker's PUBLIC landing page, one per maker -- the honest answer when
#: kiln-pro is not installed.  A link to the maker's own site is a funnel,
#: not a leak, and this is deliberately no more than that: WHICH of the
#: maker's pages is the maintenance index for WHICH model is curated work
#: and lives in kiln-pro, served for the caller's own model.  Every URL
#: here was checked to answer 200 when added.  Creality's public ids carry
#: no vendor prefix (k1, ender3, cr10), so each maker names the id prefixes
#: it answers for.
MAKER_LANDING: dict[str, dict[str, str]] = {
    "bambu": {"_maker": "Bambu Lab", "_prefixes": "bambu_", "_fallback": "https://wiki.bambulab.com/en/home"},
    "prusa": {"_maker": "Prusa Research", "_prefixes": "prusa_", "_fallback": "https://help.prusa3d.com/en"},
    "elegoo": {"_maker": "Elegoo", "_prefixes": "elegoo_", "_fallback": "https://wiki.elegoo.com/fdm-printers"},
    "qidi": {"_maker": "QIDI", "_prefixes": "qidi_", "_fallback": "https://wiki.qidi3d.com/en/home"},
    "creality": {"_maker": "Creality", "_prefixes": "creality_,k1,k2,ender3,ender5,cr10,sparkx", "_fallback": "https://wiki.creality.com/en/home"},
    "aon3d": {"_maker": "AON3D", "_prefixes": "aon3d_,aon_", "_fallback": "https://docs.aon3d.com/"},
    "visionminer": {"_maker": "Vision Miner", "_prefixes": "visionminer_,vision_miner_", "_fallback": "https://wiki.visionminer.com/docs"},
    # Every remaining maker Kiln supports, plus the three projects whose
    # own docs stand in for a maker's.
    "intamsys": {"_maker": "INTAMSYS", "_prefixes": "intamsys_", "_fallback": "https://help.intamsys.com/en/home"},
    "ankermake": {"_maker": "AnkerMake", "_prefixes": "anker_,ankermake_", "_fallback": "https://support.eufymake.com/s/"},
    "flashforge": {"_maker": "Flashforge", "_prefixes": "flashforge_", "_fallback": "https://wiki.flashforge.com/en/home"},
    "sovol": {"_maker": "Sovol", "_prefixes": "sovol_", "_fallback": "https://wiki.sovol3d.com/en/HOME"},
    "artillery": {"_maker": "Artillery", "_prefixes": "artillery_", "_fallback": "https://www.artillery3d.com/pages/support"},
    "voron": {"_maker": "Voron Design", "_prefixes": "voron_", "_fallback": "https://docs.vorondesign.com/"},
    "ratrig": {"_maker": "Rat Rig", "_prefixes": "ratrig_", "_fallback": "https://wiki.ratrig.com/"},
    "klipper": {"_maker": "Klipper", "_prefixes": "klipper_", "_fallback": "https://www.klipper3d.org/"},
    # Makers with one cataloged printer each.
    "snapmaker": {"_maker": "Snapmaker", "_prefixes": "snapmaker_", "_fallback": "https://wiki.snapmaker.com/en/home"},
    "anycubic": {"_maker": "Anycubic", "_prefixes": "anycubic_", "_fallback": "https://wiki.anycubic.com/en/home"},
}
#: Kept under the old name for the doctor and the tests.
MAKER_MAINTENANCE_INDEX = MAKER_LANDING

NO_GUIDE_SENTENCE = "your maker publishes no guide Kiln can step through"


def _model_key(printer_id: str) -> str:
    return str(printer_id or "").strip().lower().replace("-", "_").replace(" ", "_")


def _vendor_for(printer_id: str) -> str | None:
    key = _model_key(printer_id)
    for vendor, table in MAKER_MAINTENANCE_INDEX.items():
        for prefix in table["_prefixes"].split(","):
            if key.startswith(prefix) or key == prefix.rstrip("_"):
                return vendor
    return None


def maker_index(printer_id: str) -> tuple[str | None, str | None]:
    """``(maker name, landing URL)`` public Kiln knows for this model's maker, or ``(None, None)``."""
    vendor = _vendor_for(printer_id)
    if vendor is None:
        return None, None
    table = MAKER_MAINTENANCE_INDEX[vendor]
    return table.get("_maker"), table.get("_fallback")


def _resolve_printer_id(printer_id: str, printer_name: str | None) -> str:
    """The model to look up: an explicit id, else the named printer's declared model."""
    if str(printer_id or "").strip():
        return str(printer_id).strip()
    from kiln.printer_model_resolver import resolve_printer_model_for

    declared = resolve_printer_model_for(printer_name or None)
    if declared:
        from kiln.printer_profile_ids import map_printer_hint_to_profile_id

        return map_printer_hint_to_profile_id(declared) or declared
    return ""


def _display_name(printer_id: str) -> str:
    """The catalog's name for the model, exact match only, else its id.

    Never the name of a generic row: on an install without kiln-pro the
    printer record answers every model with the generic profile, and a
    sentence naming "Generic FDM Printer" as the person's machine is wrong.
    """
    try:
        from kiln.printers.bed_fit import get_printer_display_name

        name = get_printer_display_name(printer_id)
    except Exception:  # noqa: BLE001 -- a name is decoration
        name = None
    return name or printer_id


def _maker_of(guide: dict[str, Any], printer_id: str) -> str:
    vendor = str(guide.get("vendor") or _vendor_for(printer_id) or "").strip()
    table = MAKER_MAINTENANCE_INDEX.get(vendor, {})
    return table.get("_maker") or (vendor.title() if vendor else "the maker")


#: For the assistant: a repair's own steps can need the printer back on.
_ON_FOR_THAT_STEP = (
    "Where a step needs the printer hot or its screen on, it goes on for that step, and off again before "
    "anything is opened. Never cut the power during an update."
)
#: The care every repair starts with, for an answer that has no guide to carry it.
_BEFORE_ANY_REPAIR = (
    "Before any repair, let the hot end and bed cool, then turn the printer off and unplug it, unless the "
    "maker's page says the job needs it on."
)


def _step_zero(guide: dict[str, Any], maker: str) -> dict[str, Any]:
    """Step 0: the word about power, before any step.

    The maker's own power-off sentence, verbatim, where the page has one,
    with the maker's other page-level cautions beside it.  A page that says
    nothing about power is never read as the maker working with the printer
    on: Kiln's note stands in, in Kiln's words and marked as Kiln's
    (``power_note_by``), and the person is asked for the power-off
    confirmation all the same.  Only a job people do with the printer on (an
    update, a leveling, a cold pull) comes with that note leading the
    cautions and nothing to confirm.
    """
    others = [w for w in guide.get("warnings") or [] if isinstance(w, str) and w.strip()]
    power_off = str(guide.get("power_off_warning") or "").strip()
    kilns = guide.get("power_note_by") == "kiln"
    if not power_off and kilns and others:
        return {
            "step": 0,
            "title": "Before you start",
            "text": others[0],
            "also": others[1:],
            "maker_words": False,
            "printer_must_be_off": False,
        }
    return {
        "step": 0,
        "title": "Power off the printer",
        "text": power_off or f"Kiln's note, not the maker's: {maker}'s page has no power-off sentence. {_BEFORE_ANY_REPAIR}",
        "also": others,
        "maker_words": bool(power_off) and not kilns,
        "printer_must_be_off": True,
    }


def _header(slug: str, guide: dict[str, Any], printer_id: str, start: int) -> dict[str, Any]:
    maker = _maker_of(guide, printer_id)
    return {
        "printer_id": printer_id,
        "printer": _display_name(printer_id),
        "maker": maker,
        "guide": slug,
        "topic": guide.get("topic"),
        "maker_page_title": guide.get("source_title"),
        "maker_page_url": _pictures.public_link(guide.get("source_url")),
        "applies_also_to": guide.get("applies_also_to"),
        "tools": list(guide.get("tools") or []),
        "interval": guide.get("interval"),
        "parts": list(guide.get("parts") or []),
        "fetched_at": guide.get("fetched_at"),
        "printer_must_be_off": _step_zero(guide, maker)["printer_must_be_off"],
        "step_count": len(guide.get("steps") or []),
        "start_at_step": start,
        "image_note": (
            f"Pictures are {maker}'s, from {maker}'s own site. Where the chat app shows pictures, the "
            "person's own computer fetches each one as the answer leaves and shows it with its credit; "
            "Kiln never keeps them. Each step says whether its pictures were confirmed reachable, could "
            "not be checked, are gone from the maker's site, or were not given to Kiln."
        ),
    }


_PICTURE_TIMEOUT_S = 3.0
#: How long "could not check" stands before the picture is asked about again.
_UNVERIFIED_RETRY_S = 600.0
#: A step can carry over twenty pictures: this many are asked about at once.
_PROBES_AT_ONCE = 12
#: url -> (status, when it was asked).
_picture_status_cache: dict[str, tuple[str, float]] = {}


def _probe_picture(url: str) -> str:
    """What :func:`kiln.pictures_to_show.still_there` says of the maker's picture at *url*.

    ``gone`` only on the answers that mean the picture is no longer there
    (404, 410): Kiln not reaching a server is not the same as the maker
    having removed the picture.  Set ``KILN_REPAIR_GUIDE_PROBE=0``
    to skip the request (air-gapped installs; the answer then says
    unverified).
    """
    if os.environ.get("KILN_REPAIR_GUIDE_PROBE", "1") == "0":
        return "unverified"
    return _pictures.still_there(url, timeout_s=_PICTURE_TIMEOUT_S)


def picture_status(url: str) -> str:
    """:func:`_probe_picture`, remembered for the life of the process; a
    picture that could not be checked is asked about again after
    :data:`_UNVERIFIED_RETRY_S`.  An address that is not a public web one is
    never asked about."""
    if _pictures.public_link(url) is None:
        return "not_showable"
    held = _picture_status_cache.get(url)
    if held and (held[0] in ("live", "gone") or time.monotonic() - held[1] < _UNVERIFIED_RETRY_S):
        return held[0]
    status = _probe_picture(url)
    _picture_status_cache[url] = (status, time.monotonic())
    return status


def _picture_statuses(urls: list[str]) -> list[str]:
    """:func:`picture_status` for each of *urls*, asked side by side."""
    if len(urls) < 2:
        return [picture_status(url) for url in urls]
    with ThreadPoolExecutor(max_workers=min(_PROBES_AT_ONCE, len(urls))) as pool:
        return list(pool.map(picture_status, urls))


def _step_pictures(step: dict[str, Any]) -> list[dict[str, Any]]:
    """A step's pictures in the maker's order: ``images`` where the guide
    records them, else its one ``image_url``."""
    images = step.get("images")
    if isinstance(images, list) and images:
        return [i for i in images if isinstance(i, dict) and str(i.get("url") or "").strip()]
    url = step.get("image_url")
    if isinstance(url, str) and url.strip():
        return [{"url": url, "alt": step.get("image_alt")}]
    return []


def _sibling_note(shows: Any, printer_id: str, maker: str) -> str | None:
    """A line for a picture the maker took of a sibling model, else ``None``."""
    ids = [str(i) for i in shows or [] if str(i).strip()]
    if not ids or not printer_id or printer_id in ids:
        return None
    pictured = " / ".join(_display_name(i) for i in ids)
    return (
        f"This picture shows the {pictured}, not your {_display_name(printer_id)}; {maker} uses it for both, "
        "so parts may sit a little differently on yours."
    )


def _step_block(
    guide: dict[str, Any], n: int, *, maker: str, source_url: str | None, printer_id: str = "",
) -> dict[str, Any] | None:
    steps = [s for s in guide.get("steps") or [] if isinstance(s, dict)]
    by_n = {int(s.get("n", 0)): s for s in steps}
    step = by_n.get(n)
    if step is None:
        return None
    block: dict[str, Any] = {
        "step": n,
        "title": step.get("title"),
        "do": step.get("do"),
    }
    # Where a person finds the maker's page, as the end of a sentence.
    page = f"{maker}'s page for this guide: {source_url}" if source_url else f"{maker}'s own site."
    notes: list[str] = []
    agent_notes: list[str] = []
    worded = isinstance(step.get("do"), str) and bool(step["do"].strip())
    if not worded:
        block["do"] = None
        block["no_words"] = True
        notes.append(f"Kiln has no written words for this step. Before you do it, read it on {page}")
        agent_notes.append(
            "Tell the person this step has no words here and send them to the maker's page; never fill the step in yourself."
        )
    warning = step.get("warning")
    if isinstance(warning, str) and warning.strip():
        block["warning"] = warning
    pictures = _step_pictures(step)
    if pictures:
        credit = f"Image: {maker}, {source_url}" if source_url else f"Image: {maker}"
        statuses = _picture_statuses([p["url"] for p in pictures])
        kept = [(p, st) for p, st in zip(pictures, statuses, strict=True) if st not in ("gone", "not_showable", "refused")]
        gone, unshowable = statuses.count("gone"), statuses.count("not_showable")
        refused = statuses.count("refused")
        if unshowable:
            notes.append(
                f"Kiln left out {unshowable} of this step's pictures, because the address it has for them is not on "
                f"the public web. Look for them on {page}"
            )
        if refused:
            notes.append(_pictures.refused_line(f"{maker}'s", source_url, count=refused))
        if not kept:
            # Never offered with confidence.  No prose in place of the
            # photo; the maker's page (in the header) has it.
            block["no_image"] = True
            if gone:
                block["picture_gone"] = True
                notes.append(
                    f"{maker}'s picture for this step is no longer at the address Kiln has; "
                    f"look for it on {page}"
                )
        else:
            first, status = kept[0]
            block["image_url"] = first["url"]
            block["image_alt"] = first.get("alt")
            block["image_attribution"] = credit
            block["image_status"] = status
            block[_pictures.PICTURES_KEY] = [
                _pictures.picture(
                    p["url"], alt=str(p.get("alt") or ""), credit=credit, page_url=source_url,
                    note=_sibling_note(p.get("shows_model_ids"), printer_id, maker),
                    marks=p.get("marks"), marks_fingerprint=p.get("sha256"),
                )
                for p, _st in kept
            ]
            if gone:
                notes.append(
                    f"{gone} of {maker}'s pictures for this step are no longer at the "
                    f"address Kiln has. Look for them on {page}"
                )
            if any(st == "unverified" for _p, st in kept):
                notes.append(
                    f"Kiln could not reach {maker}'s server to confirm this step's pictures just now; "
                    f"if one does not load, look for it on {page}"
                )
            if len(kept) > 1:
                agent_notes.append(
                    f"This step has {len(kept)} of {maker}'s pictures; show the person every one, in order."
                )
    else:
        block["no_image"] = True
        # Kiln's own words, only where the picture cannot say it.
        if worded:
            notes.append(f"{maker}'s page has no picture for this step; follow the words.")
    if notes:
        block["kiln_note"] = " ".join(notes)
    if agent_notes:
        block["agent_note"] = " ".join(agent_notes)
    verify = step.get("verify")
    if isinstance(verify, str) and verify.strip():
        block["verify"] = verify
    # Kiln's count of the screws this step handles, and on the last step the
    # check before the printer goes back on: served words, carried as given.
    screws = step.get("screws")
    if isinstance(screws, dict) and screws:
        block["screws"] = screws
    following = by_n.get(n + 1)
    before = step.get("before_power_on")
    if following is None and isinstance(before, dict) and before:
        block["before_power_on"] = before
    block["next_step"] = {"step": n + 1, "title": following.get("title")} if following else None
    block["done"] = following is None
    return block


#: What a guide's topic suggests was repaired, in the repair record's own
#: words (:data:`kiln.machine_repairs.KINDS`).  Only topics that fix or
#: replace a part: routine care (lubrication, a bed level) and firmware are
#: not repairs, and a guide on them offers no mark.  A suggestion only --
#: a "nozzle" guide may be a clean, so the agent asks the person first.
REPAIR_KIND_OF_TOPIC: dict[str, str] = {
    "nozzle": "nozzle",
    "hotend": "hotend",
    "extruder_gears": "extruder",
    "belts": "belts",
    "cutter": "other",
    "ptfe_tube": "other",
    "filament_sensor": "other",
}


def _record_the_repair(topic: Any, printer_name: str | None) -> dict[str, Any] | None:
    """The last step's pointer to the printer's repair record, or ``None``
    for a topic that is not a repair."""
    kind = REPAIR_KIND_OF_TOPIC.get(str(topic or ""))
    if kind is None:
        return None
    return {
        "tool": "set_machine_repair",
        "status": "done",
        "kind": kind,
        "machine_name": printer_name or None,
        "command": (
            kiln_command("machine repair", printer_name) if printer_name else kiln_command("machine repair <printer>")
        )
        + f" done --kind {kind}",
        "agent_note": (
            "If this replaced or fixed a part (not a clean or a check), ask the person whether to mark "
            "the printer repaired; with their yes, set_machine_repair(machine_name, status=\"done\", "
            f"kind=\"{kind}\") makes Kiln judge it by its next prints, not the ones before the repair."
        ),
    }


def _offer_the_mark(topic: Any, model: str, printer_name: str | None) -> dict[str, Any] | None:
    """The question whether the printer a guide was opened for is out of use,
    with the call that marks it; ``None`` when nothing is owed: a guide that
    repairs nothing, Kiln's servers (they hold no printer), a printer not set
    up on this computer or one of two of its model, one already marked, and a
    printer already asked about this session."""
    kind = REPAIR_KIND_OF_TOPIC.get(str(topic or ""))
    if kind is None:
        return None
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        return None
    from kiln._pro_printer_checkin_bridge import RULE
    from kiln.machine_repairs import condition
    from kiln.printer_identity import resolve_machine
    from kiln.tiers_and_terms import claim_once

    found = resolve_machine(printer_name or model)
    if found is None or condition(found[1]).get("state") == "needs_repair" or not claim_once(f"out_of_use:{found[1]}"):
        return None
    name = found[1]
    call = f"set_machine_repair(machine_name={json.dumps(name)}, status=\"needed\", kind="
    yours = "your printer" if name.lower() == "default" else f"your {name}"
    return {
        "about": "printer_mark",
        "printer": name,
        "question": f"Is {yours} out of use, or needing maintenance?",
        "record": {
            "It's out of use": f'{call}"other")',
            "It needs maintenance": f'{call}"{kind}")',
            "It's fine": "Nothing is recorded.",
        },
        "rule": RULE,
    }


#: A fault code as other makers write one: up to three letters, then three to
#: five digits, a space or a dash between them at most.
_TYPED_CODE = re.compile(r"\[?\s*([A-Za-z]{0,3})[ -]?([0-9]{3,5})\s*\]?")


def _code_as_typed(said: str) -> str:
    """A code written another maker's way, when that is all the person typed.

    ``""`` for anything else -- a sentence, an address, a name, a number with a
    point in it -- so the door asks and nothing typed by mistake is sent on.
    """
    shaped = _TYPED_CODE.fullmatch(str(said or "").strip())
    return f"{shaped.group(1)}{shaped.group(2)}" if shaped else ""


def run_repair_guide(
    *,
    printer_id: str = "",
    topic: str = "",
    hms_code: str = "",
    step: int = 0,
    plan_only: bool = False,
    power_off_confirmed: bool = False,
    printer_name: str | None = None,
    guide: str = "",
) -> dict[str, Any]:
    """The one door every surface calls."""
    import kiln.server as _srv
    from kiln import _pro_guide_bridge as bridge
    from kiln.printer_intelligence import extract_codes

    model = _resolve_printer_id(printer_id, printer_name)
    if not model:
        return _srv._error_dict(
            "Say which printer: pass `printer_id` (e.g. `bambu_a1_mini`), or name a registered printer "
            "whose config declares `printer_model`.",
            code="PRINTER_MODEL_REQUIRED", extra={"printer_model_required": True},
        )
    # A code anywhere in ``topic`` is read as the fault code it is.
    codes = list(extract_codes(hms_code)) + list(extract_codes(topic))
    code = codes[0].replace("_", "") if codes else _code_as_typed(hms_code)
    if not topic.strip() and not code and not guide.strip():
        return _srv._error_dict(
            "Say what to repair: a topic (cutter, nozzle, hotend, `ptfe_tube`, `extruder_gears`, belts, "
            "`bed_level`, lubrication, `firmware_recovery`, `filament_sensor`, assembly, disassembly) or the fault "
            "code on the screen.",
            code="INVALID_INPUT",
        )
    maker_name, index_url = maker_index(model)
    found = bridge.find_guide(
        model, topic=topic, code=code, guide=guide.strip(), step=int(step or 0), plan_only=bool(plan_only),
    )
    if found is not None and "choices" in found:
        # More than one of the maker's guides answers this topic for this
        # model -- two machines behind one printer id, or two pages for one
        # job.  Never a silent first pick: the person says which, by slug.
        choices = found["choices"]
        return {
            "success": True,
            "printer_id": model,
            "printer": _display_name(model),
            "topic": topic or None,
            "guide": None,
            "choices": choices,
            "kiln_note": (
                f"{len(choices)} of the maker's guides match this topic for this model. Ask which one "
                "applies (machine is the maker's own product name for the page; section is the "
                "maker's page section), then call again with guide=<the chosen slug>."
            ),
        }
    if found is None:
        # The reason this ask got no answer is read before anything else is
        # asked: a later answer about the model is no answer about this guide.
        unread = bridge.unavailable_line(model, maker=maker_name)
        cover = bridge.coverage(model) if unread is None else None
        if unread is None and cover is None:
            unread = bridge.unavailable_line(model, maker=maker_name)
        payload: dict[str, Any] = {
            "success": True,
            "printer_id": model,
            "printer": _display_name(model),
            "guide": None,
            "topic": topic or None,
            "coverage": cover,
        }
        if code:
            payload["hms_code"] = code
        if unread is not None:
            # Kiln could not ask, so it does not know whether the maker has
            # a guide for this: the maker's own pages stand in, and the
            # sentence says why -- never "publishes no guide".
            line = unread.pop("line")
            payload.update(unread)
            if maker_name and index_url:
                payload["maker"] = maker_name
                payload["maker_index_url"] = index_url
                line += f" {maker_name}'s own pages are here: {index_url}"
            payload["kiln_note"] = f"{line} {_BEFORE_ANY_REPAIR}"
            return payload
        if cover and cover.get("count"):
            payload["maker"] = cover.get("maker")
            payload["kiln_note"] = (
                f"{cover.get('maker')} publishes {cover.get('count')} guide(s) Kiln can step through for this "
                f"model ({', '.join(cover.get('topics') or [])}), none for this "
                f"{'topic' if topic.strip() or not code else 'code'}."
            )
        elif (cover and cover.get("maker_index_url")) or (maker_name and index_url):
            # kiln-pro knows the maker's maintenance page for THIS model;
            # public Kiln alone knows only the maker's landing page.
            payload["maker"] = (cover or {}).get("maker") or maker_name
            payload["maker_index_url"] = (cover or {}).get("maker_index_url") or index_url
            payload["kiln_note"] = (
                f"{NO_GUIDE_SENTENCE}. {payload['maker']}'s own maintenance pages are here: {payload['maker_index_url']}"
            )
        else:
            payload["kiln_note"] = f"{NO_GUIDE_SENTENCE}."
        payload["kiln_note"] += f" {_BEFORE_ANY_REPAIR}"
        return payload

    slug, guide, start = found["slug"], found["guide"], found["start_at_step"]
    header = _header(slug, guide, model, start)
    if code:
        header["hms_code"] = code
    maker = header["maker"]
    zero = _step_zero(guide, maker)
    mark = _offer_the_mark(header.get("topic"), model, printer_name) if plan_only or not int(step or 0) else None
    opening = {"ask_the_person": mark} if mark else {}
    if plan_only:
        return {
            "success": True,
            **opening,
            **header,
            "step_zero": zero,
            "steps": [
                {"step": int(s.get("n", 0)), "title": s.get("title")}
                for s in guide.get("steps") or [] if isinstance(s, dict)
            ],
            # Two audiences, two fields: the person hears plain words; the
            # agent driving the tool reads which argument carries their word.
            "how_to_step": (
                "Power off the printer and unplug it, then say so; Kiln then gives one step at a "
                "time and names the next one after each."
            ) if zero["printer_must_be_off"] else (
                "Read Kiln's note first; Kiln then gives one step at a time and names the next one after each."
            ),
            "agent_note": (
                f"When the person says the printer is off and unplugged, call repair_guide(step={start}, "
                f"power_off_confirmed=True); never set that argument on their behalf. {_ON_FOR_THAT_STEP}"
            ) if zero["printer_must_be_off"] else (
                f"Say step 0's note to the person, then call repair_guide(step={start})."
            ),
        }
    n = int(step or 0)
    if n < 0 or n > header["step_count"]:
        return _srv._error_dict(
            f"This guide has steps 0 to {header['step_count']}; step {n} does not exist.",
            code="INVALID_INPUT", extra={"step_count": header["step_count"]},
        )
    if n == 0:
        return {
            "success": True,
            **opening,
            **header,
            **zero,
            "next_step": {
                "step": start,
                "title": next((s.get("title") for s in guide.get("steps") or [] if isinstance(s, dict) and int(s.get("n", 0)) == start), None),
                **({
                    "requires": "the person's word that the printer is off and unplugged",
                    "agent_note": f"pass power_off_confirmed=True only once the person has said so. {_ON_FOR_THAT_STEP}",
                } if zero["printer_must_be_off"] else {
                    "agent_note": "say this note to the person first; the job may need the printer on",
                }),
            },
            "done": False,
        }
    if header["printer_must_be_off"] and not power_off_confirmed:
        # Power off first; a person confirms it, never Kiln.
        # The refusal carries step 0 itself, so the warning is served before
        # any step however the door was knocked on.
        return _srv._error_dict(
            f"Before step {n}: power off the printer and unplug it, then say so. "
            + (f"{maker}'s warning, verbatim: {zero['text']}" if zero["maker_words"] else zero["text"]),
            code="POWER_OFF_REQUIRED",
            extra={
                "power_off_required": True, "step_zero": zero, "guide": slug, "printer_id": model,
                "agent_note": (
                    "Ask the person; when they say the printer is off and unplugged, call again with "
                    "power_off_confirmed=True. Never set it on their behalf."
                ),
            },
        )
    block = _step_block(guide, n, maker=maker, source_url=header.get("maker_page_url"), printer_id=model)
    if block is None:
        return _srv._error_dict(f"Step {n} is not in this guide.", code="INVALID_INPUT")
    answer = {"success": True, **header, **block}
    if block.get("done"):
        record = _record_the_repair(header.get("topic"), printer_name)
        if record is not None:
            answer["record_the_repair"] = record
    if not header["printer_must_be_off"]:
        # No power-off gate to pass through, so step 0 rides with every step:
        # the maker's cautions are read before the step, not instead of it.
        answer["step_zero"] = zero
    return answer


def repair_guide(
    printer_id: str = "",
    topic: str = "",
    hms_code: str = "",
    step: int = 0,
    plan_only: bool = False,
    power_off_confirmed: bool = False,
    printer_name: str = "",
    guide: str = "",
) -> dict[str, Any]:
    """Walk through the printer maker's own repair guide, one step per call.

    The guide is the maker's published page for THIS model, reproduced in the
    maker's order: the word about power first, their numbered steps in
    their words, their pictures for each step (shown in the chat with their
    credit where the app shows pictures, fetched from their site as the
    answer leaves and never kept; their URL always rides along), and their
    own check at the end where the page has one.  Kiln adds words only where the picture
    cannot say it.  Where the maker states them, the header carries the
    tools, the interval ("every 10-15 spools") and the parts.

    **Run it in steps, with the person at the machine.**  ``plan_only=True``
    returns the header (maker, page title and URL, the maker's own "also
    applies to" sentence, tools, interval, parts) plus step 0 and the step
    titles.  ``step=0`` is ALWAYS the word about power: the maker's power-off
    warning, verbatim, or Kiln's own note where the page has none
    (``maker_words`` says which; never call Kiln's note the maker's).
    ``step=N`` returns only step N and names step N+1.  Every step from 1 on
    requires ``power_off_confirmed=True`` -- a PERSON's statement that the
    printer is off and unplugged -- unless ``printer_must_be_off`` is false;
    without it the call is refused with ``POWER_OFF_REQUIRED`` and the
    warning itself.  Never set it on a
    person's behalf.  A person who is already partway in (the screw is out)
    skips ahead with ``step``; Kiln never assumes where they are.  A step
    that handles screws carries ``screws``: say its ``say`` with the step,
    so the person keeps each step's screws apart and knows how many are
    out.  The last step carries ``before_power_on``: walk through it with
    the person before the printer goes back on, and name any screw it says
    no step put back.  The last step of a guide that fixes or replaces a
    part carries
    ``record_the_repair``: once the person says it is done, ask whether to
    mark the printer repaired (``set_machine_repair``), so Kiln judges it by
    its next prints.

    Where Kiln has no guide for the topic it says so: the maker's own
    maintenance index for this model where Kiln knows it (``maker_index_url``),
    otherwise "your maker publishes no guide Kiln can step through".  No
    generic procedure is ever presented as the maker's.

    Args:
        printer_id: Printer model identifier (e.g. ``bambu_a1_mini``).  Omit
            to use the declared ``printer_model`` of ``printer_name`` (or the
            default printer).
        topic: What to repair -- ``cutter``, ``nozzle``, ``hotend``,
            ``ptfe_tube``, ``extruder_gears``, ``belts``, ``bed_level``,
            ``lubrication``, ``firmware_recovery``, ``filament_sensor`` --
            or ``assembly`` (building the printer from the box or the kit)
            and ``disassembly`` (taking it or a module apart, packing it for
            shipping).  A fault code written here is read as one.
        hms_code: The code on the printer's screen (``"1200-8001"``, any
            separators); where it maps to a guide, that guide is chosen and
            the answer says which step to start at.
        step: Which step to serve (0 = the power-off warning).  Ignored with
            ``plan_only``.
        plan_only: Return the header and step titles; serve no step.
        power_off_confirmed: A PERSON has powered the printer off and
            unplugged it.  Required for every ``step >= 1``.
        printer_name: Which registered printer's declared model to use when
            ``printer_id`` is omitted.
        guide: A guide's slug, from a ``choices`` answer.  When a topic
            matches more than one of the maker's guides for this model (one
            Kiln printer id can cover two machines; a maker often has two
            pages for one job) the answer lists them and nothing is picked
            for the person -- ask, then pass the chosen slug here.
    """
    import kiln.server as _srv

    if err := _srv._check_auth("intel"):
        return err
    try:
        return run_repair_guide(
            printer_id=printer_id, topic=topic, hms_code=hms_code, step=step,
            plan_only=plan_only, power_off_confirmed=power_off_confirmed,
            printer_name=printer_name or None, guide=guide,
        )
    except Exception as exc:
        _logger.exception("Unexpected error in repair_guide")
        return _srv._error_dict(f"Kiln couldn't find the repair guide: {_plain_words.said(exc)}.", code="INTERNAL_ERROR")


def coverage_line(printer_id: str) -> tuple[str, bool]:
    """``(detail, warn)`` for the ``kiln doctor`` ``repair_guides`` line.

    Reads the same bridge the tool reads, so doctor never promises a guide
    the tool would not serve.
    """
    from kiln import _pro_guide_bridge as bridge

    maker_name, index_url = maker_index(printer_id)
    cover = bridge.coverage(printer_id) if printer_id else None
    unread = bridge.unavailable_line(printer_id, maker=maker_name) if printer_id and cover is None else None
    if unread is not None:
        from kiln.served_answer import clause

        # No answer, so no claim about the maker's guides either way.
        why = clause(
            bridge.guide_unavailable(printer_id), feature="servers",
            cannot="check which of the maker's guides it can step through",
            then=f"run {kiln_command('doctor')} again",
        )
        site = f"{maker_name}'s own site is {index_url}; " if maker_name and index_url else ""
        return f"{site}{why}", True
    if cover and cover.get("count"):
        topics = ", ".join(cover.get("topics") or [])
        return (
            f"{cover.get('maker')}: {cover.get('count')} guide(s) for this model Kiln can step through "
            f"({topics}) -- repair_guide ({kiln_command('machine repair-guide <topic|code> --plan')}, "
            "then --step N)"
        ), False
    if cover and cover.get("maker_index_url"):
        return f"{NO_GUIDE_SENTENCE}; {cover.get('maker')}'s own maintenance pages for this model are at {cover['maker_index_url']}", True
    if maker_name and index_url:
        return f"{NO_GUIDE_SENTENCE}; {maker_name}'s own site is {index_url}", True
    return f"{NO_GUIDE_SENTENCE}", True


class _RepairGuideToolsPlugin:
    """The maker's repair guides, one step at a time.

    Tools:
        - repair_guide
    """

    @property
    def name(self) -> str:
        return "repair_guide_tools"

    @property
    def description(self) -> str:
        return "Walk through the printer maker's own repair guide, one step and one picture at a time"

    def register(self, mcp: Any) -> None:
        from kiln.tool_annotations import read_only

        mcp.tool(annotations=read_only("Repair guide"))(repair_guide)


plugin = _RepairGuideToolsPlugin()
