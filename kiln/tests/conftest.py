"""Shared fixtures for the Kiln test suite.

Provides reusable mock data for OctoPrint API responses, pre-configured
adapter instances, and environment variable helpers used across multiple
test modules.

NOTE: The installed ``mcp`` library's ``FastMCP`` does not accept the
``description`` keyword argument used in ``kiln.server``.  We monkey-patch
``FastMCP.__init__`` at import time so that the server module can be
loaded by the test suite without modification.
"""

from __future__ import annotations

import contextlib
import functools
import os
import site
import sys
import tempfile
import threading
from time import monotonic as _real_monotonic  # a test may put its own clock in ``time``

# ---------------------------------------------------------------------------
# Pin the user site before HOME moves.  MUST stay above the HOME move.
# ---------------------------------------------------------------------------
# Python derives the per-user package directory from HOME when an
# interpreter STARTS, so every interpreter launched after the move below
# looks for it under the scratch home and the packages installed there
# (``pip install --user``: requests, mcp, numpy on a developer machine)
# are gone.  That is every child a test spawns with ``sys.executable`` --
# and every pytest-xdist worker, which the controller launches after it
# has loaded this file.  A worker still imports those packages, because
# xdist hands it the controller's ``sys.path``, but its own
# ``site.getuserbase()`` answers with the controller's scratch home, so a
# test that reads it to build a child's environment is right in a serial
# run and wrong in a parallel one.
#
# Naming the directory in the environment fixes every interpreter at once:
# a worker inherits it, and so does any child of any test.  ``setdefault``
# because the first process to get here is the only one that still knows
# the real answer; a worker must keep what it was handed.
os.environ.setdefault("PYTHONUSERBASE", site.getuserbase())

# ---------------------------------------------------------------------------
# Relocate HOME before anything imports kiln.  MUST stay first.
# ---------------------------------------------------------------------------
# Kiln keeps its whole per-user world under ``~/.kiln`` — config.yaml,
# kiln.db, daily_stats.json, credentials, calibration.  Tests reach that
# world through a dozen different readers, several of which resolve the
# path at import time, so patching them one by one always leaves one
# behind.  Two real costs, both paid: a suite run wrote phantom activity
# into the developer's telemetry that the next heartbeat would have
# shipped, and test-ORDER pollution made a printer-registry test find a
# real Bambu plus 448 real queued jobs and fail on a clean branch.
#
# Moving the root fixes every reader at once, including the ones nobody
# has enumerated — a new store added next year is isolated for free.
_TEST_HOME = tempfile.mkdtemp(prefix="kiln-test-home-")
os.makedirs(os.path.join(_TEST_HOME, ".kiln"), exist_ok=True)
os.environ["HOME"] = _TEST_HOME
# Windows' ``expanduser`` ignores HOME and reads USERPROFILE, so without this
# the move above is a no-op there and the suite reads the developer's real
# ``~/.kiln``, its real printer host included.
os.environ["USERPROFILE"] = _TEST_HOME
os.environ.pop("KILN_PRINTER_HOST", None)  # no real printer leaks in either
os.environ.pop("KILN_PRINTER_TYPE", None)
os.environ.pop("HERMES_SESSION_ID", None)  # a run started by an AI app is still a person's terminal here
# Nor a sandbox the shell asked for: the move above already is one, and a
# test that models a sandboxed run, or an install, sets the marks itself.
os.environ.pop("KILN_SANDBOX", None)
os.environ.pop("KILN_SANDBOX_HOME", None)

# Same class of bug as the HOME move above, one store it doesn't reach:
# kiln.stage_cache keeps an in-process memo that, once set, is never
# re-read from disk for the rest of the process (see its ``document()``
# docstring).  The first test in a worker that calls visualize_model()
# with the default allow_stage=True finds no cache under the fresh
# _TEST_HOME, which is correct -- but that miss also fires
# stage_cache.warm(), a background thread doing a REAL HTTP fetch against
# production api.kiln3d.com.  On a machine with network access that
# fetch usually wins the race against the rest of a multi-minute suite
# run, so the memo goes warm partway through and every LATER test in
# that worker silently gets a real stage-photograph render instead of
# whatever visualize_model()/OpenSCAD path it thought it was exercising
# -- order- and timing-dependent, invisible unless a test happens to
# assert on OpenSCAD's own invocation. Disabling the fetch (not
# find_browser()'s KILN_NO_STAGE_STILLS, which test_stage_still.py's
# happy-path tests need live for their own KILN_STAGE_BROWSER override)
# leaves _stage_document() returning None all suite long unless a test
# opts back in via KILN_STAGE_DOC, same as it already does when offline.
os.environ["KILN_NO_STAGE_FETCH"] = "1"
# No test puts a banner on the developer's screen; a test of the screen
# door installs its own notifier and turns this back on.
os.environ.setdefault("KILN_SCREEN_CODE", "0")
# A test host answers the approval dialog in no time; the too-fast rule is
# tested where it is meant, by setting this back.
os.environ.setdefault("KILN_DIALOG_MIN_READ_S", "0")
# No test uploads a mesh to the real API for a stage link.  The moved HOME
# holds no sign-in, but a KILN_LICENSE_KEY in the environment is a bearer
# all the same, and the ask to the account asks for a link on every print
# a signed-in test puts to it.  A test of the link door clears this and
# fakes the transport itself.
os.environ.setdefault("KILN_NO_STAGE_LINKS", "1")

# ---------------------------------------------------------------------------
# Monkey-patch FastMCP to accept unknown kwargs (like ``description``)
# so that ``import kiln.server`` succeeds at collection time.
# ---------------------------------------------------------------------------
from kiln.mcp_compat import FastMCP

_original_fastmcp_init = FastMCP.__init__


@functools.wraps(_original_fastmcp_init)
def _patched_fastmcp_init(self, *args, **kwargs):
    # Strip out any kwargs the current FastMCP does not understand.
    import inspect
    sig = inspect.signature(_original_fastmcp_init)
    valid_params = set(sig.parameters.keys())
    filtered_kwargs = {k: v for k, v in kwargs.items() if k in valid_params}
    return _original_fastmcp_init(self, *args, **filtered_kwargs)


FastMCP.__init__ = _patched_fastmcp_init  # type: ignore[method-assign]

# ---------------------------------------------------------------------------
# Now safe to import everything else.
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from kiln.printers.base import (  # noqa: E402
    JobProgress,
    PrinterCapabilities,
    PrinterFile,
    PrinterState,
    PrinterStatus,
)
from kiln.printers.octoprint import OctoPrintAdapter  # noqa: E402


@pytest.fixture(autouse=True, scope="session")
def _no_test_replaces_the_test_process():
    """Kiln restarts itself by replacing its own process (``os.execve``).
    Reached in a test, that replaces the test worker, which then reads as a
    crash naming whatever test happened to be running.  Refused here: the
    restart's own failure path takes it, and a test that means to exercise
    the restart stands in for it as before.  A child a test forks (a
    terminal under test) still runs its own program."""
    real = os.execve
    worker = os.getpid()

    def refused(*args, **kwargs):
        if os.getpid() != worker:
            return real(*args, **kwargs)
        raise RuntimeError("a test tried to replace the test process; stand in for the restart")

    os.execve = refused
    try:
        yield
    finally:
        os.execve = real


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

OCTOPRINT_HOST = "http://octopi.local"
OCTOPRINT_API_KEY = "TESTAPIKEY123"


# ---------------------------------------------------------------------------
# OctoPrint API response payloads
# ---------------------------------------------------------------------------

@pytest.fixture()
def served_sweep():
    """Kiln's servers' joint sweeps answered here for one test
    (``tests._served_sweep``): fill the dict it yields."""
    from tests._served_sweep import served_sweeps

    with served_sweeps({}) as answers:
        yield answers


@pytest.fixture()
def printer_state_idle():
    """OctoPrint /api/printer response when idle and operational."""
    return {
        "temperature": {
            "tool0": {"actual": 24.5, "target": 0.0},
            "bed": {"actual": 23.1, "target": 0.0},
        },
        "state": {
            "text": "Operational",
            "flags": {
                "operational": True,
                "paused": False,
                "printing": False,
                "cancelling": False,
                "pausing": False,
                "error": False,
                "ready": True,
                "closedOrError": False,
            },
        },
    }


@pytest.fixture()
def printer_state_printing():
    """OctoPrint /api/printer response when actively printing."""
    return {
        "temperature": {
            "tool0": {"actual": 205.0, "target": 210.0},
            "bed": {"actual": 59.8, "target": 60.0},
        },
        "state": {
            "text": "Printing",
            "flags": {
                "operational": True,
                "paused": False,
                "printing": True,
                "cancelling": False,
                "pausing": False,
                "error": False,
                "ready": False,
                "closedOrError": False,
            },
        },
    }


@pytest.fixture()
def printer_state_paused():
    """OctoPrint /api/printer response when paused."""
    return {
        "temperature": {
            "tool0": {"actual": 200.0, "target": 210.0},
            "bed": {"actual": 58.0, "target": 60.0},
        },
        "state": {
            "text": "Paused",
            "flags": {
                "operational": True,
                "paused": True,
                "printing": False,
                "cancelling": False,
                "pausing": False,
                "error": False,
                "ready": False,
                "closedOrError": False,
            },
        },
    }


@pytest.fixture()
def printer_state_error():
    """OctoPrint /api/printer response when in error state."""
    return {
        "temperature": {
            "tool0": {"actual": 0.0, "target": 0.0},
            "bed": {"actual": 0.0, "target": 0.0},
        },
        "state": {
            "text": "Error",
            "flags": {
                "operational": False,
                "paused": False,
                "printing": False,
                "cancelling": False,
                "pausing": False,
                "error": True,
                "ready": False,
                "closedOrError": True,
            },
        },
    }


@pytest.fixture()
def printer_state_cancelling():
    """OctoPrint /api/printer response when cancelling a job."""
    return {
        "temperature": {
            "tool0": {"actual": 195.0, "target": 0.0},
            "bed": {"actual": 55.0, "target": 0.0},
        },
        "state": {
            "text": "Cancelling",
            "flags": {
                "operational": True,
                "paused": False,
                "printing": False,
                "cancelling": True,
                "pausing": False,
                "error": False,
                "ready": False,
                "closedOrError": False,
            },
        },
    }


@pytest.fixture()
def job_response_printing():
    """OctoPrint /api/job response for an active print job."""
    return {
        "job": {
            "file": {
                "name": "benchy.gcode",
                "origin": "local",
                "size": 1234567,
            },
            "estimatedPrintTime": 3600,
        },
        "progress": {
            "completion": 45.6789,
            "printTime": 1620,
            "printTimeLeft": 1980,
        },
        "state": "Printing",
    }


@pytest.fixture()
def job_response_idle():
    """OctoPrint /api/job response when no active job."""
    return {
        "job": {
            "file": {"name": None, "origin": None, "size": None},
        },
        "progress": {
            "completion": None,
            "printTime": None,
            "printTimeLeft": None,
        },
        "state": "Operational",
    }


@pytest.fixture()
def files_response_flat():
    """OctoPrint /api/files/local response with flat file list."""
    return {
        "files": [
            {
                "name": "benchy.gcode",
                "path": "benchy.gcode",
                "type": "machinecode",
                "size": 1234567,
                "date": 1700000000,
            },
            {
                "name": "cube.gcode",
                "path": "cube.gcode",
                "type": "machinecode",
                "size": 456789,
                "date": 1700001000,
            },
        ],
    }


@pytest.fixture()
def files_response_nested():
    """OctoPrint /api/files/local response with nested folders."""
    return {
        "files": [
            {
                "name": "benchy.gcode",
                "path": "benchy.gcode",
                "type": "machinecode",
                "size": 1234567,
                "date": 1700000000,
            },
            {
                "name": "calibration",
                "type": "folder",
                "children": [
                    {
                        "name": "first_layer.gcode",
                        "path": "calibration/first_layer.gcode",
                        "type": "machinecode",
                        "size": 99999,
                        "date": 1700002000,
                    },
                    {
                        "name": "subfolder",
                        "type": "folder",
                        "children": [
                            {
                                "name": "deep_file.gcode",
                                "path": "calibration/subfolder/deep_file.gcode",
                                "type": "machinecode",
                                "size": 55555,
                                "date": 1700003000,
                            },
                        ],
                    },
                ],
            },
        ],
    }


