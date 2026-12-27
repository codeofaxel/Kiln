"""Do the upgrade for the user — safely — so the agent can offer, not instruct.

The promise behind ``upgrade_kiln``: when a newer Kiln is needed,
the assistant says "want me to update it for you now?" and, on yes, actually
does it.  This module is that action, kept pure and injectable so it tests
without touching pip or a printer.

Three things it gets right:

* **Never mid-print.**  ``pip install --upgrade`` rewrites files on disk; the
  running process keeps its already-imported code, but a *later* lazy import
  could then load new code into an old session — a real hazard during a live
  print.  So if a print is active we DEFER, with a friendly "right after this
  finishes," and touch nothing.

* **The restart is a restart.**  Code is never swapped under a running
  session.  The install lands the new version on disk; the MCP door then
  restarts Kiln and its bridge (:mod:`kiln.update_restart`), and the message
  here is the one line that finishes it by hand when that cannot happen.

* **Graceful when the environment won't allow it.**  pipx / uv / system-managed
  installs may refuse ``pip install --upgrade`` from inside the process.  We
  try, and on failure hand back the exact command instead of pretending.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from importlib import metadata
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln.cli_command import shell_line
from kiln.redaction import redact_machine_text
from kiln.startup_failure import kiln_home

logger = logging.getLogger(__name__)

PACKAGE_NAME = "kiln3d"
UPGRADE_COMMAND = f"pip install --upgrade {PACKAGE_NAME}"

# A successful upgrade rewrites files but does NOT reload the running process.
RESTART_NOTE = (
    "Restart Kiln once (or your AI app) at a moment nothing is printing to "
    "finish; it takes about ten seconds, and I'll pick up right where we left off."
)

_DEFAULT_TIMEOUT_S = 300
_BRING_BACK_TIMEOUT_S = 60

# Set by a program that installs Kiln and keeps it up to date itself (a plugin
# manager pinning one release, an OS package).  Its value is the command that
# updates this copy; while it is set, Kiln never replaces its own files.
MANAGED_UPDATE_ENV = "KILN_UPDATE_COMMAND"


def managed_update_command() -> str | None:
    """The command that updates this install, when another program manages it.

    ``None`` means Kiln updates itself as usual.  Every door that would update
    Kiln in place asks this first and, when it answers, names the command
    instead of running pip.
    """
    value = os.environ.get(MANAGED_UPDATE_ENV, "").strip()
    return value or None


def managed_message(command: str) -> str:
    return (
        "This copy of Kiln is kept up to date by the program that installed it, "
        f"so it doesn't update itself. Update it there: {command}"
    )


# Set by uv for the programs it runs; names the uv that started this Kiln.
UV_ENV = "UV"

# Installer output that means the computer could not reach the package index.
_OFFLINE_RE = re.compile(
    r"name resolution|name or service not known|nodename nor servname|getaddrinfo failed"
    r"|failed to establish a new connection|network is unreachable|no route to host"
    r"|connection (?:refused|reset|timed out|broken by|aborted)|dns error|failed to fetch|could not connect"
    r"|max retries exceeded|proxyerror|temporary failure",
    re.IGNORECASE,
)

# Installer output that means no prebuilt package fits this computer, in pip's
# and in uv's words.  Read only when the output does not also read as offline.
_NO_BUILD_RE = re.compile(
    r"no matching distributions available for your environment"
    r"|no wheels with (?:a matching platform tag|valid tags)|for the current platform",
    re.IGNORECASE,
)

# What pip says when it was shown nothing that fits.  It says the same when it
# could not read the package index (a sign-in page, a network that refuses it),
# so alone it is no word about this computer: pip's detailed account is, where
# it names a prebuilt package it was shown and passed over.
_NOTHING_FITS_RE = re.compile(r"\(from versions:\s*(?:none)?\s*\)", re.IGNORECASE)
_PASSED_OVER_RE = re.compile(r"^\s*skipping link:.*\.whl\b", re.IGNORECASE | re.MULTILINE)

_TAIL_LINES = 3


@dataclass(frozen=True)
class InstallRun:
    """What running an installer came to.

    ``argv`` is the command that decided the outcome (``None`` when there was
    none to run), ``tail`` its last lines with no address in them, ``offline``
    whether the installer could not reach or read the package index,
    ``no_build`` whether the index holds prebuilt packages and none fits this
    computer.  ``stdout`` is the successful run's full output and ``error``
    the words of a command that could not be started.
    """

    ok: bool
    argv: list[str] | None
    tail: str
    offline: bool
    stdout: str = ""
    error: str = ""
    no_build: bool = False


def installer_argvs(
    requirement: str | Sequence[str],
    *,
    target: Path,
    find_spec: Callable[[str], object] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> list[list[str]]:
    """The commands that can put *requirement* (one, or several) into the folder *target*, best first.

    Only installers this computer has are listed: this interpreter's own pip,
    then uv.  Each writes into *target* alone, from a prebuilt package only,
    and never into the environment Kiln runs from, so a computer no build fits
    gets the installer's refusal rather than something built from source.  An
    empty list means there is nothing to run.
    """
    find_spec = find_spec or importlib.util.find_spec
    which = which or shutil.which
    target = Path(target).absolute()
    wanted = [requirement] if isinstance(requirement, str) else list(requirement)
    argvs: list[list[str]] = []
    try:
        has_pip = find_spec("pip") is not None
    except Exception:  # noqa: BLE001 -- a broken finder means "no pip here"
        has_pip = False
    if has_pip:
        argvs.append(
            [sys.executable, "-m", "pip", "install", "--upgrade", "--no-deps",
             "--only-binary", ":all:", "--target", str(target), *wanted]
        )
    uv = _uv(which)
    if uv:
        argvs.append(
            [uv, "pip", "install", "--no-deps", "--only-binary", ":all:",
             "--target", str(target), "--python", sys.executable, *wanted]
        )
    return argvs


def add_argvs(
    requirement: str,
    *,
    find_spec: Callable[[str], object] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> list[list[str]]:
    """The commands that add *requirement* to the environment Kiln runs from,
    best first: its own pip, else uv, which made an environment that has
    none.  Empty when this computer has neither."""
    find_spec = find_spec or importlib.util.find_spec
    try:
        has_pip = find_spec("pip") is not None
    except Exception:  # noqa: BLE001 -- a broken finder means "no pip here"
        has_pip = False
    if has_pip:
        return [[sys.executable, "-m", "pip", "install", "--upgrade", requirement]]
    uv = _uv(which or shutil.which)
    return [[uv, "pip", "install", "--upgrade", "--python", sys.executable, requirement]] if uv else []


def add_line(requirement: str, kind: str | None = None) -> str:
    """The one line that adds *requirement* to this copy of Kiln by hand, for
    the way it was installed."""
    kind = kind or install_kind()
    if kind == UV_TOOL:
        return f'{shell_line([_uv(shutil.which) or "uv", "pip", "install", "--python", sys.executable])} "{requirement}"'
    if kind == PIPX:
        return f'pipx inject {PACKAGE_NAME} "{requirement}"'
    return f'pip install "{requirement}"'


_bring_back_lock = threading.Lock()
#: What :func:`bring_back` came to in this process, by requirement.
_brought_back: dict[str, bool] = {}


def bring_back(
    requirement: str,
    *,
    kind: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> bool:
    """Put *requirement* back into a uv copy of Kiln from what uv already
    keeps on this computer, and say whether that worked.

    For a package that was in this copy and that an update to it dropped.
    Nothing is downloaded: with no copy kept, uv refuses and nothing changes.
    Tried once per process, never for a copy another program manages.
    """
    if managed_update_command() or (kind or install_kind()) != UV_TOOL:
        return False
    with _bring_back_lock:
        if requirement not in _brought_back:
            uv = _uv(which or shutil.which)
            argvs = [[uv, "pip", "install", "--offline", "--python", sys.executable, requirement]] if uv else []
            _brought_back[requirement] = run_installer(argvs, runner=runner, timeout=_BRING_BACK_TIMEOUT_S).ok
            if _brought_back[requirement]:
                importlib.invalidate_caches()
                logger.info("Kiln put %s back from uv's own copy", requirement)
        return _brought_back[requirement]


#: How a Kiln can have been installed, as :func:`install_kind` names it.
UV_TOOL = "uv_tool"
PIPX = "pipx"
PIP = "pip"


def install_kind(prefix: str | os.PathLike[str] | None = None) -> str:
    """How the Kiln running here was installed: :data:`UV_TOOL` (Kiln's own
    installer, or ``uv tool install``), :data:`PIPX`, or :data:`PIP` (pip into
    a Python or a virtual environment).  Read from the environment's own
    marker files; anything unmarked is pip's."""
    root = Path(prefix or sys.prefix)
    if (root / "uv-receipt.toml").is_file():
        return UV_TOOL
    if (root / "pipx_metadata.json").is_file():
        return PIPX
    return PIP


