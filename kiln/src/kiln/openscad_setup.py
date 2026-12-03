"""Which OpenSCAD Kiln uses, and setting one up when the computer has none that will do.

Every part of Kiln that needs OpenSCAD asks :func:`find_openscad` (look only)
or :func:`ensure_openscad` (look, and on a Mac set up Kiln's own copy when
nothing on the computer will do).  One search order and one verdict, so a
make, a preview, an emboss and ``kiln doctor`` always agree about which copy
runs, whatever ``PATH`` the agent app that started Kiln handed down.

A copy *will do* when:

- it runs on this computer;
- it is a current build (:func:`min_year` or newer); older builds are far
  slower and drop text and logo cut-outs;
- on an Apple silicon Mac, the program carries an Apple silicon version, so it
  never depends on Rosetta.

A copy the person named (an explicit path, or ``KILN_OPENSCAD_PATH``) is used
whenever it runs, and Kiln never sets up a replacement for it.

Kiln's own copy is the official signed OpenSCAD build for macOS pinned below,
kept in ``~/.kiln/tools`` (``KILN_HOME`` honored).  Before it is used it must
match its published checksum and carry its maker's signature.  It needs no
admin rights and leaves every other OpenSCAD on the computer alone.  Setting it
up is automatic on macOS 12 or newer and can be switched off with
``KILN_OPENSCAD_AUTO_INSTALL=0``; ``kiln install-openscad`` does it on request.
"""
from __future__ import annotations

import contextlib
import functools
import glob
import hashlib
import logging
import os
import platform
import shutil
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from kiln import run_program

logger = logging.getLogger(__name__)

#: The OpenSCAD build Kiln sets up on a Mac.  Universal (Apple silicon and
#: Intel), signed by OpenSCAD's maintainer and notarized by Apple.  The
#: checksum is the one published beside the download and the one Homebrew's
#: ``openscad@snapshot`` recipe pins for the same file.  Moving the pin is a
#: deliberate change: export a real part with the new build first.
PINNED_VERSION = "2026.10.11"
PINNED_URL = f"https://files.openscad.org/snapshots/OpenSCAD-{PINNED_VERSION}.dmg"
PINNED_SHA256 = "79fe93d09169c1f6d1fbb68320a8f1cdded2383d504088ad241a435ffd3431df"
#: The Apple developer team that signs OpenSCAD's macOS builds.
SIGNING_TEAM = "28U8KJ6T2P"
#: The oldest macOS the pinned build supports.
MIN_MACOS = (12, 0)

AUTO_INSTALL_ENV = "KILN_OPENSCAD_AUTO_INSTALL"

_CPU_ARM64 = 0x0100000C
_FAT_MAGIC = 0xCAFEBABE
_FAT_MAGIC_64 = 0xCAFEBABF
_THIN_MAGICS = (0xFEEDFACE, 0xFEEDFACF)

_DOWNLOAD_SECONDS = 600
_versions: dict[str, str] = {}
_set_up_lock = threading.Lock()
_set_up_result: SetUpResult | None = None
_set_up_note: dict | None = None


class OpenSCADNotFound(Exception):
    """No OpenSCAD on this computer will run.

    ``tried`` lists ``(path, why)`` for every copy that was looked at.
    ``named`` is the path the person chose when that was the one refused, and
    ``why`` is then ``"missing"`` (no runnable file there) or ``"wont_run"``.
    """

    def __init__(self, message: str, *, tried: list[tuple[str, str]], named: str | None = None,
                 why: str = "missing") -> None:
        super().__init__(message)
        self.tried = tried
        self.named = named
        self.why = why


@dataclass(frozen=True)
class OpenSCADCopy:
    """One OpenSCAD on this computer and what Kiln knows about it."""

    path: str
    version: str = ""
    year: int = 0
    #: ``True``/``False`` on an Apple silicon Mac when the program could be
    #: read; ``None`` anywhere else, or when it could not be read.
    apple_silicon_ready: bool | None = None
    named: bool = False
    kilns_own: bool = False
    others: tuple[tuple[str, str], ...] = field(default=(), compare=False)

    @property
    def outdated(self) -> bool:
        """A build older than the oldest one Kiln supports (unknown is not old)."""
        return bool(self.year) and self.year < min_year()

    @property
    def needs_rosetta(self) -> bool:
        """An Intel-only program on an Apple silicon Mac."""
        return self.apple_silicon_ready is False

    @property
    def will_do(self) -> bool:
        return not self.outdated and not self.needs_rosetta

    def problem(self) -> str:
        """Why this copy will not do, in a clause, or ``""``."""
        name = f"OpenSCAD {self.version}" if self.version else "OpenSCAD"
        if self.needs_rosetta:
            return (f"{name} at {self.path} is built only for Intel Macs, so it runs through "
                    "Rosetta, which macOS is phasing out")
        if self.outdated:
            return (f"OpenSCAD {self.version} at {self.path} is an outdated build that is far slower "
                    "and drops text and logo cut-outs")
        return ""


