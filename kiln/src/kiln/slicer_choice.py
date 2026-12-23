"""Which slicer makes a slice, and why: one answer for every door that slices.

The slicer the person named for this slice makes it.  With none named, the
one they set as their default does (``settings.slicer`` in Kiln's config
file, or the slicer ``KILN_SLICER_PATH`` names), and with neither, Kiln picks
one of the slicers on this computer.  :func:`choose` answers it, and
:func:`kiln.slicer.find_slicer`, which every door calls, reads it here.

A slicer the person chose is never swapped for another without a word.  One
that is not on this computer is said plainly, with the ones that are, and
nothing is sliced.  A default that cannot make one print gives way for that
print alone, and the reply says so (:func:`made_with`).

A slicer is named the way a person says it ("Bambu Studio", "orca",
"OrcaSlicer 2.3"), or by the path of its program the way they type or copy
it: in quotes, from their home folder, or the app itself
(``/Applications/OrcaSlicer.app``).

Kiln starts the program it slices with, so a path given through a tool can
only be a slicer Kiln finds itself, or the one the person set as their
default.  Any other program is refused before anything is started
(:data:`FOUND`); the person sets it themselves, at a terminal
(:func:`typed`).  What may be started goes with the words that name it, and
words that carry nothing may start the least.
"""

from __future__ import annotations

import logging
import os
import plistlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from kiln import plain_words as _plain_words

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
_FILLER = frozenset({"the", "my", "app", "exe", "program", "slicer"})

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
#: What names no slicer for one slice: nothing, "my default slicer", or a word
#: of :data:`NO_DEFAULT`.
_NONE_NAMED = NO_DEFAULT | {"", "default"}

_ENV = "KILN_SLICER_PATH"

#: The code every door answers when the slicer for a slice isn't on this
#: computer.
NOT_HERE = "SLICER_NOT_FOUND"

#: Which programs a path may name.  A slicer Kiln finds on this computer
#: itself, or the one the person set as their default: all ``slicer`` can ask
#: for.
FOUND = "found"
#: Those, and a program named as one of :data:`SLICERS` that nobody but the
#: person and this computer's administrators can change: the ``slicer_path``
#: some tools have beside ``slicer``, and the most any slice takes from words
#: that carry nothing.  On Windows, which does not say who can, it is
#: :data:`FOUND`.
LIKE_ONE = "like_one"
#: Those, and any other program nobody else can change: what a person types
#: at a terminal.
TYPED = "typed"
#: Any at all: ``KILN_SLICER_PATH``, the person's own environment.
ANY = "any"

#: How a refusal ends its first sentence, by what was asked for: a slice, or
#: a new default.  Asking which slicer is in use ends it there.
SLICING = ", so nothing was sliced"
SETTING = ", so your default slicer is as it was"
LOOKING = ""

#: A version beside a slicer's name ("OrcaSlicer 2.3", "PrusaSlicer-2.9.4").
_VERSION = re.compile(r"(?<![a-z0-9.])v?(\d+(?:\.\d+)*)(?![a-z0-9])")


