"""What a design is called.

A design's name is the person's own word for it.  A version can be kept with
no name of its own: its record then holds the design's id, or a placeholder,
where a name goes.  Neither is a name, and every reader and every save asks
here which one is.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

#: What a design nobody has named is kept under in a Kiln account.
UNTITLED = "Untitled design"

#: Between the parts of an id: anything but a letter or a digit.
_BETWEEN = re.compile(r"[\W_]+")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_HEX = re.compile(r"[0-9a-f]{8,}", re.IGNORECASE)
_LETTERS = re.compile(r"[^\W\d_]{3,}")


def _is_hash(part: str) -> bool:
    """Whether one part of an id is a code: 10 or more hex digits, or 8 or 9
    that mix letters and digits.  A date (20261120) is not one, and neither
    is a word spelled from a to f (cafe, decade)."""
    if not _HEX.fullmatch(part):
        return False
    return len(part) >= 10 or not (part.isdigit() or part.isalpha())


def _is_word(part: str) -> bool:
    """Whether one part of an id is a word: three or more letters together,
    with a vowel among them (y counts, and any letter past plain a to z)."""
    return not _is_hash(part) and any(
        any(c in "aeiouy" or not c.isascii() for c in run.casefold()) for run in _LETTERS.findall(part)
    )


def readable_id(design_id: Any) -> str | None:
    """The words of an id, as a title: ``kiln-screw-top-jar-80`` is "Kiln
    screw top jar 80", ``ashtray-01bc4d8dcd`` is "Ashtray".  ``None`` for an
    id with no word in it.  Never a name the person chose: any real name is
    shown before it, and it is only ever shown, never saved."""
    if not isinstance(design_id, str):
        return None
    parts = [p for p in _BETWEEN.split(_UUID.sub(" ", design_id)) if p and not _is_hash(p)]
    if not any(_is_word(p) for p in parts):
        return None
    title = " ".join(parts)
    return title[0].upper() + title[1:]


def shown_as(name: Any, design_id: Any) -> str:
    """What a design is shown as: its real *name*, else its id's words, else
    what was kept, else the id.  For showing only; a save asks
    :func:`name_for`."""
    return own_name(name, design_id) or readable_id(design_id) or str(name or "").strip() or str(design_id or "")


def own_name(name: Any, *ids: Any) -> str | None:
    """*name* when it is a real one: not empty, not the placeholder, and not
    one of the design's own *ids*.  ``None`` otherwise."""
    said = name.strip() if isinstance(name, str) else ""
    if not said or said == UNTITLED or said in {i.strip() for i in ids if isinstance(i, str)}:
        return None
    return said


def newest_name(versions: Iterable[Any], design_id: str) -> str | None:
    """The newest real name among *versions* (:class:`kiln.held_versions.HeldVersion`)
    of *design_id*, or ``None``.  A piece of a split is named for itself, not
    for the design, and is passed over."""
    from kiln.design_recipe import is_a_piece

    whole = [v for v in versions if not is_a_piece(v.recipe)]
    # The current recipe is a copy of a version: the version's own file is read first.
    for held in sorted(whole, key=lambda v: (v.number, not v.is_head, v.created_at), reverse=True):
        if (name := own_name(held.name, design_id)) is not None:
            return name
    return None


def kept_name(design_id: Any) -> str | None:
    """The name *design_id* goes by on this computer: the newest real one any
    of its versions carries, or ``None`` when it has none.  Reads only."""
    if not isinstance(design_id, str) or not design_id.strip():
        return None
    from kiln import held_versions

    return held_versions.name_on_this_computer(design_id)


def name_for(design_id: Any, recipe: Any) -> str | None:
    """The name of the version *recipe* records, or its design's when the
    version has none of its own; ``None`` when neither has one."""
    from kiln.design_recipe import is_a_piece

    name = recipe.get("name") if isinstance(recipe, dict) else getattr(recipe, "name", None)
    own = own_name(name, design_id)
    return own if own is not None or is_a_piece(recipe) else kept_name(design_id)


__all__ = ["UNTITLED", "kept_name", "name_for", "newest_name", "own_name", "readable_id", "shown_as"]
