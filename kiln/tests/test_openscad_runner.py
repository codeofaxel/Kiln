"""Tests for the shared OpenSCAD runner and its startup-crash retry.

Two things are pinned here, and the second matters as much as the first:

1. The retry fires for the upstream startup crash and stays out of the way
   of everything else — above all, a real error in a user's SCAD, which
   must be reported the first time and not buried under two silent reruns.
2. Every OpenSCAD invocation in the package actually goes through the
   runner.  A shared helper nobody calls is the same bug with extra steps,
   and the only thing standing between this codebase and a nineteenth
   hand-rolled ``subprocess.run`` is a test that counts them.

A note on how the crash is simulated, because the obvious way is wrong.

Having a child really die of SIGSEGV is the most faithful test and it is
not worth what it costs: macOS files a diagnostic report and throws a
"Python quit unexpectedly" dialog for every genuine crash signal, so one
run of this file buried the developer's screen in popups.  The platform
contract and the policy are therefore pinned separately:

- one real child, killed with SIGTERM, pins the only platform fact the
  runner depends on — that a signal death reaches Python as a NEGATIVE
  return code.  SIGTERM is not a crash signal, so macOS stays quiet;
- the retry policy is driven through a fake :func:`subprocess.run` that
  returns chosen return codes and counts launches.  That is the layer the
  runner's decisions live at, and no process has to die to exercise it.
"""

from __future__ import annotations

import ast
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from kiln.openscad_runner import (
    OPENSCAD_CRASH_RETURNCODES,
    crashed_on_startup,
    run_openscad,
)

_SRC = Path(__file__).resolve().parents[1] / "src" / "kiln"

_SEGV = -int(signal.SIGSEGV)
_BUS = -int(signal.SIGBUS)


# ---------------------------------------------------------------------------
# A fake OpenSCAD, installed at the subprocess.run seam
# ---------------------------------------------------------------------------

class FakeOpenSCAD:
    """Stands in for :func:`subprocess.run` and records every launch.

    :param returncodes: One entry per launch.  The final entry repeats
        forever, so ``[-11]`` means "crashes every time" and ``[-11, 0]``
        means "crashes once, then works".
    :param stderr: Text handed back as the child's stderr.
    :param writes: ``(path, content)`` written on each launch, before the
        return code is reported — the shape of a process that produced
        output and then died on the way out.
    :param duration: Seconds to burn per launch, for the late-crash rule.
    """

    def __init__(self, returncodes, *, stderr="", writes=None, duration=0.0):
        self._returncodes = list(returncodes)
        self._stderr = stderr
        self._writes = writes
        self._duration = duration
        self.launches = 0

    def __call__(self, argv, **kwargs):
        self.launches += 1
        if self._duration:
            time.sleep(self._duration)
        if self._writes:
            path, content = self._writes
            Path(path).write_text(content)

        index = min(self.launches - 1, len(self._returncodes) - 1)
        text = kwargs.get("text", True)
        blank = "" if text else b""
        stderr = self._stderr if text else self._stderr.encode()
        return subprocess.CompletedProcess(
            list(argv), self._returncodes[index], blank, stderr or blank,
        )


@pytest.fixture
def fake_run(monkeypatch):
    """Install a :class:`FakeOpenSCAD` in place of the runner's subprocess.run."""
    def install(fake: FakeOpenSCAD) -> FakeOpenSCAD:
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        return fake

    return install


CMD = ["/fake/openscad", "-o", "out.stl", "in.scad"]


# ---------------------------------------------------------------------------
# The platform fact everything else rests on
# ---------------------------------------------------------------------------

