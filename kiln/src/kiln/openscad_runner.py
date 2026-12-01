"""The one way Kiln launches OpenSCAD, so one place owns the crash retry.

Every OpenSCAD invocation in Kiln — STL compiles, PNG previews, syntax
validation, even the ``--version`` and ``--help`` probes — goes through
:func:`run_openscad`.  Nothing else in the package may call
``subprocess.run`` on an OpenSCAD binary; ``test_openscad_runner.py``
pins that, because a shared helper nobody calls is the same bug with
extra steps.

It is also where a source written as named modules composed by ``main()``
compiles to that ``main()`` (:func:`kiln.scad_main.runnable_inputs`), so every
door that hands OpenSCAD a file gets the same answer.

It is where a process that runs OpenSCAD for more than one person has its
say over every launch (:func:`set_host_policy`): which files the source may
read, how long a launch may run, and how many may run at once.  A plain
install sets no policy and runs every launch as before.

It is where OpenSCAD finds the BOSL2 and MCAD libraries Kiln ships: every
launch runs with them first on ``OPENSCADPATH`` (:func:`openscad_env`).

And it is where a compile that left part of the model out stops counting as
a success.  OpenSCAD warns when it cannot find an included library, a file it
imports, or a module, then leaves that part out, exits 0 and writes the rest.
:func:`run_openscad` reports such a run as failed, names what was missing,
and deletes the partial file (:func:`left_out_parts`).

The same holds for a setting OpenSCAD ignored.  A module called with an
argument it has no parameter for gets a warning, keeps its default, and the
compile exits 0 with a part of the wrong size.  :func:`ignored_settings` reads
those warnings from the caller's own source (a bundled library's internals
are not the caller's to fix), and :func:`run_openscad` refuses the run,
naming each setting and its line.

And it is where a mesh the fast engine left open is rebuilt with the exact
one.  When a compile not already on CGAL writes an STL that is not closed, and
its only flaw is separate closed pieces that touch, the pieces that touch are
joined into one closed solid in place (:func:`_joined_touching_pieces`), and
that file is kept when it is closed and the same part, so the same source
makes the same file however busy the machine is.  Otherwise the
same command runs once more with ``--backend=cgal``, within
:data:`EXACT_ENGINE_TIMEOUT_S`, and its file is kept only if it is closed;
otherwise the first file stays.  An
OpenSCAD too old to know the option refuses it, and the first file stays.
When the first file stays although it is open, the returned object says so:
``fast_engine_kept`` holds the sentence a person reads, what the file is, why
the exact engine's file did not replace it, and what to do
(:func:`fast_engine_kept_sentence`).
Before that check, at any size, a binary STL from such a compile is written
again without its triangles collapsed to a line or a point
(:func:`kiln.generation.validation.drop_collapsed_triangles`), the rest byte
for byte, so a part is judged closed exactly when it is closed apart from
them (``TestTrianglesCollapsedToALineOrAPoint``).

The crash retry: when OpenSCAD dies of SIGSEGV before writing any output,
:func:`run_openscad` retries that crash and only that crash, on the rules its
own docstring lists, with the salvage rule
:data:`kiln.slicer._ORCA_SIGSEGV_RETURNCODES` follows for a process that died
*after* writing good output.  On macOS every launch also runs in the locale
:data:`_MACOS_LOCALE` names.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln import run_program
from kiln.scad_main import runnable_inputs
from kiln.scad_reads import LIBRARIES

logger = logging.getLogger(__name__)

__all__ = [
    "OPENSCAD_CRASH_RETURNCODES",
    "LaunchRefused",
    "bundled_library_path",
    "fast_engine_kept_sentence",
    "host_policy",
    "ignored_settings",
    "left_out_parts",
    "openscad_env",
    "present_signals",
    "refused_source",
    "run_openscad",
    "set_host_policy",
]


# ---------------------------------------------------------------------------
# A host's say over each launch
# ---------------------------------------------------------------------------
#
# A process that runs OpenSCAD for more than one person can set ONE policy
# here, and every launch in the process consults it, because every launch
# passes through :func:`run_openscad`.  A plain install sets none, and every
# launch runs exactly as it did before.
#
# A policy is any object with two methods:
#
# * ``refuse_source(source, source_dir)``: called with the text of each
#   OpenSCAD source file a launch would read, and the folder it sits in (the
#   folder relative ``import`` / ``surface`` names resolve against), before
#   OpenSCAD starts.  It returns ``None`` to allow, or the sentence the person
#   is shown; the launch then does not happen.
# * ``admit(timeout)``: a context manager entered around the launch.  It
#   yields the time limit, in seconds, the launch runs under (``None`` for
#   none), and may raise :class:`LaunchRefused` instead.
#
# A refused launch comes back as a failed run (exit code 1, the sentence on
# stderr, ``refused`` set on the returned object), so every caller's existing
# handling of a failed compile carries the sentence to the person.  A policy
# that raises anything else has not judged, and the launch is refused.

_host_policy: Any = None

#: The largest source file a policy is handed.  A source past it is refused
#: while a policy is set: a check that cannot read the whole file has not
#: checked it.
_SOURCE_CHECK_MAX_BYTES = 4 * 1024 * 1024

_POLICY_FAULT_MESSAGE = (
    "Kiln could not check this OpenSCAD source before compiling it, so it was not compiled."
)
_TOO_LARGE_TO_CHECK_MESSAGE = (
    "This OpenSCAD source is too large for Kiln to check before compiling it, so it was not "
    "compiled."
)


class LaunchRefused(Exception):
    """A host policy declined to start OpenSCAD.

    ``message`` is the sentence the person is shown; ``retryable`` says
    whether the same call may succeed if asked again later.
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable


def set_host_policy(policy: Any) -> Any:
    """Make *policy* the one every later launch in this process consults
    (``None`` removes it).  Returns the policy it replaced."""
    global _host_policy
    previous, _host_policy = _host_policy, policy
    return previous


def host_policy() -> Any:
    """The policy every launch consults, or ``None`` on a plain install."""
    return _host_policy


def refused_source(source: str, source_dir: str | None = None) -> str | None:
    """The host policy's refusal for OpenSCAD *source*, or ``None``.

    For code that checks source before writing it to a file, so the person
    hears the same answer a launch would give.  Always ``None`` with no
    policy set.
    """
    policy = _host_policy
    if policy is None:
        return None
    try:
        return policy.refuse_source(source, source_dir)
    except Exception:  # noqa: BLE001 -- a policy that could not judge has not judged
        logger.exception("OpenSCAD host policy failed while checking source")
        return _POLICY_FAULT_MESSAGE


#: OpenSCAD options whose value is the next argument.  An option that takes
#: a value only after ``=`` (``--render``, ``--preview``) is not one: the
#: argument after it is read as an input.
_TAKES_THE_NEXT_ARGUMENT = frozenset({
    "-o", "-d", "-m", "-p", "-P", "-D", "--D", "--summary-file", "--export-format",
    "--camera", "--imgsize", "--projection", "--colorscheme", "--view", "--backend",
    "--enable", "--csglimit", "--summary", "--animate", "--check-parameters",
    "--check-parameter-ranges",
})

#: Inputs OpenSCAD reads as a shape or a picture, never as source.
_NOT_SOURCE_SUFFIXES = (".stl", ".3mf", ".off", ".obj", ".amf", ".png", ".svg", ".dxf")


def _read_launch(
    argv: Sequence[str], cwd: str | None
) -> tuple[list[tuple[int, str]], list[str], str | None]:
    """``(sources, settings, unreadable)`` for a launch of *argv*: each input
    OpenSCAD reads as source, as ``(argument index, path)``; every ``-D``
    setting (``-D x``, ``-Dx``, ``--D x``, ``--D=x``), which OpenSCAD reads
    as one more line of the source; and why the arguments cannot be read for
    their sources (an input that is not a file, a source on standard input),
    or ``None``."""
    sources: list[tuple[int, str]] = []
    settings: list[str] = []
    args = list(argv)
    i = 1
    while i < len(args):
        arg = args[i]
        if arg in ("-D", "--D"):
            if i + 1 < len(args):
                settings.append(args[i + 1])
            i += 2
            continue
        if arg.startswith("--D="):
            settings.append(arg[4:])
        elif arg.startswith("-D"):
            settings.append(arg[2:])
        elif arg in _TAKES_THE_NEXT_ARGUMENT:
            i += 2
            continue
        elif arg == "-":
            return sources, settings, "it reads a source from standard input"
        elif not arg.startswith("-"):
            path = os.path.join(cwd, arg) if cwd and not os.path.isabs(arg) else arg
            if not os.path.isfile(path):
                return sources, settings, f"it names an input that is not a file ({arg!r})"
            if not arg.lower().endswith(_NOT_SOURCE_SUFFIXES):
                sources.append((i, path))
        i += 1
    return sources, settings, None


def _source_refusal(
    argv: Sequence[str], cwd: str | None
) -> tuple[str | None, list[str], list[str]]:
    """``(refusal, argv, copies)``: the host policy's refusal for anything a
    launch of *argv* would read as source, or the argv to start, each source
    swapped for a private copy of the text the policy judged, beside the file
    so a relative name in it resolves as before, and those copies.  OpenSCAD
    then reads exactly what was judged: nothing can change between the two."""
    sources, settings, unreadable = _read_launch(argv, cwd)
    if unreadable:
        return f"Kiln did not compile this: {unreadable}.", list(argv), []
    out, copies = list(argv), []
    try:
        for index, path in sources:
            real = os.path.realpath(path)
            if os.path.getsize(real) > _SOURCE_CHECK_MAX_BYTES:
                return _TOO_LARGE_TO_CHECK_MESSAGE, list(argv), _remove(copies)
            source = Path(real).read_text(encoding="utf-8", errors="replace")
            refusal = refused_source(source, os.path.dirname(real))
            if refusal is not None:
                return refusal, list(argv), _remove(copies)
            handle, copy = tempfile.mkstemp(
                dir=os.path.dirname(real), prefix=".checked-", suffix=os.path.splitext(real)[1] or ".scad",
            )
            with os.fdopen(handle, "w", encoding="utf-8") as held:
                held.write(source)
            copies.append(copy)
            out[index] = copy
        if settings:
            beside = os.path.dirname(os.path.realpath(sources[0][1])) if sources else None
            refusal = refused_source("".join(f"{s};\n" for s in settings), beside)
            if refusal is not None:
                return refusal, list(argv), _remove(copies)
    except OSError as exc:
        return f"Kiln could not hold this source to check it ({_plain_words.said(exc)}), so it was not compiled.", list(argv), _remove(copies)
    return None, out, copies


def _remove(paths: list[str]) -> list[str]:
    for path in paths:
        with contextlib.suppress(OSError):
            os.remove(path)
    return []


def _refused_launch(
    argv: Sequence[str], message: str, *, text: bool, retryable: bool = False,
) -> subprocess.CompletedProcess:
    """A launch that never happened, shaped as the failed run callers handle."""
    stderr: Any = message.rstrip() + "\n"
    refused = subprocess.CompletedProcess(list(argv), 1, "" if text else b"",
                                          stderr if text else stderr.encode("utf-8"))
    refused.refused = True  # type: ignore[attr-defined]
    refused.retryable = retryable  # type: ignore[attr-defined]
    logger.warning("OpenSCAD launch refused by the host policy: %s", message)
    return refused


