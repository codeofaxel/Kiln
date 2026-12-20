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
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from kiln import plain_words as _plain_words

PACKAGE_NAME = "kiln3d"
UPGRADE_COMMAND = f"pip install --upgrade {PACKAGE_NAME}"

# A successful upgrade rewrites files but does NOT reload the running process.
RESTART_NOTE = (
    "Restart Kiln once (or your AI app) at a moment nothing is printing to "
    "finish; it takes about ten seconds, and I'll pick up right where we left off."
)

_DEFAULT_TIMEOUT_S = 300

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
    r"|connection (?:refused|reset|timed out)|dns error|failed to fetch|could not connect"
    r"|max retries exceeded|proxyerror|temporary failure",
    re.IGNORECASE,
)

# Installer output that means no prebuilt package fits this computer, in pip's
# and in uv's words.  Read only when the output does not also read as offline.
_NO_BUILD_RE = re.compile(
    r"no matching distribution found|no matching distributions available for your environment"
    r"|with a matching platform tag|for the current platform",
    re.IGNORECASE,
)

_TAIL_LINES = 3


@dataclass(frozen=True)
class InstallRun:
    """What running an installer came to.

    ``argv`` is the command that decided the outcome (``None`` when there was
    none to run), ``tail`` its last lines, ``offline`` whether a failure reads
    as no connection, ``no_build`` whether it reads as no prebuilt package
    fitting this computer.  ``stdout`` is the successful run's full output and
    ``error`` the words of a command that could not be started.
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
    then uv (the one that started Kiln, else one on PATH).  Each writes into
    *target* alone, from a prebuilt package only, and never into the
    environment Kiln runs from, so a computer no build fits gets the
    installer's refusal rather than something built from source.  An empty
    list means there is nothing to run.
    """
    find_spec = find_spec or importlib.util.find_spec
    which = which or shutil.which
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
    uv = os.environ.get(UV_ENV, "").strip() or which("uv")
    if uv:
        argvs.append(
            [uv, "pip", "install", "--no-deps", "--only-binary", ":all:",
             "--target", str(target), "--python", sys.executable, *wanted]
        )
    return argvs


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


def _uv(which: Callable[[str], str | None]) -> str | None:
    """A uv to run: the one that started Kiln, one on PATH, or the one
    Kiln's installer puts in ``~/.local/bin``."""
    named = os.environ.get(UV_ENV, "").strip() or which("uv")
    if named:
        return named
    local = Path.home() / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    return str(local) if local.is_file() else None


def update_argvs(
    *,
    kind: str | None = None,
    find_spec: Callable[[str], object] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> list[list[str]]:
    """The commands that update the Kiln running here in place, best first,
    for the way it was installed (:func:`install_kind`).  Empty when this
    computer has nothing that can."""
    find_spec = find_spec or importlib.util.find_spec
    which = which or shutil.which
    kind = kind or install_kind()
    uv = _uv(which)
    if kind == UV_TOOL:
        # The installer pins the release it installed, so a plain upgrade
        # would keep it; installing the package again, upgraded, does not.
        if not uv:
            return []
        python = f"{sys.version_info[0]}.{sys.version_info[1]}"
        return [[uv, "tool", "install", "--force", "--upgrade", "--python", python, PACKAGE_NAME]]
    argvs: list[list[str]] = []
    if kind == PIPX:
        pipx = which("pipx")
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
    is the answer, whatever a later one said.
    """
    if runner is None:
        runner = subprocess.run
    last = InstallRun(ok=False, argv=None, tail="", offline=False)
    no_build: InstallRun | None = None
    for argv in argvs:
        try:
            proc = runner(argv, capture_output=True, text=True, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 -- reported, never raised
            last = InstallRun(ok=False, argv=argv, tail=str(exc), offline=False, error=_plain_words.sentence(exc))
            continue
        stdout, stderr = proc.stdout or "", proc.stderr or ""
        if proc.returncode == 0:
            return InstallRun(ok=True, argv=argv, tail=_tail(stdout), offline=False, stdout=stdout)
        said = f"{stdout}\n{stderr}"
        offline = bool(_OFFLINE_RE.search(said))
        last = InstallRun(
            ok=False,
            argv=argv,
            tail=_tail(stderr or stdout),
            offline=offline,
            no_build=not offline and bool(_NO_BUILD_RE.search(said)),
        )
        if last.no_build and no_build is None:
            no_build = last
        if offline:
            break
    return no_build or last


def _tail(text: str) -> str:
    return "\n".join((text or "").strip().splitlines()[-_TAIL_LINES:])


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
        from importlib import metadata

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
        return _run_upgrade(before, runner=runner, timeout=timeout)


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


def _run_upgrade(
    before: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None,
    timeout: int,
) -> dict:
    """Run the installer and say what happened (see :func:`perform_upgrade`)."""
    kind = install_kind()
    line = update_line(kind)
    argvs = update_argvs(kind=kind)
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
    if installed is None:
        # The installer ran clean and changed nothing → already current.
        return {
            "ok": True,
            "status": "already_latest",
            "current": before,
            "restart_required": False,
            "message": f"You're already on the latest Kiln ({before}). Nothing to do.",
        }
    return {
        "ok": True,
        "status": "updated",
        "current": before,
        "installed": installed,
        "restart_required": True,
        "message": f"Updated Kiln {before} → {installed}. {RESTART_NOTE}{_bridge_clause()}",
    }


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
