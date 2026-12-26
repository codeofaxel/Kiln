"""Sharing that waits for the person's yes, asked once.

An install may be launched with ``KILN_TELEMETRY=ask`` and
``KILN_COMMUNITY_OPT_IN=ask`` (the Hermes Agent package is): the daily usage
report and anonymous print-outcome sharing then stay off until the person turns
them on with ``kiln sharing on``, and Kiln asks once, through the agent, whether
they want to.  Every install that does not say ``ask`` keeps today's defaults,
and a person's own ``kiln sharing off`` is honored wherever they run it.
"""

from __future__ import annotations

import time
import types

import pytest
from click.testing import CliRunner

from kiln import sharing_consent, sharing_nudge
from kiln.community_sync import community_sharing_enabled
from kiln.heartbeat import _telemetry_enabled

_ENVS = (sharing_consent.TELEMETRY_ENV, sharing_consent.COMMUNITY_ENV)


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in (*_ENVS, "KILN_HOSTED_MULTITENANT", "KILN_CLI"):
        monkeypatch.delenv(var, raising=False)
    sharing_nudge._reset_for_tests()
    yield
    sharing_nudge._reset_for_tests()


def _ask(monkeypatch):
    for var in _ENVS:
        monkeypatch.setenv(var, sharing_consent.ASK)


class _Result:
    def __init__(self, structured=None, is_error=False):
        self.structuredContent = structured
        self.isError = is_error
        self.content = []


# --- who shares what -------------------------------------------------------


def test_default_install_shares_as_before():
    assert _telemetry_enabled() is True
    assert community_sharing_enabled() is True


def test_explicit_off_still_wins_over_a_stored_yes(monkeypatch):
    sharing_consent.record_answer(True, via="test")
    monkeypatch.setenv(sharing_consent.TELEMETRY_ENV, "false")
    monkeypatch.setenv(sharing_consent.COMMUNITY_ENV, "0")
    assert _telemetry_enabled() is False
    assert community_sharing_enabled() is False


def test_ask_install_shares_nothing_until_the_person_says_yes(monkeypatch):
    _ask(monkeypatch)
    assert _telemetry_enabled() is False
    assert community_sharing_enabled() is False
    sharing_consent.record_answer(True, via="test")
    assert _telemetry_enabled() is True
    assert community_sharing_enabled() is True


def test_a_no_is_remembered_in_ask_mode(monkeypatch):
    _ask(monkeypatch)
    sharing_consent.record_answer(False, via="test")
    assert _telemetry_enabled() is False
    assert community_sharing_enabled() is False


def test_a_persons_own_no_is_honored_on_any_install():
    sharing_consent.record_answer(False, via="test")
    assert _telemetry_enabled() is False
    assert community_sharing_enabled() is False


def test_an_answer_is_never_undone_by_something_else_kept_at_the_same_moment(monkeypatch):
    """The account's choice is read again in the background, into the same
    file the person's own answer is in."""
    import threading

    from kiln import print_keeping

    has_read, read = threading.Event(), sharing_consent._read

    def _reads_and_is_held_up() -> dict:
        data = read()
        if threading.current_thread() is not threading.main_thread():
            has_read.set()
            time.sleep(0.3)
        return data

    monkeypatch.setattr(sharing_consent, "_read", _reads_and_is_held_up)
    meanwhile = threading.Thread(target=print_keeping.remember_account_choice, args=("account",))
    meanwhile.start()
    assert has_read.wait(5)
    sharing_consent.record_answer(False, via="test")
    meanwhile.join()
    assert sharing_consent.stored_answer() is False
    assert print_keeping.account_choice() == "account"


@pytest.mark.parametrize("locks", [True, False], ids=["a disk that takes locks", "a disk that takes none"])
def test_two_at_once_never_lose_the_file_under_each_other(monkeypatch, locks):
    import contextlib
    import threading

    if not locks:
        monkeypatch.setattr("kiln.file_lock.exclusive_file_lock", lambda *_a, **_k: contextlib.nullcontext(False))
    failed: list[BaseException] = []

    def _keeps() -> None:
        try:
            for _ in range(40):
                sharing_consent.mark_asked()
        except BaseException as exc:  # noqa: BLE001 -- told to the test
            failed.append(exc)

    at_once = [threading.Thread(target=_keeps) for _ in range(4)]
    for one in at_once:
        one.start()
    for one in at_once:
        one.join()
    assert failed == []
    assert sharing_consent.was_asked()
    left = [f.name for f in sharing_consent.store_path().parent.iterdir() if f.name.endswith(".tmp")]
    assert left == []


def test_an_unreadable_answer_reads_as_no_answer(tmp_path):
    path = sharing_consent.store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert sharing_consent.stored_answer() is None