def present_signals(*names: str) -> frozenset[int]:
    """The numbers of the named signals this platform defines.

    CPython's :mod:`signal` module on Windows has no ``SIGBUS`` and no
    ``SIGTRAP``; reading either as an attribute raises at import time and
    takes every ``kiln`` entrypoint down with it (issue #146).  A crash
    set is built from whatever the platform offers and degrades, on
    Windows, to ``SIGSEGV`` alone — which is right: the startup race the
    sets exist for is a macOS libc bug, and a platform that cannot spell
    the signal cannot produce the crash.
    """
    return frozenset(
        int(sig) for sig in (getattr(signal, name, None) for name in names) if sig is not None
    )


#: Signals treated as "the process crashed on its way up, try again".
#:
#: Only the memory-fault signals.  The exclusions are the point:
#:
#: - ``SIGABRT`` is how a C++ assertion or an uncaught exception exits.
#:   OpenSCAD can abort on genuinely bad geometry, and that is a real
#:   answer about a real model — retrying it burns time to print the
#:   same message twice.
#: - ``SIGKILL`` is the OOM killer or a human.  A retry of an
#:   out-of-memory kill is a second trip to the same wall, on a machine
#:   that just told us it is out of room.
#: - ``SIGTERM``/``SIGINT`` are somebody asking for this to stop.
#:   Restarting it is the opposite of what was asked.
_CRASH_SIGNALS = present_signals("SIGSEGV", "SIGBUS")

#: Return codes that mean one of :data:`_CRASH_SIGNALS` killed the child.
#:
#: :func:`subprocess.run` reports a signal death as a negative return
#: code.  The ``128 + N`` spellings cannot arise from this module — it
#: never launches through a shell — and are carried for the same reason
#: :mod:`kiln.slicer` carries them: cheap, and correct if a caller ever
#: hands a result from elsewhere to :func:`crashed_on_startup`.
OPENSCAD_CRASH_RETURNCODES = frozenset(
    {-sig for sig in _CRASH_SIGNALS} | {128 + sig for sig in _CRASH_SIGNALS}
)

#: How long a run may take and still be blamed on the startup race.
#:
#: The captured crash happens in ``localization_init()`` — before argument
#: parsing, before the file is opened, milliseconds into the process.  A
#: segfault forty seconds into a CGAL boolean is a different animal, and
#: retrying it means waiting out that boolean two more times to be told
#: the same thing.  Ten seconds is far past any plausible startup on a
#: loaded machine and far short of real geometry work.
_STARTUP_CRASH_WINDOW_S = 10.0

#: Total attempts, so two retries after the first crash.
#:
#: A startup-lottery crash is independent per launch, so a third ticket
#: costs milliseconds and buys real coverage.  Beyond that the odds say
#: it is not the lottery, and the honest move is to report the crash
#: rather than keep pulling the handle.
_DEFAULT_ATTEMPTS = 3


def _signal_name(returncode: int) -> str:
    """Human-readable name for a crash return code (``-11`` -> ``SIGSEGV``)."""
    number = -returncode if returncode < 0 else returncode - 128
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def _wrote_output(output_path: str | None) -> bool:
    """Whether *output_path* names a file with bytes in it.

    Deliberately only "non-empty", not "valid": this decides whether a
    retry is worth trying, and the caller is the one that knows what a
    good STL or PNG looks like.  Every call site already validates its
    own output — see the ``st_size > 84`` binary-STL check in
    :mod:`kiln.model_visualizer` — and a crash that still wrote
    something belongs in front of that check, not in place of it.
    """
    if not output_path:
        return False
    try:
        return os.path.getsize(output_path) > 0
    except OSError:
        return False


def crashed_on_startup(result: subprocess.CompletedProcess) -> bool:
    """Whether *result* looks like the upstream OpenSCAD startup crash.

    Exposed so error-message code can say "this was a known upstream
    crash, not your model" without re-deriving the return codes.
    """
    return result.returncode in OPENSCAD_CRASH_RETURNCODES


def bundled_library_path() -> str:
    """The folder of OpenSCAD libraries Kiln ships (BOSL2, MCAD), in the wheel."""
    return str(Path(__file__).resolve().parent / "data" / "scad_libraries")


def bundled_font_path() -> str:
    """The folder of fonts Kiln ships for carved text, in the wheel."""
    return str(Path(__file__).resolve().parent / "data" / "fonts")


#: The name of an environment variable that holds a secret: a key, a token, a
#: password, a database address.  OpenSCAD needs none of them.
_SECRET_NAME = re.compile(
    r"SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|PRIVATE|ACCESS_CODE|DSN"
    r"|DATABASE_URL|(?:^|_)(?:API_?)?KEYS?(?:_|$)",
    re.IGNORECASE,
)

#: The locale every OpenSCAD launch on macOS runs in (``LC_ALL``): ``C``, the
#: locale a process starts in, so OpenSCAD's own startup locale setting
#: changes nothing.  Pinned by ``TestOpenSCADLocale``.
_MACOS_LOCALE = "C"