class TestSignalDeathIsANegativeReturnCode:
    """If this is ever false, the whole crash set is meaningless.

    Uses SIGTERM deliberately: it proves the negative-return-code
    contract with a real process and a real signal, without tripping the
    macOS crash reporter the way SIGSEGV would.
    """

    def test_real_child_killed_by_signal_reports_negative(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc.terminate()
        assert proc.wait(timeout=10) == -int(signal.SIGTERM)


# ---------------------------------------------------------------------------
# The retry itself
# ---------------------------------------------------------------------------

class TestStartupCrashRetries:
    """A signal death with nothing written is retried."""

    def test_crash_with_no_output_is_retried(self, fake_run):
        fake = fake_run(FakeOpenSCAD([_SEGV]))
        result = run_openscad(CMD, timeout=30, attempts=3)

        assert result.returncode == _SEGV
        assert fake.launches == 3, "every attempt should have been used"

    def test_retry_succeeds_and_returns_the_good_run(self, fake_run, tmp_path):
        """The realistic case: crash once, succeed on the retry."""
        out = tmp_path / "out.stl"
        fake = fake_run(FakeOpenSCAD([_SEGV, 0]))
        result = run_openscad(CMD, timeout=30, output_path=str(out))

        assert result.returncode == 0
        assert fake.launches == 2, "one crash, one successful retry"

    def test_two_crashes_then_success(self, fake_run):
        """Three attempts means two retries, not one."""
        fake = fake_run(FakeOpenSCAD([_SEGV, _SEGV, 0]))
        result = run_openscad(CMD, timeout=30, attempts=3)

        assert result.returncode == 0
        assert fake.launches == 3

    def test_sigbus_is_retried_too(self, fake_run):
        """Same fault class, same window, same treatment."""
        fake = fake_run(FakeOpenSCAD([_BUS]))
        result = run_openscad(CMD, timeout=30, attempts=2)

        assert result.returncode == _BUS
        assert fake.launches == 2

    def test_shell_convention_returncode_is_retried(self, fake_run):
        """128+N, carried for the same reason kiln.slicer carries it."""
        fake = fake_run(FakeOpenSCAD([128 + int(signal.SIGSEGV)]))
        run_openscad(CMD, timeout=30, attempts=2)

        assert fake.launches == 2

    def test_attempts_one_disables_retrying(self, fake_run):
        fake = fake_run(FakeOpenSCAD([_SEGV]))
        run_openscad(CMD, timeout=30, attempts=1)

        assert fake.launches == 1

    def test_retry_is_logged_not_silent(self, fake_run, caplog):
        """An invisible retry is an invisible bug — it must reach the log."""
        fake_run(FakeOpenSCAD([_SEGV]))
        with caplog.at_level(logging.WARNING, logger="kiln.openscad_runner"):
            run_openscad(CMD, timeout=30, attempts=2)

        messages = [r.getMessage() for r in caplog.records]
        assert any("retrying" in m.lower() for m in messages)
        assert any("SIGSEGV" in m for m in messages)

    def test_exhausted_retries_are_logged_as_error(self, fake_run, caplog):
        fake_run(FakeOpenSCAD([_SEGV]))
        with caplog.at_level(logging.ERROR, logger="kiln.openscad_runner"):
            run_openscad(CMD, timeout=30, attempts=2)

        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors, "giving up must be visible, not just the retries"
        assert any("not a problem with the model" in m for m in errors)


class TestRealErrorsAreNotRetried:
    """The half that protects users from having their own bugs hidden."""

    def test_scad_syntax_error_is_not_retried(self, fake_run):
        """A genuine OpenSCAD error is an ANSWER. Retrying it hides it."""
        fake = fake_run(FakeOpenSCAD(
            [1], stderr="ERROR: Parser error: syntax error in file model.scad, line 3\n",
        ))
        result = run_openscad(CMD, timeout=30, attempts=3)

        assert result.returncode == 1
        assert "Parser error" in result.stderr
        assert fake.launches == 1, "a real SCAD error must run exactly once"

    def test_success_runs_once(self, fake_run):
        fake = fake_run(FakeOpenSCAD([0]))
        result = run_openscad(CMD, timeout=30, attempts=3)

        assert result.returncode == 0
        assert fake.launches == 1

    def test_sigabrt_is_not_retried(self, fake_run):
        """An abort is how OpenSCAD reports a real failure on real geometry."""
        fake = fake_run(FakeOpenSCAD([-int(signal.SIGABRT)]))
        run_openscad(CMD, timeout=30, attempts=3)

        assert fake.launches == 1

    def test_sigkill_is_not_retried(self, fake_run):
        """SIGKILL is the OOM killer or a human. Neither wants a rerun."""
        fake = fake_run(FakeOpenSCAD([-int(signal.SIGKILL)]))
        run_openscad(CMD, timeout=30, attempts=3)

        assert fake.launches == 1

    def test_crash_after_writing_output_is_salvaged(self, fake_run, tmp_path):
        """Died on the way out, with the file already written.

        The same call kiln.slicer makes for OrcaSlicer: keep the output
        and let the caller judge it, rather than throwing away a good
        result because of how the process happened to exit.
        """
        out = tmp_path / "out.stl"
        fake = fake_run(FakeOpenSCAD(
            [_SEGV], writes=(str(out), "solid kiln\nendsolid kiln\n"),
        ))
        result = run_openscad(CMD, timeout=30, output_path=str(out), attempts=3)

        assert result.returncode == _SEGV
        assert fake.launches == 1, "output was written — nothing to retry"
        assert out.read_text().startswith("solid")

    def test_empty_output_file_does_not_count_as_written(self, fake_run, tmp_path):
        """mkstemp pre-creates the target; zero bytes is not a result."""
        out = tmp_path / "out.stl"
        out.touch()
        fake = fake_run(FakeOpenSCAD([_SEGV]))
        run_openscad(CMD, timeout=30, output_path=str(out), attempts=2)

        assert fake.launches == 2

    def test_late_crash_is_not_retried(self, fake_run, monkeypatch):
        """A segfault deep in a boolean is not the startup race.

        Retrying it would make the user wait out the same doomed
        computation three times to be told the same thing.
        """
        monkeypatch.setattr("kiln.openscad_runner._STARTUP_CRASH_WINDOW_S", 0.05)
        fake = fake_run(FakeOpenSCAD([_SEGV], duration=0.2))
        run_openscad(CMD, timeout=30, attempts=3)

        assert fake.launches == 1


class TestRunnerContract:
    """The bits call sites depend on."""

    def test_timeout_propagates(self, fake_run):
        """Every call site already handles TimeoutExpired; don't swallow it."""
        def boom(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, 0.5)

        fake_run(boom)
        with pytest.raises(subprocess.TimeoutExpired):
            run_openscad(CMD, timeout=0.5)

    def test_missing_binary_raises_oserror(self, tmp_path):
        with pytest.raises(OSError):
            run_openscad([str(tmp_path / "does_not_exist")], timeout=5)

    def test_output_is_always_captured(self, fake_run):
        captured = {}

        def spy(argv, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(argv, 0, "", "")

        fake_run(spy)
        run_openscad(CMD, timeout=30)

        assert captured.get("capture_output") is True

    def test_text_false_is_passed_through(self, fake_run):
        fake = fake_run(FakeOpenSCAD([0]))
        result = run_openscad(CMD, timeout=30, text=False)

        assert isinstance(result.stdout, bytes)
        assert fake.launches == 1

    def test_cwd_and_timeout_are_passed_through(self, fake_run):
        captured = {}

        def spy(argv, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(argv, 0, "", "")

        fake_run(spy)
        run_openscad(CMD, timeout=17, cwd="/tmp")

        assert captured["timeout"] == 17
        assert captured["cwd"] == "/tmp"

    def test_retry_gets_a_fresh_timeout(self, fake_run):
        """A crash inside the startup window consumed none of the budget."""
        seen = []

        def spy(argv, **kwargs):
            seen.append(kwargs["timeout"])
            return subprocess.CompletedProcess(argv, _SEGV, "", "")

        fake_run(spy)
        run_openscad(CMD, timeout=60, attempts=3)

        assert seen == [60, 60, 60]

    def test_crashed_on_startup_classifies_return_codes(self):
        assert crashed_on_startup(subprocess.CompletedProcess([], _SEGV))
        assert crashed_on_startup(subprocess.CompletedProcess([], _BUS))
        assert not crashed_on_startup(subprocess.CompletedProcess([], 0))
        assert not crashed_on_startup(subprocess.CompletedProcess([], 1))
        assert not crashed_on_startup(
            subprocess.CompletedProcess([], -int(signal.SIGKILL))
        )

    def test_sigsegv_is_in_the_crash_set(self):
        """Matches kiln.slicer._ORCA_SIGSEGV_RETURNCODES, the precedent."""
        assert _SEGV in OPENSCAD_CRASH_RETURNCODES
        assert 128 + int(signal.SIGSEGV) in OPENSCAD_CRASH_RETURNCODES

    def test_abort_and_kill_are_not_in_the_crash_set(self):
        assert -int(signal.SIGABRT) not in OPENSCAD_CRASH_RETURNCODES
        assert -int(signal.SIGKILL) not in OPENSCAD_CRASH_RETURNCODES


# ---------------------------------------------------------------------------
# The door count: every OpenSCAD launch goes through the runner
# ---------------------------------------------------------------------------

#: Every module in the package that launches an OpenSCAD binary.
#:
#: Each is required to hold ZERO direct ``subprocess`` launches: as of
#: this test's writing every subprocess call in each of these modules is
#: an OpenSCAD launch, so the rule can be "none at all" rather than a
#: guess about which argv is which.  Adding a non-OpenSCAD subprocess
#: call to one of these will fail this test — at which point tighten the
#: check, don't delete it.
_OPENSCAD_MODULES = (
    "decoration_helpers.py",
    "design_reasoning.py",
    "emboss_generator.py",
    "generation/gemini.py",
    "generation/openscad.py",
    "model_visualizer.py",
    "multicolor_3mf.py",
)

_LAUNCHERS = {"run", "Popen", "call", "check_call", "check_output"}


def _subprocess_launches(path: Path) -> list[int]:
    """Line numbers of direct ``subprocess.<launcher>(...)`` calls in *path*."""
    hits: list[int] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in _LAUNCHERS
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
        ):
            hits.append(node.lineno)
    return hits


#: Shared helpers that launch OpenSCAD through the runner for their caller,
#: mapped to the module that defines each.  A listed module that calls one
#: routes through the runner as surely as one calling ``run_openscad``
#: itself; ``test_each_runner_helper_calls_the_runner`` holds each helper
#: to that.
_RUNNER_HELPERS = {"run_resolving": "scad_settings.py"}


def _called_names(tree: ast.AST) -> set[str]:
    """Names called anywhere in *tree*, as ``f(...)`` or ``x.f(...)``.

    A call, not a mention: an import or a comment naming the runner does
    not count.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            names.add(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            names.add(node.func.attr)
    return names


def _function_node(path: Path, name: str) -> ast.AST:
    """The top-level function *name* in *path*."""
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{path.name} defines no top-level function {name}")


class TestEveryDoorRoutesThroughTheRunner:
    """The retry is worthless at any site that skipped it."""

    @pytest.mark.parametrize("module", _OPENSCAD_MODULES)
    def test_no_direct_subprocess_launch(self, module):
        path = _SRC / module
        assert path.is_file(), f"{module} moved — update _OPENSCAD_MODULES"

        hits = _subprocess_launches(path)
        assert not hits, (
            f"{module} launches a subprocess directly at line(s) {hits}. "
            f"OpenSCAD must be launched through "
            f"kiln.openscad_runner.run_openscad so the startup-crash retry "
            f"applies; see the module docstring there."
        )

    @pytest.mark.parametrize("module", _OPENSCAD_MODULES)
    def test_module_actually_calls_the_runner(self, module):
        """The other half: not just 'no subprocess', but a call to the runner."""
        called = _called_names(ast.parse((_SRC / module).read_text()))
        routes = {"run_openscad", *_RUNNER_HELPERS}
        assert called & routes, (
            f"{module} is listed as an OpenSCAD invocation site but never "
            f"calls run_openscad or a helper that does "
            f"({', '.join(sorted(_RUNNER_HELPERS))}) — either it stopped "
            f"launching OpenSCAD (drop it from _OPENSCAD_MODULES) or a call "
            f"site was missed."
        )

    @pytest.mark.parametrize("helper", sorted(_RUNNER_HELPERS))
    def test_each_runner_helper_calls_the_runner(self, helper):
        """A helper counts as a route to the runner only while it calls it."""
        path = _SRC / _RUNNER_HELPERS[helper]
        assert "run_openscad" in _called_names(_function_node(path, helper)), (
            f"{_RUNNER_HELPERS[helper]}::{helper} no longer calls run_openscad, "
            f"so the modules that launch OpenSCAD through it skip the "
            f"startup-crash retry. Route it back through the runner, or drop "
            f"it from _RUNNER_HELPERS."
        )

    def test_no_unlisted_module_launches_openscad(self):
        """Catch a NEW module that starts launching OpenSCAD elsewhere.

        Heuristic but load-bearing: a subprocess launch whose argv begins
        with a variable named like an OpenSCAD binary, in a module not on
        the list.  This is the check that fires when someone adds site
        nineteen in a file nobody thought to look at.
        """
        suspicious = {"openscad", "openscad_binary", "binary", "exe", "scad_binary"}
        offenders: list[str] = []

        for path in sorted(_SRC.rglob("*.py")):
            rel = path.relative_to(_SRC).as_posix()
            if rel in _OPENSCAD_MODULES or "scad_libraries" in rel:
                continue
            try:
                tree = ast.parse(path.read_text())
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if not (
                    isinstance(func, ast.Attribute)
                    and func.attr in _LAUNCHERS
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "subprocess"
                ):
                    continue
                if not node.args:
                    continue
                argv = node.args[0]
                first = argv.elts[0] if isinstance(argv, ast.List) and argv.elts else argv
                name = ""
                if isinstance(first, ast.Name):
                    name = first.id
                elif isinstance(first, ast.Attribute):
                    name = first.attr
                if name.lower().lstrip("_") in suspicious:
                    offenders.append(f"{rel}:{node.lineno} (argv[0]={name})")

        assert not offenders, (
            "These look like OpenSCAD launches outside the shared runner:\n  "
            + "\n  ".join(offenders)
            + "\nRoute them through kiln.openscad_runner.run_openscad, or add "
            "the module to _OPENSCAD_MODULES if every launch in it is OpenSCAD."
        )


class _EnvSpy:
    """Stands in for :func:`subprocess.run`; keeps the environment of each launch."""

    def __init__(self, returncodes=(0,)):
        self._returncodes = list(returncodes)
        self.envs: list[dict[str, str]] = []

    def __call__(self, argv, **kwargs):
        self.envs.append(dict(kwargs["env"]))
        code = self._returncodes[min(len(self.envs) - 1, len(self._returncodes) - 1)]
        return subprocess.CompletedProcess(list(argv), code, "", "")


class TestOpenSCADLocale:
    """The locale OpenSCAD is handed: ``C`` on macOS, the caller's elsewhere."""

    def test_macos_launch_runs_in_the_c_locale(self, fake_run, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        for name in ("LC_ALL", "LANG", "LC_NUMERIC", "LC_MONETARY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("LC_CTYPE", "C.UTF-8")
        spy = fake_run(_EnvSpy())
        run_openscad(CMD, timeout=30)
        [env] = spy.envs
        assert env["LC_ALL"] == "C"

    def test_macos_launch_overrides_the_callers_locale(self, fake_run, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
        monkeypatch.setenv("LANG", "de_DE.UTF-8")
        spy = fake_run(_EnvSpy())
        run_openscad(CMD, timeout=30)
        assert spy.envs[0]["LC_ALL"] == "C"
        assert os.environ["LC_ALL"] == "en_US.UTF-8"

    def test_every_retry_runs_in_the_c_locale(self, fake_run, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.delenv("LC_ALL", raising=False)
        spy = fake_run(_EnvSpy([_SEGV, _SEGV, 0]))
        run_openscad(CMD, timeout=30)
        assert [env["LC_ALL"] for env in spy.envs] == ["C", "C", "C"]

    def test_other_platforms_keep_the_callers_locale(self, fake_run, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
        spy = fake_run(_EnvSpy())
        run_openscad(CMD, timeout=30)
        assert spy.envs[0]["LC_ALL"] == "en_US.UTF-8"

    def test_other_platforms_add_no_locale(self, fake_run, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.delenv("LC_ALL", raising=False)
        spy = fake_run(_EnvSpy())
        run_openscad(CMD, timeout=30)
        assert "LC_ALL" not in spy.envs[0]


# ---------------------------------------------------------------------------
# Windows: the crash sets must build on a signal module without SIGBUS
# ---------------------------------------------------------------------------

#: The Unix-only signals the crash sets name.  CPython's ``signal`` module
#: on Windows defines neither, so any module that reads them at import
#: time cannot be imported there at all.
_UNIX_ONLY_SIGNALS = ("SIGBUS", "SIGTRAP")

_WINDOWS_SHAPED_IMPORT = f"""
import json, signal
for name in {_UNIX_ONLY_SIGNALS!r}:
    delattr(signal, name)
import kiln.cli.main
import kiln.openscad_runner as runner
import kiln.slicer as slicer
print(json.dumps({{
    "openscad": sorted(runner.OPENSCAD_CRASH_RETURNCODES),
    "slic3r": sorted(slicer._SLIC3R_STARTUP_CRASH_RETURNCODES),
    "orca": sorted(slicer._ORCA_STARTUP_CRASH_RETURNCODES),
}}))
"""


class TestImportsOnWindowsShapedSignalModule:
    """Issue #146: ``kiln`` could not start on Windows.

    ``signal.SIGBUS`` is Unix-only and was read at module import time, so
    every entrypoint — ``kiln serve``, ``kiln doctor``, ``kiln --help`` —
    died with ``AttributeError`` before running a command.  ``kiln.slicer``
    carried the same fault twice over (``SIGTRAP`` and ``SIGBUS``), one
    lazy import further down the same road.

    The Windows signal module is simulated in a child interpreter by
    deleting the two attributes before the package is imported: that is
    exactly the shape of the failure, and nothing in this process has to
    be reloaded.  The sets are expected to degrade to what remains,
    ``SIGSEGV``, not to vanish.
    """

    def test_every_entrypoint_imports_and_the_sets_degrade(self):
        proc = subprocess.run(
            [sys.executable, "-c", _WINDOWS_SHAPED_IMPORT],
            capture_output=True,
            text=True,
            timeout=120,
            env=os.environ,
        )
        assert proc.returncode == 0, (
            "import failed on a signal module without SIGBUS/SIGTRAP:\n"
            + proc.stderr[-2000:]
        )
        import json

        sets = json.loads(proc.stdout.strip().splitlines()[-1])
        segv = int(signal.SIGSEGV)
        assert sets["openscad"] == sorted({-segv, 128 + segv})
        assert sets["slic3r"] == [-segv]
        assert sets["orca"] == []


# ---------------------------------------------------------------------------
# A mesh the fast engine leaves open is rebuilt with the exact one
# ---------------------------------------------------------------------------

#: A slab, a step on it, and a ledge rotated into place along the step's top.
#: OpenSCAD 2026.04.26's Manifold backend writes it as three open pieces with
#: 42 faces; CGAL writes one closed solid with 28.  Fails at ac3e1cc0.
_LEDGE_ON_A_STEP = """\
cube([30, 15, 1.2]);
translate([0, 0, 1.2]) cube([30, 1, 0.6]);
rotate([90, 0, 90]) linear_extrude(height = 30) polygon([[0, 1.8], [5, 1.8], [5, 3], [0, 3]]);
"""

_CLOSED_STL = """solid t
facet normal 0 0 -1
 outer loop
  vertex 0 0 0
  vertex 0 1 0
  vertex 1 0 0
 endloop
endfacet
facet normal 0 -1 0
 outer loop
  vertex 0 0 0
  vertex 1 0 0
  vertex 0 0 1
 endloop
endfacet
facet normal -1 0 0
 outer loop
  vertex 0 0 0
  vertex 0 0 1
  vertex 0 1 0
 endloop
endfacet
facet normal 1 1 1
 outer loop
  vertex 1 0 0
  vertex 0 1 0
  vertex 0 0 1
 endloop
endfacet
endsolid t
"""
#: The same tetrahedron missing a face: open.
_OPEN_STL = _CLOSED_STL.rsplit("facet normal 1 1 1", 1)[0] + "endsolid t\n"


class _EngineFake:
    """A fake OpenSCAD that writes *outputs* in turn and records each argv."""

    def __init__(self, path: Path, outputs: list) -> None:
        self.path = path
        self.outputs = outputs
        self.argvs: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.argvs.append(list(argv))
        out = self.outputs[min(len(self.argvs) - 1, len(self.outputs) - 1)]
        if isinstance(out, BaseException):
            raise out
        if isinstance(out, bytes):
            self.path.write_bytes(out)
        else:
            self.path.write_text(out)
        return subprocess.CompletedProcess(list(argv), 0, "", "")


def _fast(out: Path) -> list[str]:
    return ["/fake/openscad", "-o", str(out), "--backend=manifold", "in.scad"]


class TestOpenFastCompilesAreClosedByTheExactEngine:
    def test_a_closed_fast_compile_runs_once(self, monkeypatch, tmp_path):
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [_CLOSED_STL])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        run_openscad(_fast(out), output_path=str(out))
        assert len(fake.argvs) == 1

    def test_an_open_fast_compile_is_rebuilt_without_the_flag(self, monkeypatch, tmp_path):
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [_OPEN_STL, _CLOSED_STL])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        result = run_openscad(_fast(out), output_path=str(out))
        assert result.returncode == 0
        assert len(fake.argvs) == 2
        assert "--backend=manifold" not in fake.argvs[1]
        assert "--backend=cgal" in fake.argvs[1]
        assert out.read_text() == _CLOSED_STL
        assert not Path(f"{out}.fast").exists()

    def test_an_exact_engine_that_cannot_close_it_leaves_the_fast_file(self, monkeypatch, tmp_path):
        out = tmp_path / "out.stl"
        fast_file = _OPEN_STL.replace("solid t", "solid fast", 1)
        fake = _EngineFake(out, [fast_file, _OPEN_STL])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        result = run_openscad(_fast(out), output_path=str(out))
        assert result.returncode == 0
        assert out.read_text() == fast_file

    def test_an_exact_engine_past_its_budget_leaves_the_fast_file(self, monkeypatch, tmp_path):
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [_OPEN_STL, subprocess.TimeoutExpired("openscad", 60)])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        result = run_openscad(_fast(out), timeout=600, output_path=str(out))
        assert result.returncode == 0
        assert out.read_text() == _OPEN_STL

    def test_a_mesh_past_what_the_exact_engine_can_rebuild_is_left_as_it_is(self, monkeypatch, tmp_path):
        """Past the limit the exact engine runs out of time and memory (a
        280,000-triangle relief coaster: 60 s and 3.7 GB, then the fast file
        stood), so it is not started; neither is the closure check."""
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [_OPEN_STL, _CLOSED_STL])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        monkeypatch.setattr("kiln.openscad_runner._EXACT_ENGINE_MAX_TRIANGLES", 2, raising=False)
        checked: list[str] = []
        monkeypatch.setattr("kiln.openscad_runner._is_open_mesh", lambda p: checked.append(p) or True)
        result = run_openscad(_fast(out), output_path=str(out))
        assert result.returncode == 0
        assert len(fake.argvs) == 1
        assert checked == []
        assert out.read_text() == _OPEN_STL

    def test_a_mesh_within_the_limit_is_still_rebuilt(self, monkeypatch, tmp_path):
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [_OPEN_STL, _CLOSED_STL])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        monkeypatch.setattr("kiln.openscad_runner._EXACT_ENGINE_MAX_TRIANGLES", 3, raising=False)
        run_openscad(_fast(out), output_path=str(out))
        assert len(fake.argvs) == 2
        assert out.read_text() == _CLOSED_STL

    def test_a_compile_on_the_exact_engine_is_not_checked(self, monkeypatch, tmp_path):
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [_OPEN_STL])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        run_openscad(["/fake/openscad", "--backend=cgal", "-o", str(out), "in.scad"],
                     output_path=str(out))
        assert len(fake.argvs) == 1

    def test_a_compile_naming_no_engine_is_checked(self, monkeypatch, tmp_path):
        """OpenSCAD 2024+ compiles on the fast engine when none is named."""
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [_OPEN_STL, _CLOSED_STL])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        run_openscad(["/fake/openscad", "-o", str(out), "in.scad"], output_path=str(out))
        assert fake.argvs[1][:2] == ["/fake/openscad", "--backend=cgal"]
        assert out.read_text() == _CLOSED_STL

    def test_a_picture_is_not_checked(self, monkeypatch, tmp_path):
        out = tmp_path / "out.png"
        fake = _EngineFake(out, ["not a mesh"])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        run_openscad(_fast(out), output_path=str(out))
        assert len(fake.argvs) == 1

    def test_a_real_ledge_on_a_step_comes_out_one_closed_solid(self, tmp_path):
        trimesh = pytest.importorskip("trimesh")
        from kiln.emboss_generator import _find_openscad

        try:
            exe = _find_openscad()
        except (FileNotFoundError, RuntimeError):
            pytest.skip("OpenSCAD required for a real compile")
        scad = tmp_path / "ledge.scad"
        scad.write_text(_LEDGE_ON_A_STEP)
        out = tmp_path / "ledge.stl"
        result = run_openscad([exe, "-o", str(out), "--backend=manifold", str(scad)],
                              timeout=120, output_path=str(out))
        assert result.returncode == 0, result.stderr
        mesh = trimesh.load(out, force="mesh")
        assert mesh.is_watertight
        assert len(mesh.split(only_watertight=False)) == 1
        assert float(mesh.volume) == pytest.approx(738.0, abs=1e-3)


class TestTheExactEngineMustKeepThePart:
    """A closed file is not enough: it must be the part the fast engine made.

    The closed file is compared with the part the fast engine made, and a
    mismatch is a failure.
    """

    @staticmethod
    def _stl(mesh) -> str:
        return mesh.export(file_type="stl_ascii")

    @staticmethod
    def _parts():
        trimesh = pytest.importorskip("trimesh")
        pytest.importorskip("manifold3d")
        plain = trimesh.creation.box(extents=(40, 40, 7))
        pocket = trimesh.creation.box(extents=(20, 20, 4)).apply_translation((0, 0, 2.0))
        carved = plain.difference(pocket)
        opened = carved.copy()
        smallest = int(opened.area_faces.argmin())
        opened.update_faces([i for i in range(len(opened.faces)) if i != smallest])
        assert not opened.is_watertight
        return plain, carved, opened

    def test_an_exact_engine_that_drops_the_carve_leaves_the_fast_file(self, monkeypatch, tmp_path):
        plain, _carved, opened = self._parts()
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [self._stl(opened), self._stl(plain)])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        result = run_openscad(_fast(out), output_path=str(out))
        assert result.returncode == 0 and len(fake.argvs) == 2
        assert out.read_text() == self._stl(opened), "the carve must not be traded for a closed file"
        assert not Path(f"{out}.fast").exists()

    def test_an_exact_engine_that_closes_the_same_part_is_taken(self, monkeypatch, tmp_path):
        _plain, carved, opened = self._parts()
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [self._stl(opened), self._stl(carved)])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        run_openscad(_fast(out), output_path=str(out))
        assert out.read_text() == self._stl(carved)