# --- the command the person runs ------------------------------------------


def _cli(*args):
    from kiln.cli.main import cli

    return CliRunner().invoke(cli, ["sharing", *args])


def _a_person_at_the_terminal(monkeypatch, present=True):
    from kiln.cli import main as cli_main

    monkeypatch.setattr(cli_main, "_sharing_confirmable", lambda: present)


def test_turning_sharing_on_needs_a_person_to_confirm(monkeypatch):
    """The question must not hand the agent the command that grants consent:
    an agent with a shell could run it without asking anyone.  With nobody
    at a terminal to confirm, it refuses and records nothing."""
    _ask(monkeypatch)
    _a_person_at_the_terminal(monkeypatch, present=False)
    result = _cli("on")
    assert result.exit_code == 1
    assert sharing_consent.stored_answer() is None
    assert _telemetry_enabled() is False


def test_a_person_who_declines_the_confirmation_shares_nothing(monkeypatch):
    _ask(monkeypatch)
    _a_person_at_the_terminal(monkeypatch)
    from kiln.cli.main import cli

    result = CliRunner().invoke(cli, ["sharing", "on"], input="n\n")
    assert sharing_consent.stored_answer() is None
    assert community_sharing_enabled() is False, result.output


def test_sharing_on_and_off_are_remembered(monkeypatch):
    _ask(monkeypatch)
    _a_person_at_the_terminal(monkeypatch)
    from kiln.cli.main import cli

    result = CliRunner().invoke(cli, ["sharing", "on"], input="y\n")
    assert result.exit_code == 0, result.output
    assert sharing_consent.stored_answer() is True
    assert _telemetry_enabled() is True
    result = _cli("off")
    assert result.exit_code == 0, result.output
    assert sharing_consent.stored_answer() is False
    assert community_sharing_enabled() is False


def _sharing_on(monkeypatch, typed: str):
    _a_person_at_the_terminal(monkeypatch)
    from kiln.cli.main import cli

    return CliRunner().invoke(cli, ["sharing", "on"], input=typed)


def _shares() -> tuple[bool, bool]:
    return community_sharing_enabled(), _telemetry_enabled()


@pytest.mark.parametrize(("typed", "shares", "said"), [
    ("n\n", False, "Sharing is off."),
    ("y\n", True, "Sharing is on. Thank you"),
    ("\nn\n", False, "Sharing is off."),  # Enter alone is no answer
])
def test_where_sharing_is_on_it_says_so_and_a_no_turns_it_off(monkeypatch, typed, shares, said):
    """A default install shares already: the person reads that, and their
    answer is what happens."""
    result = _sharing_on(monkeypatch, typed)
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Sharing is on now on this computer.\n")
    assert sharing_nudge.WHAT_IS_SHARED in result.output
    assert "It is off until you turn it on" not in result.output
    assert said in result.output
    assert _shares() == (shares, shares) and sharing_consent.stored_answer() is shares


def test_where_sharing_is_on_an_answer_never_given_changes_nothing(monkeypatch):
    result = _sharing_on(monkeypatch, "")
    assert result.exit_code != 0
    assert _shares() == (True, True) and sharing_consent.stored_answer() is None


@pytest.mark.parametrize("why_off", ["asks_first", "said_no"])
@pytest.mark.parametrize(("typed", "shares"), [("n\n", False), ("\n", False), ("y\n", True)])
def test_where_sharing_is_off_it_says_so_and_only_a_yes_turns_it_on(monkeypatch, why_off, typed, shares):
    if why_off == "asks_first":
        _ask(monkeypatch)
    else:
        sharing_consent.record_answer(False, via="test")
    result = _sharing_on(monkeypatch, typed)
    assert result.exit_code == 0, result.output
    assert result.output.startswith("Sharing is off now on this computer.\n")
    assert sharing_nudge.WHAT_IS_SHARED in result.output
    assert ("Sharing stays off." in result.output) is (not shares)
    assert _shares() == (shares, shares)


def test_sharing_that_is_partly_on_says_which_part_and_a_no_stops_it(monkeypatch):
    monkeypatch.setenv(sharing_consent.COMMUNITY_ENV, "false")
    result = _sharing_on(monkeypatch, "n\n")
    assert "print results are off and the daily usage report is on." in result.output.splitlines()[0]
    assert _shares() == (False, False)


def test_a_yes_a_setting_overrides_is_not_said_to_be_on(monkeypatch):
    for var in _ENVS:
        monkeypatch.setenv(var, "false")
    result = _sharing_on(monkeypatch, "y\n")
    assert "a setting on this computer keeps some of it off" in result.output
    assert "Sharing is on" not in result.output and _shares() == (False, False)


def test_the_chat_question_is_the_description_and_that_it_is_off():
    assert sharing_nudge.QUESTION == f"{sharing_nudge.WHAT_IS_SHARED} It is off until you turn it on."