@pytest.fixture()
def upload_response_success():
    """OctoPrint /api/files/local upload success response."""
    return {
        "files": {
            "local": {
                "name": "test_print.gcode",
                "origin": "local",
            },
        },
        "done": True,
    }


# ---------------------------------------------------------------------------
# Pre-configured adapter
# ---------------------------------------------------------------------------

@pytest.fixture()
def adapter():
    """Return an OctoPrintAdapter configured for testing (retries=1, timeout=5)."""
    return OctoPrintAdapter(
        host=OCTOPRINT_HOST,
        api_key=OCTOPRINT_API_KEY,
        timeout=5,
        retries=1,
    )


@pytest.fixture()
def adapter_with_retries():
    """Return an OctoPrintAdapter configured with 3 retries for retry tests."""
    return OctoPrintAdapter(
        host=OCTOPRINT_HOST,
        api_key=OCTOPRINT_API_KEY,
        timeout=5,
        retries=3,
    )


# ---------------------------------------------------------------------------
# Environment variable helpers
# ---------------------------------------------------------------------------

@pytest.fixture()
def env_configured(monkeypatch):
    """Set the environment variables required by the server module."""
    monkeypatch.setenv("KILN_PRINTER_HOST", OCTOPRINT_HOST)
    monkeypatch.setenv("KILN_PRINTER_API_KEY", OCTOPRINT_API_KEY)
    monkeypatch.setenv("KILN_PRINTER_TYPE", "octoprint")


@pytest.fixture()
def env_missing_host(monkeypatch):
    """Ensure KILN_PRINTER_HOST is unset."""
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    monkeypatch.setenv("KILN_PRINTER_API_KEY", OCTOPRINT_API_KEY)


@pytest.fixture()
def env_missing_api_key(monkeypatch):
    """Ensure KILN_PRINTER_API_KEY is unset."""
    monkeypatch.setenv("KILN_PRINTER_HOST", OCTOPRINT_HOST)
    monkeypatch.delenv("KILN_PRINTER_API_KEY", raising=False)


# ---------------------------------------------------------------------------
# Mock adapter for server tests
# ---------------------------------------------------------------------------

@pytest.fixture()
def mock_printer_state_idle():
    """Return a PrinterState representing an idle printer."""
    return PrinterState(
        connected=True,
        state=PrinterStatus.IDLE,
        tool_temp_actual=24.5,
        tool_temp_target=0.0,
        bed_temp_actual=23.1,
        bed_temp_target=0.0,
    )


@pytest.fixture()
def mock_printer_state_printing():
    """Return a PrinterState representing a printing printer."""
    return PrinterState(
        connected=True,
        state=PrinterStatus.PRINTING,
        tool_temp_actual=205.0,
        tool_temp_target=210.0,
        bed_temp_actual=59.8,
        bed_temp_target=60.0,
    )


@pytest.fixture()
def mock_printer_state_offline():
    """Return a PrinterState representing an offline printer."""
    return PrinterState(
        connected=False,
        state=PrinterStatus.OFFLINE,
    )


@pytest.fixture()
def mock_printer_state_error():
    """Return a PrinterState representing an errored printer."""
    return PrinterState(
        connected=True,
        state=PrinterStatus.ERROR,
        tool_temp_actual=0.0,
        tool_temp_target=0.0,
        bed_temp_actual=0.0,
        bed_temp_target=0.0,
    )


@pytest.fixture()
def mock_job_progress():
    """Return a JobProgress for an active print."""
    return JobProgress(
        file_name="benchy.gcode",
        completion=45.68,
        print_time_seconds=1620,
        print_time_left_seconds=1980,
    )


@pytest.fixture()
def mock_capabilities():
    """Return default PrinterCapabilities."""
    return PrinterCapabilities()


@pytest.fixture()
def mock_file_list():
    """Return a list of PrinterFile objects."""
    return [
        PrinterFile(name="benchy.gcode", path="benchy.gcode", size_bytes=1234567, date=1700000000),
        PrinterFile(name="cube.gcode", path="cube.gcode", size_bytes=456789, date=1700001000),
    ]


# ---------------------------------------------------------------------------
# Overlay skip markers
# ---------------------------------------------------------------------------
# Some assertions only hold once the kiln-pro overlay is merged into the
# knowledge base.  Each probe below reads one field the overlay
# supplies; tests that need it carry the matching marker so they skip
# in a public-only environment and run when kiln-pro is installed.


def _engineering_overlay_loaded() -> bool:
    """True when both the materials and design_templates overlays are
    merged in.  Both must be present: an older kiln-pro install can
    carry one without the other, and the merger falls back silently.
    """
    try:
        from kiln.design_intelligence import (
            _get_kb,
            _reset_knowledge_base,
            get_material_profile,
        )
        _reset_knowledge_base()
        pla = get_material_profile("pla")
        if pla is None or not pla.mechanical:
            return False
        templates = _get_kb().templates
        snap = templates.get("snap_fit_cantilever") or {}
        if not snap.get("design_rules"):
            return False
    except Exception:
        return False
    return True


_ENGINEERING_OVERLAY_PRESENT = _engineering_overlay_loaded()

requires_engineering_overlay = pytest.mark.skipif(
    not _ENGINEERING_OVERLAY_PRESENT,
    reason="requires the kiln-pro overlay",
)


# ---------------------------------------------------------------------------
# Catalog-overlay skip markers
# ---------------------------------------------------------------------------


