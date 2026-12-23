"""Kiln's camera add-on: finding it, who needs it, what is said, adding it.

Some cameras send a video stream rather than pictures, and Kiln needs one
extra program to cut a picture out of a stream.  This module is the one home
of that program: where it is found, which printers need it, every sentence a
person reads about it, the block an agent reads, and the install.

Where the program is found is read fresh on every call, so an add-on or a
program installed a moment ago, by this process or another, is found on the
next call with no restart.  Two facts about this computer are learned once
per process and never written down: whether a program already on it can
open a secure stream (asked again when that program's file changes), and an
installer's word that no build of the add-on fits it.  Both are the same for
every caller.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

from kiln import plain_words as _plain_words
from kiln.printers.base import CameraStreamError, ExternalCamera

ADDON = "camera"
REFUSAL_CODE = "FFMPEG_REQUIRED"
RESULT_KEY = "camera_addon"

PIP_PACKAGE = "imageio-ffmpeg"
PIP_REQUIREMENT = f"{PIP_PACKAGE}>=0.6,<1"

#: The add-on's two parts: the one that cuts a picture from a video stream,
#: and the one that receives a camera sending video the way a video call does.
STILLS = "stills"
RECEIVER = "receiver"
PARTS = (STILLS, RECEIVER)

#: Everything the receiver part loads, each package named because Kiln's
#: installer adds no dependencies of its own accord.  Kiln's own environment
#: already carries the rest (cryptography, cffi, typing-extensions).
RECEIVER_REQUIREMENT = "aiortc>=1.17,<2"
RECEIVER_REQUIREMENTS: tuple[str, ...] = (
    RECEIVER_REQUIREMENT,
    "av>=14,<20",
    "aioice>=0.15.1,<1",
    "pylibsrtp>=0.10,<2",
    "pyee>=13,<17",
    "google-crc32c>=1.1,<2",
    "pyopenssl>=25,<27",
    "dnspython>=2,<3",
    "ifaddr>=0.2,<1",
)
#: The modules a working receiver part loads.
_RECEIVER_MODULES = ("aiortc", "av")
#: Saved printer types whose camera may need the receiver part.
RECEIVER_PRINTER_TYPES = frozenset({"creality"})

MOMENTS = ("snapshot", "setup", "health")

# Every sentence a person reads about the add-on.  None names a protocol or an
# installer, and only the two that send a person to their software center name
# the program (it cannot be found there without its name); ``{command}``,
# ``{steps}`` and ``{printer}`` are filled in.  Where a person must type a line
# themselves, ``{steps}`` says which app to open, how, and what to press, for
# the computer Kiln runs on (:func:`_steps`), and the computer is "the computer
# connected to your printer", because the sentence may be read on a phone.
WORDS: Mapping[str, str] = MappingProxyType(
    {
        "needed": "Kiln needs one free add-on to show this printer's camera.",
        "needed_yours": "Kiln needs one free add-on to show your camera.",
        "ask": "Want me to add it now?",
        "setup": "{printer} is ready. Kiln needs one free add-on to show its camera.",
        "cli_line": "Camera: needs Kiln's free camera add-on. Add it with: {command}",
        "tool_line": (
            "Camera: needs Kiln's free camera add-on "
            '(ask first, then upgrade_kiln addon="camera").'
        ),
        "panel": (
            "Kiln needs one free add-on to show this printer's camera. "
            "Ask Kiln to add it."
        ),
        "confirm": (
            "Kiln needs one free add-on to show your printer's camera. "
            "Want me to add it now? It only takes a moment, and nothing needs restarting."
        ),
        "adding": "Adding Kiln's camera add-on...",
        "added": "Camera add-on added. Kiln can show your printer's camera now.",
        "offline": (
            "Kiln couldn't reach the internet to get the camera add-on. "
            "Try again when this computer is online."
        ),
        "already": "The camera add-on is already here. Nothing to add.",
        "failed": (
            "Kiln couldn't add the camera add-on just now. Try again in a minute. "
            "If it still won't add, add it yourself:\n{steps}"
        ),
        "not_here": (
            "Kiln needs one free add-on to show this printer's camera. "
            "Ask Kiln on the computer next to your printer to add it."
        ),
        "pictures_only": (
            "Kiln shows this printer's camera as pictures. "
            "Live video isn't available for it."
        ),
        "doctor_needed": (
            "{printer}'s camera needs Kiln's free camera add-on. Add it with: {command}"
        ),
        "doctor_ready": "add-on ready",
        "no_build": (
            "Kiln's camera add-on doesn't come in a version for the computer connected "
            "to your printer, so it needs its own camera program instead:\n{steps}"
        ),
        "no_build_any": (
            "Kiln's camera add-on doesn't come in a version for the computer connected "
            "to your printer. Install the free program FFmpeg from that computer's "
            "software center, then try again."
        ),
        "system_cannot": (
            "The camera program on the computer connected to your printer can't read "
            "this printer's camera. Replace it with a standard one:\n{steps}"
        ),
        "system_cannot_any": (
            "The camera program on the computer connected to your printer can't read "
            "this printer's camera. Install the free program FFmpeg from that "
            "computer's software center, then try again."
        ),
        "receiver_no_build": (
            "Kiln's camera add-on doesn't come in a version for the computer connected "
            "to your printer, so Kiln can't show this printer's camera from there."
        ),
    }
)

_MODULE = "imageio_ffmpeg"
_SYSTEM_PLACES = ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg")
_CHECK_TIMEOUT_S = 10
# Loading the receiver the first time takes longer: its video library is large.
_RECEIVER_CHECK_TIMEOUT_S = 60
# The stream these cameras send is encrypted, so the program must open one.
_SECURE_PROTOCOL = "tls"

# The line that installs the camera program from a system's own packages,
# by the family /etc/os-release names (ID, then each ID_LIKE).  Kiln never
# runs one: it changes the system and asks for the person's password.
_SYSTEM_INSTALL: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"debian", "ubuntu", "raspbian"}), "sudo apt install ffmpeg"),
    (frozenset({"alpine"}), "apk add ffmpeg"),
    (frozenset({"fedora", "rhel"}), "sudo dnf install ffmpeg"),
    (frozenset({"arch"}), "sudo pacman -S ffmpeg"),
)
_OS_RELEASE_FILES = (Path("/etc/os-release"), Path("/usr/lib/os-release"))

# What this process has learned about this computer (see the module note):
# a program file's answer to the secure-stream check, and the no-build word.
_LEARNED: dict[tuple[str, ...], bool] = {}
_NO_BUILD = ("no_build",)
_RECEIVER_NO_BUILD = ("no_build", RECEIVER)

_INSTALL_TOOL = {"tool": "upgrade_kiln", "arguments": {"addon": ADDON, "confirm": True}}

_NOTE_FOR_AGENT_ONLY = (
    "For you, not the person: the add-on is a bundled ffmpeg kept in Kiln's own "
    "folder (an ffmpeg already on the computer works too once it can open a secure "
    "stream), plus a WebRTC receiver for cameras that send video only as a video "
    "call. Never say those names to them."
)
_NOTE_RECEIVER_NO_BUILD = (
    "Say `message` as written. Kiln's camera add-on has no build of its receiver for this "
    "computer, so do not offer it again or call upgrade_kiln for it, and hand the person "
    "no command: nothing they can install stands in for it."
)
_NOTE_NEEDED = (
    "Say `message`, then ask `ask`. Only after the person says yes, call "
    'upgrade_kiln(addon="camera", confirm=true). It is free, needs no restart and '
    "is fine to add while a print runs. Do not hand them a command unless that call "
    'answers status "failed". After it answers "installed", take the snapshot again '
    f"and show the picture. {_NOTE_FOR_AGENT_ONLY}"
)
_NOTE_NO_BUILD = (
    "Say `message` as written. Kiln's camera add-on has no build for this computer, so "
    "do not offer it again or call upgrade_kiln for it. `command`, when present, installs "
    "the camera program from the person's own system and asks for their password: relay it "
    "for them to run, or run it yourself if you can run commands on the computer connected "
    "to the printer, and say when it is done. Once it is in, take the snapshot again; "
    "nothing needs restarting. For you, not the person: that program is ffmpeg, and it must "
    "be able to open a secure stream. Never name it to them beyond what `message` says."
)


# ---------------------------------------------------------------------------
# Finding it
# ---------------------------------------------------------------------------


def addon_dir() -> Path:
    """The folder the add-on lives in once Kiln has added it.  Never created here."""
    from kiln.startup_failure import kiln_home

    return kiln_home() / "addons" / ADDON


def ffmpeg_path() -> str | None:
    """The program that cuts a picture from a stream, or ``None``.

    Looked for, in order: a program already on this computer that can open a
    secure stream, the ``kiln3d[camera]`` extra in Kiln's environment, then
    Kiln's own add-on folder.  Read fresh on every call.
    """
    found = _resolve()
    return found[0] if found else None


def source() -> str | None:
    """Where :func:`ffmpeg_path` found it: ``"system"``, ``"extra"`` or ``"addon"``."""
    found = _resolve()
    return found[1] if found else None


def health() -> dict[str, Any]:
    """``{"installed", "source"}`` for a health report; callers add who needs it."""
    where = source()
    return {"installed": where is not None, "source": where}


def receiver_dir() -> Path:
    """The folder the receiver part lives in once Kiln has added it.  Never created here."""
    return addon_dir().with_name(f"{ADDON}-{RECEIVER}")


def receiver_ready() -> bool:
    """Whether the receiver part can be loaded: from Kiln's environment, else its own folder.

    Read fresh on every call, and nothing is loaded to answer it.
    """
    _join_receiver_folder()
    importlib.invalidate_caches()
    try:
        return all(importlib.util.find_spec(name) is not None for name in _RECEIVER_MODULES)
    except (ImportError, ValueError):
        return False


def receiver_modules() -> Any:
    """The receiver part's classes Kiln uses; raises :func:`refusal` when it cannot be loaded."""
    _join_receiver_folder()
    importlib.invalidate_caches()
    try:
        import aiortc
    except Exception as exc:  # noqa: BLE001 -- absent or broken both mean "not here"
        raise refusal(part=RECEIVER) from exc
    return aiortc