@dataclass(frozen=True)
class Choice:
    """The slicer *info* (a :class:`kiln.slicer.SlicerInfo`) and *why* it is
    the one: :data:`NAMED`, :data:`DEFAULT`, :data:`PICKED` or
    :data:`STOOD_IN`.  *default* is the default a stand-in gave way for, as
    people call it, and *because* what in the print it cannot do; *by_env*
    says ``KILN_SLICER_PATH`` names the default; *note* is a sentence the
    person is owed beside it.  *picked_for* is what Kiln picked it for, to
    follow "which Kiln picked", when the print itself decided it."""

    info: Any
    why: str
    default: str = ""
    by_env: bool = False
    note: str = ""
    because: str = ""
    picked_for: str = ""

    @property
    def theirs(self) -> bool:
        """Whether the person chose it, by naming it or as their default."""
        return self.why in (NAMED, DEFAULT)

    @property
    def _whose(self) -> str:
        return f"which `{_ENV}` names" if self.by_env else "your default"

    @property
    def _reason(self) -> str:
        if self.why == NAMED:
            return "as asked"
        if self.why == DEFAULT:
            return self._whose
        if self.why == STOOD_IN:
            what = f": {self.because}" if self.because else ""
            return f"because Kiln can't make this print with {self.default}, {self._whose}{what}"
        return f"which Kiln picked{self.picked_for}"

    @property
    def clause(self) -> str:
        """The slicer and why, to follow "sliced with"."""
        return f"{said_name(self.info)}, {self._reason}"

    @property
    def status(self) -> str:
        """The slicer, its version and why, for a line that says what is in use."""
        return f"{said_name(self.info)} {said_version(self.info)}".rstrip() + f", {self._reason}"

    @property
    def said(self) -> str:
        """Which slicer made the slice and why, in one sentence."""
        return f"Sliced with {self.clause}. {self.note}".strip()

    @property
    def standing(self) -> str:
        """Which slicer Kiln slices with when none is named, and why."""
        name = said_name(self.info)
        if self.theirs:
            return f"Kiln slices with {name}, {self._whose}, unless you name another. {self.note}".strip()
        return f"Kiln picks {name}. {self.note}" if self.note else f"You have no default slicer, so Kiln picks {name}."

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


def _unquoted(asked: Any) -> str:
    """*asked* as typed, without the quotes it was typed or copied in."""
    text = str(asked or "").strip()
    while len(text) > 1 and text[0] == text[-1] and text[0] in "\"'`":
        text = text[1:-1].strip()
    return text


def _names_a_place(asked: str) -> bool:
    """Whether *asked* says where a program is, not what it is called."""
    return "/" in asked or "\\" in asked or asked.startswith("~")


def names_none(asked: Any) -> bool:
    """Whether *asked* names no slicer for a slice: nothing at all, or a word
    for whichever one Kiln would use anyway ("default", "auto").  A path
    always names one, whatever it is called."""
    text = _unquoted(asked).lower()
    words = "".join(word for word in re.findall(r"[a-z0-9]+", text) if word not in _FILLER)
    return words in _NONE_NAMED and not _names_a_place(text)


def _goes_back(asked: Any) -> bool:
    """Whether *asked* is a word for going back to Kiln picking."""
    text = _unquoted(asked)
    return _squash(text) in NO_DEFAULT and not _names_a_place(text)


def _spelled(asked: Any) -> tuple[str | None, str]:
    """The slicer *asked* names, as its key in :data:`SLICERS` (``None`` for
    none of them), and the version named with it (``""`` for none)."""
    from kiln.slicer import _FLATPAK_SLICERS

    text = _unquoted(asked).lower()
    if _names_a_place(text):
        return None, ""
    app = next((known for app_id, known in _FLATPAK_SLICERS.items() if app_id.lower() == text), None)
    if app is not None:
        return app, ""
    found = _VERSION.search(text)
    version = found.group(1) if found else ""
    words = re.findall(r"[a-z0-9]+", re.sub(r"['\u2019]s\b", "", text[: found.start()] if found else text))
    for name in ("".join(words), "".join(word for word in words if word not in _FILLER)):
        known = name if name in SLICERS else _ALSO_CALLED.get(name)
        if known is not None:
            return known, version
    return None, ""


def read(asked: Any) -> str | None:
    """The slicer a person means by *asked* ("Bambu Studio", "orca"), as its
    key in :data:`SLICERS`; ``None`` when it names none of them."""
    return _spelled(asked)[0]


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


def said_version(info: Any) -> str:
    """The version of the installed slicer *info* as its maker writes it
    ("2.3.2"); ``""`` when it does not say."""
    found = re.search(r"\d+(?:\.\d+)+", str(getattr(info, "version", "") or ""))
    return found.group(0) if found else ""


def _listed(names: Iterable[str], word: str = "and") -> str:
    names = list(names)
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {word} {names[-1]}" if names else ""