#: A binary STL's 80-byte header, as a make writes it.
_HEADER = b"kiln test part".ljust(80, b" ")


def _binary_stl(triangles, *, attr: int = 7) -> bytes:
    """A binary STL of *triangles* ``(N, 3, 3)``, each record's attribute
    word set to *attr* so a rewrite can be seen to keep records whole."""
    import numpy as np

    tris = np.asarray(triangles, dtype=np.float64).reshape(-1, 3, 3)
    records = np.zeros(len(tris), dtype=[("normal", "<f4", (3,)), ("corners", "<f4", (3, 3)), ("attr", "<u2")])
    records["corners"] = tris
    records["attr"] = attr
    return _HEADER + len(tris).to_bytes(4, "little") + records.tobytes()


def _box(at=(0.0, 0.0, 0.0)):
    trimesh = pytest.importorskip("trimesh")
    box = trimesh.creation.box(extents=(20.0, 20.0, 10.0))
    box.apply_translation((at[0], at[1], at[2] + 5.0))
    return box


def _collapsed_on(box):
    """Triangles collapsed to a line or a point: two corners at one point,
    the third on the same edge or the same point."""
    import numpy as np

    a, b, c = box.triangles[0]
    return np.array([[a, a, b], [b, c, c], [c, c, c], [a, b, b]])