def _full_path(program: str | None) -> str | None:
    """*program* when it is a full path.  A lookup can also answer with one
    lying in the folder that is open, and that one is never run."""
    return program if program and os.path.isabs(program) else None


def _uv(which: Callable[[str], str | None]) -> str | None:
    """A uv to run: the one that started Kiln, one on PATH, or the one
    Kiln's installer puts in ``~/.local/bin``."""
    named = _full_path(os.environ.get(UV_ENV, "").strip()) or _full_path(which("uv"))
    if named:
        return named
    local = Path.home() / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    return str(local) if local.is_file() else None


# A package's name, and in a requirement the extras it is asked for.
_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_REQUIREMENT_RE = re.compile(rf"\s*({_NAME_RE.pattern})\s*(?:\[([^\]]*)\])?")
_EXTRA_RE = re.compile(r"""\bextra\s*==\s*["']([^"']+)["']""")

#: Kiln's own optional part that opens CAD files.
_CAD_PART = f"{PACKAGE_NAME}[step]"


@dataclass(frozen=True)
class Added:
    """What a copy of Kiln holds beyond what Kiln itself installs.

    ``parts`` are Kiln's own optional parts, as the requirements that add
    them (``kiln3d[step]``).  ``others`` are the names of packages the person
    added themselves: names only, because where one came from is theirs to
    say and Kiln never fetches it.
    """

    parts: tuple[str, ...] = ()
    others: tuple[str, ...] = ()


