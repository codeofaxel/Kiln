"""A file named the way a person names one.

Two things a person types that the file system does not take:

* ``~/Downloads/whistle.3mf``: a path starting at their home folder.
  :func:`in_full` writes it in full, once, before any tool or gate reads the
  arguments, so every door sees the same path.
* ``whistle.3mf``: a name with no folder.  Kiln never opens a file it had to
  guess at.  When a call fails because no file is where it was told,
  :func:`say_where` adds a ``hint`` naming the files of that name in the
  person's Downloads, Desktop and Documents (:func:`kiln.found_models.files_called`),
  and the person says which.

Only the computer the person is at is read: on Kiln's shared servers neither
runs, whoever calls.
Only the names in those three folders are read, never a folder inside them,
and no file is opened.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from kiln.found_models import NAMED_FOLDERS, files_called
from kiln.runtime_env import is_hosted_multitenant

#: The reply key for the files :func:`say_where` names.
FOUND_KEY = "files_with_that_name"

_AT_HOME = ("~/", "~\\")
#: An argument whose name says it holds a place on a computer.
_NAMED_FOR_A_PLACE = re.compile(
    r"(?:^|_)(?:path|file|dir|directory|folder|image|photo|picture|font|output|dest)s?(?:_[ab])?$"
)
#: An argument, or a whole tool, that names a file held by the printer.
_ON_THE_PRINTER = re.compile(r"(?:^|_)remote_")
_PRINTER_TOOLS = frozenset({"delete_file", "fetch_from_printer"})
#: What a reply says of a file the printer holds.
_SAID_OF_THE_PRINTER = re.compile(r"\bon (?:the|your|its|this) printer\b", re.IGNORECASE)
#: An argument that says where to write.  A file already there under that
#: name is never the one meant.
_WHERE_TO_WRITE = re.compile(r"(?:^|_)(?:output|out|dest|destination|save|export|dir|directory|folder)(?:_|s?$)")
#: The kinds of file a person hands Kiln by name.
_FILE_KINDS = frozenset({
    ".3mf", ".stl", ".obj", ".step", ".stp", ".glb", ".gltf", ".ply", ".gcode", ".scad",
    ".png", ".jpg", ".jpeg", ".svg", ".pdf",
})
#: What a reply says of a missing file without naming it.
_FILE_NOT_THERE = re.compile(
    r"\bfiles? (?:(?:was |is )?not|wasn't|isn't) found|no such file|"
    r"\bfile (?:does not|doesn't) exist",
    re.IGNORECASE,
)
#: What a reply says of it beside its name.
_NOT_THERE = re.compile(
    r"not found|n't found|no such file|no file|does(?: not|n't) exist|could(?: not|n't) find|isn't there|not on this computer",
    re.IGNORECASE,
)


def _is_place(name: str) -> bool:
    return bool(_NAMED_FOR_A_PLACE.search(name)) and not _ON_THE_PRINTER.search(name)


def _one_in_full(value: str, name: str) -> str:
    """*value* in full when it starts at the home folder and either its
    argument is named for a place or a file is there; else as typed, so a
    note or a password that starts the same way is left alone."""
    if not value.startswith(_AT_HOME) or "\n" in value or _ON_THE_PRINTER.search(name):
        return value
    full = os.path.expanduser(value)
    return full if _is_place(name) or os.path.isfile(full) else value


def _rewritten(read: Any, full: Any) -> Iterator[tuple[str, str]]:
    """Each string of *read* that differs in *full*, the same value in full."""
    if isinstance(read, str):
        if read != full:
            yield read, full
    elif isinstance(read, dict):
        for key, value in read.items():
            yield from _rewritten(value, full[key])
    elif isinstance(read, list):
        for value, other in zip(read, full, strict=True):
            yield from _rewritten(value, other)


def _within(value: Any, name: str) -> Any:
    if isinstance(value, str):
        if value.lstrip()[:1] in ("[", "{") and any(f'"{mark}' in value for mark in ("~/", "~\\\\")):
            # A list of files some tools take as one string.
            try:
                read = json.loads(value)
            except ValueError:
                return value
            # Only the paths change: the rest of the text stays as written.
            for typed, full in dict(_rewritten(read, _within(read, name))).items():
                for plain in (True, False):
                    value = value.replace(
                        json.dumps(typed, ensure_ascii=plain), json.dumps(full, ensure_ascii=plain),
                    )
            return value
        return _one_in_full(value, name)
    if isinstance(value, dict):
        return {k: _within(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_within(v, name) for v in value]
    return value


def in_full(arguments: Any, tool: str = "") -> Any:
    """*arguments* with every path that starts at the home folder written in
    full.  Anything else, a bare name included, is left as it was typed, and
    so is what a *tool* about the printer's own files is given.  On
    Kiln's shared servers nothing is: the home folder there is nobody's."""
    if is_hosted_multitenant() or not isinstance(arguments, dict) or tool in _PRINTER_TOOLS:
        return arguments
    return _within(arguments, "")


def words_in_full(words: list[str]) -> list[str]:
    """The words of a command line with the home folder written in full where
    a shell leaves it: ``--output=~/part.gcode``, or a quoted path to
    something that is there."""
    out = []
    for word in words:
        option, equals, value = word.partition("=")
        if equals and option.startswith("--"):
            out.append(f"{option}={_one_in_full(value, option.lstrip('-').replace('-', '_'))}")
        else:
            out.append(_one_in_full(word, ""))
    return out


def _named_files(arguments: Any, name: str = "") -> Iterator[str]:
    """Every file *arguments* names to be read that is not where it says."""
    if isinstance(arguments, str):
        if arguments.lstrip()[:1] == "[":
            with contextlib.suppress(ValueError):
                yield from _named_files(json.loads(arguments), name)
        elif (
            _is_place(name) and not _WHERE_TO_WRITE.search(name) and "\n" not in arguments
            and Path(arguments).suffix.lower() in _FILE_KINDS and not os.path.exists(arguments)
        ):
            yield arguments
    elif isinstance(arguments, dict):
        for key, value in arguments.items():
            yield from _named_files(value, str(key))
    elif isinstance(arguments, list):
        for value in arguments:
            yield from _named_files(value, name)


def _texts(reply: Any) -> Iterator[str]:
    if isinstance(reply, str):
        yield reply
    elif isinstance(reply, dict):
        for value in reply.values():
            yield from _texts(value)
    elif isinstance(reply, (list, tuple)):
        for value in reply:
            yield from _texts(value)


def _says_missing(reply: dict[str, Any], file_name: str) -> bool:
    """Whether *reply* is a failure that says the file called *file_name* is
    not on this computer."""
    if reply.get("success") is True or reply.get("ok") is True:
        return False
    if any(_SAID_OF_THE_PRINTER.search(text) for text in _texts(reply)):
        return False
    error = reply.get("error")
    codes = (reply.get("code"), error.get("code") if isinstance(error, dict) else None)
    return "FILE_NOT_FOUND" in codes or any(
        _FILE_NOT_THERE.search(text) or (file_name in text and _NOT_THERE.search(text)) for text in _texts(reply)
    )


def _sentence(file_name: str, found: list[str], unread: list[str]) -> str:
    from kiln.plain_words import listed

    if len(found) == 1:
        said = (
            f"There is a file of that name at `{found[0]}`. Kiln has not opened it: "
            "if it is the one, ask again with that path."
        )
    elif found:
        said = (
            f"There are {len(found)} files of that name, newest first: "
            f"{listed([f'`{p}`' for p in found], last='and', quoted=False)}. Kiln has not opened any of them: "
            "ask again with the path of the one you mean."
        )
    else:
        looked = [f for f in NAMED_FOLDERS.values() if f not in unread]
        where = f" It is not in {listed(looked, quoted=False)} either." if looked else ""
        said = (
            f"Kiln needs to know which folder `{file_name}` is in.{where} "
            f"Give its path, like `~/Downloads/{file_name}`."
        )
    if unread:
        said += f" This computer did not let Kiln look in {listed(unread, quoted=False)}."
    return said


def say_where(tool: str, arguments: Any, reply: Any) -> Any:
    """*reply* with a ``hint`` saying where the file it could not find may
    be, or *reply* unchanged when it is not about a missing file.  On Kiln's
    shared servers no folder is looked in or named."""
    if is_hosted_multitenant() or not isinstance(reply, dict) or tool in _PRINTER_TOOLS:
        return reply
    for asked in dict.fromkeys(_named_files(arguments)):
        file_name = re.split(r"[\\/]", asked)[-1]
        if not _says_missing(reply, file_name):
            continue
        found, unread = files_called(file_name)
        own = reply.get("hint")
        said = _sentence(file_name, found, unread)
        return {
            **reply,
            "hint": f"{own} {said}" if isinstance(own, str) and own else own or said,
            **({FOUND_KEY: found} if found else {}),
        }
    return reply


def command_words() -> list[str] | None:
    """This process's command line with :func:`words_in_full` applied, or
    ``None`` when nothing changes.  Windows is left to click, which writes
    in full a word that starts at the home folder."""
    if os.name == "nt":
        return None
    words = sys.argv[1:]
    full = words_in_full(words)
    return full if full != words else None