def _records(data: bytes) -> list[bytes]:
    return [data[84 + 50 * i: 84 + 50 * (i + 1)] for i in range((len(data) - 84) // 50)]


class TestTrianglesCollapsedToALineOrAPoint:
    """The fast engine's binary file is written again without triangles
    whose corners meet, before the closure check: a part closed apart from
    them reads closed, and a part that is really open still reads open."""

    def test_a_part_whose_only_flaw_they_are_is_closed_with_no_second_engine(self, monkeypatch, tmp_path):
        import numpy as np

        from kiln import mesh_closure

        box = _box()
        fast = _binary_stl(np.vstack([box.triangles, _collapsed_on(box)]))
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [fast, _CLOSED_STL])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)

        result = run_openscad(_fast(out), output_path=str(out))

        assert result.returncode == 0
        assert len(fake.argvs) == 1, "a part with nothing open needs no exact engine"
        kept = out.read_bytes()
        assert kept[:80] == _HEADER
        assert _records(kept) == _records(fast)[: len(box.faces)]
        assert mesh_closure.is_watertight(str(out)) is True

    def test_two_parts_come_out_two_closed_bodies(self, monkeypatch, tmp_path):
        import numpy as np

        trimesh = pytest.importorskip("trimesh")
        left, right = _box(), _box(at=(40.0, 0.0, 0.0))
        fast = _binary_stl(np.vstack([left.triangles, _collapsed_on(left), right.triangles, _collapsed_on(right)]))
        out = tmp_path / "out.stl"
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", _EngineFake(out, [fast]))

        run_openscad(_fast(out), output_path=str(out))

        mesh = trimesh.load(out, force="mesh")
        assert mesh.is_watertight
        assert len(mesh.split(only_watertight=False)) == 2

    def test_an_open_part_still_reads_open_and_is_still_rebuilt(self, monkeypatch, tmp_path):
        import numpy as np

        from kiln import mesh_closure

        box = _box()
        rim = box.triangles[-1]
        opened = box.triangles[:-1]
        on_the_rim = np.array([[rim[0], rim[0], rim[1]], [rim[1], rim[2], rim[2]], [rim[2], rim[2], rim[0]]])
        fast = _binary_stl(np.vstack([opened, on_the_rim]))
        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [fast, fast])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)

        run_openscad(_fast(out), output_path=str(out))

        assert len(fake.argvs) == 2 and "--backend=cgal" in fake.argvs[1]
        assert mesh_closure.is_watertight(str(out)) is False

    def test_a_file_of_nothing_else_is_left_as_it_is(self, monkeypatch, tmp_path):
        box = _box()
        fast = _binary_stl(_collapsed_on(box))
        out = tmp_path / "out.stl"
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", _EngineFake(out, [fast, fast]))

        run_openscad(_fast(out), output_path=str(out))

        assert out.read_bytes() == fast

    def test_a_corner_a_rounding_away_counts_as_the_same_corner(self):
        import numpy as np

        from kiln.mesh_closure import _merged, collapsed_triangles

        a, b = np.array([10.0, 0.0, 0.0]), np.array([10.0, 5.0, 0.0])
        triangles = np.array([[a, a + [0.0, 0.0, 3e-9], b], [a, a + [0.0, 0.0, 2e-8], b], [a, b, b], [a, b, a + [1, 0, 0]]])
        faces, _coordinates = _merged(triangles)
        repeated = (faces[:, 0] == faces[:, 1]) | (faces[:, 1] == faces[:, 2]) | (faces[:, 0] == faces[:, 2])
        assert collapsed_triangles(triangles).tolist() == repeated.tolist() == [True, False, True, False]


