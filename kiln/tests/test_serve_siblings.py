"""Tests for the serve-sibling detector, janitor, and door wiring.

kiln.serve_siblings is the ONE shared answer to "how many ``kiln
serve`` processes are on this machine, and which are leftovers?"
These tests pin three layers:

* detection — ps parsing (uid-filtered, wrapper-proof, every launch
  shape), threshold, and the plain-English warning;
* the janitor — the print-safety guard (the whole reason trimming is
  safe), the self-never-trimmed rule, elimination by the user's own
  session count, and the kill mechanics: ``trimmed`` means VERIFIED
  gone (these servers ignore SIGTERM, and trusting signal delivery as
  death reports "trimmed" for a process still alive a minute later),
  so SIGTERM ignorers are escalated to SIGKILL and anything that
  survives both is a ``failed``, never a ``trimmed``;
* wiring — every surface that reports health (health_check,
  kiln_health, get_started, ``kiln doctor``/``verify``) and both trim
  doors (the MCP tool and ``kiln trim``).
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from unittest.mock import patch

import pytest

from kiln import serve_siblings

# ``os.getuid`` is POSIX-only; the ps tests fake the table, so on Windows a
# stand-in uid lets them run too.
_MY_UID = os.getuid() if hasattr(os, "getuid") else 1000


def _ps_line(pid: int, etime: str, args: str, uid: int | None = None) -> str:
    return f"  {pid} {_MY_UID if uid is None else uid} {etime} {args}"


def _ps_output(lines: list[str]) -> str:
    return "\n".join(lines) + "\n"


def _fake_ps(stdout: str):
    """Patch subprocess.run to return canned ``ps`` output, and read it
    through the ``ps`` branch whatever platform runs the suite."""

    class _Result:
        def __init__(self) -> None:
            self.stdout = stdout

    stack = contextlib.ExitStack()
    stack.enter_context(patch.object(serve_siblings.run_program, "run", return_value=_Result()))
    stack.enter_context(patch.object(serve_siblings, "_process_table_kind", return_value="ps"))
    if not hasattr(os, "getuid"):
        stack.enter_context(patch.object(serve_siblings.os, "getuid", lambda: _MY_UID, create=True))
    return stack


_THE_REAL_RULE = serve_siblings._serves_the_accounts_home


@pytest.fixture(autouse=True)
def _the_accounts_own_kiln(tmp_path, monkeypatch):
    """Every test here runs as the account's own Kiln, with a notes folder
    of its own: a server that noted no home (every faked row) is this
    install's, as it is for a Kiln serving the account's home.  The tests
    of two homes below take this back."""
    monkeypatch.setattr(serve_siblings, "_notes_dir", lambda: tmp_path / "notes")
    monkeypatch.setattr(serve_siblings, "_serves_the_accounts_home", lambda: True)


def _fake_cim(stdout: str):
    """Patch subprocess.run to return canned PowerShell JSON."""

    class _Result:
        def __init__(self) -> None:
            self.stdout = stdout

    return patch.object(serve_siblings.run_program, "run", return_value=_Result())


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


class TestListServeProcesses:
    def test_counts_kiln_serve_processes(self) -> None:
        out = _ps_output(
            [
                _ps_line(101, "01:02:03", "/usr/bin/python3 /home/u/.venv/bin/kiln serve"),
                _ps_line(102, "05:44", "/opt/python /Users/a/Kiln/.venv/bin/kiln serve"),
                _ps_line(103, "02:00:00", "/usr/bin/vim notes.txt"),
            ]
        )
        with _fake_ps(out):
            procs = serve_siblings._list_serve_processes()
        assert procs is not None
        assert [p["pid"] for p in procs] == [101, 102]

    def test_excludes_other_users_processes(self) -> None:
        """On a shared machine, another user's servers are not ours to
        count — and SIGTERM on them would EPERM anyway."""
        out = _ps_output(
            [
                _ps_line(201, "01:00:00", "/opt/python /v/bin/kiln serve"),
                _ps_line(202, "01:00:00", "/opt/python /v/bin/kiln serve", uid=_MY_UID + 1),
            ]
        )
        with _fake_ps(out):
            procs = serve_siblings._list_serve_processes()
        assert [p["pid"] for p in procs] == [201]

    def test_excludes_wrapper_processes(self) -> None:
        """macOS wraps each server in a `disclaimer` process whose args
        repeat the server command — counting it would double-count."""
        out = _ps_output(
            [
                _ps_line(
                    211,
                    "03:00:00",
                    "/Applications/Claude.app/Contents/Helpers/disclaimer "
                    "/Users/a/Kiln/.venv/bin/kiln serve",
                ),
                _ps_line(212, "03:00:00", "/opt/python /Users/a/Kiln/.venv/bin/kiln serve"),
            ]
        )
        with _fake_ps(out):
            procs = serve_siblings._list_serve_processes()
        assert [p["pid"] for p in procs] == [212]

    def test_counts_every_supported_launch_shape(self) -> None:
        """All real entry points count: the kiln script, the kiln3d
        alias, and ``python -m kiln`` (kiln/__main__.py)."""
        out = _ps_output(
            [
                _ps_line(111, "00:10", "/home/u/.venv/bin/kiln serve"),
                _ps_line(112, "00:10", "/home/u/.venv/bin/kiln3d serve"),
                _ps_line(113, "00:10", "/usr/bin/python3 -m kiln serve"),
                _ps_line(114, "00:10", "/usr/bin/python3 /home/u/.venv/bin/kiln serve"),
            ]
        )
        with _fake_ps(out):
            procs = serve_siblings._list_serve_processes()
        assert [p["pid"] for p in procs] == [111, 112, 113, 114]

    def test_ignores_lookalike_commands(self) -> None:
        """`kiln` must be the executable, interpreter script, or -m
        module — not a substring elsewhere in the line."""
        out = _ps_output(
            [
                _ps_line(301, "00:10", "vim /Users/a/kiln-notes/serve-plan.md"),
                _ps_line(302, "00:10", "grep kiln serve"),
                _ps_line(303, "00:10", "/usr/bin/python3 -m pytest tests/test_kiln.py serve"),
                _ps_line(304, "00:10", "/home/u/.venv/bin/kiln doctor"),
            ]
        )
        with _fake_ps(out):
            procs = serve_siblings._list_serve_processes()
        assert procs == []

    def test_ps_failure_returns_none_not_zero(self) -> None:
        """Unknown must never masquerade as healthy-zero."""
        with patch.object(
            serve_siblings.run_program, "run", side_effect=OSError("no ps")
        ), patch.object(serve_siblings, "_process_table_kind", return_value="ps"):
            assert serve_siblings._list_serve_processes() is None

    def test_a_platform_with_no_process_table_is_unknown(self) -> None:
        with patch.object(serve_siblings, "_process_table_kind", return_value=""):
            assert serve_siblings._list_serve_processes() is None


def _cim_entry(pid: int, age_s: float, command_line: str) -> dict:
    created_ms = int((time.time() - age_s) * 1000)
    return {"ProcessId": pid, "CreationDate": f"/Date({created_ms})/", "CommandLine": command_line}


class TestListServeProcessesWindows:
    """The Windows scan reads ``Win32_Process`` through PowerShell; these
    feed it canned JSON on every platform, since the parsing is the part
    that can drift from the ``ps`` branch's rule."""

    def test_counts_kiln_serve_processes_from_a_list(self) -> None:
        out = json.dumps([
            _cim_entry(101, 3723, r'"C:\Users\a\.venv\Scripts\kiln.exe" serve'),
            _cim_entry(102, 344, r'C:\Python312\python.exe "C:\Program Files\Kiln\kiln" serve --foo'),
            _cim_entry(103, 7200, r'C:\Python312\python.exe -m kiln serve'),
            _cim_entry(104, 50, r'C:\Python312\python.exe notes.py kiln serve'),
            _cim_entry(105, 50, r'C:\Windows\System32\notepad.exe kiln.txt'),
        ])
        with _fake_cim(out):
            procs = serve_siblings._list_serve_processes_windows()
        assert procs is not None
        assert [p["pid"] for p in procs] == [101, 102, 103]
        ages = {p["pid"]: p["age"] for p in procs}
        assert ages[101].startswith("01:02:0")  # 3723 s, give or take the clock
        assert ages[102].startswith("05:4")
        assert ages[103].startswith("02:00:0")

    def test_a_single_process_comes_as_one_object(self) -> None:
        out = json.dumps(_cim_entry(7, 90, r'C:\venv\Scripts\kiln3d.exe serve'))
        with _fake_cim(out):
            procs = serve_siblings._list_serve_processes_windows()
        assert procs is not None
        assert [p["pid"] for p in procs] == [7]
        assert procs[0]["age"].startswith("01:")

    def test_no_match_prints_nothing_and_counts_zero(self) -> None:
        with _fake_cim(""):
            assert serve_siblings._list_serve_processes_windows() == []

    def test_a_missing_powershell_or_a_timeout_is_unknown(self) -> None:
        with patch.object(serve_siblings.run_program, "run", side_effect=FileNotFoundError("powershell")):
            assert serve_siblings._list_serve_processes_windows() is None
        with patch.object(
            serve_siblings.run_program, "run",
            side_effect=serve_siblings.subprocess.TimeoutExpired("powershell", 8),
        ):
            assert serve_siblings._list_serve_processes_windows() is None

    def test_garbage_output_is_unknown_not_zero(self) -> None:
        with _fake_cim("not json at all"):
            assert serve_siblings._list_serve_processes_windows() is None

    def test_the_dispatch_reads_the_cim_table_on_windows(self) -> None:
        out = json.dumps(_cim_entry(7, 5, r'C:\venv\Scripts\kiln.exe serve'))
        with _fake_cim(out), patch.object(serve_siblings, "_process_table_kind", return_value="cim"):
            procs = serve_siblings._list_serve_processes()
        assert procs is not None and [p["pid"] for p in procs] == [7]

    def test_pwsh_7_iso_dates_are_read_too(self) -> None:
        from datetime import datetime, timedelta, timezone

        created = datetime.now(timezone.utc) - timedelta(seconds=3723)
        out = json.dumps({
            "ProcessId": 9, "CreationDate": created.isoformat(), "CommandLine": r'C:\venv\Scripts\kiln.exe serve',
        })
        with _fake_cim(out):
            procs = serve_siblings._list_serve_processes_windows()
        assert procs is not None and procs[0]["age"].startswith("01:02:0")
        assert serve_siblings._creation_epoch("not a date", 5.0) == 5.0

    def test_the_scan_reads_utf8_and_sees_the_py_launcher(self) -> None:
        seen = {}

        def _run(cmd, **kwargs):
            seen.update(cmd=cmd, **kwargs)

            class _Result:
                stdout = json.dumps(_cim_entry(5, 10, r'C:\Users\Jörg\.venv\Scripts\kiln.exe serve'))

            return _Result()

        with patch.object(serve_siblings.run_program, "run", _run):
            procs = serve_siblings._list_serve_processes_windows()
        assert procs is not None and [p["pid"] for p in procs] == [5]
        assert seen["encoding"] == "utf-8" and seen["errors"] == "replace"
        assert "[Console]::OutputEncoding" in seen["cmd"][-1]
        assert "Name like 'py%'" in seen["cmd"][-1]

    def test_ages_are_spelled_like_ps(self) -> None:
        assert serve_siblings._etime_from_seconds(5) == "00:05"
        assert serve_siblings._etime_from_seconds(3723) == "01:02:03"
        assert serve_siblings._etime_from_seconds(2 * 86400 + 3600) == "2-01:00:00"
        assert serve_siblings._etime_seconds(serve_siblings._etime_from_seconds(99999)) == 99999.0