def _printer_profiles_overlay_loaded() -> bool:
    """True when the printer_profiles overlay is merged in AND a real
    printer's record is in hand to merge it onto (kiln-pro here).

    Probed with the catalog bridge's served door sealed: asking for a
    printer's design profile fetches its record, and at collection time --
    before the autouse seal below -- that would open the network on a
    signed-in machine and import ``kiln.server`` into every test session,
    whose log lines the CLI's ``--json`` tests would then read back as
    their output.
    """
    try:
        from kiln import _pro_catalog_bridge as _bridge
        from kiln.design_intelligence import (
            _reset_knowledge_base,
            get_printer_design_profile,
        )
        from kiln.served_answer import Miss

        served = _bridge._served
        _bridge._served = lambda key: (None, Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED"))
        try:
            _reset_knowledge_base()
            profile = get_printer_design_profile("bambu_x1c")
        finally:
            _bridge._served = served
            _bridge.forget()
            _reset_knowledge_base()
        if profile is None or profile.resolved_from != "curated" or not profile.agent_notes:
            return False
    except Exception:
        return False
    return True


_PRINTER_PROFILES_OVERLAY_PRESENT = _printer_profiles_overlay_loaded()

requires_printer_profiles_overlay = pytest.mark.skipif(
    not _PRINTER_PROFILES_OVERLAY_PRESENT,
    reason="requires the kiln-pro overlay",
)


def _troubleshooting_overlay_loaded() -> bool:
    """True when the material_troubleshooting overlay is merged in."""
    try:
        from kiln.design_intelligence import (
            _reset_knowledge_base,
            troubleshoot_print_issue,
        )
        _reset_knowledge_base()
        result = troubleshoot_print_issue("pla")
        if result is None or not result.matched_issues or not result.break_in_tips:
            return False
    except Exception:
        return False
    return True


_TROUBLESHOOTING_OVERLAY_PRESENT = _troubleshooting_overlay_loaded()

requires_troubleshooting_overlay = pytest.mark.skipif(
    not _TROUBLESHOOTING_OVERLAY_PRESENT,
    reason="requires the kiln-pro overlay",
)


def _printer_intelligence_overlay_loaded() -> bool:
    """True when the printer_intelligence overlay is merged in."""
    try:
        import kiln.printer_intelligence as _mod
        from kiln._pro_catalog_bridge import available as _catalog_here
        from kiln.printer_intelligence import get_printer_intel

        # The overlay rides on a printer's record, which only kiln-pro here
        # supplies at collection time.  Asking without it would send this
        # probe to the served door, and that door's module (kiln.server)
        # builds the MCP server on import, which configures root logging
        # with a stdout handler before pytest's own are attached -- and
        # every CLI test that parses JSON then reads log lines first.
        if not _catalog_here():
            return False
        # Force a fresh load so a previous test that primed the
        # cache without the overlay doesn't poison this probe.
        _mod._reset_caches()
        intel = get_printer_intel("ender3")
        if not intel.quirks or not intel.failure_modes:
            return False
    except Exception:
        return False
    return True


_PRINTER_INTELLIGENCE_OVERLAY_PRESENT = _printer_intelligence_overlay_loaded()

requires_printer_intelligence_overlay = pytest.mark.skipif(
    not _PRINTER_INTELLIGENCE_OVERLAY_PRESENT,
    reason="requires the kiln-pro overlay",
)


def _printer_compatibility_overlay_loaded() -> bool:
    """True when the printer_material_compatibility overlay is merged in."""
    try:
        from kiln.design_intelligence import _get_kb, _reset_knowledge_base
        _reset_knowledge_base()
        compat = _get_kb().printer_compatibility
        for printer_id, mat_map in compat.items():
            if printer_id.startswith("_"):
                continue
            for entry in mat_map.values():
                if isinstance(entry, dict) and entry.get("notes"):
                    return True
        return False
    except Exception:
        return False


_PRINTER_COMPATIBILITY_OVERLAY_PRESENT = _printer_compatibility_overlay_loaded()

requires_printer_compatibility_overlay = pytest.mark.skipif(
    not _PRINTER_COMPATIBILITY_OVERLAY_PRESENT,
    reason="requires the kiln-pro overlay",
)


# ---------------------------------------------------------------------------
# License tier bypass for tests
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_print_report_is_owed_from_another_test():
    """The record of what a person was shown of a print, and which notices
    its reports have said, are per process (``kiln.report_clock``,
    ``kiln.notices_said``); a test starts and ends with none."""

    def forget():
        for name in ("kiln.report_clock", "kiln.notices_said"):
            # One a thread left by an earlier test is still importing holds nothing to forget.
            reset = getattr(sys.modules.get(name), "_reset_for_tests", None)
            if reset is not None:
                reset()

    forget()
    yield
    forget()


@pytest.fixture(autouse=True)
def _no_app_is_connected_from_another_test():
    """The app driving this process, as its handshake named it, is kept per
    process (``kiln.agent_host``), and a print, a queued job and a wait all
    read it.  A test that connects an app, or records one, would leave it
    named for every later test in the same worker; a test starts and ends
    with none.  No-op when ``kiln.agent_host`` was never imported."""

    def forget():
        reset = getattr(sys.modules.get("kiln.agent_host"), "reset_recorded", None)
        if reset is not None:
            reset()

    forget()
    yield
    forget()


@pytest.fixture(autouse=True)
def _isolate_print_watchers():
    """No test may inherit a watch an earlier test left running.

    Kiln counts watched MACHINES process-wide — live entries in
    ``kiln.server._watchers`` plus the print health monitor's sessions — and
    refuses a NEW watch past the tier's limit, which is one machine on the
    free tier every test runs as.  So one test that starts a watch and never
    stops it spends the only slot for the rest of the worker process, and
    every later test that watches anything gets a refusal back instead of a
    watch.

    One watcher left behind by a test in one file fails the watch tests of
    another file in the same process — a file that passes on its own.  In
    CI the victims move between runs as the parallel workers' mix changes,
    which is what makes a leak read as flakiness.

    Cleared as TEARDOWN, so a test that starts a watch and reads it within
    itself is unaffected.  ``stop()`` first, not a bare dict clear, so the
    watcher's thread exits instead of polling a printer for the rest of the
    run.  No-op when the modules were never imported.
    """
    yield
    server_mod = sys.modules.get("kiln.server")
    watchers = getattr(server_mod, "_watchers", None) if server_mod else None
    if isinstance(watchers, dict) and watchers:
        for watcher in list(watchers.values()):
            with contextlib.suppress(Exception):  # teardown must never mask a failure
                watcher.stop()
        watchers.clear()
    monitor_mod = sys.modules.get("kiln.print_health_monitor")
    if monitor_mod is not None:
        with contextlib.suppress(Exception):
            monitor = monitor_mod.get_print_health_monitor()
            sessions = getattr(monitor, "_sessions", None)
            if isinstance(sessions, dict) and sessions:
                for session in list(sessions.values()):
                    with contextlib.suppress(Exception):
                        monitor.stop_monitoring(getattr(session, "printer_name", ""))
                sessions.clear()
            # What the monitor remembers of each heater is process-wide too.
            heaters = getattr(monitor, "_heaters", None)
            if isinstance(heaters, dict):
                heaters.clear()


@pytest.fixture(autouse=True)
def _printer_addresses_do_not_answer(monkeypatch):
    """A printer address off this machine does not answer, and says so at once.

    Registering or saving an HTTP printer asks its address with a HEAD
    request (``kiln.cli.config._check_printer_url``, 5 s timeout).  Tests
    register printers at addresses where no printer lives -- the reserved
    192.0.2.x range, ``*.local`` names, a LAN address -- so the real
    request could only time out or fail to resolve, and each one held its
    test for up to 5 s.  Off this machine the HEAD fails immediately with the
    same ``ConnectionError`` the network would eventually give; a loopback
    address is still asked for real, since a test may serve one.  A test
    that needs the address to answer patches ``requests.head`` itself, which
    overrides this.
    """
    try:
        import requests
    except ImportError:
        return
    real_head = requests.head

    def head(url, *args, **kwargs):
        import ipaddress
        from urllib.parse import urlsplit

        host = urlsplit(str(url)).hostname or ""
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if loopback:
            return real_head(url, *args, **kwargs)
        raise requests.ConnectionError(f"unit tests do not reach {host or url}")

    monkeypatch.setattr(requests, "head", head)


#: The settings ``kiln.server`` read before any test ran, by name.
_SERVER_SETTINGS: dict[str, object] = {}


def pytest_runtest_setup(item):
    """Note what was running, and once, before the first test can change
    them, the server's settings."""
    _running_before.clear()
    _running_before.update(threading.enumerate())
    srv = sys.modules.get("kiln.server")
    if srv is None or _SERVER_SETTINGS:
        return
    for name in srv._reload_env_config.__code__.co_names:
        if name.startswith("_") and name.isupper():
            _SERVER_SETTINGS[name] = getattr(srv, name)


#: Threads of Kiln's that do one short job and end.
_SHORT_JOBS = (
    "kiln-bambu-hms-text", "kiln-engagement-peer-check", "kiln-fault-notice", "kiln-flow-report",
    "kiln-made-from", "kiln-outcome-reconcile", "kiln-print-lineage", "kiln-print-links",
    "kiln-required-check", "kiln-sliced-routines", "kiln-update-check",
)


#: The threads that were running when the test now running began.
_running_before: set[threading.Thread] = set()


def _finish_what_the_test_started(at_most: float = 2.0, others_at_most: float = 0.5) -> None:
    """Wait for the threads this test started: the short jobs *at_most* seconds
    in all, any other *others_at_most*, since some run until they are stopped.

    One still running when the next test starts does its work there: it makes
    its folder in that test's home, files what it read in that test's
    records, or puts back what that test's setup had cleared.
    """
    began = _real_monotonic()
    started = [t for t in threading.enumerate() if t not in _running_before and t is not threading.current_thread()]
    for thread in sorted(started, key=lambda t: not t.name.startswith(_SHORT_JOBS)):
        limit = at_most if thread.name.startswith(_SHORT_JOBS) else others_at_most
        with contextlib.suppress(Exception):  # a thread Python did not start cannot be joined
            thread.join(timeout=max(0.0, began + limit - _real_monotonic()))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """No test may inherit the printer an earlier test saved, or its workers.

    ``kiln.server._reload_env_config`` writes what it reads into the module,
    where nothing puts it back: a test that saves a printer and reloads leaves
    that printer's address behind, and a later test that names no printer is
    answered by it instead of by its own.  Put back after every fixture of the
    test is undone, so a patched setting is restored first.
    """
    _finish_what_the_test_started()
    yield
    srv = sys.modules.get("kiln.server")
    if srv is not None:
        for name, value in _SERVER_SETTINGS.items():
            setattr(srv, name, value)


@pytest.fixture(autouse=True)
def _isolate_printer_registry():
    """No test may inherit printers registered by an earlier test.

    ``kiln.registry`` keeps a process-wide singleton, so it is cleared as
    TEARDOWN: a test that registers and then reads within itself is
    unaffected; only the leak across the boundary is stopped.
    ``unregister`` (not a bare dict clear) so adapters disconnect instead
    of piling up MQTT threads.  The registry OBJECT is emptied rather than
    replaced, because ``kiln.server`` holds its own reference to the same
    instance.  No-op when ``kiln.registry`` was never imported.
    """
    yield
    mod = sys.modules.get("kiln.registry")
    registry = getattr(mod, "_registry_singleton", None) if mod else None
    if registry is not None:
        for name in registry.list_names():
            try:
                registry.unregister(name)
            except Exception:  # noqa: BLE001 - teardown must never mask a failure
                pass

    # ``kiln.server`` caches the active adapter in a module global, and
    # ``_get_adapter`` returns it without consulting config.  A test that
    # calls ``register_printer`` leaves a LIVE adapter there — and
    # ``resource_printers`` resurrects it whenever the registry is empty,
    # registering it as "default" and querying it over the network.  That
    # is how ``test_resources.py::TestResourcePrinters::test_empty`` ends
    # up dialling 192.0.2.11 for 98 seconds after the fleet-gate tests run.
    # Clearing the registry alone does not stop it; the cached adapter has
    # to go too, or an empty registry just refills itself.
    srv = sys.modules.get("kiln.server")
    if srv is not None and getattr(srv, "_adapter", None) is not None:
        try:
            srv._adapter = None
        except Exception:  # noqa: BLE001 - teardown must never mask a failure
            pass

    # ``kiln.server._get_registry`` adopts whatever
    # ``kiln.registry.get_printer_registry()`` returns on its FIRST call and
    # never asks again.  A test that monkeypatches that accessor with a
    # minimal fake (a ``_Registry`` carrying only ``list_machines``) and
    # happens to be the first caller leaves the fake in ``server._registry``
    # after monkeypatch has restored the accessor, and every later test in
    # the process gets "'_Registry' object has no attribute 'list_names'".
    # Forget any registry that is not the canonical singleton; the next call
    # re-adopts the real one.
    if srv is not None:
        current = getattr(srv, "_registry", None)
        if current is not None and current is not registry:
            try:
                srv._registry = None
            except Exception:  # noqa: BLE001 - teardown must never mask a failure
                pass


@pytest.fixture(autouse=True)
def _isolate_version_store(tmp_path, monkeypatch):
    """No test may inherit version numbers an earlier test gave out.

    The version store defaults to one file under ``~/.kiln`` and _TEST_HOME is
    one directory for the whole session, while most tests keep their recipes
    in a folder of their own.  A design's next number is one past every
    number its recipes AND the store hold (``kiln.version_numbers``), so a
    design id two tests share would be numbered past the other test's saves.
    A fresh store file per test; a test that names its own still wins.
    """
    from kiln import design_versions

    monkeypatch.setattr(design_versions, "_DEFAULT_DB_PATH", str(tmp_path / "design_versions.db"))


@pytest.fixture(autouse=True)
def _isolate_design_history(tmp_path, monkeypatch):
    """No test may read a design another test kept.

    The design history lives in one folder under ``~/.kiln``, and _TEST_HOME
    is one directory for the whole session, so two tests that save a design of
    one name would read each other's versions.  The folder is moved, not only
    the store opened in it, because its readers look for the store by its path
    (``kiln.held_versions``).
    """
    from kiln import history_vault

    monkeypatch.setattr(history_vault, "_kiln_home", lambda: tmp_path / ".kiln")


@pytest.fixture(autouse=True)
def _isolate_signin_offers(tmp_path):
    """No test may inherit a sign-in offer an earlier test made.

    ``kiln.signin_offer`` keeps once-per-install pacing in a ledger under
    ``~/.kiln``, and _TEST_HOME is one directory for the whole session, so an
    offer one test claimed would be "already said" for every later test.  A
    fresh ledger per test; a test of the pacing itself makes its claims inside
    one test.
    """
    from kiln import signin_offer

    signin_offer.reset_for_tests(tmp_path / "signin_offers.json")
    yield
    signin_offer.reset_for_tests(None)


@pytest.fixture(autouse=True)
def _no_session_crosses_a_test():
    """No test may inherit a sign-in an earlier test left in the shared home.

    ``kiln.auth_session`` keeps the session at ``~/.kiln/auth_tokens.json``,
    and _TEST_HOME is one directory for the whole worker, so a test that fakes
    the session READ but not a write (a refused refresh stamps the file)
    leaves a lapsed sign-in for every later test on that worker, which then
    answers "your session has expired" to a signed-out wording test and
    SIGN_IN_AGAIN to the fleet tier tests while the other workers stay
    green.  The file is cleared before and after every test; a test that
    sets its own ``KILN_AUTH_HOME`` or home keeps its own.
    """
    from pathlib import Path

    shared = Path(_TEST_HOME) / ".kiln" / "auth_tokens.json"
    shared.unlink(missing_ok=True)
    yield
    shared.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _no_design_crosses_a_test():
    """No test may inherit a design an earlier test left in the shared home.

    The design library is ``~/.kiln/designs``, and _TEST_HOME is one directory
    for the whole worker.  A print of a model file from outside Kiln keeps the
    file there as a new design, and many tests print the same small cube, so
    one test's kept cube made every later print of that cube on the worker a
    print of a saved design: its row named a design and a version, and its
    approval said "v1".  What a test adds to the shared library is taken out
    when the test ends; a design a wider fixture put there before the test
    stays, and a test that names its own library or home keeps its own.
    """
    import shutil
    from pathlib import Path

    shared = Path(_TEST_HOME) / ".kiln" / "designs"

    def held() -> set[str]:
        try:
            return set(os.listdir(shared))
        except OSError:
            return set()

    before = held()
    yield
    for name in held() - before:
        added = shared / name
        if added.is_dir() and not added.is_symlink():
            shutil.rmtree(added, ignore_errors=True)
        else:
            added.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _isolate_plate_record():
    """No test may inherit a plate record an earlier test's start left.

    The adapter template records "the plate holds a part" after every
    start it runs -- fake printers included -- into
    ``$HOME/.kiln/plate_state.json``, and _TEST_HOME is one directory for
    the whole session.  Every door that starts a print, or slices for one,
    reads that record first (``kiln.plate_state.start_refusal`` and the
    slice doors' plate gate), so a fake printer "started" in one test used
    to refuse the next test's start on the same fake host with
    PLATE_OCCUPIED_START_NOT_YET: order-dependent, and invisible before the
    gate existed.  A fresh record per test; a test that wants an occupied
    plate writes one.  A test that sets its own ``KILN_HOME`` keeps its own
    store, untouched by this.
    """
    from kiln.plate_state import _store_path

    _store_path().unlink(missing_ok=True)
    yield


@pytest.fixture(autouse=True)
def _isolate_saved_printers():
    """No test may inherit a printer an earlier test saved.

    ``register_printer`` saves to ``$HOME/.kiln/config.yaml`` unless told
    ``persist=False``, and _TEST_HOME is one directory for the whole session.
    A served call reads that file to say which printers this install has, so
    a "shelf" Voron one test registered rode along on every later served
    call in the same worker: order-dependent, and red on CI only when the
    two tests shared a worker.  The file is put back as it was after each
    test, so whatever the session itself wrote is kept.
    """
    from kiln.cli.config import get_config_path

    path = get_config_path()
    before = path.read_bytes() if path.exists() else None
    yield
    if before is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(before)


@pytest.fixture(autouse=True)
def _unproven_saved_plans_stay_honored(monkeypatch):
    """Keep a paid plan saved with no proof counting, whatever today's date.

    Many tests write a paid plan into a sign-in file without a proof.  The
    package honors such a plan only until a fixed date, so without this they
    would all turn red on that day.  Tests of the proof itself set the date
    back themselves (``tests/test_plan_proof.py``).
    """
    try:
        import kiln.plan_proof as _plan_proof
    except ImportError:
        return
    monkeypatch.setattr(_plan_proof, "UNPROVEN_PLAN_HONORED_UNTIL", float("inf"))


@pytest.fixture(autouse=True)
def _bypass_license_tier(monkeypatch, tmp_path):
    """Ensure all tests run with tier checks bypassed by default.

    This prevents tier-gated MCP tools from returning LICENSE_REQUIRED
    errors in existing tests.  Tests that specifically test licensing
    behavior can override this by patching ``kiln.licensing._manager``
    or ``check_tier`` themselves.
    """
    try:
        import kiln.licensing  # noqa: F401 — ensure shim is resolved
        monkeypatch.setattr(
            "kiln.licensing.check_tier", lambda _tier: (True, None)
        )
    except (ImportError, AttributeError):
        pass  # Licensing not available; stub requires_tier in server.py handles it



@pytest.fixture(autouse=True)
def _no_openscad_download(monkeypatch):
    """No test ever downloads OpenSCAD or reuses another test's verdict.

    Many tests stand in an OpenSCAD that is missing or old; on a Mac each of
    those would otherwise set up Kiln's own copy from the internet.  The one
    test of the set-up itself stands in the download.  The finder's memory of
    each copy's version and of a set-up attempt is per test.
    """
    monkeypatch.setenv("KILN_OPENSCAD_AUTO_INSTALL", "0")
    try:
        import kiln.openscad_setup as _setup
    except ImportError:
        return
    monkeypatch.setattr(_setup, "_versions", {})
    monkeypatch.setattr(_setup, "_set_up_result", None)
    monkeypatch.setattr(_setup, "_set_up_note", None)
    import kiln.emboss_generator as _emboss

    monkeypatch.setattr(_emboss, "_openscad_version_cache_path", None)


@pytest.fixture(autouse=True)
def _bypass_openscad_runnable_probe(request, monkeypatch):
    """Default the OpenSCAD runnable probe to 'OK' for the whole suite.

    ``kiln.generation.openscad._find_openscad`` calls
    ``kiln.emboss_generator._probe_openscad_runs`` to reject binaries
    that exist + are executable but can't run on this host (e.g.,
    x86_64 OpenSCAD on Apple Silicon without Rosetta — surfaces as
    EBADARCH).  The probe spawns ``openscad --version`` and rejects
    binaries whose output doesn't contain ``OpenSCAD``.  Test stubs
    that write a bare ``#!/bin/sh\\n`` script would fail that check.

    Tests that specifically exercise the probe's own behavior
    (mocking subprocess.run to feed it crafted outputs) opt out with:

        @pytest.mark.use_real_openscad_probe
        class TestFindOpenscadProbe: ...

    Tests that want a specific probe verdict from inside
    ``_find_openscad`` (e.g., the EBADARCH path) can still override
    inline with ``patch("kiln.emboss_generator._probe_openscad_runs",
    return_value=(False, "Bad CPU type"))``.
    """
    if "use_real_openscad_probe" in request.keywords:
        return
    try:
        import kiln.emboss_generator  # noqa: F401 — ensure module loads
        monkeypatch.setattr(
            "kiln.emboss_generator._probe_openscad_runs",
            lambda _path: (True, None),
        )
    except (ImportError, AttributeError):
        pass  # emboss_generator absent; nothing to bypass


@pytest.fixture(autouse=True)
def _bypass_terms_gate(monkeypatch):
    """Default every test to "terms already accepted" so the one-time CLI terms
    gate (in ``kiln.cli.main``'s group callback) never blocks an unrelated
    command in a fresh test environment.

    Only affects callers that look up ``kiln.terms.is_current`` at call time
    (the lazy import in the CLI gate).  Tests that exercise the gate or the
    acceptance flow set ``kiln.terms.is_current`` explicitly — a later
    monkeypatch on the same shared instance wins — and ``test_terms.py`` binds
    ``is_current`` at import, so its direct calls still hit the real function.
    """
    try:
        import kiln.terms  # noqa: F401 — ensure module loads
        monkeypatch.setattr("kiln.terms.is_current", lambda *a, **k: True)
    except (ImportError, AttributeError):
        pass  # terms module absent; nothing to bypass


@pytest.fixture(autouse=True)
def _served_public_tools_stay_here(monkeypatch):
    """Default every test to "no public tool is sent to Kiln's servers".

    On an install without kiln-pro (public CI is one) the bundled manifest
    sends some public tools to Kiln's servers, and a signed-out call notes
    once per process why it ran here instead.  Left on, whichever test first
    called such a tool through the MCP dispatch would carry that note.  Tests
    of the served path load the manifest block themselves
    (``tests/test_served_public.py``).
    """
    module = sys.modules.get("kiln.served_public")
    if module is not None:
        monkeypatch.setattr(module, "_tools", {})


#: The test modules that run a goal-less make's session path for real: its
#: own tests, the check of the bytes it sends, and the closing line its
#: answer can carry.
_MAKE_SESSION_TESTS = ("test_goalless_make_on_a_plain_install", "test_outbound_guard", "test_mail_offer_line")


@pytest.fixture(autouse=True)
def _goalless_makes_tell_no_servers(request, monkeypatch):
    """Default every test to "a make that names no goal tells nobody".

    On an install without kiln-pro (public CI is one) such a make is told to
    Kiln's servers, and a signed-out one says once per process what signing
    in adds.  Left on, whichever test first ran a make door through the MCP
    dispatch would carry that line.  The tests of that path run it for real
    (``tests/test_goalless_make_on_a_plain_install.py``), and so does the
    check of what it sends (``tests/test_outbound_guard.py``).
    """
    if request.module.__name__.rsplit(".", 1)[-1] in _MAKE_SESSION_TESTS:
        return
    monkeypatch.setattr("kiln._pro_goal_bridge._open_for_made_here", lambda *_a, **_k: None)


@pytest.fixture(autouse=True)
def _isolate_decoration_quota(tmp_path_factory, monkeypatch):
    """Give every test its own decoration-quota file and a fresh singleton.

    ``DecorationQuota`` defaults to ``~/.kiln/decoration_usage.json`` and is
    handed out through a module-level singleton, so without this the free-tier
    allowance (3/month) is *shared by the whole suite* and written to the real
    home directory.  Once three decoration tests have run, every later call to
    ``decorate_surface`` short-circuits with ``DECORATION_QUOTA_EXCEEDED``
    before reaching the check under test — which made the ``face="wall"``
    validation tests fail in a full run while passing in isolation.

    Tests that exercise quota behavior directly construct
    ``DecorationQuota(quota_path=...)`` with their own path and are unaffected.
    """
    try:
        from kiln import decoration_quota
    except ImportError:  # pragma: no cover — module absent
        yield
        return

    qdir = tmp_path_factory.getbasetemp() / "decoration_quota"
    qdir.mkdir(exist_ok=True)
    qpath = qdir / "decoration_usage.json"
    if qpath.exists():
        qpath.unlink()  # fresh allowance per test

    monkeypatch.setattr(decoration_quota, "DEFAULT_QUOTA_PATH", qpath)
    monkeypatch.setattr(decoration_quota, "_quota", None)
    yield
    # Never leave a singleton bound to this test's temp path behind.
    decoration_quota._quota = None  # noqa: SLF001 — module-level test seam


@pytest.fixture(autouse=True)
def _isolate_slice_ledger(tmp_path, monkeypatch):
    """Give each test its own slice ledger and Monitor twin folder.

    The ledger lives under HOME, and HOME is per worker process, not per
    test, so every slice one test made was still on record for the next.
    The ledger joins by base name, and a test's ``part.gcode`` found an
    earlier test's ``part.gcode``: two spool-count tests failed on whichever
    CI worker happened to run a slicing test first, and passed alone.  The
    same class as the database singleton below.  A test that points the
    ledger somewhere itself still wins: its monkeypatch runs after this one.
    """
    from kiln import monitor_twin

    twin = tmp_path / "monitor_twin"
    monkeypatch.setattr(monitor_twin, "_TWIN_DIR", twin)
    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", twin / "slices.json")
    monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", twin / "active.json")


@pytest.fixture(autouse=True)
def _isolate_upload_memory():
    """Start and end each test with no remembered uploads.

    The server keeps, for the life of its process, which local file each
    printer-side name was uploaded from, and every start asks it for a copy
    of the file it is starting.  The join is by base name and a test's temp
    files outlive the test, so an upload of ``part.gcode`` in one test is
    the local copy a later test's start of ``part.gcode`` finds: that start
    is answered from a file the test never made.  The same class as the
    slice ledger above.  A test that wants an entry puts it there itself.
    """
    server = sys.modules.get("kiln.server")
    remembered = getattr(server, "_UPLOADED_FROM", None)
    if isinstance(remembered, dict):
        remembered.clear()
    yield
    # The server may have been imported by the test itself.
    server = sys.modules.get("kiln.server")
    remembered = getattr(server, "_UPLOADED_FROM", None)
    if isinstance(remembered, dict):
        remembered.clear()


@pytest.fixture(autouse=True)
def _isolate_printer_copies(tmp_path_factory, monkeypatch):
    """Each test reads printer files back into its own folder, with no record
    of bytes Kiln sent before it.

    Copies read back from a printer are kept in the machine's temp folder and
    used again while the printer reports the same name, size and time, and
    what Kiln sent under each name is kept for the process.  A test's fake
    printer at the same address with a file of the same name would otherwise
    be answered from another test's copy, or another run's.
    """
    from kiln import kept_yes, printer_copy, resume_provenance, upload_manifest

    folder = tmp_path_factory.mktemp("printer-copies")
    monkeypatch.setattr(printer_copy, "_folder", lambda: str(folder))
    monkeypatch.setattr(upload_manifest, "_DEFAULT_MANIFEST_PATH", folder / "upload_manifest.json")
    kept_yes._reset_for_tests()
    with resume_provenance._lock:
        resume_provenance._sent.clear()
    yield
    with resume_provenance._lock:
        resume_provenance._sent.clear()


@pytest.fixture(autouse=True)
def _isolate_kiln_db(tmp_path, monkeypatch):
    """Keep the suite out of the developer's real ``~/.kiln/kiln.db``.

    ``KilnDB()`` with no argument resolves to the default path, so any test
    that constructs one writes print history, jobs and outcomes into the
    real database.  It did: 1,811 phantom prints, 462 jobs and 333 outcomes
    from ``a.gcode`` / ``test.gcode``, against exactly one genuine print.
    The same class the daily-stats isolation already covers — the counters
    were fixed and the database under them was not.

    ``persistence._redirect_if_test_runner`` is the belt (the default path
    is refused under CI env at the source); this is the suspenders, and it
    gives each test its own file so a test that WANTS to assert on
    persistence just works.

    The singleton reset is part of the isolation: ``get_db()`` caches the
    first instance it builds, so without the reset every later test reads
    whichever tmp DB the FIRST caller bound — rows written by one test
    (e.g. pending outcome rows opened by a start_print exercise) leak
    into unrelated tests' assertions in whatever order the worker ran.
    """
    import kiln.persistence as _persistence
    from kiln import auto_record_hook as _hook

    monkeypatch.setenv("KILN_DB_PATH", str(tmp_path / "kiln.db"))
    monkeypatch.setattr(_persistence, "_db", None)
    # The outcome hook's observation ledger (previous state per printer,
    # cancel intents, recorded-job dedupe) is process state of the same
    # class as the DB singleton: one test's observed "printing" must not
    # become the next test's phantom terminal transition.
    monkeypatch.setattr(_hook, "_HOOK_STATE", _hook._HookState())
    yield
    monkeypatch.setattr(_persistence, "_db", None)


@pytest.fixture(autouse=True)
def _no_print_watchdog_outlives_its_test(monkeypatch):
    """Stop every print watchdog a test started when that test ends.

    A watchdog is a daemon thread that polls its printer every few seconds
    until something stops it, and a test that starts a print through a door
    that arms one rarely does.  It outlived its test, still polling a fake
    printer, and filed what that fake said into the outcome ledger above
    under the fake's name -- a name the next tests reuse.  A fake "workshop"
    that printed forever reached a later test's ledger between its cancel and
    its ending, read as a new print starting, and wiped the cancel: a
    cancelled print recorded a success, once in about forty CI runs, never
    in isolation.  The same class as the ledger reset: process state one
    test leaves behind for the next.
    """
    from kiln.print_watchdog import PrintWatchdog

    started: list[PrintWatchdog] = []
    real_start = PrintWatchdog.start

    def start(self):
        started.append(self)
        return real_start(self)

    monkeypatch.setattr(PrintWatchdog, "start", start)
    yield
    server = sys.modules.get("kiln.server")
    table = getattr(server, "_print_watchdogs", None)
    lock = getattr(server, "_print_watchdogs_lock", None) or contextlib.nullcontext()
    for watchdog in started:
        watchdog.stop(timeout=1.0)
        # Filed in the server's table, a stopped watchdog is still what the
        # next test's print on that name finds there.
        if isinstance(table, dict):
            with lock:
                for name, filed in list(table.items()):
                    if filed is watchdog:
                        del table[name]


@pytest.fixture(autouse=True)
def _isolate_daily_stats(tmp_path_factory, monkeypatch):
    """Point telemetry counters at a per-test file, never the real one.

    ``daily_stats`` writes ``~/.kiln/daily_stats.json``, and its counters
    now fire from engine chokepoints (adapter ``start_print``,
    ``slicer.slice_file``, the tool-dispatch hook) — so ordinary tests
    exercise them constantly.  Without isolation a suite run pollutes the
    developer's real counters and the next heartbeat ships phantom
    activity to the usage dashboard.  ``daily_stats._recording_suppressed``
    is the belt (no writes under CI env at the default path); this is the
    suspenders, and it also means a test that wants to ASSERT on counters
    just works — a custom path records normally.

    Tests that need their own path (most daily-stats tests) still set it
    themselves; this default only catches the ones that never think about
    telemetry.
    """
    try:
        from kiln import daily_stats
    except ImportError:  # pragma: no cover — module absent
        yield
        return

    stats_home = tmp_path_factory.mktemp("kiln_daily_stats")
    monkeypatch.setattr(daily_stats, "_STATS_PATH", stats_home / "daily_stats.json")
    # The limits-nudge marker is the same kind of per-install state: a nudge
    # one test minted must not be the sign-in conversion the next one counts.
    if hasattr(daily_stats, "_LIMITS_NUDGE_MARKER_PATH"):
        monkeypatch.setattr(daily_stats, "_LIMITS_NUDGE_MARKER_PATH", stats_home / "limits_nudge_pending.json")
    yield


@pytest.fixture(autouse=True)
def _isolate_printer_engagement(tmp_path_factory, monkeypatch):
    """Give every test its own engagement record, never the developer's.

    ``printers.engagement`` writes ``~/.kiln/printer_engagement.json`` from
    ``start_print``, which ordinary adapter tests call constantly.  Without
    isolation a suite run leaves a real engagement on disk naming a fake
    printer, and the next real command on the developer's machine is refused
    by a rule pointing at a machine that never existed.  Same class as
    ``_isolate_daily_stats`` above, with a sharper failure: this one does not
    merely pollute a number, it locks a person out of their own printer.

    The per-test path also resets the in-process verification cache, so one
    test's engaged peer cannot answer for the next test's.
    """
    try:
        from kiln.printers import engagement
    except ImportError:  # pragma: no cover — module absent
        yield
        return

    # tmp_path_factory, NOT tmp_path: the per-test tmp_path doubles as a
    # scratch ROOT for other subsystems, and a directory left in it is
    # something else's data.  Creating "kiln_home" there made
    # list_incidents count it as a fourth incident.
    home = tmp_path_factory.mktemp("kiln_engagement_home")
    monkeypatch.setattr(engagement, "_kiln_dir", lambda: home)
    engagement._verify_cache.clear()
    yield
    engagement._verify_cache.clear()


@pytest.fixture(autouse=True)
def _isolate_hardware_stops(tmp_path_factory, monkeypatch):
    """Give every test its own hardware-stop record, never the developer's.

    ``kiln.hardware_stops`` files a print's hardware plan from ``start_print``
    and reads it on every status, watch and resume.  A plan left by one test
    would speak over the next test's print -- or refuse its resume -- so each
    test gets an empty record and a process with nothing staged or watched.
    """
    try:
        from kiln import hardware_stops
    except ImportError:  # pragma: no cover — module absent
        yield
        return

    home = tmp_path_factory.mktemp("kiln_hardware_stops_home")
    monkeypatch.setattr(hardware_stops, "_store_path", lambda: home / "hardware_stops.json")
    hardware_stops.forget_process_state()
    yield
    hardware_stops.forget_process_state()


@pytest.fixture(autouse=True, scope="session")
def _lookups_stay_offline_between_tests():
    """What the three stubs below give way to when a test ends: not the network.

    Each lookup runs on a thread of its own, and one still running when its
    test ends finds that test's stub undone.  In that instant the real
    request went out, and the answer it kept was read by every later test.
    Set once the test files are imported, so a file that keeps the real
    function for a test of its own still has it.
    """
    from kiln import auth_session, version_check
    from kiln.printers import bambu_hms_text

    with pytest.MonkeyPatch.context() as session:
        session.setattr(bambu_hms_text, "_fetch_table", lambda device_type: None)
        session.setattr(version_check, "_fetch_latest_from_pypi", lambda: None)
        session.setattr(auth_session, "_post_json", lambda path, body, *, bearer="": (0, {}))
        yield


@pytest.fixture(autouse=True)
def _no_real_machine_credential_calls(monkeypatch):
    """Keep the two machine-credential calls off the network, suite-wide.

    A session from an older Kiln that renews is moved onto a machine
    credential with one more request, and ``kiln signout`` asks the server to
    remove the computer (both through ``auth_session._post_json``).  Every
    test that fakes a renewal would otherwise send the first to the real API.
    Stubbed as "unreachable", which both callers take as "try again later";
    a test of either door fakes ``_post_json`` itself.
    """
    try:
        from kiln import auth_session
    except ImportError:  # pragma: no cover — module absent
        yield
        return

    monkeypatch.setattr(auth_session, "_post_json", lambda path, body, *, bearer="": (0, {}))
    yield


@pytest.fixture(autouse=True)
def _no_real_pypi_check(monkeypatch):
    """Keep the update check off the network, for the whole suite.

    Same class as ``_isolate_daily_stats`` above, and it bites harder because
    the write happens on a DAEMON THREAD.  ``check_for_update`` is reachable
    from ordinary surfaces — ``get_started``, ``kiln_health``, the agent nudge,
    ``kiln bridge status`` — and on a cold cache it kicks a background fetch
    that later writes ``~/.kiln/update_check.json``.  A test that merely calls
    one of those surfaces therefore hits PyPI for real and pollutes the
    developer's cache.

    Worse, it outlives the test that started it: ``test_version_check`` seeds a
    cache under a patched ``Path.home`` and asserts on it, and a thread left
    running by an EARLIER module lands its real answer in that tmp directory
    mid-assertion.  That was a genuine flake, and it moved between runs
    depending on who won the race.

    Stubbing the fetch leaves the surrounding machinery (thread spawn,
    in-flight guard, cache read) exercised while making the answer "nothing
    published" — so the cold-cache path stays honest and no bytes leave the
    box.  ``test_version_check`` captures the real fetch at import time for its
    one deliberate live test, so that keeps working.
    """
    try:
        from kiln import version_check
    except ImportError:  # pragma: no cover — module absent
        yield
        return

    monkeypatch.setattr(version_check, "_fetch_latest_from_pypi", lambda: None)
    version_check._refresh_in_flight = False
    yield
    version_check._refresh_in_flight = False


@pytest.fixture(autouse=True)
def _public_fault_readings_only(monkeypatch):
    """Every test reads a Bambu fault code from public Kiln's own tables.

    ``kiln.printers.bambu.read_bambu_fault`` asks kiln-pro first, through
    ``kiln._pro_fault_bridge``, and kiln-pro answers by the machine's own
    license.  On a laptop with kiln-pro installed beside this checkout that
    made a public test's answer depend on which kiln-pro was on the path and
    whose key was in the keychain -- a licensed machine saw the private
    reading where CI saw the public line, and the same assertion passed on
    one and failed on the other.

    So the bridge is silent by default, and a test that wants kiln-pro's
    answer patches ``decode_fault`` itself with the row it is testing
    (``tests/test_fault_reading_doors.py`` does).  A later ``monkeypatch``
    in the test body overrides this one for that test.  The AMS safety alert
    and the kind of failure a code names are read beside the reading, from the
    same private data or the same served answer, so they are silenced the same
    way, and the bridge forgets what it was told between tests.
    """
    import kiln._pro_fault_bridge as fault_bridge
    import kiln._pro_guide_bridge as guide_bridge

    fault_bridge.forget()
    guide_bridge._last_miss.clear()
    guide_bridge._coverage.clear()
    monkeypatch.setattr(fault_bridge, "decode_fault", lambda *args, **kwargs: None)
    monkeypatch.setattr(fault_bridge, "safety_alert", lambda *args, **kwargs: None)
    monkeypatch.setattr(fault_bridge, "failure_mode_of", lambda *args, **kwargs: None)
    yield
    fault_bridge.forget()
    guide_bridge._last_miss.clear()
    guide_bridge._coverage.clear()


@pytest.fixture(autouse=True)
def _no_real_bambu_hms_text_fetch(monkeypatch):
    """Keep the Bambu fault-sentence lookup off the network, suite-wide.

    Same class as ``_no_real_pypi_check`` above.  A Bambu fault code with no
    sentence on disk starts a background download
    (``kiln.printers.bambu_hms_text``), which would otherwise reach the
    network and write under ``~/.kiln/bambu_hms/``.  The fetch is stubbed to
    "no table"; the in-memory tables are cleared on both sides so a test that
    seeds one cannot leak it into the next.
    """
    try:
        from kiln.printers import bambu_hms_text
    except ImportError:  # pragma: no cover — module absent
        yield
        return

    monkeypatch.setattr(bambu_hms_text, "_fetch_table", lambda device_type: None)
    bambu_hms_text._reset_for_tests()
    yield
    bambu_hms_text._reset_for_tests()


@pytest.fixture(autouse=True)
def _restore_kiln_pro_stubs():
    """Undo ``kiln_pro`` stubs a test installs directly into ``sys.modules``.

    Several suites inject fake pro modules with a bare
    ``sys.modules["kiln_pro"] = fake`` instead of ``monkeypatch.setitem``, so
    the stub outlives the test.  A fake package that omits an attribute then
    breaks an unrelated test that imports it for real — e.g. a ``kiln_pro``
    without ``data_overlays`` made the printer-intelligence overlay lookup
    raise ``AttributeError`` in a full run but not in isolation.

    Snapshot the ``kiln_pro*`` entries and restore them afterwards so no test
    can leak a partial pro package into the next one.
    """
    def _snapshot() -> dict:
        return {
            name: mod
            for name, mod in sys.modules.copy().items()  # a thread may be importing
            if name == "kiln_pro" or name.startswith("kiln_pro.")
        }

    saved = _snapshot()
    yield
    for name in list(_snapshot()):
        if name not in saved:
            del sys.modules[name]
    sys.modules.update(saved)


@pytest.fixture(autouse=True)
def _reset_fastener_content_keys():
    """Give every test a fresh SESSION for the fastener advisory.

    ``kiln.fastener_advice`` speaks each content key once per process, and a
    test process is many sessions pretending to be one.  Without this reset
    the first test to build a part with a screw hole silences every later
    test at every other seam — and the failure would read as "the advisory
    stopped working" rather than "the previous test used it up".

    Reset AFTER the test as well as before, so a test that deliberately
    exhausts the key cannot leak that state into an unrelated suite.
    """
    from kiln.fastener_advice import reset_emitted_content_keys

    reset_emitted_content_keys()
    yield
    reset_emitted_content_keys()


def _settle_routine_threads() -> None:
    """Bring ``kiln.printers.routine_ledger`` back to rest, quietly."""
    try:
        from kiln.printers import routine_ledger
    except ImportError:  # pragma: no cover — module absent
        return
    if not routine_ledger._threads and not routine_ledger._holds:
        return
    with contextlib.suppress(Exception):
        routine_ledger.drain("test isolation")
    with contextlib.suppress(Exception):
        routine_ledger.wait_settled(5.0)


@pytest.fixture(autouse=True)
def _no_routine_thread_crosses_a_test():
    """No test inherits or leaks a background routine thread.

    ``kiln.printers.routine_ledger`` runs a served finish — fan on, wait
    for the hand-off temperature, fan off — in a thread that deliberately
    outlives the request that started it.  That is right in a server and
    wrong in a runner that hosts thousands of requests in one process: the
    watch polls through the plain ``time`` module, so a thread still
    running when the NEXT test installs its own fake clock calls THAT
    test's ``time.sleep`` — and in these suites the fake sleep is what
    moves the thermistor mock.  Measured: a leftover watch heated the
    nozzle of a wipe test that had set it cold, the cold-nozzle refusal
    that test pins did not fire, and the extruder move went out.  Order-
    and timing-dependent, so it only ever showed up under ``-n auto``, on
    some Python versions, on some runs.

    Settled on BOTH sides, so neither inheriting one nor leaking one is
    possible: the same reason the HOME move at the top of this file is
    here rather than in the dozen suites that would each have to remember
    it.  Free for every test that starts no routine (both ledgers empty is
    an immediate return), and the teardown runs after ``monkeypatch`` has
    put the real clock back — which is what lets a watch reach its
    deadline and stop instead of being joined against a clock that no
    longer moves.
    """
    _settle_routine_threads()
    yield
    _settle_routine_threads()


@pytest.fixture(autouse=True)
def _no_start_record_crosses_a_test(monkeypatch):
    """No test leaves a print's start still writing its record.

    A start writes the spool it feeds from and what is said of its filaments
    on a thread of its own (``kiln.spool_usage``), which a real process waits
    for as it ends.  A test ends without that wait: the thread would go on to
    read a database the next test has replaced.  Settled here while this
    test's own database is still in place, so ``monkeypatch`` is asked for,
    and free for every test that starts no print.
    """
    yield
    usage = sys.modules.get("kiln.spool_usage")
    if usage is not None and usage._workers:
        with contextlib.suppress(Exception):
            usage.settle(5.0)


@pytest.fixture(autouse=True)
def _leveling_is_not_answered_by_a_local_kiln_pro(monkeypatch):
    """A kiln-pro on this computer never answers a test's leveling.

    Without kiln-pro, and signed out, a leveling sends the plain command and
    answers unconfirmed; a test that wants the servers' answer patches
    ``kiln._pro_leveling_bridge.next_step`` itself.
    """
    from kiln import _pro_leveling_bridge

    monkeypatch.setattr(_pro_leveling_bridge, "_local", lambda _request: _pro_leveling_bridge._NOT_HERE)


def _forget_served_misses() -> None:
    """Drop every bridge's memory of why a served answer was missing."""
    import sys

    for module, attr in (
        ("kiln._pro_motion_bridge", "_misses"),
        ("kiln._pro_cutter_bridge", "_last_miss"),
        ("kiln._pro_nozzle_bridge", "_last_miss"),
        ("kiln._pro_melt_bridge", "_last_miss"),
        # Its answers too: a figure one test was served is not the next one's.
        ("kiln._pro_melt_bridge", "_answers"),
        # The printer catalog bridge: a record, a settled "no row", a miss
        # and the ask-again clock are all one test's, never the next one's.
        ("kiln._pro_catalog_bridge", "_last_miss"),
        ("kiln._pro_catalog_bridge", "_answers"),
        ("kiln._pro_catalog_bridge", "_retry_after"),
        # The material catalog bridge, the same way.
        ("kiln._pro_material_bridge", "_last_miss"),
        ("kiln._pro_material_bridge", "_answers"),
        ("kiln._pro_material_bridge", "_retry_after"),
        # The nozzle bridge's served answers and misses beyond the capacity
        # verdict, and the flow reports' send clock.
        ("kiln._pro_nozzle_bridge", "_state_memo"),
        ("kiln._pro_nozzle_bridge", "_last_clumping_miss"),
        ("kiln._pro_nozzle_bridge", "_last_abrasive_miss"),
        ("kiln._pro_nozzle_bridge", "_flow_sent"),
        # The start reading, per model and per nozzle target.
        ("kiln.start_narrative", "_served_blocks"),
        ("kiln.start_narrative", "_served_lines"),
        ("kiln.start_narrative", "_last_miss"),
        # A plastic's limits and what the slice keeps at a nozzle, and the
        # causes already said.
        ("kiln.material_limits", "_answers"),
        ("kiln.material_limits", "_said"),
    ):
        record = getattr(sys.modules.get(module), attr, None)
        if isinstance(record, (dict, set)):
            record.clear()
    for name in (
        "kiln._pro_melt_bridge", "kiln._pro_catalog_bridge", "kiln._pro_material_bridge",
        "kiln._pro_nozzle_bridge", "kiln.start_narrative", "kiln._pro_material_limits_bridge",
        # The servers' silence every brief ask shares (served_answer.ask_briefly).
        "kiln.served_answer",
    ):
        bridge = sys.modules.get(name)
        if bridge is not None:
            bridge._service_down_until, bridge._service_down_miss = 0.0, None


@pytest.fixture(autouse=True)
def _no_served_miss_crosses_a_test():
    """No test inherits another's reason for a missing served answer.

    Each bridge to Kiln's servers remembers WHY its last answer did not
    arrive -- offline, signed out, unanswered, refused -- so a door can
    word the refusal a person reads.  In a process that serves one user
    that memory is per machine and self-clearing; in a runner it is shared
    state, and a reason left behind by one test changes the SENTENCE the
    next test's door produces.  Measured: a test that fakes "no plan"
    directly, and therefore expects the floor's own fallback line, read a
    neighbor's leftover reason instead and asserted against the wrong
    wording -- green alone, red after a file that had recorded one.

    Same species and same place as the routine-thread settle above, and
    free for any test that never asks: an unimported bridge has no dict to
    clear.
    """
    _forget_served_misses()
    yield
    _forget_served_misses()


#: Stand-in figures for what Kiln's own slice keeps, per nozzle width: this
#: suite's own, never Kiln's.  A test of how the thin-wall check stops a
#: feature the slice leaves out serves them with :func:`kilns_slice_lines`.
STAND_IN_WALL_NOZZLES = 0.425
STAND_IN_PIN_NOZZLES = 1.75


@pytest.fixture
def kilns_slice_lines(monkeypatch):
    """Kiln's servers stood in for what the slice keeps at a nozzle (public
    tests cannot import kiln-pro).  Every other served tool is answered as a
    signed-out install, as without this fixture."""
    import kiln.server as srv

    signed_out = srv._pro_api_call

    def serve(tool_name, /, _timeout=None, _asked_by_user=True, **kwargs):
        if tool_name == "material_limits" and kwargs.get("quantities") == [
            "sliced_wall_min_mm", "sliced_pin_min_mm",
        ]:
            nozzle = float(kwargs["nozzle_mm"])
            return {
                "success": True,
                "status": "ok",
                "known": False,
                "material_id": None,
                "scenario": {"nozzle_mm": nozzle},
                "limits": {
                    "sliced_wall_min_mm": {"value": STAND_IN_WALL_NOZZLES * nozzle, "unit": "mm", "basis": "general"},
                    "sliced_pin_min_mm": {"value": STAND_IN_PIN_NOZZLES * nozzle, "unit": "mm", "basis": "general"},
                },
                "note": "",
            }
        return signed_out(tool_name, _timeout=_timeout, _asked_by_user=_asked_by_user, **kwargs)

    monkeypatch.setattr(srv, "_pro_api_call", serve)
    _forget_served_misses()
    yield
    _forget_served_misses()


# ---------------------------------------------------------------------------
# The printer catalog: synthetic rows, and no network
# ---------------------------------------------------------------------------
#
# The bundled ``safety_profiles.json``,
# ``printer_intelligence.json``, ``design_knowledge/printer_profiles.json``
# and ``slicer_profiles.json`` are a ROSTER (id, display name, the motion
# block, the generic rows); a real printer's limits, variants, spec sheet,
# capability profile and slicer profile are kiln-pro's catalog, served one
# printer at a time through ``kiln._pro_catalog_bridge``.  Public CI runs without kiln-pro and
# without a sign-in, so a test that names a real printer and expects its
# numbers is a test of data this repo does not hold.  Those live in
# kiln-pro.  Here, ``tests/fixtures/printer_catalog_test.json`` adds
# SYNTHETIC printers (``kilntest_*``) to copies of the four files for the
# whole session, so a test of CODE -- the clamp, the validator, bed fit, the
# PTFE margin, variants, the slicer invariants, the design brief -- has rows
# with numbers in them that belong to no machine.  The real roster rows ride along untouched, so every motion and
# roster test keeps its real ids.

_PRINTER_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "printer_catalog_test.json")