#: Two solids sharing the bed plane: a model the make door must return as
#: one closed solid.
_SHARED_BED_PLANE = """$fa = 6; $fs = 2;
hull() { cylinder(r = 52.6, h = 3); translate([0, 0, 8]) cylinder(r = 47, h = 0.01); }
linear_extrude(height = 100, twist = 30, scale = 1.2, slices = {slices})
    polygon([for (a = [0 : {step} : 359.99]) (50 + 2.6 * cos(24 * a)) * [cos(a), sin(a)]]);
"""


class TestASharedBedPlaneCompilesClosed:
    """The make door, on the real binary: two solids that share the bed
    plane compile to one closed solid, small or large."""

    @staticmethod
    def _compile(tmp_path, monkeypatch, *, slices: int, step: float):
        trimesh = pytest.importorskip("trimesh")
        from kiln.emboss_generator import _find_openscad
        from kiln.parametric import compile_scad_code

        try:
            _find_openscad()
        except (FileNotFoundError, RuntimeError):
            pytest.skip("OpenSCAD required for a real compile")
        monkeypatch.setenv("KILN_OPENSCAD_BACKEND", "manifold")
        launches: list[list[str]] = []
        real = subprocess.run

        def spy(argv, *args, **kwargs):
            launches.append(list(argv))
            return real(argv, *args, **kwargs)

        monkeypatch.setattr("kiln.openscad_runner.run_program.run", spy)
        source = _SHARED_BED_PLANE.replace("{slices}", str(slices)).replace("{step}", str(step))
        stl = compile_scad_code(source, output_path=str(tmp_path / "part.stl"))
        return trimesh.load(stl, force="mesh"), launches

    def test_a_small_part_needs_no_exact_engine(self, tmp_path, monkeypatch):
        mesh, launches = self._compile(tmp_path, monkeypatch, slices=30, step=1.875)
        assert mesh.is_watertight
        assert len(mesh.split(only_watertight=False)) == 1
        assert not [argv for argv in launches if "--backend=cgal" in argv]

    def test_a_part_past_the_exact_engines_reach_comes_out_closed(self, tmp_path, monkeypatch):
        mesh, _launches = self._compile(tmp_path, monkeypatch, slices=160, step=1)
        assert len(mesh.faces) > 100_000
        assert mesh.is_watertight
        assert len(mesh.split(only_watertight=False)) == 1