def _join_receiver_folder() -> None:
    # Joined last, as the stills part's folder is, so it never stands in front
    # of anything Kiln's environment provides.
    folder = receiver_dir()
    if folder.is_dir() and str(folder) not in sys.path:
        sys.path.append(str(folder))


def _part_present(part: str) -> bool:
    return ffmpeg_path() is not None if part == STILLS else receiver_ready()


def _resolve() -> tuple[str, str] | None:
    system = _system_program()
    if system and _reads_secure_streams(system):
        return system, "system"
    folder = addon_dir()
    # Only a folder that exists joins the search, and it joins last, so it
    # can never stand in front of anything Kiln's environment provides.
    if folder.is_dir() and str(folder) not in sys.path:
        sys.path.append(str(folder))
    program = _bundled_program()
    if program is None:
        return None
    return program, ("addon" if _is_inside(program, folder) else "extra")


def _system_program() -> str | None:
    path = shutil.which("ffmpeg")
    if path:
        return path
    for candidate in _SYSTEM_PLACES:
        if os.path.isfile(candidate):
            return candidate
    return None


def _reads_secure_streams(program: str) -> bool:
    """Whether *program* lists the secure protocol; asked once per program file per process."""
    try:
        stat = os.stat(program)
    except OSError:
        return False
    key = ("secure", os.path.realpath(program), str(stat.st_mtime_ns), str(stat.st_size))
    if key not in _LEARNED:
        _LEARNED[key] = _check_program(program) == ""
    return _LEARNED[key]