def _key(name: str) -> str:
    """A package name as package indexes compare it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _asks_for(dist: metadata.Distribution, extras: frozenset[str]) -> Iterator[tuple[str, frozenset[str]]]:
    """The packages *dist* needs with *extras* asked of it, each with the
    extras it asks of them.  Every platform's needs count."""
    for line in dist.requires or ():
        wanted, _, marker = line.partition(";")
        only_for = {_key(name) for name in _EXTRA_RE.findall(marker)}
        named = _REQUIREMENT_RE.match(wanted)
        if named and (not only_for or only_for & extras):
            asked = (named[2] or "").split(",")
            yield _key(named[1]), frozenset(_key(name) for name in asked if name.strip())


def _brings(packages: dict[str, metadata.Distribution], name: str, *extras: str) -> set[str]:
    """*name* and every installed package that comes along with it."""
    seen: set[tuple[str, frozenset[str]]] = set()
    todo = [(name, frozenset(_key(extra) for extra in extras))]
    while todo:
        item = todo.pop()
        if item in seen or item[0] not in packages:
            continue
        seen.add(item)
        todo.extend(_asks_for(packages[item[0]], item[1]))
    return {package for package, _ in seen}


def added_to(prefix: str | os.PathLike[str] | None = None) -> Added:
    """What was added to the Kiln at *prefix* (default: the one running here).

    Read from the packages that are there, so the way one was added does not
    matter.  A package that only came along with another is left to that one.
    A copy that opens CAD files through a package of the person's own counts
    as having Kiln's part for it, so it opens them after an update too.
    """
    root = Path(prefix or sys.prefix)
    folders = [f for f in (root / "Lib" / "site-packages", *root.glob("lib/python*/site-packages")) if f.is_dir()]
    packages: dict[str, metadata.Distribution] = {}
    for dist in metadata.distributions(path=[str(folder) for folder in folders]):
        name = dist.metadata["Name"] or ""
        if _NAME_RE.fullmatch(name):
            packages.setdefault(_key(name), dist)
    kiln = packages.get(PACKAGE_NAME)
    if kiln is None:
        return Added()
    included = _brings(packages, PACKAGE_NAME)
    added = set(packages) - included
    parts: list[str] = []
    for extra in kiln.metadata.get_all("Provides-Extra") or ():
        needs = {name for name, _ in _asks_for(kiln, frozenset({_key(extra)}))} - included
        if needs and needs <= added:
            parts.append(f"{PACKAGE_NAME}[{extra}]")
            added -= _brings(packages, PACKAGE_NAME, extra)
    if _CAD_PART not in parts and any(next(folder.glob(n), None) for folder in folders for n in ("OCP", "OCP.*")):
        parts.append(_CAD_PART)
    others: list[str] = []
    # The package that brings the most first: what it brings is not named.
    for name in sorted(added, key=lambda name: (-len(_brings(packages, name)), name)):
        if name in added:
            others.append(name)
            added -= _brings(packages, name)
    return Added(tuple(parts), tuple(others))