# ---------------------------------------------------------------------------
# A fast file that stays although it is open is said, with what to do
# ---------------------------------------------------------------------------

def _touching_boxes() -> bytes:
    """Two closed boxes that share a whole face, written as two pieces: the
    shape OpenSCAD's fast engine writes for blocks that meet face to face."""
    import numpy as np

    return _binary_stl(np.vstack([_box().triangles, _box(at=(20.0, 0.0, 0.0)).triangles]))


@pytest.fixture
def _cannot_join(monkeypatch):
    """Pieces that touch which cannot be joined here, so the exact engine is asked."""
    monkeypatch.setattr("kiln.openscad_runner._joined_touching_pieces", lambda path: False, raising=False)


class _ExactEngineFails:
    """The fast engine writes *fast*; the exact engine exits 1 and writes nothing."""

    def __init__(self, path: Path, fast: bytes | str) -> None:
        self.path, self.fast, self.argvs = path, fast, []

    def __call__(self, argv, **kwargs):
        self.argvs.append(list(argv))
        if len(self.argvs) == 1:
            if isinstance(self.fast, bytes):
                self.path.write_bytes(self.fast)
            else:
                self.path.write_text(self.fast)
            return subprocess.CompletedProcess(list(argv), 0, "", "")
        return subprocess.CompletedProcess(list(argv), 1, "", "ERROR: CGAL error in CGAL_Nef_polyhedron3()\n")