def openscad_env() -> dict[str, str]:
    """The environment every OpenSCAD launch gets.

    This process's environment without a variable whose name says it holds a
    secret (:data:`_SECRET_NAME`): a source compiled for someone else must
    find nothing of the server's own there.  Then Kiln's bundled libraries first on
    ``OPENSCADPATH``: first, so ``include <BOSL2/...>`` reaches the copy Kiln
    ships even where another one is installed.  Folders already on the path
    stay, after it.  Kiln's bundled fonts are added on ``OPENSCAD_FONT_PATH``
    the same way, so ``text()`` draws them on a machine that has none of
    them installed.  On macOS, ``LC_ALL`` is :data:`_MACOS_LOCALE`.
    """
    env = {name: value for name, value in os.environ.items() if not _SECRET_NAME.search(name)}
    if sys.platform == "darwin":
        env["LC_ALL"] = _MACOS_LOCALE
    library = bundled_library_path()
    if os.path.isdir(library):
        rest = [p for p in env.get("OPENSCADPATH", "").split(os.pathsep) if p and p != library]
        env["OPENSCADPATH"] = os.pathsep.join([library, *rest])
    fonts = bundled_font_path()
    if os.path.isdir(fonts):
        rest = [p for p in env.get("OPENSCAD_FONT_PATH", "").split(os.pathsep) if p and p != fonts]
        env["OPENSCAD_FONT_PATH"] = os.pathsep.join([fonts, *rest])
    return env


#: OpenSCAD's words for a part of the source it could not build, a pattern
#: that reads the name out of the warning, and what that name is.  After every
#: one of these OpenSCAD leaves that part out, exits 0 and writes the rest, so
#: a caller reading the exit code keeps a partial part as the whole one.  An
#: unknown FUNCTION is not here: it returns undef, which OpenSCAD reports again
#: where the value is used, and it leaves no part out by itself.  A name ends
#: at a quote followed by punctuation, a space or the end, because the
#: warnings themselves contain apostrophes ("Can't", "couldn't").
_LEFT_OUT_WARNINGS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("Can't find include file", re.compile(r"include file '(.+?)'(?=[.,\s]|$)"), "library"),
    ("Can't open library", re.compile(r"library '(.+?)'(?=[.,\s]|$)"), "library"),  # use <...>
    ("Can't open import file", re.compile(r"import file '(.+?)'(?=[.,\s]|$)"), "file"),
    ("couldn't be opened", re.compile(r"file '(.+)' couldn't be opened"), "file"),  # surface()
    ("Ignoring unknown module", re.compile(r"module '(.+?)'(?=[.,\s]|$)"), "module"),
)
#: How many missing names the failure message lists before "and N more".
_LEFT_OUT_NAMES_SHOWN = 6


def left_out_parts(stderr: str | bytes | None) -> list[tuple[str, str]]:
    """``(kind, name)`` for each part OpenSCAD said it left out, once each.

    Only OpenSCAD's own ``WARNING:`` lines count, so a source that echoes the
    same words is not misread.  A file is named by its base name: the folder
    is a temporary one on Kiln's side, and the name is what the source wrote.
    A warning whose name cannot be read still counts, named by its own text.
    """
    if not stderr:
        return []
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    found: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("WARNING:"):
            continue
        for words, pattern, kind in _LEFT_OUT_WARNINGS:
            if words not in line:
                continue
            match = pattern.search(line)
            if match:
                name = os.path.basename(match.group(1)) if kind == "file" else match.group(1)
            else:
                name = line.removeprefix("WARNING:").strip()
            if (kind, name) not in found:
                found.append((kind, name))
            break
    return found


#: How each kind of missing part is named in the failure message.
_LEFT_OUT_LABELS = {"library": "library file", "file": "file", "module": "module"}


def _left_out_message(parts: list[tuple[str, str]]) -> str:
    """The sentence a failed caller shows: what was missing, and the fix."""
    shown = ", ".join(
        f"{_LEFT_OUT_LABELS[kind]} '{name}'" for kind, name in parts[:_LEFT_OUT_NAMES_SHOWN]
    )
    if len(parts) > _LEFT_OUT_NAMES_SHOWN:
        shown += f" and {len(parts) - _LEFT_OUT_NAMES_SHOWN} more"
    kinds = {kind for kind, _ in parts}
    fixes = []
    if "library" in kinds:
        # A missing library takes its modules with it: those are named too,
        # and defining them by hand is the wrong fix.
        fixes.append(
            "check the library file's name (Kiln ships BOSL2 and MCAD)"
            + ("; the missing modules most likely come from it" if "module" in kinds else "")
        )
    elif "module" in kinds:
        fixes.append("define the module or fix its name")
    if "file" in kinds:
        fixes.append("put the file where the source points")
    return (
        f"OpenSCAD left part of this model out (missing {shown}) and still reported "
        f"success, so Kiln deleted the partial file and counts the compile as failed. "
        f"To fix: {'; '.join(fixes)}."
    )


#: OpenSCAD's warning for an argument a module has no parameter for, across
#: versions (``variable "x"`` from 2021 on, a bare name before), with where it
#: was written when OpenSCAD says.
_IGNORED_SETTING = re.compile(
    r'variable "?([A-Za-z_$][\w$]*)"? not specified as parameter'
    r"(?: in file (.+?), line (\d+))?"
)
#: The bundled libraries: a warning raised inside one is not the caller's.
_LIBRARY_FOLDERS = LIBRARIES