def _system_cannot() -> bool:
    """Whether a program on this computer was passed over because it cannot open a secure stream."""
    system = _system_program()
    return system is not None and not _reads_secure_streams(system)


def _system_command(files: tuple[Path, ...] | None = None) -> str | None:
    """The line that installs the camera program from this computer's own packages, or ``None``."""
    release = _os_release(files or _OS_RELEASE_FILES)
    names = [release.get("ID", ""), *release.get("ID_LIKE", "").split()]
    for name in names:
        for family, line in _SYSTEM_INSTALL:
            if name in family:
                return line
    return None


def _os_release(files: tuple[Path, ...]) -> dict[str, str]:
    """The first readable os-release file's fields, lower-cased values, unquoted."""
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        fields: dict[str, str] = {}
        for line in text.splitlines():
            key, sep, value = line.strip().partition("=")
            if not sep or key.startswith("#"):
                continue
            try:
                words = shlex.split(value)
            except ValueError:
                words = [value.strip("\"'")]
            fields[key] = " ".join(words).lower()
        return fields
    return {}


def _bundled_program() -> str | None:
    """The program the bundled package names, from wherever it loads right now."""
    for _attempt in range(2):
        # Python remembers folders that had nothing to load; forget that first.
        importlib.invalidate_caches()
        try:
            program = importlib.import_module(_MODULE).get_ffmpeg_exe()
        except Exception:  # noqa: BLE001 -- absent or broken both mean "not here"
            program = None
        if program and os.path.isfile(str(program)):
            return str(program)
        # A copy loaded from a folder that has since moved answers wrongly
        # for ever; drop it so the next look loads what is there now.
        if not _forget_bundled():
            break
    return None