class TestAFastFileThatStaysIsSaid:
    """The fast engine's file staying although it is open is the same source
    coming out another way on a busier machine (a 17-link chain: 83 pieces
    with the fast engine's file, 17 with the exact one's).  The run says so on
    its result, ``fast_engine_kept``: what the file is, why the exact engine's
    file did not replace it, and what to do."""

    @staticmethod
    def _run(monkeypatch, tmp_path, outputs, **kwargs):
        out = tmp_path / "out.stl"
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", _EngineFake(out, outputs))
        return run_openscad(_fast(out), output_path=str(out), **kwargs), out

    def test_pieces_kept_apart_past_the_exact_engines_time_are_said(self, monkeypatch, tmp_path, _cannot_join):
        pytest.importorskip("trimesh")
        fast = _touching_boxes()
        result, out = self._run(monkeypatch, tmp_path, [fast, subprocess.TimeoutExpired("openscad", 60)],
                                timeout=600)
        said = result.fast_engine_kept
        assert said.startswith("Made with OpenSCAD's fast engine, which keeps pieces of a model that only "
                               "touch as separate pieces: OpenSCAD's exact engine did not finish within 60 seconds.")
        assert "A slicer prints pieces that touch as one solid, but a count of pieces can read them apart." in said
        assert "make it again when the computer is less busy, or set a lower `$fn`" in said
        assert "lets the fast engine join them itself" in said
        assert "—" not in said
        assert out.read_bytes() == fast, "the fast file is still the one kept"

    def test_an_open_surface_kept_past_the_exact_engines_time_is_said(self, monkeypatch, tmp_path):
        result, _out = self._run(monkeypatch, tmp_path, [_OPEN_STL, subprocess.TimeoutExpired("openscad", 20)],
                                 timeout=20)
        said = result.fast_engine_kept
        assert said.startswith("Made with OpenSCAD's fast engine, which left this model's surface not fully "
                               "closed: OpenSCAD's exact engine did not finish within 20 seconds.")
        assert "`$fn`" in said
        assert "slicer" not in said and "overlap" not in said.lower()

    def test_an_exact_engine_that_cannot_build_it_is_said(self, monkeypatch, tmp_path, _cannot_join):
        pytest.importorskip("trimesh")
        out = tmp_path / "out.stl"
        fake = _ExactEngineFails(out, _touching_boxes())
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)
        result = run_openscad(_fast(out), output_path=str(out))
        assert result.returncode == 0 and len(fake.argvs) == 2
        said = result.fast_engine_kept
        assert ": OpenSCAD's exact engine could not build this model." in said
        assert "less busy" not in said and "`$fn`" not in said, "trying again does not help a failed build"
        assert "lets the fast engine join them itself" in said

    def test_an_exact_engine_that_leaves_it_open_too_is_said(self, monkeypatch, tmp_path):
        result, _out = self._run(monkeypatch, tmp_path, [_OPEN_STL.replace("solid t", "solid fast", 1), _OPEN_STL])
        assert ": OpenSCAD's exact engine did not close it either." in result.fast_engine_kept

    def test_an_exact_engine_that_changes_the_part_is_said(self, monkeypatch, tmp_path):
        plain, _carved, opened = TestTheExactEngineMustKeepThePart._parts()
        stl = TestTheExactEngineMustKeepThePart._stl
        result, out = self._run(monkeypatch, tmp_path, [stl(opened), stl(plain)])
        assert out.read_text() == stl(opened)
        assert "closed it but lost or added part of the model, so its file was not used" in result.fast_engine_kept

    def test_nothing_is_said_when_the_file_is_closed(self, monkeypatch, tmp_path):
        closed, _out = self._run(monkeypatch, tmp_path, [_CLOSED_STL])
        assert getattr(closed, "fast_engine_kept", None) is None
        rebuilt, _out = self._run(monkeypatch, tmp_path, [_OPEN_STL, _CLOSED_STL])
        assert getattr(rebuilt, "fast_engine_kept", None) is None


class _Engines:
    """OpenSCAD stood in at the launch seam: ``--version`` answers, the fast
    compile writes *fast*, the exact engine runs out of time."""

    def __init__(self, fast: bytes) -> None:
        self.fast = fast

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "OpenSCAD version 2026.04.26\n")
        if "--backend=cgal" in argv:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 60)
        Path(argv[argv.index("-o") + 1]).write_bytes(self.fast)
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def _openscad_found():
    from kiln.generation.openscad import OpenSCADProvider

    try:
        OpenSCADProvider()._require_binary()
    except Exception:  # noqa: BLE001 -- no binary, no make door to walk
        pytest.skip("OpenSCAD required: the make door looks the binary up before it compiles")