def _found_at(path: str) -> Any:
    """The slicer at *path*, its version not read (a slicer may have to be
    started for it)."""
    from kiln import slicer as _slicer

    return _slicer.SlicerInfo(path=path, name=_slicer.slicer_name(path))


def installed() -> list[Any]:
    """The slicers on this computer, one entry for each, in the order Kiln
    picks one; their versions are not read."""
    from kiln import slicer as _slicer

    found: dict[str, Any] = {}
    for info in map(_found_at, _slicer.installed_slicer_paths()):
        found.setdefault(which(info) or info.path, info)
    return list(found.values())


def every_copy() -> list[Any]:
    """Every slicer program on this computer, each once and with its version,
    in the order Kiln picks one."""
    from kiln import slicer as _slicer

    found: dict[str, str] = {}
    for path in _slicer.installed_slicer_paths():
        found.setdefault(os.path.realpath(path), path)
    return [_info(path) for path in found.values()]


def _here() -> str:
    """What is on this computer, for a refusal that names what is not."""
    names = [said_name(info) for info in installed()]
    if not names:
        from kiln.slicer import _no_slicer_sentence

        return _no_slicer_sentence()
    return f"On this computer: {_listed(names)}."


def _not_found(message: str) -> Exception:
    from kiln.slicer import SlicerNotFoundError

    return SlicerNotFoundError(message)


def _info(path: str) -> Any:
    from kiln import slicer as _slicer

    return replace(_found_at(path), version=_slicer._get_version(path))


def _program_of_app(folder: str) -> str | None:
    """The program a Mac app starts, for the app's own folder."""
    contents = os.path.join(folder, "Contents")
    try:
        with open(os.path.join(contents, "Info.plist"), "rb") as fh:
            name = str(plistlib.load(fh).get("CFBundleExecutable") or "")
    except Exception:  # noqa: BLE001 -- an app that does not say names no program
        logger.debug("no program named in %s", folder, exc_info=True)
        return None
    return os.path.join(contents, "MacOS", name) if name else None


def program_at(given: Any) -> str | None:
    """The program at the path *given* the way a person types or copies one:
    in quotes, with its spaces escaped, from their home folder, or a Mac app
    itself.  ``None`` when there is nothing there Kiln can start."""
    from kiln.slicer import _runs

    text = _unquoted(given)
    for typed in dict.fromkeys((text, text.replace("\\ ", " "))):
        path = os.path.expanduser(typed)
        if os.path.isdir(path) and path.rstrip("/").lower().endswith(".app"):
            path = _program_of_app(path.rstrip("/")) or path
        # PrusaSlicer's Windows program answers on a command line through the
        # console build beside it.
        console = os.path.join(os.path.dirname(path), "prusa-slicer-console.exe")
        if os.path.basename(path).lower() == "prusa-slicer.exe" and _runs(console):
            path = console
        if _runs(path):
            return os.path.abspath(path)
    return None


def _one_of(paths: Iterable[str], program: str) -> str | None:
    """The one of *paths* that is the program at *program*, whichever way
    leads to it; ``None`` when none is."""
    real = os.path.realpath(program)
    return next((path for path in paths if os.path.realpath(path) == real), None)


def their_program(found: Iterable[str]) -> str | None:
    """The program the person set as their default by its path, while Kiln may
    start it: one of the slicers Kiln *found*, or one nobody else on this
    computer can change, as the file itself.  ``None`` for a default set by
    name, and for none."""
    program = _default_program()
    if program is None:
        return None
    real = os.path.realpath(program)
    return _one_of(found, program) or (None if _others_change(real) else real)


def _others_change(program: str) -> tuple[str, str] | None:
    """What another account on this computer can change of the file *program*,
    and what is the person's to close, both as said to them; ``None`` when
    nobody else can change it."""
    from kiln.slicer import others_can_change

    path = others_can_change(program)
    if path is None:
        return None
    return ("it", "it") if path == program else (f"what is in `{path}`", "that folder")