def added_here(kind: str) -> Added:
    """:func:`added_to` the Kiln running here, when an update for this *kind*
    of install would otherwise drop it.  Never raises: packages that cannot
    be read never stop an update."""
    if kind != UV_TOOL:
        return Added()
    try:
        return added_to()
    except Exception:  # noqa: BLE001 -- logged; the update goes ahead without them
        logger.warning("what was added to this Kiln could not be read", exc_info=True)
        return Added()


def others_line(others: Sequence[str]) -> str:
    """The line naming the packages of the person's own that an update leaves
    out.  Empty when there are none."""
    if not others:
        return ""
    names = ", ".join(f"`{name}`" for name in others)
    return (
        f"This update leaves out packages you had added to Kiln yourself: {names}. "
        "Add them again the way you first did."
    )


def left_behind(argv: Sequence[str], added: Added) -> str:
    """What the person is told when the update that worked, *argv*, went ahead
    without something in *added*.  Empty when everything came along."""
    lost = [part for part in added.parts if part not in argv]
    said = []
    if lost:
        again = shell_line([argv[0], "pip", "install", "--python", sys.executable, *lost])
        names = ", ".join(f"`{part}`" for part in lost)
        said.append(f"The update could not bring along a part of Kiln you had added: {names}. To add it again, run `{again}`.")
    said.append(others_line(added.others))
    return " ".join(line for line in said if line)


def update_argvs(
    *,
    kind: str | None = None,
    find_spec: Callable[[str], object] | None = None,
    which: Callable[[str], str | None] | None = None,
    parts: Sequence[str] = (),
) -> list[list[str]]:
    """The commands that update the Kiln running here in place, best first,
    for the way it was installed (:func:`install_kind`).  Empty when this
    computer has nothing that can.

    *parts* are Kiln's own optional parts in this copy (:class:`Added`).  uv
    makes Kiln's environment match the command exactly, so a uv copy names
    them, then goes without: a part that cannot be installed never holds an
    update back.  pip and pipx leave them in place.
    """
    find_spec = find_spec or importlib.util.find_spec
    which = which or shutil.which
    kind = kind or install_kind()
    uv = _uv(which)
    if kind == UV_TOOL:
        # The installer pins the release it installed, so a plain upgrade
        # would keep it; installing the package again, upgraded, does not.
        # Without --force the environment is changed only once everything is
        # downloaded, so a dropped connection leaves this Kiln as it was.
        if not uv:
            return []
        python = f"{sys.version_info[0]}.{sys.version_info[1]}"
        base = [uv, "tool", "install", "--upgrade", "--python", python]
        along = [word for part in parts for word in ("--with", part)]
        return [[*base, *carried, PACKAGE_NAME] for carried in ((along, []) if along else ([],))]
    argvs = []
    if kind == PIPX:
        pipx = _full_path(which("pipx"))
        if pipx:
            argvs.append([pipx, "upgrade", PACKAGE_NAME])
    try:
        has_pip = find_spec("pip") is not None
    except Exception:  # noqa: BLE001 -- a broken finder means "no pip here"
        has_pip = False
    if has_pip:
        argvs.append([sys.executable, "-m", "pip", "install", "--upgrade", PACKAGE_NAME])
    elif uv:
        argvs.append([uv, "pip", "install", "--upgrade", "--python", sys.executable, PACKAGE_NAME])
    return argvs


