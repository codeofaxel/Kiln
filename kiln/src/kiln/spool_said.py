"""What is said of a spool, copied from whoever says it.

Several things describe the spool on a printer, each in a shape of its own:
the printer's reading of a slot, a spool tracker beside the printer
(Spoolman, OctoPrint's Filament Manager), the filament a Prusa has loaded,
and what the person told Kiln.  Each reader here copies the few fields of one
of them that describe the filament, as they are written there, and leaves the
rest: never a spool's id or the number on its tag, what it cost, how much is
left on it or a note about it.  ``None`` when there is nothing to copy.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

__all__ = ["from_bambu_tray", "from_filament_manager", "from_person", "from_prusa_material", "from_slot", "from_spoolman"]

#: The most characters of one field, and the most colors of one spool.
_TEXT, _COLORS = 60, 5
#: A printer maker's own short code for a filament it lists (``GFL99``).
_CODE = re.compile(r"GF[A-Z][A-Z0-9]{1,8}")


def _copied(source: str | None, colors: Any = None, tagged: bool = False, **fields: Any) -> dict[str, Any] | None:
    """The *fields* that hold text, with who says them."""
    out: dict[str, Any] = {
        key: text for key, value in fields.items()
        if isinstance(value, str) and (text := " ".join(value.split())[:_TEXT])
    }
    if isinstance(colors, list) and len(colors) > 1:
        out["colors"] = [str(color).strip()[:9] for color in colors[:_COLORS]]
    if not out:
        return None
    return {**({"from": source} if source else {}), **out, **({"tagged": True} if tagged else {})}


def from_bambu_tray(tray: Any) -> dict[str, Any] | None:
    """A slot, or the outside spool, as a Bambu printer reports it; ``None``
    for one with no plastic set.  A name is copied only off a spool the
    printer read the tag of: any other was typed by somebody."""
    if not isinstance(tray, Mapping) or not str(tray.get("tray_type") or "").strip():
        return None
    tagged = bool(str(tray.get("tag_uid") or "").strip(" 0"))
    code = str(tray.get("tray_info_idx") or "")
    return _copied(
        "bambu", tray.get("cols"), tagged, material=tray.get("tray_type"), color=tray.get("tray_color"),
        name=tray.get("tray_sub_brands") if tagged else None, code=code if _CODE.fullmatch(code) else None,
    )


def from_slot(material: str, color: str | None) -> dict[str, Any] | None:
    """A slot of any other filament unit: its plastic and its color code."""
    return _copied("slot", material=material, color=color)


def from_spoolman(spool: Any) -> dict[str, Any] | None:
    """The filament of the spool Spoolman holds (its ``Spool`` object, with the
    filament and the vendor inside it)."""
    filament = spool.get("filament") if isinstance(spool, Mapping) else None
    if not isinstance(filament, Mapping):
        return None
    vendor, several = filament.get("vendor"), filament.get("multi_color_hexes")
    return _copied(
        "spoolman", several.split(",") if isinstance(several, str) else None,
        material=filament.get("material"), color=filament.get("color_hex"), name=filament.get("name"),
        maker=vendor.get("name") if isinstance(vendor, Mapping) else None,
    )


def from_filament_manager(selections: Any, tool: int = 0) -> dict[str, Any] | None:
    """The spool selected for *tool* in OctoPrint's Filament Manager, whose
    only word for a color is in the spool's own name."""
    for selection in selections if isinstance(selections, list) else ():
        spool = selection.get("spool") if isinstance(selection, Mapping) else None
        if isinstance(spool, Mapping) and selection.get("tool") == tool:
            profile = spool.get("profile")
            profile = profile if isinstance(profile, Mapping) else {}
            return _copied(
                "filament_manager", material=profile.get("material"), name=spool.get("name"), maker=profile.get("vendor"),
            )
    return None


def from_prusa_material(name: Any) -> dict[str, Any] | None:
    """The filament a Prusa printer says is loaded; it shows dashes for none."""
    return _copied("prusa", material=name) if str(name or "").strip("- ") else None


def from_person(material: Any, color: Any = None, maker: Any = None) -> dict[str, Any] | None:
    """A spool in the words the person gave Kiln for it."""
    return _copied(None, material=material, color=color, maker=maker)