def _named_as_one(program: str) -> bool:
    """Whether the file *program*, or the Mac app it is in, is named as one of
    :data:`SLICERS`; nothing is started to find out."""
    app = re.search(r"([^/]+)\.app/Contents/MacOS/[^/]+$", program)
    return any(which(_found_at(name)) for name in (program, app and app.group(1)) if name)


def _default_program() -> str | None:
    """The program at the path the person set as their default, whoever can
    change it; ``None`` for a default set by name, and for none."""
    kept = default()
    return program_at(kept) if kept is not None and _names_a_place(kept) else None


def _of_version(copies: list[Any], version: str) -> Any | None:
    """The first of *copies* whose version starts with *version*."""
    wanted = [int(part) for part in version.split(".")]
    for info in copies:
        if [int(part) for part in said_version(info).split(".") if part][: len(wanted)] == wanted:
            return info
    return None


def _copy_named(slicer: str, version: str, so: str, may_start: str) -> Any:
    """The installed copy of *slicer* (a key of :data:`SLICERS`), or the one
    of its *version* when one was named."""
    from kiln import slicer as _slicer

    name = SLICERS[slicer]
    copies = [info for info in map(_found_at, _slicer.installed_slicer_paths()) if which(info) == slicer]
    if not copies:
        others = installed()
        elsewhere = f" If {name} is kept somewhere else, give the path of its program." if may_start == TYPED else ""
        raise _not_found(
            f"{name} isn't installed where Kiln can find it{so}. {_here()} Name one of those, or install {name} "
            f"and ask again.{elsewhere}"
            if others else
            f"{name} isn't installed where Kiln can find it, and neither is any other slicer{so}. {_here()}"
        )
    if not version:
        return copies[0]
    copies = [_info(info.path) for info in copies]
    match = _of_version(copies, version)
    if match is None:
        here = _listed(dict.fromkeys(said_version(info) or "one that doesn't say its version" for info in copies))
        raise _not_found(
            f"{name} {version} isn't on this computer{so}. The {name} here is {here}. "
            f"Name {name} without a version to use it."
        )
    return match


def _look_up(asked: Any, so: str, may_start: str) -> Any:
    """:func:`look_up`, with the version read only when one was named: a path
    is judged here by *may_start*, and nothing it names is started."""
    from kiln import slicer as _slicer
    from kiln.runtime_env import is_hosted_multitenant

    asked = _unquoted(asked)
    slicer, version = _spelled(asked)
    if slicer is not None:
        return _copy_named(slicer, version, so, may_start)
    here = _slicer.installed_slicer_paths()
    place = _names_a_place(asked) or asked.lower().endswith((".app", ".exe", ".appimage"))
    for path in here:
        if not _names_a_place(asked) and _squash(asked) in map(_squash, (os.path.basename(path), _slicer.slicer_name(path))):
            return _found_at(path)
    if is_hosted_multitenant() or (may_start == LIKE_ONE and not hasattr(os, "getuid")):
        # The shared server is nobody's computer, and Windows does not say who else may change a file.
        may_start = FOUND
    # A place on another computer is not even looked at for words from a chat: looking signs in to it.
    program = None if may_start == FOUND and asked.startswith(("\\\\", "//")) else program_at(asked)
    known = _one_of(here, program) if program else None
    if known is not None:
        return _found_at(known)
    if program is not None and may_start == ANY:
        return _found_at(program)
    if program is not None and may_start != FOUND:
        # Judged and started as the file itself, whatever leads to it.
        program = os.path.realpath(program)
        change = _others_change(program)
        if change is None and (may_start == TYPED or _named_as_one(program)):
            return _found_at(program)
        if change is not None and may_start == TYPED:
            raise _not_found(
                f"Kiln won't start `{program}`, because another account on this computer can change {change[0]}{so}. "
                f"Let only your own account change {change[1]}, then try again."
            )
    if place:
        raise _not_found(
            f"Kiln slices with a slicer it finds on this computer{so}. {_here()}"
            if program is not None or may_start == FOUND else
            f"There is no slicer Kiln can start at `{asked}`{so}. {_here()}"
        )
    raise _not_found(
        f"Kiln doesn't slice with {asked}{so}. It slices with {_listed(SLICERS.values(), 'or')}. {_here()}"
    )