def put_back_argvs(argvs: Sequence[list[str]], kind: str) -> list[list[str]]:
    """The commands that install Kiln again when a failed update of a uv copy
    left it missing, best first; empty when Kiln is still there.  They are
    the update's own commands, so the last names Kiln alone: a part that
    cannot be downloaded never keeps Kiln itself from coming back."""
    if kind != UV_TOOL or install_kind() == UV_TOOL:
        return []
    return [[*argv[:3], "--force", *argv[3:]] for argv in argvs]


def missing_part(what: str, package: str) -> str:
    """What to say when *package*, which every install of Kiln has, cannot be
    loaded: this copy is incomplete, and the line that completes it."""
    line = managed_update_command() or update_line()
    return f"{what} needs `{package}`, a part of Kiln that this copy is missing. To put it back, run `{line}`."


#: What a person types to update, for each way Kiln can be installed.
_UPDATE_LINES = {
    UV_TOOL: "curl -fsSL https://www.kiln3d.com/install.sh | sh",
    PIPX: f"pipx upgrade {PACKAGE_NAME}",
    PIP: UPGRADE_COMMAND,
}


def update_line(kind: str | None = None) -> str:
    """The one line that updates this install by hand, for when Kiln cannot
    run it: Kiln's installer again for an installer copy (on Windows, the
    PowerShell one), pipx's own upgrade, else pip."""
    kind = kind or install_kind()
    if kind == UV_TOOL and os.name == "nt":
        return "irm https://www.kiln3d.com/install.ps1 | iex"
    return _UPDATE_LINES.get(kind, UPGRADE_COMMAND)


def _own_folder() -> str:
    """The folder Kiln keeps its own things in, else the one it is installed in."""
    home = kiln_home()
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError:
        return sys.prefix
    return os.path.abspath(home)


def start(run: Callable[..., Any], argv: list[str], **options: Any) -> Any:
    """Start the installer command *argv* with *run*.  Every one Kiln runs
    starts here, in a folder of Kiln's own.

    ``python -m pip`` imports from the folder it starts in, and ``uv pip``
    takes its settings from there, the package index included.  That is never
    the folder an AI app or a person happens to have open.
    """
    return run(argv, cwd=_own_folder(), **options)


def run_installer(
    argvs: list[list[str]],
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    timeout: int = _DEFAULT_TIMEOUT_S,
) -> InstallRun:
    """Run *argvs* in order until one succeeds, and say what happened.

    Never raises: a command that cannot start, times out or exits non-zero is
    a failed run, and the next one is tried.  A failure that reads as no
    connection ends the attempt, since every installer needs the same network.
    When none succeeds, an installer's word that no build fits this computer
    is the answer, whatever a later one said; then one's that it could not
    read the package index.
    """
    if runner is None:
        runner = subprocess.run
    last = InstallRun(ok=False, argv=None, tail="", offline=False)
    no_build: InstallRun | None = None
    unread: InstallRun | None = None
    for argv in argvs:
        last, said = _run_one(argv, runner, timeout)
        if last.ok:
            return last
        if last.offline:
            break
        if not last.no_build and _NOTHING_FITS_RE.search(said):
            again, account = _run_one([*argv, "-vv"], runner, timeout)
            if again.ok:
                return again
            shown = not again.offline and bool(_PASSED_OVER_RE.search(account))
            last = replace(last, no_build=shown, offline=not shown)
            unread = unread or (None if shown else last)
        if last.no_build and no_build is None:
            no_build = last
    return no_build or unread or last