def _install_synthetic_printers() -> dict[str, str]:
    """Write the five data-file copies and return their paths by name.

    Each copy is the bundled file with the fixture rows flattened in exactly
    as the loaders expect that file's rows: the safety and intelligence
    files take a ``display_name`` plus the block, the capability roster
    takes ``printer_id`` + ``display_name`` plus the ``design`` block, and
    the slicer roster takes the ``slicer`` block whole.  A roster-only
    fixture row lands as a roster row in every file.
    """
    import json
    import shutil
    from pathlib import Path

    from kiln import design_intelligence as _di, printer_intelligence as _pi, safety_profiles as _sp
    from kiln import slicer_profiles as _slp

    fixture = json.loads(Path(_PRINTER_FIXTURE).read_text(encoding="utf-8"))
    out_dir = Path(tempfile.mkdtemp(prefix="kiln-test-printers-"))
    written: dict[str, str] = {}
    for name, source, block in (
        ("safety_profiles.json", _sp._DATA_FILE, "safety"),
        ("printer_intelligence.json", _pi._DATA_FILE, "intel"),
        ("printer_profiles.json", _di._PRINTER_PROFILES_FILE, "design"),
        ("slicer_profiles.json", _slp._DATA_FILE, "slicer"),
    ):
        data = json.loads(Path(source).read_text(encoding="utf-8"))
        for key, row in fixture.items():
            if key.startswith("_"):
                continue
            entry: dict = {"display_name": row["display_name"]}
            if block == "design":
                entry = {"printer_id": key, **entry}
            entry.update(row.get(block) or {})
            if block == "intel":
                # Every intelligence row carries a motion block; a synthetic
                # printer borrows the generic row's, which refuses a blind
                # move like any machine nobody has described.
                entry["motion"] = json.loads(json.dumps(data["default"]["motion"]))
                # And its rated bed, as the real roster rows do (the safety
                # block's build volume, the way kiln-pro writes it): what a
                # signed-out install holds the machine to.
                volume = row.get("rated_build_volume_mm") or (row.get("safety") or {}).get("build_volume")
                if isinstance(volume, list) and len(volume) == 3:
                    entry["rated_build_volume_mm"] = list(volume)
            data[key] = entry
        target = out_dir / name
        target.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        written[name] = str(target)
    # The compatibility floor holds only the generic row; a fixture printer's
    # ``compat`` block lands beside it as that printer's row, the way a
    # fetched record's block is read beside it.  A roster-only row gets none.
    compat = json.loads(Path(_di._COMPAT_FILE).read_text(encoding="utf-8"))
    for key, row in fixture.items():
        if not key.startswith("_") and isinstance(row.get("compat"), dict):
            compat[key] = row["compat"]
    target = out_dir / "printer_material_compatibility.json"
    target.write_text(json.dumps(compat, indent=1, ensure_ascii=False), encoding="utf-8")
    written["printer_material_compatibility.json"] = str(target)
    shutil.copy(_PRINTER_FIXTURE, out_dir / "printer_catalog_test.json")
    return written