class TestTheMakeDoorsSayIt:
    """The sentence reaches what a person reads at the make doors: the job,
    the compile helper, and the registered ``compile_scad`` tool."""

    def test_the_job_and_the_build_carry_it(self, monkeypatch, tmp_path, _openscad_found, _cannot_join):
        pytest.importorskip("trimesh")
        from kiln.generation.openscad import OpenSCADProvider
        from kiln.parametric import compile_scad_source

        monkeypatch.setattr("kiln.openscad_runner.run_program.run", _Engines(_touching_boxes()))
        job = OpenSCADProvider().generate("cube(1);", output_dir=str(tmp_path / "job"))
        assert job.status.value == "succeeded"
        assert job.fast_engine_kept.startswith("Made with OpenSCAD's fast engine")
        assert job.notes[-1] == job.fast_engine_kept and job.to_dict()["fast_engine_kept"] == job.fast_engine_kept
        build = compile_scad_source("cube(1);", output_path=str(tmp_path / "part.stl"))
        assert build.fast_engine_kept == job.fast_engine_kept

    def test_the_compile_scad_tool_says_it(self, monkeypatch, tmp_path, _openscad_found, _cannot_join):
        pytest.importorskip("trimesh")
        import asyncio

        import kiln.server as srv

        for name in [n for n in sys.modules if n == "kiln_pro" or n.startswith("kiln_pro.")]:
            monkeypatch.setitem(sys.modules, name, None)
        monkeypatch.setitem(sys.modules, "kiln_pro", None)
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", _Engines(_touching_boxes()))
        out = asyncio.run(srv.mcp._tool_manager.call_tool(
            "compile_scad", {"scad_code": "cube(1);"}, context=None, convert_result=False,
        ))
        out = next(x for x in out if isinstance(x, dict)) if isinstance(out, list) else out
        assert out.get("success") is True, out
        said = out["fast_engine_kept"]
        assert said.startswith("Made with OpenSCAD's fast engine, which keeps pieces of a model that only touch")
        assert said in out["message"] and said in out["warnings"]

    def test_a_tweak_says_it(self, monkeypatch, tmp_path, _openscad_found, _cannot_join):
        pytest.importorskip("trimesh")
        from kiln.parametric import tweak_and_compile

        monkeypatch.setattr("kiln.openscad_runner.run_program.run", _Engines(_touching_boxes()))
        result = tweak_and_compile("w = 10;\ncube(w);\n", "w", 12, output_path=str(tmp_path / "part.stl"))
        assert result["fast_engine_kept"].startswith("Made with OpenSCAD's fast engine")

    def test_a_closed_make_says_nothing(self, monkeypatch, tmp_path, _openscad_found):
        pytest.importorskip("trimesh")
        from kiln.parametric import compile_scad_source, tweak_and_compile

        monkeypatch.setattr("kiln.openscad_runner.run_program.run",
                            _Engines(_binary_stl(_box().triangles)))
        build = compile_scad_source("cube(1);", output_path=str(tmp_path / "part.stl"))
        assert build.fast_engine_kept is None
        tweaked = tweak_and_compile("w = 10;\ncube(w);\n", "w", 12, output_path=str(tmp_path / "t.stl"))
        assert "fast_engine_kept" not in tweaked


#: A rounded end and a block that meet face to face, each drawn in a rotated
#: frame: OpenSCAD 2026.04.26's fast engine writes them as two closed pieces
#: that share an edge, and its exact engine as one closed solid (1.3 s for a
#: whole drag-chain link, 53 s for a chain of 17 on an idle machine).
_BLOCKS_THAT_TOUCH = """$fn = 64;
module plate(y0, y1) { translate([0,y1,0]) rotate([90,0,0]) linear_extrude(y1 - y0) children(); }
module band(x0, x1) { union() { translate([x0, 6]) circle(6); translate([x0, 0]) square([x1 - x0, 12]); } }
plate(13.0, 15.0) band(22.0, 28.8);
plate(10.7, 15.0) translate([28.8, 0]) square([8.4, 12]);
"""


class TestPiecesThatTouchAreJoined:
    """A fast file whose only flaw is closed pieces that touch is joined into
    one closed solid in place, with no second engine: the same source makes
    the same file however busy the machine is.  A 17-link chain made 83
    pieces when the exact engine ran out of time and 17 when it did not."""

    def test_pieces_that_touch_are_joined_with_no_second_engine(self, monkeypatch, tmp_path):
        trimesh = pytest.importorskip("trimesh")
        pytest.importorskip("manifold3d")
        from kiln import mesh_closure

        out = tmp_path / "out.stl"
        fake = _EngineFake(out, [_touching_boxes()])
        monkeypatch.setattr("kiln.openscad_runner.run_program.run", fake)

        result = run_openscad(_fast(out), output_path=str(out))

        assert result.returncode == 0
        assert len(fake.argvs) == 1, "pieces that only touch need no exact engine"
        assert mesh_closure.is_watertight(str(out)) is True
        mesh = trimesh.load(out, force="mesh")
        assert len(mesh.split(only_watertight=False)) == 1
        assert float(mesh.volume) == pytest.approx(8000.0, abs=1e-3)
        assert getattr(result, "fast_engine_kept", None) is None

    def test_a_real_make_of_blocks_that_touch_is_one_closed_solid_however_busy(self, monkeypatch, tmp_path):
        """The exact engine is given no time at all, the busiest machine there
        is, and the part still comes out one closed solid."""
        trimesh = pytest.importorskip("trimesh")
        pytest.importorskip("manifold3d")
        from kiln.emboss_generator import _find_openscad

        try:
            exe = _find_openscad()
        except (FileNotFoundError, RuntimeError):
            pytest.skip("OpenSCAD required for a real compile")
        monkeypatch.setattr("kiln.openscad_runner.EXACT_ENGINE_TIMEOUT_S", 0.001)
        launches: list[list[str]] = []
        real = subprocess.run

        def spy(argv, *args, **kwargs):
            launches.append(list(argv))
            return real(argv, *args, **kwargs)

        monkeypatch.setattr("kiln.openscad_runner.run_program.run", spy)
        scad = tmp_path / "blocks.scad"
        scad.write_text(_BLOCKS_THAT_TOUCH)
        out = tmp_path / "blocks.stl"
        result = run_openscad([exe, "--export-format", "binstl", "-o", str(out), "--backend=manifold", str(scad)],
                              timeout=120, output_path=str(out))

        assert result.returncode == 0, result.stderr
        mesh = trimesh.load(out, force="mesh")
        assert mesh.is_watertight
        assert len(mesh.split(only_watertight=False)) == 1
        assert getattr(result, "fast_engine_kept", None) is None
        assert not [argv for argv in launches if "--backend=cgal" in argv]