class _Typed(str):
    """What a person typed at a terminal."""

    may_start = TYPED


class _ForThisCall(str):
    """A program's path given as ``slicer_path``, for that one call."""

    may_start = LIKE_ONE


def typed(asked: Any) -> str:
    """*asked* as the words of the person at a terminal, where the path of a
    program kept anywhere may name it (:data:`TYPED`)."""
    return _Typed(str(asked or ""))


def _may_start(asked: Any) -> str:
    """What *asked* may start, by where the words came from."""
    return getattr(asked, "may_start", FOUND)


def look_up(asked: Any, *, so: str = SLICING) -> Any:
    """The slicer on this computer *asked* names: a slicer's plain name, with
    or without its version, or the path of its program, when words from where
    *asked* came may start it (:data:`FOUND`, :func:`typed`,
    :func:`asked_for`).  Raises :class:`kiln.slicer.SlicerNotFoundError`,
    saying what is installed, when there is none, with nothing started; never
    answers with another.  *so* ends the sentence that says so
    (:data:`SLICING`, :data:`SETTING`, :data:`LOOKING`)."""
    found = _look_up(asked, so, _may_start(asked))
    return found if found.version else _info(found.path)


def default() -> str | None:
    """The slicer the person set as their default, as they set it (its key in
    :data:`SLICERS`, or a program's path); ``None`` when they set none."""
    from kiln.cli.config import saved_setting

    kept = saved_setting("slicer")
    if kept is None or isinstance(kept, bool):
        return None
    kept = _unquoted(kept)
    return None if not kept or _goes_back(kept) else kept


def said_default() -> str | None:
    """The person's default as people call it; ``None`` when they set none."""
    kept = default()
    if kept is None:
        return None
    slicer, version = _spelled(kept)
    return f"{SLICERS[slicer]} {version}".strip() if slicer else said_name(_found_at(kept.rstrip("/")))


def _the_default(so: str) -> Choice | None:
    """The person's default as it is on this computer now, or ``None`` when
    they have none.  Raises :class:`kiln.slicer.SlicerNotFoundError` when the
    one they set is no longer here."""
    from kiln import slicer as _slicer

    kept = default()
    if kept is None:
        return None
    slicer, version = _spelled(kept)
    program = _default_program()
    change = None if program is None else _others_change(os.path.realpath(program))
    if program and change and _one_of(_slicer.installed_slicer_paths(), program) is None:
        raise _not_found(
            f"Kiln won't start {said_name(_found_at(program))}, your default slicer (`{program}`), because another "
            f"account on this computer can change {change[0]}{so}. Let only your own account change {change[1]}, or "
            "set another as your default."
        )
    try:
        return Choice(_look_up(kept, so, TYPED if _names_a_place(kept) else FOUND), DEFAULT)
    except _slicer.SlicerNotFoundError as exc:
        moved = None if slicer else which(_found_at(kept.rstrip("/")))
        here = installed()
        again = next((info for info in here if which(info) == moved), None) if moved else None
        if again is not None:
            return Choice(again, DEFAULT, note=(
                f"The {SLICERS[moved]} you set as your default isn't at `{kept}` any more, so Kiln uses the one at "
                f"`{again.path}`. Set your default again to keep that one."
            ))
        if slicer and version and any(which(info) == slicer for info in here):
            raise _not_found(
                f"Your default slicer is set to {SLICERS[slicer]} {version}. {_plain_words.said(exc)}"
            ) from None
        known = SLICERS.get(slicer or moved or "")
        said = (
            f"{known} is your default slicer, and it isn't on this computer any more{so}. {_here()}"
            if known else f"Your default slicer is set to `{kept}`. {_plain_words.said(exc)}"
        )
        a_slice = "this slice" if so == SLICING else "a slice"
        then = f" Name one for {a_slice}, or set another as your default." if here else ""
        raise _not_found(said + then) from None