def _run_one(argv: list[str], runner: Callable[..., Any], timeout: float) -> tuple[InstallRun, str]:
    """What one installer command came to, and everything it said."""
    try:
        proc = start(runner, argv, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 -- reported, never raised
        words = str(exc)
        return InstallRun(ok=False, argv=argv, tail=_tail(words), offline=False, error=_plain_words.sentence(exc)), ""
    stdout, stderr = proc.stdout or "", proc.stderr or ""
    if proc.returncode == 0:
        return InstallRun(ok=True, argv=argv, tail=_tail(stdout), offline=False, stdout=stdout), stdout
    said = f"{stdout}\n{stderr}"
    unbroken = " ".join(said.split())  # uv breaks a long sentence over several lines
    offline = bool(_OFFLINE_RE.search(unbroken))
    return InstallRun(
        ok=False,
        argv=argv,
        tail=_tail(stderr or stdout),
        offline=offline,
        no_build=not offline and bool(_NO_BUILD_RE.search(unbroken)),
    ), said


def _tail(text: str) -> str:
    """The last lines an installer printed, as a reply may carry them: an
    address in them can hold the person's sign-in, so none stays."""
    return redact_machine_text("\n".join((text or "").strip().splitlines()[-_TAIL_LINES:]))


# pip prints "Successfully installed kiln3d-1.2.3 ..." — pull the version back
# out so we can name what landed (the in-process __version__ is stale until a
# restart, so we trust pip's own report instead).
_INSTALLED_RE = re.compile(
    rf"{re.escape(PACKAGE_NAME)}(?:-|==)([0-9][0-9A-Za-z.\-+!]*)"  # pip, uv
    rf"|upgraded package {re.escape(PACKAGE_NAME)} from \S+ to ([0-9][0-9A-Za-z.\-+!]*)"  # pipx
)


def current_version() -> str:
    """The version running right now (best-effort)."""
    try:
        return metadata.version(PACKAGE_NAME)
    except Exception:  # noqa: BLE001
        try:
            import kiln

            return getattr(kiln, "__version__", "unknown")
        except Exception:  # noqa: BLE001
            return "unknown"


def _parse_installed_version(pip_stdout: str) -> str | None:
    """Pull the just-installed kiln3d version out of pip's success output."""
    hits = [a or b for a, b in _INSTALLED_RE.findall(pip_stdout or "")]
    return hits[-1] if hits else None


def perform_upgrade(
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
    print_active: Callable[[], bool] | None = None,
    force: bool = False,
    timeout: int = _DEFAULT_TIMEOUT_S,
) -> dict:
    """Update ``kiln3d`` in place and report what happened.

    ``runner`` / ``print_active`` are injected in tests; in production they
    default to :func:`subprocess.run` and a best-effort printer-state probe.

    Returns a structured result with a ``status`` of:
      ``managed`` | ``deferred_active_print`` | ``busy`` | ``updated`` |
      ``already_latest`` | ``failed`` — each carrying a ``message`` written
      for the user.  ``busy`` means another Kiln process on this computer
      is running the installer; nothing is run.  ``managed`` means another program keeps this install up
      to date (:func:`managed_update_command`); nothing is run.
    """
    before = current_version()

    managed = managed_update_command()
    if managed:
        return {
            "ok": False,
            "status": "managed",
            "current": before,
            "restart_required": False,
            "command": managed,
            "message": managed_message(managed),
        }

    # The mid-print guard is owned by the AGENT (it knows the live print state
    # from the session) and reinforced by the restart-timing message below; we
    # do NOT poll printer hardware on an upgrade.  A caller that holds a cheap
    # live-print signal may inject ``print_active`` to have us defer outright.
    if not force and print_active is not None:
        try:
            active = bool(print_active())
        except Exception:  # noqa: BLE001 -- a flaky probe must never block, nor green-light
            active = False
        if active:
            return {
                "ok": False,
                "status": "deferred_active_print",
                "current": before,
                "restart_required": False,
                "message": (
                    "A print is running, so I'll hold off on updating — swapping "
                    "Kiln mid-print isn't safe. I'll update the moment it finishes "
                    "(or say 'update now' to override)."
                ),
            }

    with _install_lock() as got:
        if got == "busy":
            return {
                "ok": False,
                "status": "busy",
                "current": before,
                "restart_required": False,
                "message": "Another Kiln on this computer is updating it right now, so this one did not start a second update.",
            }
        kind = install_kind()
        line = update_line(kind)
        added = added_here(kind)
        argvs = update_argvs(kind=kind, parts=added.parts)
        if not argvs:
            return {
                "ok": False,
                "status": "failed",
                "current": before,
                "restart_required": False,
                "command": line,
                "message": f"This computer has nothing Kiln can update itself with. Update it with: {line}",
            }
        run = run_installer(argvs, runner=runner, timeout=timeout)
        if not run.ok:
            # One at a time: a part that could not be downloaded says nothing
            # about Kiln itself, which uv may already have here.
            for argv in put_back_argvs(argvs, kind):
                run = run_installer([argv], runner=runner, timeout=timeout)
                if run.ok:
                    break
        if run.error:
            return {
                "ok": False,
                "status": "failed",
                "current": before,
                "restart_required": False,
                "command": line,
                "message": (
                    f"I couldn't run the update here ({run.error}). You can do it in one "
                    f"line: {line}"
                ),
            }

        if not run.ok:
            return {
                "ok": False,
                "status": "failed",
                "current": before,
                "restart_required": False,
                "command": line,
                "detail": run.tail,
                "message": (
                    "I couldn't update automatically"
                    + (", because this computer couldn't reach the internet" if run.offline else "")
                    + f". Run this and you're set: {line}"
                ),
            }

        installed = _parse_installed_version(run.stdout)
        if installed is None:
            # The installer may name nothing it installed; the copy on disk says.
            from kiln.version_check import installed_version

            on_disk = installed_version()
            if on_disk and on_disk != before:
                installed = on_disk
        if installed is not None and installed == before:
            # An installer that reinstalls names the version it put back.
            installed = None
        lost = left_behind(run.argv or [], added)
        if installed is None:
            # The installer ran clean and changed nothing → already current.
            return {
                "ok": True,
                "status": "already_latest",
                "current": before,
                "restart_required": False,
                "left_behind": lost,
                "message": f"You're already on the latest Kiln ({before}). {lost or 'Nothing to do.'}",
            }
        return {
            "ok": True,
            "status": "updated",
            "current": before,
            "installed": installed,
            "restart_required": True,
            "left_behind": lost,
            "message": f"Updated Kiln {before} → {installed}. {RESTART_NOTE}{_bridge_clause()} {lost}".rstrip(),
        }


@contextlib.contextmanager
def _install_lock() -> Iterator[str]:
    """One update at a time on this computer: ``"held"`` for this process,
    ``"busy"`` when another Kiln is updating it, ``"unsupported"`` when no
    lock can be taken here (the update then goes ahead).  The lock file sits
    in Kiln's home folder, which every Kiln process on the computer shares."""
    from kiln.file_lock import UNSUPPORTED, try_exclusive_file_lock

    home = Path(os.environ.get("KILN_HOME", "").strip() or (Path.home() / ".kiln"))
    try:
        home.mkdir(parents=True, exist_ok=True)
        handle = open(home / "update.lock", "a+b")  # noqa: SIM115 -- closed below, after the lock is let go
    except OSError:
        yield UNSUPPORTED
        return
    try:
        with try_exclusive_file_lock(handle) as got:
            yield got
    finally:
        handle.close()


def _bridge_clause() -> str:
    """The same restart, said for Kiln's bridge when one runs on this
    computer: it keeps the Kiln it started with until it is restarted."""
    try:
        from kiln.bridge_client import read_bridge_state
        from kiln.proc_alive import pid_alive

        if pid_alive(read_bridge_state().get("pid"), unknown=False):
            from kiln.cli_command import kiln_command

            return f" Kiln's bridge runs here too: restart it with `{kiln_command('bridge restart')}`."
    except Exception:  # noqa: BLE001 -- a clause never breaks the result
        pass
    return ""


def _main(argv: Sequence[str]) -> int:
    """``python -m kiln.self_update --added FOLDER``, for Kiln's installers:
    they ask the release they are about to install what it brings along from
    the copy in FOLDER.  One requirement per line; what is left out is said
    on the error stream, which the person sees."""
    if len(argv) != 2 or argv[0] != "--added":
        return 2
    try:
        added = added_to(argv[1])
    except Exception:  # noqa: BLE001 -- the install goes ahead without them
        return 1
    print("\n".join(added.parts))
    if added.others:
        print(f"  {others_line(added.others)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