def _forget_bundled() -> bool:
    names = [n for n in sys.modules if n == _MODULE or n.startswith(f"{_MODULE}.")]
    for name in names:
        sys.modules.pop(name, None)
    return bool(names)


def _is_inside(path: str, folder: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(folder.resolve())
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Who needs it
# ---------------------------------------------------------------------------


def _adapter_says_so(adapter: Any) -> bool:
    try:
        return getattr(adapter, "camera_needs_addon", lambda: False)() is True
    except Exception:  # noqa: BLE001 -- an adapter that cannot say is not nudged
        return False


def parts_needed(adapter: Any) -> tuple[str, ...]:
    """The add-on parts *adapter*'s camera needs: its own word, else the stills part."""
    if not _adapter_says_so(adapter):
        return ()
    ask = getattr(adapter, "camera_addon_parts", None)
    try:
        named = tuple(part for part in (ask() if callable(ask) else ()) if part in PARTS)
    except Exception:  # noqa: BLE001 -- an adapter that cannot say needs what most do
        named = ()
    return named or (STILLS,)


def _waiting_on(part: str) -> bool:
    if part == RECEIVER and _LEARNED.get(_RECEIVER_NO_BUILD, False):
        return False
    return not _part_present(part)


def needed_by(adapter: Any) -> bool:
    """Whether *adapter*'s camera needs a part of the add-on this computer lacks."""
    return any(_waiting_on(part) for part in parts_needed(adapter))


def printers_needing(adapters: Mapping[str, Any]) -> list[str]:
    """The names in *adapters* whose camera is waiting on the add-on, in order."""
    return [name for name, adapter in adapters.items() if needed_by(adapter)]


def parts_wanted(adapters: Mapping[str, Any]) -> tuple[str, ...]:
    """Every add-on part the cameras in *adapters* need, in :data:`PARTS` order; the stills part when none do."""
    needed = {part for adapter in adapters.values() for part in parts_needed(adapter)}
    return tuple(part for part in PARTS if part in needed) or (STILLS,)


def parts_for_printer_types(types: Any) -> tuple[str, ...]:
    """The add-on parts saved printers of *types* may need: the stills part, and the receiver for its types."""
    wanted = {STILLS}
    if any(str(kind).strip().lower() in RECEIVER_PRINTER_TYPES for kind in types):
        wanted.add(RECEIVER)
    return tuple(part for part in PARTS if part in wanted)


def _camera_needs(camera: ExternalCamera | None) -> bool:
    from kiln.printers.base import _is_rtsp

    return camera is not None and _is_rtsp(camera.snapshot_url or camera.stream_url)


# ---------------------------------------------------------------------------
# What is said
# ---------------------------------------------------------------------------


def command() -> str:
    """The line a person types on this computer to add the add-on."""
    from kiln.cli_command import kiln_command

    return kiln_command("install-camera")


def refusal(*, yours: bool = False, part: str = STILLS) -> CameraStreamError:
    """The refusal a camera door raises when a part of the add-on is missing.

    Its message is the sentence for the person (``yours`` for a camera they
    registered themselves; the no-build sentence once this process has heard
    the add-on has no build of *part* for this computer) and its code is
    :data:`REFUSAL_CODE`.
    """
    if part == RECEIVER and _LEARNED.get(_RECEIVER_NO_BUILD, False):
        message = WORDS["receiver_no_build"]
    elif part != RECEIVER and _no_build_heard():
        message = _no_build_words(system_cannot=not yours and _system_cannot())[0]
    else:
        message = WORDS["needed_yours" if yours else "needed"]
    exc = CameraStreamError(message, code=REFUSAL_CODE)
    exc.yours = yours  # type: ignore[attr-defined]
    return exc


def block(*, printer_name: str | None = None, moment: str, yours: bool = False) -> dict[str, Any]:
    """What an agent reads when a camera is waiting on the add-on.

    *moment* is where it is being said: ``"snapshot"``, ``"setup"`` (a printer
    was just added; the message names it) or ``"health"``.  ``status`` is
    ``"needed"``: ``install`` names the call that adds it, after a yes, and
    ``command`` the line that adds it from a terminal on this computer.  The
    same block is said on every kind of install, including a copy of Kiln
    another program keeps up to date.  Once this process has heard that the
    add-on has no build for this computer, ``status`` is ``"no_build"``:
    nothing to call, and ``command`` (when the system is known) installs the
    camera program from the system's own packages.
    """
    if moment not in MOMENTS:
        raise ValueError(f"moment must be one of {MOMENTS}, not {moment!r}")
    if _no_build_heard():
        return _no_build_block(printer_name=printer_name, moment=moment, yours=yours)
    if moment == "setup":
        message = WORDS["setup"].format(printer=printer_name or "Your printer")
    else:
        message = WORDS["needed_yours" if yours else "needed"]
    return {
        "status": "needed",
        "message": message,
        "ask": WORDS["ask"],
        "install": {"tool": _INSTALL_TOOL["tool"], "arguments": dict(_INSTALL_TOOL["arguments"])},
        "command": command(),
        "free": True,
        "restart_required": False,
        "agent_note": _NOTE_NEEDED,
    }


def _no_build_block(*, printer_name: str | None, moment: str, yours: bool) -> dict[str, Any]:
    message, line = _no_build_words(system_cannot=not yours and _system_cannot())
    if moment == "setup":
        message = f"{printer_name or 'Your printer'} is ready. {message}"
    found: dict[str, Any] = {"status": "no_build", "message": message}
    if line:
        found["command"] = line
    found.update({"free": True, "restart_required": False, "agent_note": _NOTE_NO_BUILD})
    return found


def _no_build_heard() -> bool:
    return _LEARNED.get(_NO_BUILD, False)


#: Opening a place to type a line, on each kind of computer.  Windows is
#: Command Prompt, not PowerShell: the line Kiln writes there can start with a
#: quoted program path, which PowerShell will not run without a prefix.
_OPEN_TYPING_APP = {
    "darwin": "open Terminal (press Command-Space, type Terminal, press Return)",
    "win32": "open Command Prompt (press the Windows key, type cmd, press Enter)",
}
_RETURN_KEY = {"darwin": "Return"}


def _steps(line: str, *, on_that_computer: bool = False) -> str:
    """Numbered steps that get *line* typed on the computer Kiln runs on.

    *on_that_computer*: the sentence before them already named the computer
    connected to the printer, so step 1 says "that computer".  A line that
    starts with ``sudo`` asks for the computer's password, so a last step
    says so.
    """
    where = "On that computer" if on_that_computer else "On the computer connected to your printer"
    opening = _OPEN_TYPING_APP.get(sys.platform, "open a terminal")
    key = _RETURN_KEY.get(sys.platform, "Enter")
    steps = [f"{where}, {opening}.", f"Paste this line and press {key}: `{line}`"]
    if line.startswith("sudo "):
        steps.append("Type your computer's password when it asks, then try again.")
    elif on_that_computer:
        steps.append("Then try again.")
    return "\n".join(f"{n}. {step}" for n, step in enumerate(steps, 1))


def _no_build_words(*, system_cannot: bool = False) -> tuple[str, str | None]:
    """(sentence, the system's own line or ``None``) for a computer the add-on has no build for.

    *system_cannot*: a program is already on this computer but cannot open a
    secure stream, so the sentence says that instead.
    """
    key = "system_cannot" if system_cannot else "no_build"
    line = _system_command()
    if line is None:
        return WORDS[f"{key}_any"], None
    return WORDS[key].format(steps=_steps(line, on_that_computer=True)), line


def refusal_fields(exc: BaseException | None) -> dict[str, Any]:
    """``{RESULT_KEY: block}`` to ride beside a refusal with this add-on's code, else ``{}``."""
    if getattr(exc, "code", None) != REFUSAL_CODE:
        return {}
    return {RESULT_KEY: block(moment="snapshot", yours=bool(getattr(exc, "yours", False)))}


def setup_line(adapter: Any, *, door: str) -> str:
    """One line for the moment a printer is added, or ``""`` when nothing is needed.

    *door* is ``"cli"`` (a person reads it; it carries the command) or
    ``"tool"`` (an agent reads it; it names the call).
    """
    return _line(door) if needed_by(adapter) else ""


def setup_line_for_camera(camera: ExternalCamera, *, door: str) -> str:
    """:func:`setup_line` for a camera the person registered, with no adapter to ask."""
    return _line(door, yours=True) if _camera_needs(camera) and ffmpeg_path() is None else ""


def _line(door: str, *, yours: bool = False) -> str:
    if door not in ("cli", "tool"):
        raise ValueError(f'door must be "cli" or "tool", not {door!r}')
    if _no_build_heard():
        return f"Camera: {_no_build_words(system_cannot=not yours and _system_cannot())[0]}"
    if door == "tool":
        return WORDS["tool_line"]
    return WORDS["cli_line"].format(command=command())


# ---------------------------------------------------------------------------
# Adding it
# ---------------------------------------------------------------------------


def install(
    *,
    confirm: bool,
    parts: Any = None,
    runner: Callable[..., Any] | None = None,
    find_spec: Callable[[str], object] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Add the camera add-on's *parts* to Kiln's own folder and say what happened.

    *parts* defaults to the stills part (:data:`STILLS`); :func:`parts_wanted`
    names what a computer's printers need.  Nothing runs unless *confirm* is
    true, this is a person's own computer, and a part asked for is missing.
    Kiln's own files and environment are never written, so it is safe while a
    print runs and on a copy of Kiln another program keeps up to date.  Each
    part's folder appears only once what is in it has been run and shown to
    work; a failed or interrupted install leaves nothing behind.

    ``status``: ``not_here`` | ``already_installed`` | ``needs_confirmation``
    | ``offline`` | ``no_build`` | ``failed`` | ``installed``.  ``no_build``
    is the installer's word that no build of a part fits this computer: for
    the stills part, ``command``, when the system is known, installs the
    camera program from the system's own packages (Kiln never runs it), and
    this process stops offering that part until an install succeeds; the
    receiver part has no stand-in.  Every result carries ``ok``, ``message``
    (for the person), ``agent_note`` and ``restart_required`` (always false).
    *runner*, *find_spec* and *which* are injected in tests.
    """
    from kiln.update_nudge import _hosted_multitenant

    if _hosted_multitenant():
        return _result(
            "not_here",
            WORDS["not_here"],
            "This runs only on the person's own computer, never on Kiln's servers. "
            "Say `message`.",
        )
    wanted = tuple(part for part in PARTS if part in set(parts or (STILLS,)))
    missing = [part for part in wanted if not _part_present(part)]
    if not missing:
        return _result(
            "already_installed",
            WORDS["already"],
            "Nothing was changed. Take the snapshot now and show the picture.",
            ok=True,
        )
    if not confirm:
        return _result(
            "needs_confirmation",
            WORDS["confirm"],
            "Nothing was changed. Say `message`; only after the person says yes, call "
            'upgrade_kiln(addon="camera", confirm=true).',
        )
    added: list[str] = []
    for part in missing:
        failure = _add_part(part, runner=runner, find_spec=find_spec, which=which)
        if failure is not None:
            return {**failure, "part": part, "added_parts": added}
        added.append(part)
    return _result(
        "installed",
        WORDS["added"],
        "Say `message`, then take the snapshot again now and show the picture. "
        "No restart is needed.",
        ok=True,
    )


def _add_part(
    part: str,
    *,
    runner: Callable[..., Any] | None,
    find_spec: Callable[[str], object] | None,
    which: Callable[[str], str | None] | None,
) -> dict[str, Any] | None:
    """Stage, check and place one part; the failure to say, or ``None`` once it is in."""
    from kiln import self_update

    final = addon_dir() if part == STILLS else receiver_dir()
    requirements: tuple[str, ...] = (PIP_REQUIREMENT,) if part == STILLS else RECEIVER_REQUIREMENTS
    staging = final.with_name(f"{final.name}.staging-{os.getpid()}")
    argvs = self_update.installer_argvs(
        requirements if part == RECEIVER else PIP_REQUIREMENT,
        target=staging, find_spec=find_spec, which=which,
    )
    if not argvs:
        return _failed("This copy of Kiln has no installer it can run.")
    try:
        return _stage_and_place(argvs, part=part, staging=staging, final=final, runner=runner)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _stage_and_place(
    argvs: list[list[str]], *, part: str, staging: Path, final: Path, runner: Callable[..., Any] | None,
) -> dict[str, Any] | None:
    from kiln import self_update

    shutil.rmtree(staging, ignore_errors=True)
    try:
        staging.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _failed(str(exc))
    run = self_update.run_installer(argvs, runner=runner)
    installer = " ".join(run.argv or [])
    if not run.ok:
        if run.offline:
            return _result(
                "offline",
                WORDS["offline"],
                "Nothing was changed. Say `message` and try again later.",
                retryable=True,
                detail=run.tail,
                installer=installer,
            )
        if run.no_build and part == RECEIVER:
            _LEARNED[_RECEIVER_NO_BUILD] = True
            return _result(
                "no_build", WORDS["receiver_no_build"], _NOTE_RECEIVER_NO_BUILD,
                detail=run.tail, installer=installer,
            )
        if run.no_build:
            _LEARNED[_NO_BUILD] = True
            message, line = _no_build_words()
            return _result(
                "no_build", message, _NOTE_NO_BUILD, command=line, detail=run.tail, installer=installer,
            )
        return _failed(run.tail, installer=installer)

    problem = (
        _staged_problem(staging, runner=runner) if part == STILLS else _staged_receiver_problem(staging, runner=runner)
    )
    if problem:
        return _failed(problem, installer=installer)
    try:
        # One rename, so another look finds the whole part or none of it.
        if final.exists():
            shutil.rmtree(final)
        os.replace(staging, final)
    except OSError as exc:
        return _failed(str(exc), installer=installer)
    if not _part_present(part):
        shutil.rmtree(final, ignore_errors=True)
        return _failed("The add-on was placed but Kiln could not load it.", installer=installer)
    _LEARNED.pop(_NO_BUILD if part == STILLS else _RECEIVER_NO_BUILD, None)
    return None


def _staged_receiver_problem(staging: Path, *, runner: Callable[..., Any] | None) -> str:
    """Why the staged receiver part cannot be loaded, or ``""`` when it loads beside Kiln's own packages."""
    probe = f"import sys; sys.path.append({str(staging)!r}); import " + ", ".join(_RECEIVER_MODULES)
    try:
        proc = (runner or subprocess.run)(
            [sys.executable, "-c", probe], capture_output=True, text=True, timeout=_RECEIVER_CHECK_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 -- a check that cannot start is the finding
        return f"The receiver could not be checked on this computer ({_plain_words.said(exc)})."
    if proc.returncode != 0:
        return "The receiver did not load on this computer."
    return ""


def _staged_problem(staging: Path, *, runner: Callable[..., Any] | None) -> str:
    """Why the staged add-on cannot be used, or ``""`` when it runs and opens secure streams."""
    program = _program_in(staging)
    if program is None:
        return "The installer finished, but the add-on's program is not in what it installed."
    return _check_program(program, runner=runner)


def _check_program(program: str, *, runner: Callable[..., Any] | None = None) -> str:
    """Why *program* cannot cut a picture from an encrypted stream, or ``""`` when it can."""
    argv = [program, "-hide_banner", "-protocols"]
    try:
        proc = (runner or subprocess.run)(
            argv, capture_output=True, text=True, timeout=_CHECK_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 -- a program that cannot start is the finding
        return f"The program did not run on this computer ({_plain_words.said(exc)})."
    if proc.returncode != 0:
        return "The program did not run on this computer."
    listed = f"{proc.stdout or ''}\n{proc.stderr or ''}".split()
    if _SECURE_PROTOCOL not in listed:
        return "The program cannot open a secure stream."
    return ""


def _program_in(folder: Path) -> str | None:
    """The program the package staged in *folder* names, leaving nothing loaded from there."""
    _forget_bundled()
    sys.path.insert(0, str(folder))
    try:
        return _bundled_program()
    finally:
        with contextlib.suppress(ValueError):
            sys.path.remove(str(folder))
        _forget_bundled()


def _failed(detail: str, *, installer: str = "") -> dict[str, Any]:
    line = command()
    return _result(
        "failed",
        WORDS["failed"].format(steps=_steps(line)),
        "Nothing was left behind. Relay `message` with `command` exactly as written, or run "
        "`command` yourself if you can run commands on the computer connected to the "
        "printer, and say when it is done. "
        f"`detail` and `installer` are for you only. {_NOTE_FOR_AGENT_ONLY}",
        command=line,
        detail=detail,
        installer=installer,
    )


def _result(
    status: str, message: str, agent_note: str, *, ok: bool = False, **extra: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "addon": ADDON,
        "message": message,
        "agent_note": agent_note,
        "restart_required": False,
    }
    result.update({k: v for k, v in extra.items() if v not in ("", None)})
    return result
