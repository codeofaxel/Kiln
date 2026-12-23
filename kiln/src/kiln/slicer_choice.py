"""Which slicer makes a slice, and why: one answer for every door that slices.

The slicer the person named for this slice makes it.  With none named, the
one they set as their default does (``settings.slicer`` in Kiln's config
file, or the program ``KILN_SLICER_PATH`` names), and with neither, Kiln
picks one of the slicers on this computer.  :func:`choose` answers it, and
:func:`kiln.slicer.find_slicer`, which every door calls, reads it here.

A slicer the person chose is never swapped for another without a word.  One
that is not on this computer is said plainly, with the ones that are, and
nothing is sliced.  A default that cannot make one print gives way for that
print alone, and the reply opens with it (:func:`stood_in`).
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

logger = logging.getLogger(__name__)

#: The slicers Kiln runs, by the one-word name :func:`kiln.slicer.slicer_name`
#: squashes to, and each as people call it.
SLICERS: dict[str, str] = {
    "prusaslicer": "PrusaSlicer",
    "orcaslicer": "OrcaSlicer",
    "bambustudio": "Bambu Studio",
    "crealityprint": "Creality Print",
}

#: What else a person calls each one, squashed to letters and digits.
_ALSO_CALLED: dict[str, str] = {
    "prusa": "prusaslicer",
    "orca": "orcaslicer",
    "bambu": "bambustudio",
    "bambulab": "bambustudio",
    "bambulabstudio": "bambustudio",
    "creality": "crealityprint",
}
#: Words around a slicer's name that say nothing about which one it is.
_FILLER = frozenset({"the", "my", "app", "program", "slicer"})

#: The person named it for this slice.
NAMED = "named"
#: The person set it as the one to use whenever none is named.
DEFAULT = "default"
#: Nobody chose: Kiln picked one of the slicers on this computer.
PICKED = "picked"
#: The person's default cannot make this print, so another slicer did.
STOOD_IN = "stood_in"

#: What a person passes to go back to Kiln picking.
NO_DEFAULT = frozenset({"none", "off", "auto", "automatic", "any", "kiln"})

_ENV = "KILN_SLICER_PATH"


@dataclass(frozen=True)
class Choice:
    """The slicer *info* (a :class:`kiln.slicer.SlicerInfo`) and *why* it is
    the one: :data:`NAMED`, :data:`DEFAULT`, :data:`PICKED` or
    :data:`STOOD_IN`.  *default* is the default a stand-in gave way for, as
    people call it; *by_env* says ``KILN_SLICER_PATH`` names the default;
    *note* is a sentence the person is owed beside it."""

    info: Any
    why: str
    default: str = ""
    by_env: bool = False
    note: str = ""

    @property
    def theirs(self) -> bool:
        """Whether the person chose it, by naming it or as their default."""
        return self.why in (NAMED, DEFAULT)

    @property
    def clause(self) -> str:
        """The slicer and why, to follow "sliced with"."""
        name = said_name(self.info)
        if self.why == NAMED:
            return f"{name}, as asked"
        if self.why == DEFAULT:
            return f"{name}, which `{_ENV}` names" if self.by_env else f"{name}, your default"
        if self.why == STOOD_IN:
            return f"{name}, because Kiln can't make this print with {self.default}, your default"
        return f"{name}, which Kiln picked"

    @property
    def said(self) -> str:
        """Which slicer made the slice and why, in one sentence."""
        return f"Sliced with {self.clause}. {self.note}".strip()

    def to_dict(self) -> dict[str, Any]:
        """The choice for a slice's reply: ``slicer`` (its one-word name, or
        ``None`` for a program Kiln does not know by name), ``name``,
        ``version``, ``why`` and ``said``."""
        return {
            "slicer": which(self.info), "name": said_name(self.info), "version": getattr(self.info, "version", None),
            "why": self.why, "said": self.said, **({"default": self.default} if self.default else {}),
        }


def _squash(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def read(asked: Any) -> str | None:
    """The slicer a person means by *asked* ("Bambu Studio", "orca"), as its
    key in :data:`SLICERS`; ``None`` when it names none of them."""
    words = re.findall(r"[a-z0-9]+", str(asked or "").lower())
    for spelled in ("".join(words), "".join(word for word in words if word not in _FILLER)):
        if spelled in SLICERS:
            return spelled
        if spelled in _ALSO_CALLED:
            return _ALSO_CALLED[spelled]
    return None


def which(info: Any) -> str | None:
    """Which slicer the installed program *info* is, as its key in
    :data:`SLICERS`, by its name, its file name or its version banner;
    ``None`` for a program that is none of them."""
    seen = [getattr(info, "name", ""), os.path.basename(getattr(info, "path", "") or ""), getattr(info, "version", "")]
    for text in map(_squash, seen):
        found = next((slicer for slicer in SLICERS if slicer in text), None)
        if found:
            return found
    return None


def said_name(info: Any) -> str:
    """The installed slicer *info* as people call it; a program Kiln does not
    know by its file name."""
    return SLICERS.get(which(info) or "") or os.path.basename(getattr(info, "path", "") or "") or "the slicer in use"


def _listed(names: Iterable[str], word: str = "and") -> str:
    names = list(names)
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {word} {names[-1]}" if names else ""


def installed() -> list[Any]:
    """The slicers on this computer, one entry for each, in the order Kiln
    picks one; their versions are not read (a slicer may have to be started
    for it)."""
    from kiln import slicer as _slicer

    found: dict[str, Any] = {}
    for path in _slicer.installed_slicer_paths():
        info = _slicer.SlicerInfo(path=path, name=_slicer.slicer_name(path))
        found.setdefault(which(info) or path, info)
    return list(found.values())


def _here(besides: str = "") -> str:
    """What is on this computer, for a refusal that names what is not."""
    names = [name for name in map(said_name, installed()) if name != besides]
    if not names:
        from kiln.slicer import install_advice

        return f"No slicer is installed where Kiln can find it. {install_advice()}"
    return f"On this computer: {_listed(names)}."


def _not_found(message: str) -> Exception:
    from kiln.slicer import SlicerNotFoundError

    return SlicerNotFoundError(message)


def _info(path: str) -> Any:
    from kiln import slicer as _slicer

    return _slicer.SlicerInfo(path=path, name=_slicer.slicer_name(path), version=_slicer._get_version(path))


def _looks_like_a_path(asked: str) -> bool:
    return os.sep in asked or "/" in asked or "\\" in asked or asked.startswith("~")


def look_up(asked: str) -> Any:
    """The slicer on this computer *asked* names: a slicer's plain name, or
    the path of its program.  Raises
    :class:`kiln.slicer.SlicerNotFoundError`, saying what is installed, when
    there is none; never answers with another."""
    from kiln import slicer as _slicer

    asked = str(asked).strip()
    program = os.path.expanduser(asked)
    if _slicer._runs(program):
        return _info(program)
    named = read(asked)
    if named is None:
        if _looks_like_a_path(asked):
            raise _not_found(f"There is no slicer Kiln can start at `{asked}`, so nothing was sliced. {_here()}")
        raise _not_found(
            f"Kiln doesn't slice with {asked}. It slices with {_listed(SLICERS.values(), 'or')}. {_here()}"
        )
    found = next((info for info in installed() if which(info) == named), None)
    if found is None:
        raise _not_found(
            f"{SLICERS[named]} isn't installed where Kiln can find it, so nothing was sliced. {_here()} "
            f"Name one of those, or install {SLICERS[named]} and ask again."
            if installed() else
            f"{SLICERS[named]} isn't installed where Kiln can find it, and neither is any other slicer, so nothing "
            f"was sliced. {_install_words()}"
        )
    return _info(found.path)


def _install_words() -> str:
    from kiln.slicer import install_advice

    return install_advice()


def default() -> str | None:
    """The slicer the person set as their default, as they set it (its key in
    :data:`SLICERS`, or a program's path); ``None`` when they set none."""
    from kiln.cli.config import saved_setting

    kept = saved_setting("slicer")
    return kept.strip() if isinstance(kept, str) and kept.strip() else None


def _the_default() -> Choice | None:
    """The person's default as it is on this computer now, or ``None`` when
    they have none.  Raises :class:`kiln.slicer.SlicerNotFoundError` when the
    one they set is no longer here."""
    from kiln import slicer as _slicer

    kept = default()
    if kept is not None:
        try:
            return Choice(look_up(kept), DEFAULT)
        except _slicer.SlicerNotFoundError:
            name = SLICERS.get(kept, f"`{kept}`")
            raise _not_found(
                f"{name} is your default slicer, and it isn't on this computer any more, so nothing was sliced. "
                f"{_here()} Name one for this slice, or set another as your default."
            ) from None
    named = os.environ.get(_ENV)
    if named and _slicer._runs(named):
        return Choice(_info(named), DEFAULT, by_env=True)
    return None


def choose(asked: str | None = None) -> Choice:
    """The slicer for one slice, and why it is the one.  *asked* is the
    slicer the person named for it, by name or by the path of its program.

    Raises :class:`kiln.slicer.SlicerNotFoundError` when the slicer they
    named, or the one they set as their default, is not on this computer,
    and when none is."""
    if asked and str(asked).strip():
        return Choice(look_up(asked), NAMED)
    theirs = _the_default()
    if theirs is not None:
        return theirs
    from kiln import slicer as _slicer

    for path in _slicer.installed_slicer_paths():
        named = os.environ.get(_ENV)
        note = f"`{_ENV}` names a program that isn't there." if named else ""
        return Choice(_info(path), PICKED, note=note)
    raise _not_found(_slicer._no_slicer_sentence())


def why(asked: str | None, info: Any) -> Choice:
    """Why *info*, which :func:`kiln.slicer.find_slicer` answered for *asked*,
    is the one: :func:`choose` without looking for a slicer again."""
    if asked and str(asked).strip():
        return Choice(info, NAMED)
    if default() is not None:
        return Choice(info, DEFAULT)
    named = os.environ.get(_ENV)
    if named and os.path.realpath(named) == os.path.realpath(getattr(info, "path", "") or ""):
        return Choice(info, DEFAULT, by_env=True)
    return Choice(info, PICKED, note=f"`{_ENV}` names a program that isn't there." if named else "")


def made_with(choice: Choice, info: Any) -> Choice:
    """*choice* once the slice is made with *info*: the same choice when it is
    the slicer chosen, a stand-in when the person's default gave way to it,
    and Kiln's own pick otherwise."""
    if getattr(info, "path", None) == getattr(choice.info, "path", None):
        return choice
    if choice.why == DEFAULT:
        return Choice(info, STOOD_IN, default=said_name(choice.info))
    return replace(choice, info=info)


def set_default(asked: str) -> dict[str, Any]:
    """Make *asked* the slicer every later slice uses when none is named, and
    say so: ``{"default", "name", "said"}``.  A word of :data:`NO_DEFAULT`
    goes back to Kiln picking.  Raises
    :class:`kiln.slicer.SlicerNotFoundError` when it is not on this computer,
    and :class:`ValueError` when the choice could not be saved."""
    from kiln.cli.config import save_setting

    if _squash(asked) in NO_DEFAULT:
        if not save_setting("slicer", None):
            raise ValueError("Kiln couldn't save that, so your default slicer is as it was.")
        return {"default": None, "name": None, "said": "Kiln picks the slicer for each print again."}
    info = look_up(asked)
    kept = which(info) if read(asked) is not None else info.path
    if not save_setting("slicer", kept):
        raise ValueError("Kiln couldn't save that, so your default slicer is as it was.")
    name = said_name(info)
    return {"default": kept, "name": name, "said": f"{name} is your default slicer now. Name another any time for one print."}