def min_year() -> int:
    """The oldest OpenSCAD release year Kiln supports (stated once, in emboss)."""
    from kiln.emboss_generator import _OPENSCAD_MIN_VERSION_YEAR

    return _OPENSCAD_MIN_VERSION_YEAR


def kilns_copy_app() -> Path:
    """Where Kiln keeps its own OpenSCAD on a Mac."""
    home = os.environ.get("KILN_HOME", "").strip()
    base = Path(home) if home else Path.home() / ".kiln"
    return base / "tools" / "OpenSCAD.app"


def kilns_copy_program() -> str:
    return str(kilns_copy_app() / "Contents" / "MacOS" / "OpenSCAD")


def _candidates() -> list[str]:
    """Every place an OpenSCAD is usually found, in the order Kiln prefers.

    ``PATH`` first, since that is the person's own choice; then the usual
    install places, because an agent app may start Kiln with a short ``PATH``.
    Only a copy that will do is taken, so order matters only among good ones.
    """
    places: list[str] = []
    on_path = shutil.which("openscad")
    if on_path:
        places.append(on_path)
    if sys.platform == "darwin":
        home_apps = str(Path.home() / "Applications")
        places.append(kilns_copy_program())
        for apps in ("/Applications", home_apps):
            places.append(f"{apps}/OpenSCAD.app/Contents/MacOS/OpenSCAD")
            places.extend(sorted(glob.glob(f"{apps}/OpenSCAD-*.app/Contents/MacOS/OpenSCAD"), reverse=True))
        places += ["/opt/homebrew/bin/openscad", "/usr/local/bin/openscad"]
    elif sys.platform.startswith("win"):
        for root in {os.environ.get("PROGRAMFILES", r"C:\Program Files"), r"C:\Program Files"}:
            places += [os.path.join(root, "OpenSCAD (Nightly)", "openscad.exe"),
                       os.path.join(root, "OpenSCAD", "openscad.exe")]
    else:
        places += ["/snap/bin/openscad", "/usr/local/bin/openscad", "/usr/bin/openscad"]
    return places


@functools.lru_cache(maxsize=1)
def on_apple_silicon() -> bool:
    """True on an Apple silicon Mac, even when Python itself runs through Rosetta."""
    if sys.platform != "darwin":
        return False
    if platform.machine() == "arm64":
        return True
    try:
        done = run_program.run(["sysctl", "-n", "hw.optional.arm64"], capture_output=True, text=True, timeout=5)
    except Exception:  # noqa: BLE001 - an unreadable answer means "not known to be"
        return False
    return (done.stdout or "").strip() == "1"