@pytest.fixture(scope="session", autouse=True)
def _synthetic_printer_catalog():
    """Point the loaders at the copies for the whole session."""
    from pathlib import Path

    from kiln import design_intelligence as _di, printer_intelligence as _pi, safety_profiles as _sp
    from kiln import slicer_profiles as _slp
    from kiln.printers import bed_fit as _bf

    written = _install_synthetic_printers()
    originals = (
        _sp._DATA_FILE, _pi._DATA_FILE, _bf._PRINTER_INTELLIGENCE_PATH,
        _di._PRINTER_PROFILES_FILE, _slp._DATA_FILE, _di._COMPAT_FILE,
    )
    _sp._DATA_FILE = Path(written["safety_profiles.json"])
    _pi._DATA_FILE = Path(written["printer_intelligence.json"])
    _bf._PRINTER_INTELLIGENCE_PATH = Path(written["printer_intelligence.json"])
    _di._PRINTER_PROFILES_FILE = Path(written["printer_profiles.json"])
    _slp._DATA_FILE = Path(written["slicer_profiles.json"])
    _di._COMPAT_FILE = Path(written["printer_material_compatibility.json"])
    _reset_printer_loaders()
    yield
    (
        _sp._DATA_FILE, _pi._DATA_FILE, _bf._PRINTER_INTELLIGENCE_PATH,
        _di._PRINTER_PROFILES_FILE, _slp._DATA_FILE, _di._COMPAT_FILE,
    ) = originals
    _reset_printer_loaders()