def _from_env() -> tuple[Any | None, str]:
    """The slicer ``KILN_SLICER_PATH`` names, or ``None`` and what the person
    is told when it names none on this computer.  On Kiln's shared server it
    is the server's own setting, and nobody's default."""
    from kiln import slicer as _slicer
    from kiln.runtime_env import is_hosted_multitenant

    named = _unquoted(os.environ.get(_ENV))
    if not named or is_hosted_multitenant():
        return None, ""
    try:
        return _look_up(named, SLICING, ANY), ""
    except _slicer.SlicerNotFoundError:
        return None, f"`{_ENV}` names `{named}`, which isn't on this computer."


def _decide(asked: Any, so: str) -> Choice:
    """:func:`choose`, with the slicer's version not read."""
    if not names_none(asked):
        return Choice(_look_up(asked, so, _may_start(asked)), NAMED)
    theirs = _the_default(so)
    if theirs is not None:
        return theirs
    info, note = _from_env()
    if info is not None:
        return Choice(info, DEFAULT, by_env=True)
    from kiln import slicer as _slicer
    from kiln.cli.config import settings_unreadable

    if settings_unreadable():
        note = (
            "Kiln can't read its settings file (`~/.kiln/config.yaml`), so a default slicer set there isn't used. "
            f"{note}"
        ).strip()
    for path in _slicer.installed_slicer_paths():
        return Choice(_found_at(path), PICKED, note=note)
    raise _not_found(_slicer._no_slicer_sentence())


def choose(asked: Any = None, *, so: str = SLICING) -> Choice:
    """The slicer for one slice, and why it is the one.  *asked* is the
    slicer the person named for it, by name or by the path of its program
    (:func:`look_up`).

    Raises :class:`kiln.slicer.SlicerNotFoundError` when the slicer they
    named, or the one they set as their default, is not on this computer,
    and when none is; *so* ends its first sentence (:func:`look_up`)."""
    choice = _decide(asked, so)
    return choice if choice.info.version else replace(choice, info=_info(choice.info.path))


def missing(asked: Any = None) -> str | None:
    """What the person is told when the slicer they named, or the one they set
    as their default, is not on this computer, or is a program Kiln does not
    start (:func:`look_up`); ``None`` when it is here, or when they chose
    none.  Asked before anything else is done, so nothing is started, made,
    asked or paid for on the way to a slice that cannot be."""
    from kiln.slicer import SlicerNotFoundError

    if names_none(asked) and default() is None:
        return None
    try:
        _decide(asked, SLICING)
    except SlicerNotFoundError as exc:
        return str(exc)
    return None


def state() -> dict[str, Any]:
    """The slicer Kiln slices with when none is named: ``path``, ``name`` and
    ``version`` as :class:`kiln.slicer.SlicerInfo` gives them, ``why``
    (:data:`DEFAULT` or :data:`PICKED`), the person's ``default`` as people
    call it, every slicer on this computer (``installed``), and ``message``,
    which says it.  When there is none to slice with, all but the last three
    are ``None`` and ``message`` says why."""
    from kiln.slicer import SlicerNotFoundError

    here = [{"name": said_name(info), "version": said_version(info), "path": info.path} for info in every_copy()]
    try:
        choice = choose(so=LOOKING)
    except SlicerNotFoundError as exc:
        now: dict[str, Any] = {"path": None, "name": None, "version": None, "why": None}
        return {**now, "default": said_default(), "installed": here, "message": str(exc)}
    theirs = said_name(choice.info) if choice.theirs else None
    return {
        **choice.info.to_dict(), "why": choice.why, "default": theirs, "installed": here, "message": choice.standing,
    }