def ignored_settings(stderr: str | bytes | None) -> list[tuple[str, int | None]]:
    """``(setting, line)`` for each argument OpenSCAD ignored in the caller's
    own source, once each, in the order OpenSCAD reported them.

    Only OpenSCAD's own ``WARNING:`` lines count.  A warning raised inside a
    bundled library is left out: the caller cannot fix the library's call.
    """
    if not stderr:
        return []
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    found: list[tuple[str, int | None]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("WARNING:"):
            continue
        match = _IGNORED_SETTING.search(line)
        if not match:
            continue
        where = match.group(2) or ""
        if any(part in _LIBRARY_FOLDERS for part in re.split(r"[\\/]", where)):
            continue
        entry = (match.group(1), int(match.group(3)) if match.group(3) else None)
        if entry not in found:
            found.append(entry)
    return found


def _ignored_message(settings: list[tuple[str, int | None]]) -> str:
    """The sentence a refused caller shows for settings OpenSCAD ignored."""
    shown = ", ".join(
        f"'{name}'" + (f" (line {line})" if line else "")
        for name, line in settings[:_LEFT_OUT_NAMES_SHOWN]
    )
    if len(settings) > _LEFT_OUT_NAMES_SHOWN:
        shown += f" and {len(settings) - _LEFT_OUT_NAMES_SHOWN} more"
    return (
        f"OpenSCAD ignored {shown}: the module it was given to has no setting by that name, "
        f"so the part would have come out at its default size, and Kiln counts the compile "
        f"as failed. To fix: use the module's own name for that setting."
    )


def _resolved_output(output_path: str | None, cwd: str | None) -> str | None:
    """*output_path* as the child saw it: relative paths are under *cwd*."""
    if not output_path:
        return None
    if cwd and not os.path.isabs(output_path):
        return os.path.join(cwd, output_path)
    return output_path


#: One of OpenSCAD's own messages: its kind in capitals, then a colon
#: (``WARNING:``, ``ECHO:``, ``TRACE:``, ``DEPRECATED:``, ``FONT-WARNING:``).
_OPENSCAD_MESSAGE = re.compile(r"^[A-Z][A-Z-]*:")


def _messages_only(stderr: str) -> str:
    """*stderr* without the report of a successful run (cache sizes, render
    time, the finished object's facet count), keeping OpenSCAD's messages.

    A refused run is a failure, and that report describes a part Kiln has just
    deleted; read as a failure's output, each line would be one more "error".
    """
    return "".join(
        line for line in stderr.splitlines(keepends=True) if _OPENSCAD_MESSAGE.match(line.lstrip())
    )


def _refused_for_left_out_parts(
    result: subprocess.CompletedProcess,
    parts: list[tuple[str, str]],
    *,
    cwd: str | None,
    output_path: str | None,
    ignored: list[tuple[str, int | None]] | None = None,
) -> subprocess.CompletedProcess:
    """*result* as a failed run: exit 1, the message first on stderr, no file.

    After the message come OpenSCAD's own messages (what it left out and
    where, the source's echoes), not its report of a run that went well.  The
    partial file is deleted so no caller that looks for the file before the
    exit code can pick it up.  ``left_out_parts`` on the returned object
    carries the names for a caller that wants them as data.
    """
    path = _resolved_output(output_path, cwd)
    if path:
        with contextlib.suppress(OSError):
            os.remove(path)
    said_why = [_left_out_message(parts)] if parts else []
    if ignored:
        said_why.append(_ignored_message(ignored))
    message = " ".join(said_why) + "\n"
    stderr = result.stderr
    if isinstance(stderr, bytes):
        said = _messages_only(stderr.decode("utf-8", "replace"))
        stderr = (message + said).encode("utf-8")
    else:
        stderr = message + _messages_only(stderr or "")
    refused = subprocess.CompletedProcess(result.args, 1, result.stdout, stderr)
    refused.left_out_parts = tuple(parts)  # type: ignore[attr-defined]
    refused.ignored_settings = tuple(ignored or ())  # type: ignore[attr-defined]
    logger.warning("%s", message.strip())
    return refused


def run_openscad(
    cmd: Sequence[str],
    *,
    timeout: float | None = None,
    cwd: str | None = None,
    text: bool = True,
    output_path: str | None = None,
    attempts: int = _DEFAULT_ATTEMPTS,
) -> subprocess.CompletedProcess:
    """Run an OpenSCAD command, retrying the upstream startup crash.

    A drop-in for ``run_program.run(cmd, capture_output=True, ...)`` at
    every OpenSCAD call site.  Output is always captured, because every
    OpenSCAD site in Kiln wants stderr.

    A rerun happens only when all of the following hold, and the whole
    point is what each one rules out:

    - the child died of :data:`_CRASH_SIGNALS` — so a non-zero exit with
      a real OpenSCAD diagnostic on stderr is returned untouched.  A
      syntax error in a user's SCAD is an answer, and retrying an answer
      just hides it behind a delay;
    - it wrote nothing to *output_path* — so a crash after a complete
      write is handed back for the caller to salvage, the same call the
      Orca path in :mod:`kiln.slicer` makes;
    - it died inside :data:`_STARTUP_CRASH_WINDOW_S` — so a crash during
      real geometry work is reported once instead of three times;
    - attempts remain.

    Timeouts and :exc:`OSError` (a missing or unrunnable binary) are not
    caught.  They propagate to the caller, which already handles both
    and would only be confused by three of them.

    :param cmd: Full argv, starting with the OpenSCAD binary path.
    :param timeout: Per-attempt timeout in seconds.  A retry gets a
        fresh one: a crash inside the startup window consumed none of it.
    :param cwd: Working directory for the child.
    :param text: Decode stdout/stderr as text.  ``False`` matches the
        sites that only test the return code and want bytes.
    :param output_path: The file this command is supposed to produce, if
        it produces one.  Without it a crash cannot be told from a crash
        that finished the job first, and the retry becomes willing to
        throw away good output.
    :param attempts: Total attempts including the first.  ``1`` disables
        retrying entirely.
    :returns: The :class:`subprocess.CompletedProcess` of the last
        attempt — a crash that outlives every retry is still returned,
        not raised, so existing error handling at each site keeps working.
        A run that exited 0 after leaving part of the model out, or after
        ignoring a setting in the caller's source, comes back with exit
        code 1, the reason first on stderr, ``left_out_parts`` and
        ``ignored_settings`` set, and *output_path* deleted.  A launch the
        host policy refused (:func:`set_host_policy`) never starts, and
        comes back the same way with ``refused`` set.  A compile whose file
        is the fast engine's although that engine left it open comes back
        with ``fast_engine_kept`` set to the sentence a person reads.
    """
    policy = _host_policy
    if policy is None:
        return _launch(cmd, timeout=timeout, cwd=cwd, text=text,
                       output_path=output_path, attempts=attempts)
    refusal, checked, copies = _source_refusal(cmd, cwd)
    if refusal is not None:
        return _refused_launch(cmd, refusal, text=text)
    try:
        admission = contextlib.ExitStack()
        try:
            limit = admission.enter_context(policy.admit(timeout))
        except LaunchRefused as refused:
            return _refused_launch(cmd, refused.message, text=text, retryable=refused.retryable)
        except Exception:  # noqa: BLE001 -- a policy that could not judge has not judged
            logger.exception("OpenSCAD host policy failed while admitting a launch")
            return _refused_launch(cmd, _POLICY_FAULT_MESSAGE, text=text)
        with admission:
            return _launch(checked, timeout=limit, cwd=cwd, text=text,
                           output_path=output_path, attempts=attempts)
    finally:
        _remove(copies)


def _launch(
    cmd: Sequence[str],
    *,
    timeout: float | None,
    cwd: str | None,
    text: bool,
    output_path: str | None,
    attempts: int,
) -> subprocess.CompletedProcess:
    """The launch itself, once any host policy has allowed it."""
    with runnable_inputs(cmd, cwd=cwd) as argv:
        result = _run_with_retry(argv, timeout=timeout, cwd=cwd, text=text,
                                 output_path=output_path, attempts=attempts)
        if result.returncode == 0:
            parts = left_out_parts(result.stderr)
            ignored = ignored_settings(result.stderr)
            if parts or ignored:
                return _refused_for_left_out_parts(result, parts, cwd=cwd,
                                                   output_path=output_path, ignored=ignored)
        if result.returncode == 0 and _EXACT_ENGINE_FLAG not in argv:
            _drop_collapsed_triangles(_resolved_output(output_path, cwd))
            result = _closed_by_the_exact_engine(
                argv, result, timeout=timeout, cwd=cwd, text=text,
                output_path=output_path, attempts=attempts,
            )
        return result


#: The flag that picks OpenSCAD's exact CGAL backend.  OpenSCAD 2024+ runs
#: its fast Manifold backend unless told otherwise.
_EXACT_ENGINE_FLAG = "--backend=cgal"
#: The longest the exact engine may take to close what the fast one left
#: open.  CGAL can be far slower, so past this the fast engine's file stands
#: and the delay a person waits stays bounded.
EXACT_ENGINE_TIMEOUT_S = 60.0
#: Files above this are not loaded to check; the cost is memory, not time.
_CLOSURE_CHECK_MAX_BYTES = 256 * 1024 * 1024
#: A fast-engine file past this many triangles is not rebuilt with the exact
#: engine, because the rebuild's memory grows with the triangle count and the
#: hosted server's memory is shared by every caller.  The parts the rebuild
#: exists for are far smaller than this.  The cap holds on a local install
#: too, so an open part past it keeps its fast file there as well.
_EXACT_ENGINE_MAX_TRIANGLES = 100_000
#: How far the exact engine's part may differ from the fast engine's and still
#: be the same part: its volume as a share of the fast one's (judged only when
#: the open file has a volume to judge; a file missing a whole face has none),
#: and its outer size as a share of the fast one's diagonal.  A closing seam
#: moves these by far less; a dropped feature moves them by far more, and the
#: exact engine's part is then not taken.
_SAME_PART_SHARE = 0.01


def release_checked_mesh() -> None:
    """Free the trimesh mesh a check just loaded, now rather than whenever.

    A trimesh mesh holds reference cycles, so it outlives the check that
    loaded it until Python's cycle collector happens to run, and whatever
    runs next peaks on top of it: after a hollow check, a relief carve's
    face record measured 360 MB still held and peaked 180 MB higher than it
    does alone.  Collecting here makes each step's peak its own.

    Call it only when a mesh was built.  A full collection walks every
    tracked object in the process and holds every thread while it does: in
    the hosted API (about two million objects) that was 0.39 s a call,
    against 0.4 ms for a check the triangle arrays answer on their own.
    """
    import gc

    gc.collect()


def _is_open_mesh(path: str) -> bool:
    """True when *path* is an STL whose surface has open or over-shared edges.

    Anything it cannot judge (no file, not an STL, too big, trimesh absent or
    unable to read it) counts as not open, so the compile is left alone.
    """
    if not path.lower().endswith(".stl") or not os.path.isfile(path):
        return False
    if os.path.getsize(path) > _CLOSURE_CHECK_MAX_BYTES:
        return False
    mesh = None
    try:
        from kiln.mesh_closure import is_watertight
        from kiln.mesh_frame import load_mesh

        closed = is_watertight(path)
        if closed is not None:
            return not closed
        mesh = load_mesh(path, force="mesh")
        return len(mesh.faces) > 0 and not mesh.is_watertight
    except Exception:  # noqa: BLE001 — an unreadable file is the caller's to report
        logger.debug("closure check could not read %s", path, exc_info=True)
        return False
    finally:
        if mesh is not None:
            mesh = None  # the last reference, dropped so the collection can free it
            release_checked_mesh()


def _drop_collapsed_triangles(path: str | None) -> None:
    """The fast engine's binary STL at *path* without its triangles collapsed
    to a line or a point (:func:`kiln.generation.validation.drop_collapsed_triangles`).

    A file it cannot read is left for the closure check to judge.
    """
    if not path or not path.lower().endswith(".stl") or not os.path.isfile(path):
        return
    from kiln.generation.validation import drop_collapsed_triangles

    try:
        dropped = drop_collapsed_triangles(path)
    except Exception:  # noqa: BLE001 — an unreadable file is the closure check's to judge
        logger.debug("collapsed-triangle pass could not read %s", path, exc_info=True)
        return
    if dropped:
        logger.info("Left %d triangle(s) collapsed to a line or a point out of %s.",
                    dropped, os.path.basename(path))


def _same_part(fast_path: str, exact_path: str) -> bool:
    """True when the exact engine's file is the fast engine's part, closed.

    Anything it cannot judge counts as the same part, as before this check.
    """
    try:
        import numpy as np

        from kiln.mesh_frame import load_mesh

        # The fast file is set aside as "<name>.stl.fast": name the type.
        fast = load_mesh(fast_path, file_type="stl", force="mesh")
        exact = load_mesh(exact_path, file_type="stl", force="mesh")
        if not len(fast.faces) or not len(exact.faces):
            return len(fast.faces) == len(exact.faces)
        diag = float(np.linalg.norm(fast.extents)) or 1.0
        if float(np.abs(fast.bounds - exact.bounds).max()) > _SAME_PART_SHARE * diag:
            return False
        fast_volume = abs(float(fast.volume))
        if not np.isfinite(fast_volume) or fast_volume <= _SAME_PART_SHARE * float(np.prod(fast.extents)):
            return True  # no volume to compare against; the outer size agreed
        return abs(abs(float(exact.volume)) - fast_volume) <= _SAME_PART_SHARE * fast_volume
    except Exception:  # noqa: BLE001 — an unreadable file leaves the old behaviour
        logger.debug("same-part check could not read %s / %s", fast_path, exact_path, exc_info=True)
        return True


def _closed_by_the_exact_engine(
    argv: list[str],
    fast: subprocess.CompletedProcess,
    *,
    timeout: float | None,
    cwd: str | None,
    text: bool,
    output_path: str | None,
    attempts: int,
) -> subprocess.CompletedProcess:
    """The exact engine's file when the fast one wrote an open mesh and it
    closes it into the same part; the fast file otherwise."""
    path = _resolved_output(output_path, cwd)
    if not path:
        return fast
    if path.lower().endswith(".stl"):
        from kiln.generation.validation import stl_facet_count

        count = stl_facet_count(path)
        if count is not None and count > _EXACT_ENGINE_MAX_TRIANGLES:
            # Read from the header before the closure check loads anything:
            # the fast file stands whether or not it is closed.
            logger.info("%s has %d triangles, past what the exact engine can rebuild in "
                        "its time; keeping the fast engine's file.", os.path.basename(path), count)
            return fast
    if not _is_open_mesh(path):
        return fast
    if _joined_touching_pieces(path):
        logger.info("OpenSCAD's fast engine left %s as separate pieces that touch; they are "
                    "joined into one closed solid.", os.path.basename(path))
        return fast

    kept = f"{path}.fast"
    os.replace(path, kept)
    budget = EXACT_ENGINE_TIMEOUT_S if timeout is None else min(timeout, EXACT_ENGINE_TIMEOUT_S)
    exact_argv = [argv[0], _EXACT_ENGINE_FLAG,
                  *(arg for arg in argv[1:] if not arg.startswith("--backend"))]
    try:
        exact = _run_with_retry(exact_argv, timeout=budget, cwd=cwd, text=text,
                                output_path=output_path, attempts=attempts)
    except subprocess.TimeoutExpired:
        exact = None
    closed = exact is not None and exact.returncode == 0 and os.path.isfile(path) and not _is_open_mesh(path)
    if closed and not _same_part(kept, path):
        logger.warning("OpenSCAD's exact engine closed %s but changed the part (it lost or added "
                       "geometry the fast engine made); keeping the fast engine's file.",
                       os.path.basename(path))
        os.replace(kept, path)
        return _kept_fast(fast, path, "changed", budget)
    if closed:
        os.remove(kept)
        logger.info("OpenSCAD's fast engine left %s open; the exact engine closed it.",
                    os.path.basename(path))
        return exact
    os.replace(kept, path)
    if exact is None:
        logger.warning("OpenSCAD's fast engine left %s open and the exact engine did not close "
                       "it within %.0fs; keeping the fast engine's file.", os.path.basename(path), budget)
        return _kept_fast(fast, path, "timed_out", budget)
    why = "failed" if exact.returncode != 0 else "still_open"
    logger.warning("OpenSCAD's fast engine left %s open and the exact engine %s; keeping the "
                   "fast engine's file.", os.path.basename(path),
                   "could not build it" if why == "failed" else "left it open too")
    return _kept_fast(fast, path, why, budget)


#: Why a compile's file is the fast engine's although that engine left it
#: open, as the clause a person reads after what the fast engine left.
_EXACT_ENGINE_KEPT_OUT = {
    "timed_out": "OpenSCAD's exact engine did not finish within {seconds} seconds",
    "failed": "OpenSCAD's exact engine could not build this model",
    "still_open": "OpenSCAD's exact engine did not close it either",
    "changed": ("OpenSCAD's exact engine closed it but lost or added part of the model, "
                "so its file was not used"),
}


def _kept_fast(
    fast: subprocess.CompletedProcess, path: str, why: str, budget: float,
) -> subprocess.CompletedProcess:
    """*fast* with ``fast_engine_kept`` set to what a person reads about the
    file at *path* (:func:`fast_engine_kept_sentence`)."""
    fast.fast_engine_kept = fast_engine_kept_sentence(path, why, budget)  # type: ignore[attr-defined]
    return fast


def _only_touching_pieces(path: str) -> bool | None:
    """True when the only flaw of the STL at *path* is separate closed pieces
    that touch; False when its surface has an open or pinched edge; None
    when it cannot be read.  Read by :mod:`kiln.mesh_bodies`, the reading
    every door that counts pieces asks."""
    try:
        from kiln.generation.validation import read_stl_triangles
        from kiln.mesh_bodies import read_triangles

        reading = read_triangles(read_stl_triangles(Path(path)))
    except Exception:  # noqa: BLE001 -- an unread file is said in general words
        logger.debug("piece reading could not read %s", path, exc_info=True)
        return None
    return bool(reading.sealed and reading.touching_edges)


def _joined_touching_pieces(path: str) -> bool:
    """Join the separate closed pieces that touch in the STL at *path* into
    one closed solid, in place, when that is the file's only flaw.

    True when the file was rewritten: every piece is a closed solid, the
    joined file is closed, and it is the same part (:func:`_same_part`).
    False, with the file as it was, otherwise.
    """
    joined_path = f"{path}.joined.stl"
    try:
        import manifold3d as mf
        import numpy as np
        import trimesh

        from kiln.generation.validation import read_stl_triangles
        from kiln.mesh_bodies import read_triangles

        triangles = np.asarray(read_stl_triangles(Path(path)), dtype=np.float64).reshape(-1, 3, 3)
        reading = read_triangles(triangles)
        if reading.piece_count < 2 or not (reading.sealed and reading.touching_edges):
            return False
        piece = np.asarray(reading.face_piece)
        solids = []
        for k in range(reading.piece_count):
            corners, index = np.unique(triangles[piece == k].reshape(-1, 3), axis=0, return_inverse=True)
            solid = mf.Manifold(mf.Mesh(vert_properties=corners.astype(np.float32),
                                        tri_verts=index.reshape(-1, 3).astype(np.uint32)))
            if solid.status() != mf.Error.NoError:
                return False
            solids.append(solid)
        joined = mf.Manifold.batch_boolean(solids, mf.OpType.Add).to_mesh()
        trimesh.Trimesh(vertices=np.asarray(joined.vert_properties)[:, :3],
                        faces=np.asarray(joined.tri_verts), process=False).export(joined_path, file_type="stl")
        if _is_open_mesh(joined_path) or not _same_part(path, joined_path):
            return False
        os.replace(joined_path, path)
        return True
    except Exception:  # noqa: BLE001 -- the exact engine is asked instead, as before
        logger.debug("the touching pieces of %s could not be joined", path, exc_info=True)
        return False
    finally:
        with contextlib.suppress(OSError):
            os.remove(joined_path)


def fast_engine_kept_sentence(path: str, why: str, budget: float) -> str:
    """The sentence a person reads when the file at *path* is OpenSCAD's fast
    engine's although that engine left it open: what the file is, why the
    exact engine's file did not take its place (*why*, a key of
    :data:`_EXACT_ENGINE_KEPT_OUT`; *budget* the seconds it was given), and
    what to do.  ``run_openscad`` sets it on its result as ``fast_engine_kept``.
    """
    touching = _only_touching_pieces(path)
    if touching:
        lead = "Made with OpenSCAD's fast engine, which keeps pieces of a model that only touch as separate pieces"
    else:
        lead = "Made with OpenSCAD's fast engine, which left this model's surface not fully closed"
    said = [f"{lead}: {_EXACT_ENGINE_KEPT_OUT[why].format(seconds=f'{budget:.0f}')}."]
    if touching:
        said.append("A slicer prints pieces that touch as one solid, but a count of pieces can read them apart.")
    if why == "timed_out":
        said.append("For the exact engine's file, make it again when the computer is less busy, "
                    "or set a lower `$fn` so curves have fewer sides.")
    if touching:
        said.append("Overlapping pieces that should be one by a little, and running each cut a little "
                    "past the face it cuts, lets the fast engine join them itself.")
    return " ".join(said)


def _run_with_retry(
    argv: list[str],
    *,
    timeout: float | None,
    cwd: str | None,
    text: bool,
    output_path: str | None,
    attempts: int,
) -> subprocess.CompletedProcess:
    """The launch loop behind :func:`run_openscad`."""
    result: subprocess.CompletedProcess | None = None

    for attempt in range(1, max(1, attempts) + 1):
        started = time.monotonic()
        result = run_program.run(  # noqa: S603 — argv is built by Kiln, never shell
            argv,
            capture_output=True,
            text=text,
            timeout=timeout,
            cwd=cwd,
            env=openscad_env(),
        )
        elapsed = time.monotonic() - started

        if not crashed_on_startup(result):
            return result

        if _wrote_output(output_path):
            logger.warning(
                "OpenSCAD died on %s after writing %s — keeping the output and "
                "letting the caller validate it.",
                _signal_name(result.returncode),
                os.path.basename(output_path or ""),
            )
            return result

        if elapsed > _STARTUP_CRASH_WINDOW_S:
            logger.error(
                "OpenSCAD died on %s after %.1fs of work. That is too late to be "
                "the known startup crash, so it is not being retried — this one "
                "looks like the model.",
                _signal_name(result.returncode),
                elapsed,
            )
            return result

        if attempt >= max(1, attempts):
            logger.error(
                "OpenSCAD died on %s during startup on all %d attempts. This is a "
                "known upstream crash in OpenSCAD/Qt on macOS, not a problem with "
                "the model — it happens before the file is read. Try again, or see "
                "https://github.com/openscad/openscad/issues if it is persistent.",
                _signal_name(result.returncode),
                attempt,
            )
            return result

        logger.warning(
            "OpenSCAD died on %s during startup after %.2fs, before reading any "
            "input, and wrote nothing — retrying (attempt %d of %d). This is a "
            "known upstream crash, not a problem with the model.",
            _signal_name(result.returncode),
            elapsed,
            attempt + 1,
            max(1, attempts),
        )

    # Unreachable: the loop runs at least once and every branch returns.
    assert result is not None
    return result