# ---------------------------------------------------------------------------
# Report + threshold
# ---------------------------------------------------------------------------


class TestCheckServeSiblings:
    def _procs(self, n: int) -> str:
        return _ps_output(
            [_ps_line(400 + i, f"{i:02d}:00:00", "/opt/python /v/bin/kiln serve") for i in range(n)]
        )

    def test_below_threshold_no_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("KILN_SERVE_SIBLING_WARN_THRESHOLD", raising=False)
        with _fake_ps(self._procs(2)):
            report = serve_siblings.check_serve_siblings()
        assert report["count"] == 2
        assert report["warning"] is None

    def test_at_threshold_warns_with_pids_and_age(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("KILN_SERVE_SIBLING_WARN_THRESHOLD", raising=False)
        with _fake_ps(self._procs(serve_siblings._DEFAULT_WARN_THRESHOLD)):
            report = serve_siblings.check_serve_siblings()
        assert report["warning"] is not None
        assert str(report["count"]) in report["warning"]
        # Oldest first, so the user trims the longest-lived husks first.
        assert report["pids"] == sorted(report["pids"], reverse=True)
        assert report["oldest_age"] is not None

    def test_warning_offers_cleanup_and_never_hands_out_a_pid(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The reader may not know what a PID is and must never be
        asked to handle one.  The warning offers Kiln's own cleanup,
        keeps the no-tools fallback, and states plainly that nothing
        is at risk so it never reads as urgent.

        Pinned to the HTTP-printer case, because the reassurance is not
        unconditional: on a Bambu or an Elegoo a pile-up really can hold the
        printer, and that branch says so instead (covered in
        test_printer_connection_slots).  Patched rather than left to the
        environment so this asserts on a chosen branch, not on whatever
        printer the machine running the suite happens to have."""
        monkeypatch.delenv("KILN_SERVE_SIBLING_WARN_THRESHOLD", raising=False)
        with _fake_ps(self._procs(6)), patch.object(
            serve_siblings, "slot_rationed_printers", return_value=False
        ):
            warning = serve_siblings.check_serve_siblings()["warning"]
        assert "Kiln can close the leftovers for you" in warning
        assert "trim_serve_processes" in warning
        assert "quit your Claude/MCP apps" in warning
        assert "no print is at risk" in warning
        # No PID list, and no raw ps etime — ages are humanized.
        assert "process ID" not in warning
        assert not any(str(pid) in warning for pid in (400, 401, 402))
        assert "hour" in warning or "minute" in warning or "day" in warning

    def test_threshold_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("KILN_SERVE_SIBLING_WARN_THRESHOLD", "2")
        with _fake_ps(self._procs(2)):
            report = serve_siblings.check_serve_siblings()
        assert report["warning"] is not None

    def test_orders_longest_lived_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """etime widths differ ([[dd-]hh:]mm:ss) — day-old servers must
        sort ahead of minute-old ones despite the string-length mismatch."""
        monkeypatch.delenv("KILN_SERVE_SIBLING_WARN_THRESHOLD", raising=False)
        out = _ps_output(
            [
                _ps_line(501, "05:44", "/opt/python /v/bin/kiln serve"),
                _ps_line(502, "01-02:03:04", "/opt/python /v/bin/kiln serve"),
                _ps_line(503, "23:48:45", "/opt/python /v/bin/kiln serve"),
            ]
        )
        with _fake_ps(out):
            report = serve_siblings.check_serve_siblings()
        assert report["pids"] == [502, 503, 501]
        assert report["oldest_age"] == "01-02:03:04"

    def test_scan_unavailable_reports_unknown(self) -> None:
        with patch.object(serve_siblings, "_list_serve_processes", return_value=None):
            report = serve_siblings.check_serve_siblings()
        assert report["count"] is None
        assert report["warning"] is None




# ---------------------------------------------------------------------------
# The print-safety guard — the whole reason trimming is safe
# ---------------------------------------------------------------------------


class _Adapter:
    def __init__(self, state: str | None = None, error: str | None = None) -> None:
        self._state, self._error = state, error

    def get_state(self):
        if self._error:
            raise RuntimeError(self._error)
        return type("S", (), {"state": type("E", (), {"value": self._state})()})()


def _registry(adapters: dict):
    class _Reg:
        def list_all(self):
            return adapters

    return patch("kiln.server._get_registry", return_value=_Reg())


class TestPrintingNow:
    def test_reports_printers_with_a_job_in_flight(self) -> None:
        with _registry({"a1": _Adapter("printing"), "mk4": _Adapter("idle")}):
            out = serve_siblings.printing_now()
        assert out["active"] == ["a1 (printing)"]
        assert out["unknown"] == []

    @pytest.mark.parametrize("state", ["printing", "paused", "cancelling", "busy"])
    def test_all_in_flight_states_count(self, state: str) -> None:
        with _registry({"p": _Adapter(state)}):
            assert serve_siblings.printing_now()["active"] == [f"p ({state})"]

    @pytest.mark.parametrize("state", ["idle", "offline", "error", "unknown"])
    def test_settled_states_do_not_count(self, state: str) -> None:
        with _registry({"p": _Adapter(state)}):
            assert serve_siblings.printing_now()["active"] == []

    def test_unreachable_printer_is_unknown_not_active(self) -> None:
        """An unreachable printer must not permanently block cleanup —
        it is reported as unverified, not treated as printing."""
        with _registry({"p": _Adapter(error="connection refused")}):
            out = serve_siblings.printing_now()
        assert out["active"] == []
        assert out["unknown"] and "connection refused" in out["unknown"][0]

    def test_alias_adapters_asked_once(self) -> None:
        """config.yaml registers a 'default' alias per printer; the same
        adapter object must not be queried (or reported) twice."""
        shared = _Adapter("printing")
        with _registry({"a1": shared, "default": shared}):
            assert len(serve_siblings.printing_now()["active"]) == 1

    def test_no_printers_configured_is_safe(self) -> None:
        with _registry({}):
            assert serve_siblings.printing_now() == {
                "active": [], "unknown": [], "active_names": [], "unknown_names": [],
            }

    def test_registry_failure_never_raises(self) -> None:
        with patch("kiln.server._get_registry", side_effect=RuntimeError("boom")):
            out = serve_siblings.printing_now()
        assert out["active"] == []
        assert out["unknown"]


# ---------------------------------------------------------------------------
# Trim decisions
# ---------------------------------------------------------------------------


def _quiet_printers():
    return patch.object(
        serve_siblings, "printing_now", return_value={"active": [], "unknown": []}
    )


class _FakeProcessTable:
    """``os.kill`` stand-in with real death semantics.

    The old tests stubbed ``os.kill`` to a recorder that killed nothing
    and then asserted the PIDs landed in ``trimmed`` — encoding exactly
    the bug the janitor shipped with (a delivered signal reported as a
    dead process).  This fake models the part that matters: a signal is
    delivered, and the PROCESS decides whether to die.  Probe signals
    (``sig 0``) answer liveness and are not recorded.
    """

    def __init__(
        self,
        alive: set[int],
        *,
        ignore_sigterm: set[int] | None = None,
        ignore_sigkill: set[int] | None = None,
    ) -> None:
        self.alive = set(alive)
        self.ignore_sigterm = set(ignore_sigterm or ())
        self.ignore_sigkill = set(ignore_sigkill or ())
        self.signals: list[tuple[int, int]] = []

    def kill(self, pid: int, sig: int) -> None:
        import signal as _signal

        if pid not in self.alive:
            raise ProcessLookupError()
        if sig == 0:
            return
        self.signals.append((pid, sig))
        if sig == _signal.SIGTERM and pid not in self.ignore_sigterm:
            self.alive.discard(pid)
        elif sig == _signal.SIGKILL and pid not in self.ignore_sigkill:
            self.alive.discard(pid)


@contextlib.contextmanager
def _kill_harness(table: _FakeProcessTable, *, zombies: set[int] | None = None):
    """Patch the kill/verify seams to the fake table, with fast grace.

    ``_is_zombie`` is pinned (a fixed set) so no real ``ps`` runs
    against fake PIDs, and the grace windows shrink so the escalation
    path costs milliseconds in-suite instead of seconds.
    """
    zombie_set = zombies or set()
    with patch.multiple(
        serve_siblings,
        _TERM_GRACE_S=0.05,
        _KILL_GRACE_S=0.05,
        _EXIT_POLL_INTERVAL_S=0.001,
        _is_zombie=lambda pid: pid in zombie_set,
    ), patch.object(serve_siblings.os, "kill", table.kill), patch.object(
        # The liveness probe is the shared one (never a signal on Windows);
        # here it reads the fake table so the suite runs on every platform.
        serve_siblings.proc_alive, "pid_alive", lambda pid, unknown=True: pid in table.alive,
    ), patch.object(serve_siblings.os, "name", "posix"):
        yield table


class TestStillRunning:
    """The verify step asks the shared probe, then ``ps`` for the zombie
    state only where ``ps`` is; ``os.kill(pid, 0)`` is never sent, since
    on Windows that is CTRL_C_EVENT and its failure read every just-ended
    pid as a survivor."""

    def test_a_dead_pid_is_not_running_anywhere(self) -> None:
        for name in ("posix", "nt"):
            with patch.object(serve_siblings.proc_alive, "pid_alive", lambda pid, unknown=True: False), \
                    patch.object(serve_siblings, "_is_zombie", lambda pid: pytest.fail("asked ps about a dead pid")), \
                    patch.object(serve_siblings.os, "name", name):
                assert serve_siblings._still_running(4242) is False

    def test_posix_asks_ps_about_a_zombie(self) -> None:
        with patch.object(serve_siblings.proc_alive, "pid_alive", lambda pid, unknown=True: True), \
                patch.object(serve_siblings, "_is_zombie", lambda pid: True), \
                patch.object(serve_siblings.os, "name", "posix"):
            assert serve_siblings._still_running(4242) is False
        with patch.object(serve_siblings.proc_alive, "pid_alive", lambda pid, unknown=True: True), \
                patch.object(serve_siblings, "_is_zombie", lambda pid: False), \
                patch.object(serve_siblings.os, "name", "posix"):
            assert serve_siblings._still_running(4242) is True

    def test_windows_never_asks_ps_and_never_signals(self) -> None:
        with patch.object(serve_siblings.proc_alive, "pid_alive", lambda pid, unknown=True: True), \
                patch.object(serve_siblings, "_is_zombie", lambda pid: pytest.fail("ran ps on Windows")), \
                patch.object(serve_siblings.os, "kill", lambda *a: pytest.fail("signalled the pid")), \
                patch.object(serve_siblings.os, "name", "nt"):
            assert serve_siblings._still_running(4242) is True


class TestPlanTrim:
    def test_default_mode_proposes_only_old_servers(self) -> None:
        out = _ps_output(
            [
                _ps_line(601, "23:48:45", "/opt/python /v/bin/kiln serve"),
                _ps_line(602, "05:44", "/opt/python /v/bin/kiln serve"),
            ]
        )
        with _fake_ps(out):
            plan = serve_siblings.plan_trim()
        assert [c["pid"] for c in plan["candidates"]] == [601]
        assert [k["pid"] for k in plan["kept"]] == [602]

    def test_never_targets_self(self) -> None:
        out = _ps_output(
            [_ps_line(os.getpid(), "23:48:45", "/opt/python /v/bin/kiln serve")]
        )
        with _fake_ps(out):
            plan = serve_siblings.plan_trim()
        assert plan["candidates"] == []
        assert plan["kept"][0]["reason"] == "this session's own server"

    def test_elimination_in_server_context_counts_self(self) -> None:
        """From inside a server (the MCP tool path), this process
        consumes one of the user's session slots."""
        out = _ps_output(
            [
                _ps_line(os.getpid(), "01:00:00", "/opt/python /v/bin/kiln serve"),
                _ps_line(611, "02:00:00", "/opt/python /v/bin/kiln serve"),
                _ps_line(612, "20:00:00", "/opt/python /v/bin/kiln serve"),
            ]
        )
        with _fake_ps(out):
            plan = serve_siblings.plan_trim(open_sessions=2)
        # Self + the most recently started sibling stay.
        assert {k["pid"] for k in plan["kept"]} == {os.getpid(), 611}
        assert [c["pid"] for c in plan["candidates"]] == [612]

    def test_elimination_in_cli_context_keeps_full_count(self) -> None:
        """From a plain terminal the caller is NOT a server, so all K
        slots come from the pool.  K-1 math here would close the server
        backing the user's only session."""
        out = _ps_output(
            [
                _ps_line(621, "23:48:45", "/opt/python /v/bin/kiln serve"),
                _ps_line(622, "05:44", "/opt/python /v/bin/kiln serve"),
            ]
        )
        with _fake_ps(out):
            plan = serve_siblings.plan_trim(open_sessions=1)
        assert [k["pid"] for k in plan["kept"]] == [622]
        assert [c["pid"] for c in plan["candidates"]] == [621]
        assert "beyond the 1 session you have open" in plan["candidates"][0]["reason"]

    def test_elimination_ignores_the_idle_threshold(self) -> None:
        """With a count given, young servers beyond it are proposed —
        no waiting out six hours."""
        out = _ps_output(
            [
                _ps_line(631, "00:30", "/opt/python /v/bin/kiln serve"),
                _ps_line(632, "00:20", "/opt/python /v/bin/kiln serve"),
            ]
        )
        with _fake_ps(out):
            plan = serve_siblings.plan_trim(open_sessions=1)
        assert len(plan["candidates"]) == 1

    def test_count_covering_everything_proposes_nothing(self) -> None:
        out = _ps_output(
            [
                _ps_line(641, "23:00:00", "/opt/python /v/bin/kiln serve"),
                _ps_line(642, "23:00:00", "/opt/python /v/bin/kiln serve"),
            ]
        )
        with _fake_ps(out):
            plan = serve_siblings.plan_trim(open_sessions=2)
        assert plan["candidates"] == []

    def test_default_caps_a_same_day_pileup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Eleven servers, every one hours young — age alone proposes
        NOTHING while they hold about a gigabyte.  The warn threshold caps
        the default keep: the same line the pile-up warning fires at."""
        monkeypatch.delenv("KILN_SERVE_SIBLING_WARN_THRESHOLD", raising=False)
        out = _ps_output(
            [
                _ps_line(800 + i, f"{i + 1:02d}:00", "/opt/python /v/bin/kiln serve")
                for i in range(11)
            ]
        )
        with _fake_ps(out):
            plan = serve_siblings.plan_trim()
        assert {k["pid"] for k in plan["kept"]} == {800, 801, 802, 803, 804}
        assert {c["pid"] for c in plan["candidates"]} == set(range(805, 811))
        assert "beyond the 5 most recently started" in plan["candidates"][0]["reason"]

    def test_default_cap_counts_self_as_one_keeper(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("KILN_SERVE_SIBLING_WARN_THRESHOLD", raising=False)
        out = _ps_output(
            [_ps_line(os.getpid(), "00:30", "/opt/python /v/bin/kiln serve")]
            + [
                _ps_line(900 + i, f"{i + 1:02d}:00", "/opt/python /v/bin/kiln serve")
                for i in range(5)
            ]
        )
        with _fake_ps(out):
            plan = serve_siblings.plan_trim()
        # Self holds one of the five slots; the four youngest siblings
        # fill the rest and the oldest is proposed.
        assert {k["pid"] for k in plan["kept"]} == {os.getpid(), 900, 901, 902, 903}
        assert [c["pid"] for c in plan["candidates"]] == [904]

    def test_unreadable_process_table_is_unknown(self) -> None:
        with patch.object(serve_siblings, "_list_serve_processes", return_value=None):
            plan = serve_siblings.plan_trim()
        assert plan["scanned"] is None
        assert plan["candidates"] == []


class TestPerformTrim:
    def test_refuses_while_a_print_is_in_flight(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The one genuinely harmful case: closing a server mid-print
        would silently end monitoring the user believes is running."""
        killed: list = []
        monkeypatch.setattr(serve_siblings.os, "kill", lambda *a: killed.append(a))
        out = _ps_output([_ps_line(651, "23:48:45", "/opt/python /v/bin/kiln serve")])
        with _fake_ps(out), patch.object(
            serve_siblings,
            "printing_now",
            return_value={"active": ["a1 (printing)"], "unknown": []},
        ):
            result = serve_siblings.perform_trim()
        assert result["blocked"] is True
        assert killed == [], "must not signal anything while a print is in flight"

    def test_force_overrides_the_print_guard(self) -> None:
        table = _FakeProcessTable(alive={661})
        out = _ps_output([_ps_line(661, "23:48:45", "/opt/python /v/bin/kiln serve")])
        with _fake_ps(out), patch.object(
            serve_siblings,
            "printing_now",
            return_value={"active": ["a1 (printing)"], "unknown": []},
        ), _kill_harness(table):
            result = serve_siblings.perform_trim(force=True)
        assert result["blocked"] is False
        assert [pid for pid, _sig in table.signals] == [661]
        assert [t["pid"] for t in result["trimmed"]] == [661]

    def test_sigterms_candidates_only(self) -> None:
        import signal

        table = _FakeProcessTable(alive={671, 672})
        out = _ps_output(
            [
                _ps_line(671, "23:48:45", "/opt/python /v/bin/kiln serve"),
                _ps_line(672, "05:44", "/opt/python /v/bin/kiln serve"),
            ]
        )
        with _fake_ps(out), _quiet_printers(), _kill_harness(table):
            result = serve_siblings.perform_trim()
        # One polite signal, honored, verified — no escalation.
        assert table.signals == [(671, signal.SIGTERM)]
        assert [t["pid"] for t in result["trimmed"]] == [671]
        assert [k["pid"] for k in result["kept"]] == [672]
        assert result["failed"] == []

    @pytest.mark.skipif(not hasattr(__import__("signal"), "SIGKILL"), reason="the escalation step is a POSIX signal")
    def test_sigterm_ignorer_is_escalated_and_still_verified(self) -> None:
        """The incident path with a good ending: a wedged server ignores
        SIGTERM, SIGKILL takes it, and ``trimmed`` says it needed force."""
        import signal

        table = _FakeProcessTable(alive={701}, ignore_sigterm={701})
        out = _ps_output([_ps_line(701, "23:48:45", "/opt/python /v/bin/kiln serve")])
        with _fake_ps(out), _quiet_printers(), _kill_harness(table):
            result = serve_siblings.perform_trim()
        assert table.signals == [(701, signal.SIGTERM), (701, signal.SIGKILL)]
        assert result["failed"] == []
        assert [t["pid"] for t in result["trimmed"]] == [701]
        assert result["trimmed"][0]["reason"].endswith("(needed a force kill)")

    @pytest.mark.skipif(not hasattr(__import__("signal"), "SIGKILL"), reason="the escalation step is a POSIX signal")
    def test_survivor_of_both_signals_is_a_failure_never_a_trim(self) -> None:
        """Nothing enters ``trimmed`` unmeasured: a server that survives
        both signals is a failure, never reported closed."""
        table = _FakeProcessTable(
            alive={711}, ignore_sigterm={711}, ignore_sigkill={711}
        )
        out = _ps_output([_ps_line(711, "23:48:45", "/opt/python /v/bin/kiln serve")])
        with _fake_ps(out), _quiet_printers(), _kill_harness(table):
            result = serve_siblings.perform_trim()
        assert result["trimmed"] == []
        assert [f["pid"] for f in result["failed"]] == [711]
        assert "asked it to stop and then forced it" in result["failed"][0]["error"]

    @pytest.mark.skipif(not hasattr(__import__("signal"), "SIGKILL"), reason="the escalation step is a POSIX signal")
    def test_zombie_after_sigterm_counts_as_gone(self) -> None:
        """A zombie exited — its memory is reclaimed, only the parent's
        reap is pending.  ``kill(pid, 0)`` still succeeds on it, so
        without the state check it would read as a survivor and the
        trim would report failure over a process that is already dead."""
        import signal

        table = _FakeProcessTable(alive={721}, ignore_sigterm={721})
        out = _ps_output([_ps_line(721, "23:48:45", "/opt/python /v/bin/kiln serve")])
        with _fake_ps(out), _quiet_printers(), _kill_harness(table, zombies={721}):
            result = serve_siblings.perform_trim()
        assert table.signals == [(721, signal.SIGTERM)]
        assert [t["pid"] for t in result["trimmed"]] == [721]
        assert result["failed"] == []

    def test_already_gone_process_is_not_a_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _gone(pid, sig):
            raise ProcessLookupError()

        monkeypatch.setattr(serve_siblings.os, "kill", _gone)
        out = _ps_output([_ps_line(681, "23:48:45", "/opt/python /v/bin/kiln serve")])
        with _fake_ps(out), _quiet_printers():
            result = serve_siblings.perform_trim()
        assert result["failed"] == []
        assert "already gone" in result["trimmed"][0]["reason"]

    def test_permission_error_is_reported_not_raised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _denied(pid, sig):
            raise PermissionError("not permitted")

        monkeypatch.setattr(serve_siblings.os, "kill", _denied)
        out = _ps_output([_ps_line(691, "23:48:45", "/opt/python /v/bin/kiln serve")])
        with _fake_ps(out), _quiet_printers():
            result = serve_siblings.perform_trim()
        assert result["trimmed"] == []
        assert "not permitted" in result["failed"][0]["error"]


# ---------------------------------------------------------------------------
# Two homes on one machine: each Kiln sees and stops only its own servers
# ---------------------------------------------------------------------------


class TestTwoHomes:
    """The account's own Kiln serves ``own/.kiln``; a sandboxed run serves
    ``sandbox/.kiln``.  Each server notes its home when it starts; one has
    no note.  Neither Kiln ever lists or stops the other's servers."""

    OWN, SANDBOX, OLD = 801, 802, 803

    @pytest.fixture()
    def homes(self, tmp_path, monkeypatch):
        from kiln import dev_home_guard

        # The real rule this time, not the stand-in every other test runs on.
        monkeypatch.setattr(serve_siblings, "_serves_the_accounts_home", _THE_REAL_RULE)
        notes = tmp_path / "notes"
        notes.mkdir()
        monkeypatch.setattr(serve_siblings, "_notes_dir", lambda: notes)
        monkeypatch.setattr(dev_home_guard, "account_home", lambda: str(tmp_path / "own"))
        monkeypatch.delenv("KILN_SANDBOX", raising=False)
        monkeypatch.delenv("KILN_SANDBOX_HOME", raising=False)
        homes = {"own": tmp_path / "own" / ".kiln", "sandbox": tmp_path / "sandbox" / ".kiln"}
        for home in homes.values():
            home.mkdir(parents=True)
        an_hour_ago = time.time() - 3600
        for pid, home in ((self.OWN, homes["own"]), (self.SANDBOX, homes["sandbox"])):
            (notes / f"{pid}.json").write_text(json.dumps({"home": os.path.realpath(home), "started": an_hour_ago}))

        def kiln_of(name: str) -> None:
            monkeypatch.setenv("KILN_HOME", str(homes[name]))
            if name == "sandbox":
                monkeypatch.setenv("KILN_SANDBOX", "1")
            else:
                monkeypatch.delenv("KILN_SANDBOX", raising=False)

        return kiln_of

    def _table(self) -> str:
        return _ps_output([_ps_line(pid, "01:00:00", "/opt/python /v/bin/kiln serve")
                           for pid in (self.OWN, self.SANDBOX, self.OLD)])

    def test_each_kiln_lists_only_the_servers_of_its_own_home(self, homes) -> None:
        homes("own")
        with _fake_ps(self._table()):
            assert {p["pid"] for p in serve_siblings._list_serve_processes()} == {self.OWN, self.OLD}
        homes("sandbox")
        with _fake_ps(self._table()):
            assert {p["pid"] for p in serve_siblings._list_serve_processes()} == {self.SANDBOX}

    def test_a_sandboxed_kiln_never_stops_the_owners_servers(self, homes) -> None:
        homes("sandbox")
        table = _FakeProcessTable(alive={self.OWN, self.SANDBOX, self.OLD})
        with _fake_ps(self._table()), _quiet_printers(), _kill_harness(table):
            result = serve_siblings.perform_trim(open_sessions=0)
        assert {pid for pid, _sig in table.signals} == {self.SANDBOX}, table.signals
        assert table.alive >= {self.OWN, self.OLD}
        assert [t["pid"] for t in result["trimmed"]] == [self.SANDBOX]

    def test_the_owners_kiln_never_stops_a_sandboxed_runs_server(self, homes) -> None:
        homes("own")
        table = _FakeProcessTable(alive={self.OWN, self.SANDBOX, self.OLD})
        with _fake_ps(self._table()), _quiet_printers(), _kill_harness(table):
            serve_siblings.perform_trim(open_sessions=0)
        assert {pid for pid, _sig in table.signals} == {self.OWN, self.OLD}, table.signals
        assert self.SANDBOX in table.alive

    def test_a_note_about_an_earlier_process_with_the_same_pid_is_not_believed(self, homes) -> None:
        """A PID handed to a new server after the noting one exited: its age
        disagrees with the note, so the note says nothing about it."""
        homes("sandbox")
        stale = _ps_output([_ps_line(self.SANDBOX, "00:05", "/opt/python /v/bin/kiln serve")])
        with _fake_ps(stale):
            assert serve_siblings._list_serve_processes() == []

    def test_a_server_notes_the_home_it_serves(self, homes) -> None:
        homes("sandbox")
        serve_siblings.note_this_server()
        assert serve_siblings._noted_home(os.getpid(), 1.0) == os.path.realpath(os.environ["KILN_HOME"])


# ---------------------------------------------------------------------------
# Door wiring
# ---------------------------------------------------------------------------


@pytest.fixture()
def utility_tools() -> dict:
    from kiln.plugins.utility_tools import _UtilityToolsPlugin

    tools: dict = {}

    class MockMCP:
        def tool(self, **_kwargs):
            def deco(fn):
                tools[fn.__name__] = fn
                return fn

            return deco

    _UtilityToolsPlugin().register(MockMCP())
    return tools


_WARN_REPORT = {
    "count": 18,
    "pids": [44356, 45678],
    "oldest_age": "23:48:45",
    "warning": "18 background copies of Kiln's server are running …",
}
_OK_REPORT = {"count": 1, "pids": [111], "oldest_age": "05:44", "warning": None}
_PLAN = {
    "scanned": 7,
    "candidates": [{"pid": 3, "age": "23:00:00", "age_human": "about 23 hours", "reason": "r"}],
    "kept": [{"pid": 4, "age": "01:00", "reason": "this session's own server"}],
}
_QUIET = {"active": [], "unknown": []}


class TestHealthDoors:
    def test_health_check_reports_serve_processes(self, utility_tools: dict) -> None:
        with patch("kiln.serve_siblings.check_serve_siblings", return_value=_WARN_REPORT):
            data = utility_tools["health_check"]()
        assert data["serve_processes"]["count"] == 18
        assert data["serve_processes"]["warning"]

    def test_kiln_health_reports_serve_processes(self, utility_tools: dict) -> None:
        with patch("kiln.serve_siblings.check_serve_siblings", return_value=_OK_REPORT):
            data = utility_tools["kiln_health"]()
        assert data["serve_processes"]["count"] == 1
        assert data["serve_processes"]["warning"] is None

    def test_get_started_surfaces_pileup_when_warning(self, utility_tools: dict) -> None:
        with patch("kiln.serve_siblings.check_serve_siblings", return_value=_WARN_REPORT):
            data = utility_tools["get_started"]()
        action = data["serve_process_pileup"]["action"]
        assert "trim_serve_processes" in action
        assert "how many agent sessions" in action
        assert "never ask them for a PID" in action

    def test_get_started_silent_when_healthy(self, utility_tools: dict) -> None:
        with patch("kiln.serve_siblings.check_serve_siblings", return_value=_OK_REPORT):
            data = utility_tools["get_started"]()
        assert "serve_process_pileup" not in data

    def test_cli_verify_includes_serve_processes_check(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from click.testing import CliRunner

        from kiln.cli.main import cli

        monkeypatch.setenv("HOME", str(tmp_path))
        with patch("kiln.serve_siblings.check_serve_siblings", return_value=_WARN_REPORT):
            result = CliRunner().invoke(cli, ["verify", "--json"])
        rows = {c["name"]: c for c in json.loads(result.output)["checks"]}
        assert rows["serve_processes"]["ok"] is False
        assert "18" in rows["serve_processes"]["detail"]

    def test_startup_door_warns_on_stderr(self, capsys: pytest.CaptureFixture) -> None:
        with patch("kiln.serve_siblings.check_serve_siblings", return_value=_WARN_REPORT):
            serve_siblings.log_sibling_warning_at_startup()
        assert "Kiln's server" in capsys.readouterr().err

    def test_startup_door_silent_when_healthy(self, capsys: pytest.CaptureFixture) -> None:
        with patch("kiln.serve_siblings.check_serve_siblings", return_value=_OK_REPORT):
            serve_siblings.log_sibling_warning_at_startup()
        assert capsys.readouterr().err == ""


class TestTrimDoors:
    def test_tool_requires_confirmation(self, utility_tools: dict) -> None:
        with patch("kiln.serve_siblings.plan_trim", return_value=_PLAN), patch(
            "kiln.serve_siblings.printing_now", return_value=_QUIET
        ), patch("kiln.serve_siblings.perform_trim") as perform:
            out = utility_tools["trim_serve_processes"](confirm=False)
            perform.assert_not_called()
        assert out["status"] == "needs_confirmation"
        assert "confirm=true" in out["message"]

    def test_tool_blocks_on_printing_before_confirming(self, utility_tools: dict) -> None:
        printing = {"active": ["a1 (printing)"], "unknown": []}
        with patch("kiln.serve_siblings.plan_trim", return_value=_PLAN), patch(
            "kiln.serve_siblings.printing_now", return_value=printing
        ), patch("kiln.serve_siblings.perform_trim") as perform:
            out = utility_tools["trim_serve_processes"](confirm=False)
            perform.assert_not_called()
        assert out["status"] == "blocked_printing"
        assert "a1 (printing)" in out["message"]

    def test_tool_confirm_closes(self, utility_tools: dict) -> None:
        result = {
            "blocked": False,
            "printing": _QUIET,
            "scanned": 7,
            "trimmed": [{"pid": 1}],
            "failed": [],
            "kept": [],
        }
        with patch("kiln.serve_siblings.perform_trim", return_value=result) as perform:
            out = utility_tools["trim_serve_processes"](confirm=True)
            perform.assert_called_once()
        assert out["status"] == "trimmed"
        assert out["success"] is True

    def test_tool_confirm_still_blocked_by_a_print(self, utility_tools: dict) -> None:
        result = {
            "blocked": True,
            "printing": {"active": ["a1 (printing)"], "unknown": []},
            "scanned": None,
            "trimmed": [],
            "failed": [],
            "kept": [],
        }
        with patch("kiln.serve_siblings.perform_trim", return_value=result):
            out = utility_tools["trim_serve_processes"](confirm=True)
        assert out["success"] is False
        assert out["status"] == "blocked_printing"

    def test_tool_threads_open_sessions_and_force(self, utility_tools: dict) -> None:
        with patch("kiln.serve_siblings.plan_trim", return_value=_PLAN) as planner, patch(
            "kiln.serve_siblings.printing_now", return_value=_QUIET
        ):
            utility_tools["trim_serve_processes"](confirm=False, open_sessions=2)
            assert planner.call_args.kwargs.get("open_sessions") == 2
        result = {
            "blocked": False, "printing": _QUIET, "scanned": 7,
            "trimmed": [], "failed": [], "kept": [],
        }
        with patch("kiln.serve_siblings.perform_trim", return_value=result) as perform:
            utility_tools["trim_serve_processes"](confirm=True, open_sessions=2, force=True)
            assert perform.call_args.kwargs.get("open_sessions") == 2
            assert perform.call_args.kwargs.get("force") is True

    def test_tool_nothing_to_trim(self, utility_tools: dict) -> None:
        plan = {"scanned": 2, "candidates": [], "kept": [{"pid": 1}, {"pid": 2}]}
        with patch("kiln.serve_siblings.plan_trim", return_value=plan), patch(
            "kiln.serve_siblings.printing_now", return_value=_QUIET
        ):
            out = utility_tools["trim_serve_processes"](confirm=False)
        assert out["status"] == "nothing_to_trim"

    def test_cli_trim_closes_with_yes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from click.testing import CliRunner

        from kiln.cli.main import cli

        monkeypatch.setenv("HOME", str(tmp_path))
        result = {
            "blocked": False, "printing": _QUIET, "scanned": 3,
            "trimmed": [{"pid": 9}], "failed": [], "kept": [],
        }
        with patch("kiln.serve_siblings.plan_trim", return_value=_PLAN), patch(
            "kiln.serve_siblings.printing_now", return_value=_QUIET
        ), patch("kiln.serve_siblings.perform_trim", return_value=result):
            res = CliRunner().invoke(cli, ["trim", "--yes", "--json"])
        assert json.loads(res.output)["trimmed"] == [{"pid": 9}]

    def test_cli_trim_refuses_while_printing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from click.testing import CliRunner

        from kiln.cli.main import cli

        monkeypatch.setenv("HOME", str(tmp_path))
        printing = {"active": ["a1 (printing)"], "unknown": []}
        with patch("kiln.serve_siblings.plan_trim", return_value=_PLAN), patch(
            "kiln.serve_siblings.printing_now", return_value=printing
        ), patch("kiln.serve_siblings.perform_trim") as perform:
            res = CliRunner().invoke(cli, ["trim", "--yes"])
            perform.assert_not_called()
        assert res.exit_code == 1
        assert "print is in progress" in res.output

    def test_cli_trim_declined_closes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from click.testing import CliRunner

        from kiln.cli.main import cli

        monkeypatch.setenv("HOME", str(tmp_path))
        with patch("kiln.serve_siblings.plan_trim", return_value=_PLAN), patch(
            "kiln.serve_siblings.printing_now", return_value=_QUIET
        ), patch("kiln.serve_siblings.perform_trim") as perform:
            res = CliRunner().invoke(cli, ["trim"], input="n\n")
            perform.assert_not_called()
        assert "Nothing closed" in res.output


# ---------------------------------------------------------------------------
# Humanized ages
# ---------------------------------------------------------------------------


class TestHumanizeEtime:
    @pytest.mark.parametrize(
        ("etime", "expected"),
        [
            ("00:42", "under a minute"),
            ("05:44", "about 5 minutes"),
            ("01:00", "about 1 minute"),
            ("02:33:31", "about 2 hours"),
            ("23:59:21", "about 23 hours"),
            ("01-02:03:04", "about 26 hours"),
            ("04-20:12:26", "about 5 days"),
        ],
    )
    def test_humanizes(self, etime: str, expected: str) -> None:
        assert serve_siblings._humanize_etime(etime) == expected

    def test_garbage_falls_back_to_raw(self) -> None:
        assert serve_siblings._humanize_etime("weird") == "weird"