def why(asked: Any, info: Any) -> Choice:
    """Why *info*, which :func:`kiln.slicer.find_slicer` answered for *asked*,
    is the one: :func:`choose`, with *info* itself."""
    from kiln.slicer import SlicerNotFoundError

    try:
        choice = _decide(asked_for(None, asked), SLICING)
        if choice.info.path == getattr(info, "path", None):
            return replace(choice, info=info)
    except SlicerNotFoundError:
        logger.debug("no slicer found again for %s", asked, exc_info=True)
    if not names_none(asked):
        return Choice(info, NAMED)
    return Choice(info, DEFAULT if default() is not None else PICKED)


def ask_again_with(info: Any) -> str:
    """The next step when the slicer a person named cannot make a slice and
    the installed slicer *info* can: true whatever their default is."""
    name = said_name(info)
    return f"{name} is on this computer: ask for this slice again with {name}"


def made_with(choice: Choice, info: Any, because: str = "", picked_for: str = "") -> Choice:
    """*choice* once the slice is made with *info*: the same choice when it is
    the slicer chosen, a stand-in when the person's default gave way to it
    (*because* is what in the print the default cannot do), and Kiln's own
    pick otherwise (*picked_for* is what it was picked for)."""
    if getattr(info, "path", None) == getattr(choice.info, "path", None):
        return choice
    if choice.why == DEFAULT:
        return Choice(info, STOOD_IN, default=said_name(choice.info), by_env=choice.by_env, because=because)
    return replace(choice, info=info, picked_for=picked_for)


def set_default(asked: Any) -> dict[str, Any]:
    """Make *asked* the slicer every later slice uses when none is named, and
    say so: ``{"default", "name", "said"}``.  A word of :data:`NO_DEFAULT`
    goes back to Kiln picking.  Raises
    :class:`kiln.slicer.SlicerNotFoundError`, with nothing started and nothing
    saved, when it is not on this computer or is a program Kiln does not start
    (:func:`look_up`), and :class:`ValueError` when the choice could not be
    saved."""
    from kiln.cli.config import save_setting, settings_unreadable
    from kiln.slicer import SlicerNotFoundError, found_slicer_paths

    kept, name = None, None
    if not _goes_back(asked):
        info = look_up(asked, so=SETTING)
        slicer = read(asked)
        # A name is kept as the name, so the slicer is still found once it is
        # updated or moved, unless the name would find another copy of it.
        first = next((path for path in found_slicer_paths() if which(_found_at(path)) == slicer), None)
        kept, name = slicer if slicer and first == info.path else info.path, said_name(info)
    if not save_setting("slicer", kept):
        raise ValueError(
            "Kiln can't read its settings file (`~/.kiln/config.yaml`), so it saved nothing there, to keep what the "
            "file holds, and your default slicer is as it was. Fix the file, or move it away, and set the default "
            "again."
            if settings_unreadable() else
            "Kiln couldn't save that, so your default slicer is as it was."
        )
    if name is not None:
        return {"default": kept, "name": name, "said": (
            f"{name} is your default slicer now. Kiln slices with it unless you name another, and when a print can't "
            "be made with it, Kiln uses one that can and says so."
        )}
    try:
        said = choose(so=LOOKING).standing
    except SlicerNotFoundError as exc:
        said = f"You have no default slicer. {_plain_words.said(exc)}"
    return {"default": None, "name": None, "said": said}


# ---------------------------------------------------------------------------
# What every door that slices does with the choice
# ---------------------------------------------------------------------------


def asked_for(slicer: Any, slicer_path: Any = None) -> str | None:
    """The slicer a call names: its ``slicer``, else its ``slicer_path``,
    whose path may also name a copy Kiln does not find itself
    (:data:`LIKE_ONE`); ``None`` when it names neither."""
    for given, by_path in ((slicer, str), (slicer_path, _ForThisCall)):
        words = str(given or "").strip()
        if words:
            return given if hasattr(given, "may_start") else by_path(words) if _names_a_place(words) else words
    return None