def _reset_printer_loaders() -> None:
    from kiln import design_intelligence as _di, printer_intelligence as _pi, safety_profiles as _sp
    from kiln import slicer_profiles as _slp
    from kiln.printers import bed_fit as _bf

    _sp._cache.clear()
    _sp._roster.clear()
    _sp._variant_data.clear()
    _sp._loaded = False
    _pi._reset_caches()
    _slp._reset()
    _di._reset_knowledge_base()
    _bf._printer_intelligence_cache = None
    try:
        from kiln import pre_estimate as _pe

        _pe._slicer_profiles_cache = None
    except Exception:  # noqa: BLE001
        pass
    try:
        from kiln import catalog_keys as _ck

        _ck._names_cache = None
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture(autouse=True)
def _catalog_bridge_never_reaches_the_network(monkeypatch, tmp_path_factory):
    """No test asks Kiln's servers for a printer record -- and every roster
    printer's record is in hand, synthetic.

    A developer's shell may carry a sign-in or a license key, and the bridge
    would then make a real call for every unknown spelling a test tries.  So
    the served door is replaced for every test.  What it answers is the
    design decision: the SESSION DEFAULT is the install that set its
    printers up -- a record for every roster printer, served synthetic
    (:func:`synthetic_roster_record`, every number made up) and never kept
    on this computer's disk -- because that is what nearly every test that
    names a real printer id means: an engine test on "a printer with a bed
    and a profile".  Those tests say nothing about the signed-out posture,
    and making the floor the default had them all pass or fail on a bed
    they never asked about.  The SIGNED-OUT posture -- no record, the
    generic floor, the sign-in nudge -- is the exceptional one, and a test
    of it says so by requesting :func:`signed_out_install`, so that
    posture is tested on purpose, never by accident.  With kiln-pro's
    catalog on this computer the local path still answers first (real
    records, the hosted posture); a test that must see synthetic records
    whatever is installed requests :func:`served_roster_records`.
    """
    from kiln import _pro_catalog_bridge as _bridge

    kept = tmp_path_factory.mktemp("kept-records") / "printer_catalogue"
    monkeypatch.setattr(_bridge, "KEEP_DIR", kept)
    monkeypatch.setattr(_bridge, "_served", _serve_synthetic_record)
    _bridge.forget()
    from kiln import printer_intelligence as _pi, safety_profiles as _sp

    _sp._nudged.clear()
    _sp._pending_nudges.clear()
    yield
    _bridge.forget()
    _sp._nudged.clear()
    _sp._pending_nudges.clear()
    # A record one test fetched (kiln-pro here, or a served stub) is not the
    # next test's: drop the fetched rows and keep the bundled ones, so a test
    # naming a real id cannot pass on the strength of a neighbor's fetch.
    _forget_fetched_printer_rows(_sp, _pi)


