"""The line a person types to run a Kiln command on this computer.

Kiln often runs without a ``kiln`` on the person's PATH: a plugin starts it
through uvx, or it lives in a virtualenv nobody activated.  A message telling
them to run ``kiln accept-terms`` then names a command their terminal does not
have, on the first thing a new install asks of them.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

# Set by the program that launches Kiln when it knows the right command better
# than Kiln can guess, e.g. "uvx --from kiln3d==1.5.0 kiln".
CLI_ENV = "KILN_CLI"

_ON_WINDOWS = os.name == "nt"


def _quoted(path: str) -> str:
    """A path quoted the way this computer's shell reads it."""
    return subprocess.list2cmdline([path]) if _ON_WINDOWS else shlex.quote(path)


# What needs no quotes in cmd, PowerShell or sh.
_BARE_WORD = re.compile(r"[A-Za-z0-9_@%+=:,./\\-]+" if _ON_WINDOWS else r"[A-Za-z0-9_@%+=:,./-]+")


def shell_line(words: Sequence[str]) -> str:
    """*words*, a command Kiln would run, as the one line that runs it when
    pasted into this computer's shell."""
    return " ".join(
        word if _BARE_WORD.fullmatch(word) else f'"{word}"' if _ON_WINDOWS else shlex.quote(word) for word in words
    )


def _made_by_uvx(folder: str) -> bool:
    """Whether *folder* is inside an environment ``uvx`` made to run a program
    without installing it.  uv puts that environment on the PATH of the program
    it runs and of nothing else."""
    return any(part.startswith(("archive-v", "environments-v")) for part in Path(folder).parts)


def _kiln_base() -> str:
    """What the person types for ``kiln`` when no launcher has said."""
    this_python = f"{_quoted(sys.executable)} -m kiln"
    if not _made_by_uvx(sys.prefix):
        return "kiln" if shutil.which("kiln") else this_python
    theirs = os.pathsep.join(
        folder for folder in os.environ.get("PATH", "").split(os.pathsep) if folder and not _made_by_uvx(folder)
    )
    if shutil.which("kiln", path=theirs):
        return "kiln"
    if shutil.which("uvx", path=theirs):
        from kiln import __version__

        return f"uvx --from kiln3d=={__version__} kiln"
    return this_python


def kiln_command(subcommand: str, *values: str) -> str:
    """``kiln <subcommand> [values...]`` as a line that runs on this computer.

    ``KILN_CLI`` wins when set.  Otherwise ``kiln`` when the person's own
    terminal has one, ``uvx --from kiln3d==... kiln`` when Kiln was started by
    uvx, and failing both this interpreter's ``-m kiln``, which always reaches
    the install that is running.

    *subcommand* is Kiln's own words, as typed.  Each of *values* (a printer
    or file name, an id, anything a person or a printer chose) is quoted for
    this computer's shell, so "Garage A1" stays one argument.
    """
    base = os.environ.get(CLI_ENV, "").strip() or _kiln_base()
    return " ".join([f"{base} {subcommand}", *(_value(str(v)) for v in values)])


# What a value may carry into a line meant to be pasted: plain ASCII letters,
# digits, spaces and a few separators, and never a leading "-" (it would read
# as an option).  Anything else, in any shell, is shown as a placeholder: an
# allowlist, because each shell (cmd, PowerShell, sh) acts on different
# characters and a terminal acts on invisible ones.
_SAFE_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/@+=,-]*")
_PLACEHOLDER = "<name>"


def _value(value: str) -> str:
    """A person's or a printer's value, quoted, or a placeholder when it holds
    anything a shell or a terminal could act on."""
    if not _SAFE_VALUE.fullmatch(value):
        return _PLACEHOLDER
    return _quoted(value)
