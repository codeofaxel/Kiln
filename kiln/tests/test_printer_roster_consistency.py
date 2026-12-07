"""Every file that describes a printer describes the SAME printers.

Every file keyed by printer id must list exactly the same printers, so a
lookup by id never comes back empty for a supported machine.  The rosters
must be identical, not merely overlapping; adding a printer means adding it
everywhere, and the failure message names the file that is missing it.
"""

from __future__ import annotations

import json
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / "src" / "kiln" / "data"

# Every file keyed by printer id. A new one belongs in this list.  The
# per-printer filament verdicts are served from Kiln's catalogue, not shipped
# here, so the public compatibility file holds only its default row.
ROSTER_FILES = {
    "printer_profiles": DATA_DIR / "design_knowledge" / "printer_profiles.json",
    "safety_profiles": DATA_DIR / "safety_profiles.json",
    "printer_intelligence": DATA_DIR / "printer_intelligence.json",
    "slicer_profiles": DATA_DIR / "slicer_profiles.json",
}


def _roster(path: Path) -> set[str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {k for k in raw if not k.startswith("_")}


def _rosters() -> dict[str, set[str]]:
    return {name: _roster(path) for name, path in ROSTER_FILES.items()}


def test_every_printer_file_lists_the_same_printers():
    """A machine Kiln can drive is a machine Kiln can answer questions about."""
    rosters = _rosters()
    everyone = set().union(*rosters.values())

    holes: dict[str, list[str]] = {}
    for name, roster in rosters.items():
        missing = sorted(everyone - roster)
        if missing:
            holes[name] = missing

    assert not holes, (
        "these printer files are missing machines the other files know about, so "
        "a lookup keyed by printer id returns nothing instead of an answer: "
        f"{holes}. Add the record — for a capability profile, an honest "
        "conservative entry beats absence, because absence forces every consumer "
        "to guess."
    )


def _name_tokens(name: str) -> tuple[str, ...]:
    return tuple(t for t in str(name).lower().split() if t)


def family_members(display_name: str) -> list[tuple[str, ...]]:
    """The machines a "/"-joined display name lists, each spelled in full.

    A later member inherits the first member's leading words: the words of
    the first member that come before the point where the later member
    overlaps it ("Sovol SV07 / SV07 Plus" -> "Sovol SV07 Plus"), or, with no
    overlap, all but the words the later member replaces ("Voron 0 / 0.2"
    -> "Voron 0.2").
    """
    parts = [_name_tokens(part) for part in str(display_name).split("/")]
    parts = [part for part in parts if part]
    if not parts:
        return []
    first = parts[0]
    members = [first]
    for member in parts[1:]:
        overlap = 0
        for size in range(min(len(first), len(member)), 0, -1):
            if first[-size:] == member[:size]:
                overlap = size
                break
        if overlap:
            members.append(first[:-overlap] + member)
        elif len(member) < len(first):
            members.append(first[: len(first) - len(member)] + member)
        else:
            members.append(member)
    return members


def test_family_members_spell_each_listed_machine_in_full():
    assert family_members("Sovol SV07 / SV07 Plus") == [("sovol", "sv07"), ("sovol", "sv07", "plus")]
    assert family_members("Voron 0 / 0.2") == [("voron", "0"), ("voron", "0.2")]
    assert family_members("Elegoo Centauri Carbon 2 / Carbon 2 Combo") == [
        ("elegoo", "centauri", "carbon", "2"),
        ("elegoo", "centauri", "carbon", "2", "combo"),
    ]
    assert family_members("Elegoo Neptune 3 / 3 Pro / 3 Plus")[1:] == [
        ("elegoo", "neptune", "3", "pro"),
        ("elegoo", "neptune", "3", "plus"),
    ]
    # A family that lists a machine with its own row reads as a shadow.
    assert _name_tokens("Sovol SV07 Plus") in family_members("Sovol SV07 / SV07 Plus")
    # And a longer name containing a shorter one does not.
    assert _name_tokens("Elegoo Centauri Carbon") not in family_members(
        "Elegoo Centauri Carbon 2 / Carbon 2 Combo"
    )


def test_no_family_profile_shadows_a_machine_that_has_its_own_id():
    """A family profile is fine; one that shadows a real id is not.

    A profile may cover a model family whose members share an envelope and
    thermals ("Elegoo Neptune 4 / 4 Pro").  It may not name a machine that also
    exists as its own printer id, or two records answer for the same machine.

    Detection reads the machines a family name lists -- each "/" member, with
    the leading words the first member lends it ("Sovol SV07 / SV07 Plus"
    lists a "Sovol SV07 Plus") -- and fails when one of them IS another row's
    machine.  A longer name merely containing a shorter one ("Elegoo Centauri
    Carbon 2 / Carbon 2 Combo" beside "Elegoo Centauri Carbon") is not a shadow.
    """
    profiles = json.loads(ROSTER_FILES["printer_profiles"].read_text(encoding="utf-8"))
    entries = {k: v for k, v in profiles.items() if not k.startswith("_")}

    shadowed: list[str] = []
    for pid, entry in entries.items():
        if "/" not in str(entry.get("display_name", "")):
            continue
        for member in family_members(entry.get("display_name", "")):
            for other_id, other in entries.items():
                if other_id == pid:
                    continue
                if member == _name_tokens(other.get("display_name", "")):
                    shadowed.append(
                        f"{pid}={entry.get('display_name')!r} shadows "
                        f"{other_id}={other.get('display_name')!r}"
                    )

    assert not shadowed, (
        "these family profiles name a machine that also has its own printer id, "
        "so two records answer for one machine and the caller gets whichever id "
        f"they used: {shadowed}. Narrow the family profile's display_name to the "
        "machines it actually describes."
    )


def test_the_generic_envelope_is_plausible_and_the_roster_carries_none():
    """A profile with no envelope cannot answer the only question it exists
    for.  The bundled file is a roster: the generic row is
    the one envelope here (every catalogued printer's is its served record,
    judged beside it in kiln-pro), and a roster row carries no envelope at
    all -- a number that drifted back in would be a copy of a served value."""
    profiles = json.loads(ROSTER_FILES["printer_profiles"].read_text(encoding="utf-8"))

    vol = profiles["default"].get("build_volume_mm") or {}
    for axis in ("x", "y", "z"):
        value = vol.get(axis)
        assert isinstance(value, (int, float)) and 50 <= value <= 2000, f"default.{axis}={value!r}"
    carrying = sorted(
        pid for pid, entry in profiles.items()
        if not pid.startswith("_") and pid != "default" and set(entry) != {"printer_id", "display_name"}
    )
    assert carrying == [], f"roster rows carrying more than an id and a name: {carrying}"