def test_the_choice_works_before_the_terms_are_accepted(monkeypatch):
    """Saying no to sharing is a privacy choice and sends nothing; a fresh
    install's terms step must not stand in front of it."""
    from kiln.cli import main as cli_main

    assert "sharing" in cli_main._TERMS_GATE_EXEMPT
    monkeypatch.setattr("kiln.terms.is_current", lambda *a, **k: False)
    monkeypatch.setattr(
        cli_main, "_enforce_terms_gate",
        lambda: (_ for _ in ()).throw(AssertionError("terms gate ran")),
    )
    result = _cli("off")
    assert result.exit_code == 0, result.output
    assert sharing_consent.stored_answer() is False


def test_status_says_why_when_the_environment_overrides(monkeypatch):
    sharing_consent.record_answer(True, via="test")
    monkeypatch.setenv(sharing_consent.TELEMETRY_ENV, "false")
    result = _cli("status")
    assert result.exit_code == 0, result.output
    assert sharing_consent.TELEMETRY_ENV in result.output


# --- asked once, through the agent ---------------------------------------


def test_ask_mode_attaches_the_question_once_ever(monkeypatch):
    _ask(monkeypatch)
    monkeypatch.setenv("KILN_CLI", "uvx --from kiln3d==9.9.9 kiln")
    first = _Result({"success": True, "designs": []})
    sharing_nudge._attach(first, None, "list_designs")
    block = first.structuredContent[sharing_nudge.RESULT_KEY]
    assert block["person_runs"] == "uvx --from kiln3d==9.9.9 kiln sharing on"
    assert "turn_on" not in block
    assert "do not run it for them" in block["note"].lower()
    assert first.structuredContent["success"] is True

    # A later result in this process, and a later process, never ask again.
    second = _Result({"success": True})
    sharing_nudge._attach(second, None, "list_designs")
    assert sharing_nudge.RESULT_KEY not in second.structuredContent
    sharing_nudge._reset_for_tests()
    third = _Result({"success": True})
    sharing_nudge._attach(third, None, "list_designs")
    assert sharing_nudge.RESULT_KEY not in third.structuredContent


def test_the_question_names_what_the_daily_report_carries():
    """A wording that says only "a daily report of Kiln's version, your
    printer models and counts" and "no account details" understates a report
    that also carries an anonymous install number, the system type,
    firmware, the AI app and whether the install is signed in."""
    q = sharing_nudge.QUESTION.lower()
    for fact in ("install number", "system type", "firmware", "ai app", "signed in"):
        assert fact in q, fact
    assert "account details" not in q


def test_the_question_names_only_what_a_print_result_carries():
    """The question lists the fields a shared print result has, so every
    field it names is one :func:`shared_print_record` can send, and it never
    offers to share something about the part."""
    from kiln.community_sync import SHARED_PRINT_FIELDS

    q = sharing_nudge.QUESTION.lower()
    for said, field in (
        ("printer model", "printer_model"),
        ("material", "material"),
        ("nozzle size", "nozzle_diameter_mm"),
        ("how each print went", "outcome"),
    ):
        assert said in q, said
        assert field in SHARED_PRINT_FIELDS, field
    assert "signature" not in q
    assert "settings" not in q
    assert "their shape" in q


def test_no_question_on_a_default_install():
    r = _Result({"success": True})
    sharing_nudge._attach(r, None, "list_designs")
    assert sharing_nudge.RESULT_KEY not in r.structuredContent


def test_no_question_once_answered(monkeypatch):
    _ask(monkeypatch)
    sharing_consent.record_answer(False, via="test")
    r = _Result({"success": True})
    sharing_nudge._attach(r, None, "list_designs")
    assert sharing_nudge.RESULT_KEY not in r.structuredContent


def test_no_question_on_a_failure(monkeypatch):
    _ask(monkeypatch)
    r = _Result({"success": False, "error": "x"})
    sharing_nudge._attach(r, None, "list_designs")
    assert sharing_nudge.RESULT_KEY not in r.structuredContent
    ok = _Result({"success": True})
    sharing_nudge._attach(ok, None, "list_designs")
    assert sharing_nudge.RESULT_KEY in ok.structuredContent


def test_no_question_on_the_hosted_server(monkeypatch):
    _ask(monkeypatch)
    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
    r = _Result({"success": True})
    sharing_nudge._attach(r, None, "list_designs")
    assert sharing_nudge.RESULT_KEY not in r.structuredContent


def test_the_question_is_wired_into_the_server():
    """A nudge nobody installs is the same as no nudge."""
    import inspect

    from kiln import server

    assert "sharing_nudge.install(mcp)" in inspect.getsource(server)