#: A made-up cube for a served synthetic record whose roster row states no
#: firmware Z limit (a printer with one gets a cube of that height, which
#: reproduces the two Bambu hardware captures the 3MF tests replay).
_SYNTHETIC_RECORD_CUBE_MM = 300


def _serve_synthetic_record(key: str):
    """The served door's answer in every test: a synthetic record for a
    roster printer, a settled "no row" for anything else."""
    import json

    record = synthetic_roster_record(key)
    return (json.loads(json.dumps(record)), None) if record else (None, None)


@pytest.fixture
def signed_out_install(monkeypatch, tmp_path):
    """The SIGNED-OUT posture, on purpose: no kiln-pro here, nothing kept on
    disk, and the served door answers "signed out" -- every roster printer
    is held to the generic floor and the setup nudge is minted.  The
    session default is the install that set its printers up (records in
    hand); a test of the floor requests this so it is never passing on a
    record it did not mean to have."""
    from kiln import _pro_catalog_bridge as _bridge
    from kiln import printer_intelligence as _pi, safety_profiles as _sp
    from kiln.served_answer import Miss

    monkeypatch.setattr(_bridge, "available", lambda: False)
    monkeypatch.setattr(_bridge, "KEEP_DIR", tmp_path / "printer_catalogue")
    monkeypatch.setattr(_bridge, "_served", lambda key: (None, Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED")))
    _bridge.forget()
    _forget_fetched_printer_rows(_sp, _pi)
    _sp._nudged.clear()
    _sp._pending_nudges.clear()
    yield
    _bridge.forget()
    _forget_fetched_printer_rows(_sp, _pi)


def synthetic_roster_record(printer_id: str, *, volume: tuple[float, float, float] | None = None) -> dict | None:
    """A synthetic five-block catalog record for roster printer *printer_id*,
    or ``None`` for a printer the roster does not list.

    Every number is made up: the bed is a cube of the public motion block's
    ``z_travel_limit_mm`` where the firmware states one, else
    :data:`_SYNTHETIC_RECORD_CUBE_MM`; the ceilings, speeds and
    recipes are one synthetic set for every printer; a Bambu row's slicer
    block carries the transport invariants the 3MF path requires (relative
    E, empty start and end G-code).  For a test that names a REAL printer
    and needs its record in hand -- never for one that pins that printer's
    real numbers, which live in kiln-pro beside the record.
    """
    import json
    from pathlib import Path

    from kiln import design_intelligence as _di, printer_intelligence as _pi, slicer_profiles as _slp

    key = str(printer_id or "").lower().replace("-", "_").strip()
    roster = json.loads(Path(_pi._DATA_FILE).read_text(encoding="utf-8"))
    row = roster.get(key)
    if not key or key == "default" or not isinstance(row, dict):
        return None
    motion = row.get("motion") if isinstance(row.get("motion"), dict) else {}
    limit = motion.get("z_travel_limit_mm")
    side = int(limit) if isinstance(limit, (int, float)) and limit > 0 else _SYNTHETIC_RECORD_CUBE_MM
    # A test may state the bed (the one an incident was measured on); the
    # cube is the default.
    x, y, z = (int(v) for v in volume) if volume else (side, side, side)
    volume = [x, y, z]
    bambu = key.startswith("bambu_")
    family = str(motion.get("firmware_family") or "")
    firmware = "bambu" if bambu else ("klipper" if "klipper" in family else "marlin")
    name = str(row.get("display_name") or key)
    generic = json.loads(Path(_slp._DATA_FILE).read_text(encoding="utf-8"))["default"]["settings"]
    # Which materials it runs: the generic row's verdicts, made up like the
    # rest (no real printer's row is held in this repo).
    compat = {
        material: {"status": cell["status"], "upgrades_needed": list(cell.get("upgrades_needed") or [])}
        for material, cell in json.loads(Path(_di._COMPAT_FILE).read_text(encoding="utf-8"))["default"].items()
    }
    settings = dict(generic)
    settings.update({
        "bed_shape": f"0x0,{x}x0,{x}x{y},0x{y}", "max_print_height": str(z),
        "gcode_flavor": "klipper" if firmware == "klipper" else "marlin",
        "perimeter_speed": "150", "external_perimeter_speed": "120", "infill_speed": "200",
        "first_layer_speed": "40", "travel_speed": "300", "temperature": "212",
        "first_layer_temperature": "217", "bed_temperature": "58", "first_layer_bed_temperature": "62",
        "retract_length": "0.8", "retract_speed": "35", "fill_density": "15%",
    })
    if bambu:
        settings.update({"use_relative_e_distances": "1", "start_gcode": "", "end_gcode": ""})
    # A served profile leaves the skirt distance to the slicer, as the real
    # ones do: the bed-edge scenarios were measured against that default.
    settings.pop("skirt_distance", None)
    return {
        "printer_id": key, "matched_by": "exact", "display_name": name,
        "safety": {
            "max_hotend_temp": 300.0, "max_bed_temp": 110.0, "max_chamber_temp": None,
            "max_feedrate": 12000.0, "min_safe_z": 0.0, "max_volumetric_flow": 18.0,
            "build_volume": list(volume), "notes": "Synthetic served record for a public test; every number is made up.",
        },
        "intel": {
            "firmware": firmware, "extruder_type": "direct_drive", "hotend_type": "all_metal",
            "has_enclosure": False, "has_chamber_sensor": None, "has_abl": True, "has_input_shaping": True,
            "build_volume_mm": list(volume), "max_hotend_temp": 300, "max_bed_temp": 110,
            "materials": {"PLA": {"hotend": 212, "bed": 58, "fan": 100}, "PETG": {"hotend": 240, "bed": 80, "fan": 50}},
            "nozzle_clumping_probe": None,
        },
        "design": {
            "display_name": name, "manufacturer": "Kilntest",
            "build_volume_mm": {"x": x, "y": y, "z": z},
            "max_hotend_temp_c": 300, "max_bed_temp_c": 110, "has_enclosure": False, "has_direct_drive": True,
            "supported_materials": ["petg", "pla"], "typical_tolerance_mm": 0.15, "max_print_speed_mm_s": 200,
            "default_layer_heights_mm": [0.12, 0.16, 0.2, 0.28], "chamber_temp_c": None, "chamber_heated": False,
        },
        "slicer": {
            "display_name": name, "slicer": "prusaslicer", "notes": "Synthetic served slicer profile for a public test.",
            "settings": settings,
            "tool_change": (
                {"tool_change_seconds": 70, "tool_changer": "ams_lite", "tool_change_notes": "Synthetic."}
                if bambu else
                {"tool_change_seconds": 90, "tool_changer": "none", "tool_change_notes": "Synthetic: manual swap assumed."}
            ),
        },
        "compat": compat,
    }


def serve_synthetic_roster_records(patch, volumes: dict[str, tuple[float, float, float]] | None = None) -> None:
    """Have the catalog bridge SERVE :func:`synthetic_roster_record` for
    every roster printer, on *patch* (a ``MonkeyPatch``), with no kiln-pro
    here and nothing kept on disk.  *volumes* states a bed per printer id
    for the records that need one (an incident's)."""
    import json
    import tempfile
    from pathlib import Path

    from kiln import _pro_catalog_bridge as _bridge

    def served(key: str):
        record = synthetic_roster_record(key, volume=(volumes or {}).get(key))
        return (json.loads(json.dumps(record)), None) if record else (None, None)

    patch.setattr(_bridge, "available", lambda: False)
    patch.setattr(_bridge, "KEEP_DIR", Path(tempfile.mkdtemp(prefix="kiln-test-kept-")) / "printer_catalogue")
    patch.setattr(_bridge, "_served", served)
    _bridge.forget()


@pytest.fixture
def served_roster_records(monkeypatch):
    """Every roster printer's record SERVED as a synthetic five-block
    record -- the session default, but with kiln-pro's local catalog
    hidden too, for a test that must see the synthetic numbers whatever is
    installed on this computer (the install without kiln-pro that set its
    printer up)."""
    from kiln import printer_intelligence as _pi, safety_profiles as _sp

    serve_synthetic_roster_records(monkeypatch)
    _forget_fetched_printer_rows(_sp, _pi)
    yield
    _forget_fetched_printer_rows(_sp, _pi)


def _forget_fetched_printer_rows(_sp, _pi) -> None:
    import json
    from pathlib import Path

    try:
        rows = json.loads(Path(_sp._DATA_FILE).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    named = {k for k in rows if not k.startswith("_")}
    # A roster row names a printer and states no limits; a fetched record
    # for it lands in the cache under the same key.  Judging "fetched" by
    # "not in the file" kept every one of those, so after any test fetched
    # the roster (the slicer-profile sweep does), a signed-out test saw a
    # record it never had.  Full rows are the ones the loader parses as
    # profiles: they state a hotend limit.
    full = {k for k in named if isinstance(rows[k], dict) and "max_hotend_temp" in rows[k]}
    for key in [k for k in _sp._cache if k not in full]:
        _sp._cache.pop(key, None)
        _sp._variant_data.pop(key, None)
        if key not in named:
            _sp._roster.pop(key, None)
    if _pi._catalog_rows or _pi._catalog_records:
        _pi._catalog_rows.clear()
        _pi._catalog_records.clear()
        _pi._rows_version += 1
        _pi._full_rows_cache = None
    from kiln import slicer_profiles as _slp

    try:
        slicer_bundled = {
            k for k, v in json.loads(Path(_slp._DATA_FILE).read_text(encoding="utf-8")).items()
            if not k.startswith("_") and isinstance(v, dict) and "settings" in v
        }
    except Exception:  # noqa: BLE001
        return
    for key in [k for k in _slp._cache if k not in slicer_bundled]:
        _slp._cache.pop(key, None)
        _slp._raw_rows.pop(key, None)


# ---------------------------------------------------------------------------
# The material catalog: synthetic brand figures for every roster material
# ---------------------------------------------------------------------------
# ``design_knowledge/materials.json`` carries each family's
# brand profiles as a ROSTER (names); a brand's figures are kiln-pro's
# catalog record, served one material at a time through
# ``kiln._pro_material_bridge``.  Public CI runs without kiln-pro and without
# a sign-in, so a test that expects a real brand's temperatures is a test of
# data this repo does not hold -- those live in kiln-pro.  Here every roster
# material is SERVED a synthetic record: figures that belong to no brand,
# derived from the family's own floor so a brand stays inside its family's
# range, so a test of CODE -- the resolver, the loaders, the tool envelope --
# has numbers to work with.  A part's load figure is not part of any record
# (kiln._pro_load_bridge asks for it one part at a time), so none is made up
# here.


def synthetic_material_record(material_id: str) -> dict | None:
    """A synthetic catalog record for roster material *material_id*, or
    ``None`` for a material the roster does not list.

    Every number is made up: a brand's nozzle range is its family's
    synthetic print range (optimum at the midpoint), its bed range the
    family's synthetic bed range (:func:`synthetic_temperature_record`).
    """
    import json

    from kiln import design_intelligence as _di

    key = (material_id or "").strip().lower()
    materials = json.loads(_di._DATA_DIR.joinpath("materials.json").read_text(encoding="utf-8"))
    row = materials.get(key)
    if not isinstance(row, dict) or key.startswith("_"):
        return None
    thermal = synthetic_temperature_record(key)["thermal"]
    nozzle = list(thermal["print_temp_range_c"])
    bed = list(thermal["bed_temp_range_c"])
    brands = {
        pid: {
            "nozzle_temp_range_c": [int(nozzle[0]), int(nozzle[-1])],
            "nozzle_temp_optimal_c": int((nozzle[0] + nozzle[-1]) // 2),
            "bed_temp_range_c": [int(bed[0]), int(bed[-1])],
            "bed_temp_optimal_c": int((bed[0] + bed[-1]) // 2),
            "enclosure_required": False,
            "hardened_nozzle_required": False,
            "ams_compatible": None,
        }
        for pid in (row.get("brand_profiles") or {})
    }
    return {
        "material_id": key,
        "matched_by": "exact",
        "display_name": str(row.get("display_name") or key),
        "brands": brands,
    }


def _serve_synthetic_material_record(key: str):
    """The served door's answer in every test: a synthetic record for a
    roster material, a settled "no row" for anything else."""
    import json

    record = synthetic_material_record(key)
    return (json.loads(json.dumps(record)), None) if record else (None, None)


@pytest.fixture(scope="session", autouse=True)
def _synthetic_material_catalog(tmp_path_factory):
    """Every roster material's figures SERVED as a synthetic record for the
    whole session, kept under a temp dir, so a test never reads a record the
    real install kept and never asks Kiln's servers.  With kiln-pro's
    catalog on this computer the local path still answers first (real
    records); a test that must see synthetic figures whatever is installed
    requests :func:`served_material_records`."""
    from kiln import _pro_material_bridge as _bridge

    kept = tmp_path_factory.mktemp("kept-material-records") / "material_catalogue"
    original_keep, original_served = _bridge.KEEP_DIR, _bridge._served
    _bridge.KEEP_DIR = kept
    _bridge._served = _serve_synthetic_material_record
    _bridge.forget()
    yield
    _bridge.KEEP_DIR, _bridge._served = original_keep, original_served
    _bridge.forget()


@pytest.fixture
def served_material_records(monkeypatch, tmp_path):
    """Every roster material SERVED as a synthetic record, with kiln-pro's
    local catalog hidden too, for a test that must see the synthetic
    numbers whatever is installed."""
    from kiln import _pro_material_bridge as _bridge

    monkeypatch.setattr(_bridge, "available", lambda: False)
    monkeypatch.setattr(_bridge, "KEEP_DIR", tmp_path / "material_catalogue")
    monkeypatch.setattr(_bridge, "_served", _serve_synthetic_material_record)
    _bridge.forget()
    yield
    _bridge.forget()


# ---------------------------------------------------------------------------
# A material's temperatures: one made-up record for every material
# ---------------------------------------------------------------------------
# A material's temperatures are its record, asked one material at a time
# through ``kiln._pro_material_properties_bridge``.  Public CI runs without
# kiln-pro and without a sign-in, so in every test each material is SERVED
# the same made-up record: figures no plastic prints at, so a test of CODE
# has numbers to work with and never states a real material's.  A test that
# needs one material to differ names its own figures with
# ``material_records``.

#: The made-up figures every material's record carries in a test.
SYNTHETIC_TEMPERATURES: dict = {
    "print_temp_range_c": [111, 222],
    "bed_temp_range_c": [33, 44],
    "filament_change_nozzle_range_c": [177.0, 288.0],
    "filament_change_bed_range_c": [33.0, 44.0],
    "chamber_air_range_c": [None, 44.0],
    "typical_nozzle_c": 166.0,
    "typical_bed_c": 38.0,
    "generic_printer_nozzle_c": 166,
    "generic_printer_bed_c": 38,
    "generic_printer_fan_pct": 77,
}

#: Made-up ranges for the material Kiln's printer profiles are tuned for
#: (:data:`kiln.slicer_material.PROFILE_MATERIAL`), laid over
#: :data:`SYNTHETIC_TEMPERATURES`: they hold the temperatures of every printer
#: profile the tests slice with, so those profiles stand for it.  The bed range
#: starts where the shared one does, so a plate of it and another material is
#: still one bed can hold.
_PROFILE_MATERIAL_TEMPERATURES: dict = {"bed_temp_range_c": [33, 60]}

#: Figures a test named for one material (``material_records``), laid over
#: :data:`SYNTHETIC_TEMPERATURES` for that material only.
_TEMPERATURE_OVERRIDES: dict = {}


def synthetic_temperature_record(material_id: str) -> dict:
    """The made-up record served for *material_id* in a test: its blocks,
    with the thermal figures :data:`SYNTHETIC_TEMPERATURES` and any a test
    named for it."""
    import json

    from kiln.slicer_material import PROFILE_MATERIAL

    key = (material_id or "").strip().lower()
    thermal = json.loads(json.dumps(SYNTHETIC_TEMPERATURES))
    if key == PROFILE_MATERIAL:
        thermal.update(json.loads(json.dumps(_PROFILE_MATERIAL_TEMPERATURES)))
    thermal.update(json.loads(json.dumps(_TEMPERATURE_OVERRIDES.get(key, {}))))
    return {"thermal": {k: v for k, v in thermal.items() if v is not None}, "chemical": {}, "bonding": {}}


def _serve_synthetic_temperatures(key: str, *, asked_by_user: bool = True):
    """The material record door's answer in every test: the made-up record."""
    return synthetic_temperature_record(key), None


@pytest.fixture(scope="session", autouse=True)
def _synthetic_material_temperatures(tmp_path_factory):
    """Every material's record SERVED made up for the whole session, with
    kiln-pro's own record hidden and nothing kept on this computer read, so
    no test reads a real material's temperatures."""
    from kiln import _pro_material_properties_bridge as _bridge

    kept = tmp_path_factory.mktemp("kept-material-properties") / "material_properties"
    original = (_bridge.KEEP_DIR, _bridge._served, _bridge._local)
    _bridge.KEEP_DIR = kept
    _bridge._served = _serve_synthetic_temperatures
    _bridge._local = lambda material: _bridge._NOT_HERE
    _bridge._answers.clear()
    _REAL_MATERIAL_PROPERTIES_DOOR.update(served=original[1], local=original[2])
    yield
    _bridge.KEEP_DIR, _bridge._served, _bridge._local = original
    _bridge._answers.clear()


#: The record door as it is outside the tests, for a test that stands in
#: Kiln's servers itself (``real_material_properties_door``).
_REAL_MATERIAL_PROPERTIES_DOOR: dict = {}


@pytest.fixture
def real_material_properties_door(monkeypatch):
    """The material record asked through the door every served tool uses
    (:func:`kiln.server._pro_api_call`), for a test that stands in Kiln's
    servers there."""
    from kiln import _pro_material_properties_bridge as _bridge

    monkeypatch.setattr(_bridge, "_served", _REAL_MATERIAL_PROPERTIES_DOOR["served"])
    monkeypatch.setattr(_bridge, "_local", _REAL_MATERIAL_PROPERTIES_DOOR["local"])
    _bridge._answers.clear()
    yield
    _bridge._answers.clear()


@pytest.fixture
def material_records():
    """Name made-up figures for one material:
    ``material_records("peek", print_temp_range_c=[999, 1000])``; a figure
    named ``None`` is left out of that material's record."""
    from kiln import _pro_material_properties_bridge as _bridge

    def name(material_id: str, **figures) -> None:
        held = _TEMPERATURE_OVERRIDES.setdefault(material_id.strip().lower(), {})
        held.update(figures)
        _bridge._answers.clear()

    _bridge._answers.clear()
    yield name
    _TEMPERATURE_OVERRIDES.clear()
    _bridge._answers.clear()


@pytest.fixture
def signed_out_material_install(monkeypatch, tmp_path):
    """The SIGNED-OUT posture, on purpose: no kiln-pro here, nothing kept on
    disk, and the served door answers "signed out" -- every brand profile is
    names only and says why."""
    from kiln import _pro_material_bridge as _bridge
    from kiln.served_answer import Miss

    monkeypatch.setattr(_bridge, "available", lambda: False)
    monkeypatch.setattr(_bridge, "KEEP_DIR", tmp_path / "material_catalogue")
    monkeypatch.setattr(_bridge, "_served", lambda key: (None, Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED")))
    _bridge.forget()
    yield
    _bridge.forget()


@pytest.fixture(autouse=True)
def _the_stays_put_question_is_answered(monkeypatch):
    """Kiln's servers answer "it stays put on the plate" for every part.

    A test run is signed out and offline, where that question goes
    unanswered and no part reads as ready.  Most tests are about something
    else (a wall, a hole, a kit) and need the part's own verdict, so the
    servers' answer is stood in here.  A test of the question itself says
    what the servers answer (``tests._stands_answers.servers_say``), which
    replaces this.
    """
    import kiln._pro_stands_bridge as bridge
    from tests._stands_answers import HOLDS

    monkeypatch.setattr(bridge, "_local", lambda kwargs: bridge._NOT_HERE)
    monkeypatch.setattr(bridge, "_served", lambda kwargs, *, brief: dict(HOLDS))
    monkeypatch.setattr(bridge, "_answers", {})  # no answer kept from another test