def _cpu_types(path: str) -> frozenset[int] | None:
    """The CPU types a Mac program is built for, or ``None`` if it is not one."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
            if len(head) < 8:
                return None
            magic = int.from_bytes(head[:4], "big")
            if magic in (_FAT_MAGIC, _FAT_MAGIC_64):
                count = int.from_bytes(head[4:8], "big")
                if not 0 < count <= 16:  # the same first bytes open a Java class file
                    return None
                size = 20 if magic == _FAT_MAGIC else 32
                body = fh.read(size * count)
                return frozenset(int.from_bytes(body[i * size:i * size + 4], "big") for i in range(count))
            if int.from_bytes(head[:4], "little") in _THIN_MAGICS:
                return frozenset({int.from_bytes(head[4:8], "little")})
    except OSError:
        return None
    return None


def _apple_silicon_ready(path: str) -> bool | None:
    if not on_apple_silicon():
        return None
    cpus = _cpu_types(os.path.realpath(path))
    if cpus is None:
        return None
    return _CPU_ARM64 in cpus


def _version(path: str) -> str:
    if path not in _versions:
        from kiln import emboss_generator as eg

        _versions[path] = eg._detect_openscad_version(path)
    return _versions[path]


def _look_at(path: str, *, named: bool = False) -> tuple[OpenSCADCopy | None, str]:
    """``(copy, "")`` when *path* runs, else ``(None, why)``."""
    from kiln import emboss_generator as eg

    if not os.path.isfile(path):
        return None, "not found"
    if not os.access(path, os.X_OK):
        return None, "not executable"
    ready = _apple_silicon_ready(path)
    ok, reason = eg._probe_openscad_runs(path)
    if not ok:
        if ready is False:
            reason = "built only for Intel Macs, and Rosetta is not available"
        return None, reason or "it didn't answer when asked for its version"
    version = _version(path)
    return OpenSCADCopy(
        path=path,
        version=version,
        year=eg._openscad_version_year(version),
        apple_silicon_ready=ready,
        named=named,
        kilns_own=os.path.realpath(path) == os.path.realpath(kilns_copy_program()),
    ), ""


_INTEL_ONLY_UNSTARTED = "built only for Intel Macs; Kiln did not start it"


def find_openscad(explicit_path: str | None = None, *, run_intel_only: bool = True) -> OpenSCADCopy:
    """The OpenSCAD Kiln should use on this computer.  Looks; never installs.

    An *explicit_path* is used if it runs and refused otherwise.  A
    ``KILN_OPENSCAD_PATH`` that runs is used; one that does not is passed
    over.  Otherwise the first copy that will do is chosen, else the best one
    that runs.  Raises :class:`OpenSCADNotFound` when none runs.

    On an Apple silicon Mac an Intel-only copy is known from its program
    header without starting it, and is only started (through Rosetta) when
    nothing else runs; with *run_intel_only* false it is never started.
    """
    tried: list[tuple[str, str]] = []
    if explicit_path:
        copy, why = _look_at(explicit_path, named=True)
        if copy:
            return copy
        missing = why in ("not found", "not executable")
        raise OpenSCADNotFound(
            f"The OpenSCAD at {explicit_path} " + ("isn't there." if missing else f"won't run: {why}."),
            tried=[(explicit_path, why)], named=explicit_path, why="missing" if missing else "wont_run",
        )

    env_path = os.environ.get("KILN_OPENSCAD_PATH", "").strip()
    if env_path:
        copy, why = _look_at(env_path, named=True)
        if copy:
            return copy
        tried.append((env_path, why))

    fallbacks: list[OpenSCADCopy] = []
    intel_only: list[str] = []
    seen: set[str] = set()
    for place in _candidates():
        real = os.path.realpath(place)
        if real in seen:
            continue
        seen.add(real)
        if os.path.isfile(place) and _apple_silicon_ready(place) is False:
            intel_only.append(place)
            continue
        copy, why = _look_at(place)
        if copy is None:
            if why != "not found":
                tried.append((place, why))
            continue
        if copy.will_do:
            return _with_others(copy, tried + [(p, _INTEL_ONLY_UNSTARTED) for p in intel_only], fallbacks)
        fallbacks.append(copy)

    for place in intel_only:
        if not run_intel_only:
            tried.append((place, _INTEL_ONLY_UNSTARTED))
            continue
        copy, why = _look_at(place)
        if copy is None:
            tried.append((place, why))
        else:
            fallbacks.append(copy)

    if fallbacks:
        best = sorted(fallbacks, key=lambda c: (c.outdated, c.needs_rosetta))[0]
        return _with_others(best, tried, [c for c in fallbacks if c is not best])
    raise OpenSCADNotFound("No OpenSCAD on this computer will run.", tried=tried)


def _with_others(copy: OpenSCADCopy, tried: list[tuple[str, str]], passed: list[OpenSCADCopy]) -> OpenSCADCopy:
    others = tuple(tried) + tuple((c.path, c.problem()) for c in passed)
    return OpenSCADCopy(**{**copy.__dict__, "others": others})


def auto_install_allowed() -> bool:
    """Whether Kiln may set up its own copy without being asked, here and now."""
    if sys.platform != "darwin":
        return False
    if os.environ.get(AUTO_INSTALL_ENV, "").strip().lower() in ("0", "false", "no", "off"):
        return False
    return macos_supported()


def macos_supported() -> bool:
    release = platform.mac_ver()[0]
    try:
        parts = tuple(int(p) for p in release.split(".")[:2])
    except ValueError:
        return False
    return bool(parts) and parts >= MIN_MACOS[: len(parts)]


def _worth_setting_up(tried: list[tuple[str, str]]) -> bool:
    """With no copy that runs: set one up only when nothing is there, or what is
    there needs Rosetta.  A copy that is there and crashes or is refused by the
    app that started Kiln is a problem a second download would not fix."""
    return all(why in ("not found", "not executable", _INTEL_ONLY_UNSTARTED)
               or "Intel" in why or "bad cpu type" in why.lower()
               for _path, why in tried)


def ensure_openscad(explicit_path: str | None = None) -> OpenSCADCopy:
    """:func:`find_openscad`, and on a Mac set up Kiln's own copy when the
    computer has none that will do.  Never replaces a copy the person named.

    When setting up fails (offline, say), the best copy that runs is still
    returned; with none, :class:`OpenSCADNotFound` is raised as before.
    """
    if not auto_install_allowed():
        return find_openscad(explicit_path)
    try:
        # An Intel-only copy is not started here: Kiln sets up its own first,
        # and starts the Intel one only if that set-up does not finish.
        copy = find_openscad(explicit_path, run_intel_only=False)
    except OpenSCADNotFound as exc:
        if exc.named or not _worth_setting_up(exc.tried):
            raise
        intel = any(why == _INTEL_ONLY_UNSTARTED for _path, why in exc.tried)
        set_up_kilns_copy(reason=(
            "the OpenSCAD on this Mac is built only for Intel Macs, so it needs Rosetta, "
            "which macOS is phasing out" if intel else "this computer has no OpenSCAD that runs"
        ))
        return find_openscad()
    if copy.named or copy.will_do:
        return copy
    if set_up_kilns_copy(reason=copy.problem()).ok:
        return find_openscad()
    return copy


@dataclass(frozen=True)
class SetUpResult:
    ok: bool
    message: str
    path: str = ""


def set_up_kilns_copy(*, reason: str = "", force: bool = False) -> SetUpResult:
    """Download, check and keep Kiln's own OpenSCAD.  Mac only.

    Tried once per process unless *force* (the ``kiln install-openscad``
    command); many Kiln servers starting together share one download.
    """
    global _set_up_result, _set_up_note  # noqa: PLW0603
    if sys.platform != "darwin":
        return SetUpResult(False, "Kiln sets up its own OpenSCAD on a Mac only.")
    if not macos_supported():
        return SetUpResult(False, "OpenSCAD's current build needs macOS 12 or newer.")
    with _set_up_lock:
        if _set_up_result is not None and not force:
            return _set_up_result
        _set_up_result = SetUpResult(False, "Kiln's OpenSCAD set-up didn't finish.")
        app = kilns_copy_app()
        app.parent.mkdir(parents=True, exist_ok=True)
        import fcntl  # macOS only; keeps the module importable on Windows

        with open(app.parent / ".openscad-setup.lock", "w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not force and _kilns_copy_is_current():
                _set_up_result = SetUpResult(True, "Kiln's own OpenSCAD is already set up.", kilns_copy_program())
                return _set_up_result
            logger.info("Setting up Kiln's own OpenSCAD %s (%s)", PINNED_VERSION, reason or "requested")
            try:
                _download_and_place(app)
            except _SetUpFailed as exc:
                logger.warning("OpenSCAD set-up didn't finish: %s", exc.detail)
                _set_up_result = SetUpResult(False, str(exc))
                return _set_up_result
    from kiln import emboss_generator as eg

    eg._openscad_probe_cache.pop(kilns_copy_program(), None)
    _versions.pop(kilns_copy_program(), None)
    _set_up_note = {
        "status": "set_up",
        "version": PINNED_VERSION,
        "message": (f"Kiln set up its own copy of OpenSCAD {PINNED_VERSION}, the program it designs "
                    "parts with" + (f", because {reason}" if reason else "") + ". This is a one-time "
                    "download; nothing else on this Mac was changed."),
    }
    _set_up_result = SetUpResult(True, _set_up_note["message"], kilns_copy_program())
    return _set_up_result


def take_set_up_note() -> dict | None:
    """The sentence to show once after Kiln set up its own OpenSCAD in this process."""
    global _set_up_note  # noqa: PLW0603
    note, _set_up_note = _set_up_note, None
    return note


def attach_set_up_note(result: dict) -> dict:
    """Put the one-time set-up sentence on *result* as ``openscad_set_up``, if
    Kiln set up its own OpenSCAD during this call.  The make and the preview
    replies carry it, so the person hears about the download once."""
    note = take_set_up_note()
    if note:
        result["openscad_set_up"] = note
    return result


def _kilns_copy_is_current() -> bool:
    program = kilns_copy_program()
    if not os.path.isfile(program):
        return False
    copy, _why = _look_at(program)
    return bool(copy and copy.will_do and copy.year)


class _SetUpFailed(Exception):
    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail or message


def _run(cmd: list[str], *, timeout: int) -> str:
    try:
        done = run_program.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - every failure here is "set-up didn't finish"
        logger.warning("OpenSCAD set-up: %s could not run: %s", cmd[0], exc)
        raise _SetUpFailed("A step of the OpenSCAD set-up didn't finish.") from exc
    if done.returncode != 0:
        raise _SetUpFailed("A step of the OpenSCAD set-up didn't finish.",
                           f"{cmd[0]} exited {done.returncode}: {(done.stderr or done.stdout or '').strip()[:300]}")
    return (done.stdout or "") + (done.stderr or "")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _download_and_place(app: Path) -> None:
    """Fetch the pinned build, check it, and move it into place in one step."""
    work = Path(tempfile.mkdtemp(prefix=".openscad-setup-", dir=app.parent))
    mount = work / "mount"
    mounted = False
    try:
        dmg = work / "OpenSCAD.dmg"
        # curl uses the Mac's own certificate store; some Python builds lack one.
        try:
            _run(["curl", "-fsSL", "--retry", "2", "--connect-timeout", "20",
                  "--max-time", str(_DOWNLOAD_SECONDS), "-o", str(dmg), PINNED_URL],
                 timeout=_DOWNLOAD_SECONDS + 30)
        except _SetUpFailed as exc:
            raise _SetUpFailed("OpenSCAD couldn't be downloaded. Check the internet connection and try again.",
                               exc.detail) from exc
        if _sha256(dmg) != PINNED_SHA256:
            raise _SetUpFailed("The OpenSCAD download didn't match its published checksum, so Kiln didn't use it.")
        mount.mkdir()
        _run(["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", str(mount), str(dmg)],
             timeout=120)
        mounted = True
        source = mount / "OpenSCAD.app"
        if not source.is_dir():
            raise _SetUpFailed("The OpenSCAD download didn't hold the app Kiln expected.")
        staged = work / "OpenSCAD.app"
        _run(["ditto", str(source), str(staged)], timeout=300)
        _run(["hdiutil", "detach", "-quiet", str(mount)], timeout=60)
        mounted = False
        _check_signature(staged)
        if app.exists():
            retired = work / "retired.app"
            os.replace(app, retired)
        os.replace(staged, app)
    finally:
        if mounted:
            # A mount left behind is harmless and goes away on restart.
            with contextlib.suppress(Exception):
                run_program.run(["hdiutil", "detach", "-force", "-quiet", str(mount)],
                                capture_output=True, timeout=60)
        shutil.rmtree(work, ignore_errors=True)


def _check_signature(app: Path) -> None:
    _run(["codesign", "--verify", "--deep", "--strict", str(app)], timeout=120)
    details = _run(["codesign", "-dv", "--verbose=2", str(app)], timeout=60)
    if f"TeamIdentifier={SIGNING_TEAM}" not in details:
        raise _SetUpFailed("The OpenSCAD download wasn't signed by OpenSCAD's maker, so Kiln didn't use it.")


def install_hint() -> str:
    """The one step to offer a person when no OpenSCAD that will do is here."""
    from kiln.cli_command import kiln_command

    command = kiln_command("install-openscad")
    if sys.platform == "darwin":
        return f"Run `{command}` and Kiln sets up its own copy, no admin rights needed."
    if sys.platform.startswith("linux"):
        return f"Install it with `sudo snap install openscad --edge`, or run `{command}`."
    return "Download the current build from https://openscad.org/downloads#snapshots and install it."


def describe(copy: OpenSCADCopy) -> str:
    """One line for ``kiln doctor`` and the like."""
    bits = [copy.path]
    if copy.version:
        bits.append(copy.version)
    if copy.kilns_own:
        bits.append("Kiln's own copy")
    if copy.apple_silicon_ready:
        bits.append("Apple silicon")
    return " · ".join(bits)