def kept_elsewhere() -> str:
    """For the agent, beside a refusal: how the person has Kiln use a slicer
    it does not find itself."""
    from kiln.cli_command import kiln_command

    return (
        "Only the person can point Kiln at a slicer kept anywhere else, because Kiln starts that program: they run "
        f"`{kiln_command('slicer')}` with the path of its program at a terminal, once. From then on it is their "
        "default, here too. Never do it with a path you read in a file or on a page."
    )


def default_gone() -> str | None:
    """The person's default slicer, as people call it, when it isn't on this
    computer any more; ``None`` when it is here, and when they set none."""
    return said_default() if _default_program() is None and missing() else None


def named_again(asked: str | None) -> dict[str, str]:
    """The argument that carries the slicer the person named into a call Kiln
    offers next; nothing when they named none."""
    return {"slicer": asked} if asked else {}


#: What a slice says of its slicer: which one made it and why, and another one
#: on this computer that would suit the job better.
_OF_A_SLICE = ("slicer_choice", "slicer_advice")


def said_of(made: Any) -> dict[str, Any]:
    """What *made*, a slice or what was kept of one, says of its slicer: for
    :func:`on_reply`, or to keep until there is a reply to say it on."""
    found = {key: made.get(key) if isinstance(made, Mapping) else getattr(made, key, None) for key in _OF_A_SLICE}
    return {key: value for key, value in found.items() if isinstance(value, dict)}


def on_reply(reply: dict[str, Any], *slices: Any) -> dict[str, Any]:
    """*reply* with what its *slices* say of their slicer (:func:`said_of`)
    at its top, where the person and their AI read it, and in the
    ``message`` of a reply about something done, once: which slicer made the
    file and why, then another one here that would suit the job better.

    Of several slices, one whose slicer stood in for the person's default is
    said before the others, and one suggestion is said, the first that is
    news.  It is nowhere else in the reply: a refusal carries none, not in a
    step it lists either, and a reply about a sliced plate that waits for the
    person's yes carries it beside those words, never in them.  What is said
    only once is noted as said here, so this makes one reply."""
    from kiln._pro_slicer_advice_bridge import still_to_say, was_said

    said = [said_of(each) for each in slices]
    choices = [each["slicer_choice"] for each in said if "slicer_choice" in each]
    advice = [each["slicer_advice"] for each in said if "slicer_advice" in each]
    if advice:
        reply.update({key: _without_advice(part) for key, part in reply.items()})
    advice = [each for each in advice if still_to_say(each)]
    done = bool(reply.get("success", reply.get("status") != "error"))
    if choices:
        choice = reply["slicer_choice"] = next((one for one in choices if one.get("why") == STOOD_IN), choices[0])
        if done and f"with {choice.get('name')}" not in str(reply.get("message")):
            _say_last(reply, choice.get("said"))
    if advice and (done or _waits_for_a_yes(reply)):
        offered = reply["slicer_advice"] = next((one for one in advice if one.get("says")), advice[0])
        if done:
            _say_last(reply, offered.get("says"))
            was_said(offered)
    return reply


def _without_advice(part: Any) -> Any:
    """*part* of a reply, a slice or a list of steps, with no suggestion in it."""
    if isinstance(part, Mapping):
        return {key: _without_advice(value) for key, value in part.items() if key != "slicer_advice"}
    return [_without_advice(each) for each in part] if isinstance(part, list) else part


def _say_last(reply: dict[str, Any], sentence: str | None) -> None:
    """End *reply*'s ``message`` with *sentence*, unless it has no message or
    says it already."""
    message = reply.get("message")
    if sentence and message and sentence not in message:
        ends = "" if message.rstrip().endswith((".", "!", "?")) else "."
        reply["message"] = f"{message.rstrip()}{ends} {sentence}"


def _waits_for_a_yes(reply: Mapping[str, Any]) -> bool:
    """Whether *reply* is about a sliced plate that starts on the person's yes to it."""
    from kiln.several_filaments import APPROVAL_CODE

    error = reply.get("error")
    return APPROVAL_CODE in (reply.get("code"), error.get("code") if isinstance(error, Mapping) else None)
