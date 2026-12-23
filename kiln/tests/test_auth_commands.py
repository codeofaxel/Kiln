"""Tests for ``kiln.cli.auth_commands`` — the ``kiln signin`` / ``signout``
/ ``whoami`` / ``pair`` device-code + pairing flow that ships in the
public CLI.

These tests cover the local-only surface of the commands:
registration, the logout/whoami code paths that don't hit the network,
and the 0600 permissions guarantee on the token file.  The server-side
device-flow endpoints and the LicenseManager's consumption of the
written tokens are covered by the kiln-pro test suite
(``tests/test_device_auth_flow.py``) since those components live there.
"""
from __future__ import annotations

import json
import os

import pytest


# =====================================================================
# CLI: register_auth_cli
# =====================================================================


class TestRegisterAuthCli:
    """The CLI registration hook must install the four device-flow /
    pairing commands at the top level, and must relocate any
    pre-existing top-level ``login`` command (a legacy
    identity-linking flow, if ever present) under
    ``kiln identity login`` so the OAuth device flow owns the
    first-run ``login`` name."""

    def test_installs_five_commands(self):
        import click
        from kiln.cli.auth_commands import register_auth_cli

        g = click.Group("kiln")
        register_auth_cli(g)
        assert set(g.commands.keys()) >= {
            "login",
            "logout",
            "whoami",
            "pair",
            "link",
            "invite",  # deprecated alias for `link`; hidden, kept one release.
        }

    def test_imports_match_registered_names(self):
        """The five @click.command callables should be importable by
        name directly for external wiring (tests, docs, alt entry
        points)."""
        from kiln.cli.auth_commands import (
            auth_link,
            auth_login,
            auth_logout,
            auth_pair,
            auth_whoami,
        )
        # Canonical click names (match the web workshop + MCP tools).
        # `login` / `logout` stay reachable as aliases via register_auth_cli.
        # `invite` stays reachable as a deprecation alias for `link`.
        assert auth_login.name == "signin"
        assert auth_logout.name == "signout"
        assert auth_whoami.name == "whoami"
        assert auth_pair.name == "pair"
        assert auth_link.name == "link"

    def test_login_alias_points_to_auth_signin(self):
        # `kiln login` must be the backcompat alias for our OAuth
        # signin command — NOT kiln-pro's identity-linking command
        # (which now lives at `kiln identity link`).  If this invariant
        # breaks, users typing `kiln login` will suddenly hit a
        # completely different flow.
        import click
        from kiln.cli.auth_commands import register_auth_cli, auth_login

        g = click.Group("kiln")
        register_auth_cli(g)

        assert "login" in g.commands, "backcompat `kiln login` alias missing"
        assert g.commands["login"] is auth_login, (
            "`kiln login` must alias auth_login (OAuth signin), not some "
            "other command"
        )
        assert "signin" in g.commands
        assert g.commands["signin"] is auth_login

    def test_does_not_touch_identity_group(self):
        # Regression guard: the old register_auth_cli popped a
        # top-level `login` and relocated it into the `identity` group
        # to clear the name for OAuth.  kiln-pro now registers its
        # identity-linking command natively as `kiln identity link`,
        # so register_auth_cli must NOT mutate the identity group.
        import click
        from kiln.cli.auth_commands import register_auth_cli

        g = click.Group("kiln")
        identity_group = click.Group("identity")

        @identity_group.command("link")
        def pro_identity_link():
            pass

        g.add_command(identity_group)
        register_auth_cli(g)

        # identity group is intact.
        assert "link" in identity_group.commands
        assert identity_group.commands["link"] is pro_identity_link
        # No stray `login` got relocated in.
        assert "login" not in identity_group.commands


# =====================================================================
# CLI: `kiln login --provider <X>` redirect hint
# =====================================================================


class TestLoginProviderHint:
    """`kiln login --provider github` is the natural wrong guess —
    account sign-in (this command) vs. linking a GitHub identity for
    signing design releases (`kiln identity link`) are different things.
    Instead of Click's bare "No such option: --provider", the command
    catches it and redirects to the right place, exiting non-zero
    WITHOUT starting a device flow.  Plain `kiln login` is unchanged."""

    def test_provider_flag_redirects_instead_of_no_such_option(self, monkeypatch):
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        # If the redirect failed to short-circuit, the command would try
        # to start the device flow — explode loudly so a regression that
        # silently hit the network can't pass.
        def _explode(*a, **k):  # pragma: no cover - must never be reached
            raise AssertionError("device flow started despite --provider")

        monkeypatch.setattr(auth_commands, "_http_post", _explode)

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["login", "--provider", "github"])

        # Non-zero exit, but NOT Click's bare "No such option" failure.
        assert r.exit_code != 0
        assert "No such option" not in r.output
        # It says what to run instead, and never names a command a plain
        # install does not have.
        assert "kiln signin" in r.output
        assert "kiln identity" not in r.output

    def test_provider_flag_message_goes_to_stderr(self, monkeypatch):
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        monkeypatch.setattr(
            auth_commands, "_http_post",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("device flow started despite --provider")
            ),
        )

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["login", "--provider", "github"])

        # The hint is operator guidance, not pipeable output — stderr only,
        # so `kiln login | ...` stays clean.
        assert "kiln signin" in r.stderr and "kiln identity" not in r.stderr
        assert r.stdout == ""

    def test_provider_flag_is_hidden_from_help(self):
        import click
        from click.testing import CliRunner
        from kiln.cli.auth_commands import register_auth_cli

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["login", "--help"])
        assert r.exit_code == 0, r.output
        # Hidden so docs + --help advertise only the real flags.
        assert "--provider" not in r.output
        assert "--no-browser" in r.output
        assert "--timeout" in r.output

    def test_plain_login_is_unchanged(self, auth_home, monkeypatch):
        """No `--provider` → the redirect branch never fires and the
        device flow runs exactly as before.  We stub the network so the
        flow completes locally and assert it actually went through.

        `auth_home` redirects ~/.kiln so the success path's token write
        lands in a temp dir, never the developer's real session."""
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        calls: list[str] = []

        def fake_post(path, payload, *, bearer=None, timeout=15.0):
            calls.append(path)
            if path.endswith("/device/start"):
                return {
                    "success": True,
                    "device_code": "dev-123",
                    "user_code": "WXYZ-1234",
                    "verification_uri": "https://app.kiln3d.com/auth/device",
                    "interval": 1,
                    "expires_in": 900,
                }
            # poll → immediate success so the flow terminates without sleeping
            # on a real network.
            return {
                "status": "success",
                "access_token": "tok",
                "refresh_token": "ref",
                "email": "a@example.com",
                "tier": "free",
                "auth_uid": "uid-1",
                "has_entitlement": False,
            }

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)
        # Don't pop a real browser open during the test.
        monkeypatch.setattr(auth_commands.run_program, "open_url", lambda *a, **k: False)

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["login", "--no-browser"])

        assert r.exit_code == 0, r.output
        # The device flow was exercised — start THEN poll — proving the
        # `--provider` addition didn't divert the normal path.
        assert any(p.endswith("/device/start") for p in calls)
        assert any(p.endswith("/device/poll") for p in calls)
        assert "You’re in" in r.stdout


# =====================================================================
# CLI: the sign-in poll outlives a network blip
# =====================================================================
#
# A single dropped connection minutes into the poll must not end `kiln signin`
# with "is the server up?" and throw away a device code the person is about to
# claim while the server has answered every request.  The poll rides that
# out: retry with a growing
# but capped wait, say something only after a few misses in a row, and give up
# only at the flow's own deadline or after minutes without a single answer.


class _FakeClock:
    """A clock the poll loop reads and advances by sleeping, so an outage of
    minutes plays out in milliseconds and the deadline math stays real."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


_START_OK = {
    "success": True,
    "device_code": "dev-123",
    "user_code": "WXYZ-1234",
    "verification_uri": "https://app.kiln3d.com/auth/device",
    "interval": 2,
    "expires_in": 900,
}

_POLL_SUCCESS = {
    "status": "success",
    "access_token": "tok",
    "refresh_token": "ref",
    "email": "a@example.com",
    "tier": "free",
    "auth_uid": "uid-1",
    "has_entitlement": False,
}


@pytest.fixture
def signin_cli(auth_home, monkeypatch):
    """A `kiln login` wired to a fake clock and no browser; returns a runner
    that takes the poll's answers in order (an exception instance is raised)."""
    import click
    from click.testing import CliRunner
    from kiln.cli import auth_commands
    from kiln.cli.auth_commands import register_auth_cli

    clock = _FakeClock()
    monkeypatch.setattr(auth_commands, "time", clock)
    monkeypatch.setattr(auth_commands.run_program, "open_url", lambda *a, **k: False)
    # The sign-in's own follow-ups (the Terms hand-over and the account
    # agreement pull) are not what these tests are about and must not reach
    # out over the network.
    monkeypatch.setattr("kiln.terms.sync_to_account", lambda **k: False)
    monkeypatch.setattr("kiln.terms.is_current", lambda *a, **k: True)

    def run(poll_answers, *, timeout: int | None = None):
        answers = list(poll_answers)
        polls = {"n": 0}

        def fake_post(path, payload, *, bearer=None, timeout=15.0):
            if path.endswith("/device/start"):
                return dict(_START_OK)
            polls["n"] += 1
            # The last answer repeats so a "down for good" script never
            # runs out before the loop gives up.
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(answer, BaseException):
                raise answer
            return dict(answer)

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)
        g = click.Group("kiln")
        register_auth_cli(g)
        args = ["login", "--no-browser"]
        if timeout is not None:
            args += ["--timeout", str(timeout)]
        result = CliRunner().invoke(g, args)
        return result, polls["n"], clock

    return run


def _unreachable():
    from kiln.cli.auth_commands import _ApiUnavailable

    return _ApiUnavailable("Could not reach Kiln API at https://api.kiln3d.com — is the server up?")


class TestSigninPollRidesOutOutages:

    def test_one_dropped_tick_is_retried_and_the_signin_completes(self, signin_cli):
        result, polls, clock = signin_cli([_unreachable(), _POLL_SUCCESS])

        assert result.exit_code == 0, result.output
        assert "You’re in" in result.stdout
        assert polls == 2
        # One miss is a blip nobody needs to hear about.
        assert "Lost contact" not in result.output

    def test_the_wait_grows_after_misses_and_is_capped(self, signin_cli):
        from kiln.cli.auth_commands import _POLL_OUTAGE_MAX_WAIT_S

        # Six misses span 88 s of outage: long enough to reach the cap, short
        # of the give-up window.
        misses = [_unreachable()] * 6
        result, polls, clock = signin_cli([*misses, _POLL_SUCCESS])

        assert result.exit_code == 0, result.output
        assert polls == 7
        # interval, then doubling: 2, 4, 8, 16, 30, 30, 30 -- never above the
        # cap, and never below the flow's own interval.
        assert clock.sleeps[0] == 2
        assert clock.sleeps[1:4] == [4, 8, 16]
        assert max(clock.sleeps) == _POLL_OUTAGE_MAX_WAIT_S
        assert "Lost contact with Kiln" in result.output
        assert "Back in touch" in result.output

    def test_the_notice_waits_for_a_few_misses_in_a_row(self, signin_cli):
        from kiln.cli.auth_commands import _POLL_OUTAGE_NOTICE_AFTER

        misses = [_unreachable()] * (_POLL_OUTAGE_NOTICE_AFTER - 1)
        result, polls, clock = signin_cli([*misses, _POLL_SUCCESS])

        assert result.exit_code == 0, result.output
        assert "Lost contact" not in result.output

    def test_a_pending_answer_resets_the_outage(self, signin_cli):
        """Contact regained resets both the wait and the give-up clock, so a
        flaky link that still answers now and then never trips the give-up."""
        pending = {"status": "pending"}
        script = [_unreachable(), _unreachable(), pending, _unreachable(), _unreachable(), pending, _POLL_SUCCESS]
        result, polls, clock = signin_cli(script)

        assert result.exit_code == 0, result.output
        assert polls == 7
        # After each pending answer the wait is back to the flow's interval.
        assert clock.sleeps[3] == 2
        assert clock.sleeps[6] == 2

    def test_servers_down_for_minutes_gives_up_with_a_clear_message(self, signin_cli, monkeypatch):
        from kiln.cli import auth_commands

        stages: list[str] = []
        monkeypatch.setattr(auth_commands, "_record_signin_stage", stages.append)

        result, polls, clock = signin_cli([_unreachable()])

        assert result.exit_code == 1
        assert "about two minutes" in result.output
        assert "kiln signin" in result.output
        assert "is the server up" not in result.output
        # It kept trying for the outage window before giving up, well short
        # of the device code's own fifteen-minute life.
        assert polls > 3
        outage = clock.now - 1_000.0
        assert auth_commands._POLL_OUTAGE_GIVE_UP_S <= outage < 900
        assert "poll_unreachable" in stages
        assert "timed_out" not in stages

    def test_the_flows_own_deadline_still_wins_during_an_outage(self, signin_cli):
        result, polls, clock = signin_cli([_unreachable()], timeout=30)

        assert result.exit_code == 1
        assert "timed out" in result.output.lower()
        # It says the servers were out of reach, not that the browser was slow.
        assert "out of reach" in result.output
        assert clock.now - 1_000.0 >= 30

    def test_a_plain_timeout_does_not_blame_the_servers(self, signin_cli):
        result, polls, clock = signin_cli([{"status": "pending"}], timeout=30)

        assert result.exit_code == 1
        assert "timed out" in result.output.lower()
        assert "out of reach" not in result.output

    def test_other_failures_still_end_the_signin_at_once(self, signin_cli):
        """Only "could not reach" is retried.  Anything else the API says is a
        verdict, and asking again would not change it."""
        import click

        result, polls, clock = signin_cli([click.ClickException("Kiln API returned non-JSON for /api/auth/device/poll: <html>")])

        assert result.exit_code == 1
        assert polls == 1
        assert "non-JSON" in result.output

    def test_a_start_that_cannot_reach_the_server_fails_fast(self, auth_home, monkeypatch):
        """The first request keeps failing fast: a server that is down is
        better said at once than discovered after a wait."""
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        clock = _FakeClock()
        monkeypatch.setattr(auth_commands, "time", clock)

        def fake_post(path, payload, *, bearer=None, timeout=15.0):
            raise _unreachable()

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)
        g = click.Group("kiln")
        register_auth_cli(g)
        result = CliRunner().invoke(g, ["login", "--no-browser"])

        assert result.exit_code == 1
        assert "is the server up" in result.output
        assert clock.sleeps == []


class TestHttpPostUnavailable:
    """``_http_post`` names the retriable failures with one exception type and
    keeps every other caller's behavior: it is still a ClickException."""

    def test_connection_error_is_api_unavailable(self, monkeypatch):
        import click
        import requests
        from kiln.cli import auth_commands

        def boom(*a, **k):
            raise requests.exceptions.ConnectionError("refused")

        monkeypatch.setattr(requests, "post", boom)
        with pytest.raises(auth_commands._ApiUnavailable) as exc:
            auth_commands._http_post("/api/auth/device/poll", {})
        assert isinstance(exc.value, click.ClickException)
        assert "Kiln couldn't reach its servers" in str(exc.value)
        assert isinstance(exc.value.__cause__, requests.exceptions.ConnectionError)

    def test_timeout_is_api_unavailable(self, monkeypatch):
        import requests
        from kiln.cli import auth_commands

        def boom(*a, **k):
            raise requests.exceptions.Timeout("slow")

        monkeypatch.setattr(requests, "post", boom)
        with pytest.raises(auth_commands._ApiUnavailable):
            auth_commands._http_post("/api/auth/device/poll", {})

    def test_5xx_is_api_unavailable(self, monkeypatch):
        import requests
        from kiln.cli import auth_commands

        class _Resp:
            status_code = 502
            text = "bad gateway"

            def json(self):
                return {}

        monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp())
        with pytest.raises(auth_commands._ApiUnavailable):
            auth_commands._http_post("/api/auth/device/poll", {})

    def test_a_reset_mid_body_is_api_unavailable(self, monkeypatch):
        """A connection reset partway through the response (seen on Windows)
        arrives as ChunkedEncodingError, which is neither a ConnectionError
        nor a Timeout; it must still be a retriable failure, never a raw
        traceback out of the poll loop."""
        import requests
        from kiln.cli import auth_commands

        def boom(*a, **k):
            raise requests.exceptions.ChunkedEncodingError("reset mid-body")

        monkeypatch.setattr(requests, "post", boom)
        with pytest.raises(auth_commands._ApiUnavailable) as exc:
            auth_commands._http_post("/api/auth/device/poll", {})
        assert "dropped before Kiln got an answer" in str(exc.value)
        assert isinstance(exc.value.__cause__, requests.exceptions.ChunkedEncodingError)


# =====================================================================
# CLI: a sign-in brings the account's Terms agreement onto this machine
# =====================================================================


def test_signin_pulls_the_accounts_terms_agreement(auth_home, monkeypatch):
    """Right after a sign-in lands, the account is asked (past the recheck
    throttle) whether it already agreed to the Terms, so the next command
    never shows them to a person who accepted on another device."""
    import click
    from click.testing import CliRunner
    from kiln.cli import auth_commands
    from kiln.cli.auth_commands import register_auth_cli

    seen: list[dict] = []
    monkeypatch.setattr("kiln.terms.sync_to_account", lambda **k: False)
    monkeypatch.setattr("kiln.terms.is_current", lambda *a, **k: seen.append(k) or True)
    monkeypatch.setattr(auth_commands.run_program, "open_url", lambda *a, **k: False)
    monkeypatch.setattr(auth_commands.time, "sleep", lambda s: None)

    def fake_post(path, payload, *, bearer=None, timeout=15.0):
        if path.endswith("/device/start"):
            return dict(_START_OK)
        return dict(_POLL_SUCCESS)

    monkeypatch.setattr(auth_commands, "_http_post", fake_post)
    g = click.Group("kiln")
    register_auth_cli(g)
    result = CliRunner().invoke(g, ["login", "--no-browser"])

    assert result.exit_code == 0, result.output
    assert seen == [{"force_server": True}]


def test_a_completed_signin_clears_the_lapsed_verdict(auth_home, monkeypatch):
    """A sign-in replaces the token file outright, so the server's earlier
    refusal (the ``refresh_rejected_at`` stamp) is gone and the terms gate no
    longer takes the "run kiln signin" path.  Pinned so a future merge-style
    token write cannot carry the stale verdict across a fresh sign-in."""
    import click
    from click.testing import CliRunner
    from kiln.cli import auth_commands
    from kiln.cli.auth_commands import register_auth_cli
    from kiln.terms import lapsed_account_signin

    (auth_home / ".kiln").mkdir(exist_ok=True)
    (auth_home / ".kiln" / "auth_tokens.json").write_text(json.dumps({
        "email": "maker@example.com",
        "access_token": "expired.jwt.token",
        "refresh_rejected_at": "2026-10-19T02:36:31Z",
    }))
    assert lapsed_account_signin() != ""  # the gate would send them to sign in

    monkeypatch.setattr("kiln.terms.sync_to_account", lambda **k: False)
    monkeypatch.setattr("kiln.terms.is_current", lambda *a, **k: True)
    monkeypatch.setattr(auth_commands.run_program, "open_url", lambda *a, **k: False)
    monkeypatch.setattr(auth_commands.time, "sleep", lambda s: None)

    def fake_post(path, payload, *, bearer=None, timeout=15.0):
        if path.endswith("/device/start"):
            return dict(_START_OK)
        return dict(_POLL_SUCCESS)

    monkeypatch.setattr(auth_commands, "_http_post", fake_post)
    g = click.Group("kiln")
    register_auth_cli(g)
    result = CliRunner().invoke(g, ["login", "--no-browser"])

    assert result.exit_code == 0, result.output
    assert lapsed_account_signin() == ""
    written = json.loads((auth_home / ".kiln" / "auth_tokens.json").read_text())
    assert "refresh_rejected_at" not in written
    assert written["email"] == "a@example.com"


def test_pair_pulls_the_accounts_terms_agreement(auth_home, monkeypatch):
    import click
    from click.testing import CliRunner
    from kiln.cli import auth_commands
    from kiln.cli.auth_commands import register_auth_cli

    seen: list[dict] = []
    monkeypatch.setattr("kiln.terms.sync_to_account", lambda **k: False)
    monkeypatch.setattr("kiln.terms.is_current", lambda *a, **k: seen.append(k) or True)
    monkeypatch.setattr(auth_commands, "_http_post", lambda *a, **k: {"success": True, **_POLL_SUCCESS})
    monkeypatch.setattr(auth_commands, "_http_get", lambda *a, **k: (200, {}))
    g = click.Group("kiln")
    register_auth_cli(g)
    result = CliRunner().invoke(g, ["pair", "KLN-ABCD-EFGH", "--client", "Terminal"])

    assert result.exit_code == 0, result.output
    assert seen == [{"force_server": True}]


# =====================================================================
# CLI: logout / whoami (no network required)
# =====================================================================


@pytest.fixture
def auth_home(tmp_path, monkeypatch):
    """Redirect ~/.kiln/ to an isolated temp dir so tests don't touch
    the developer's real token file."""
    monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path))
    yield tmp_path


class TestLogoutAndWhoami:
    def test_logout_when_not_signed_in(self, auth_home):
        import click
        from click.testing import CliRunner
        from kiln.cli.auth_commands import register_auth_cli

        g = click.Group("kiln")
        register_auth_cli(g)
        runner = CliRunner()
        r = runner.invoke(g, ["logout"])
        assert r.exit_code == 0
        assert "weren't signed in" in r.output.lower()

    def test_logout_deletes_token_file(self, auth_home):
        import click
        from click.testing import CliRunner
        from kiln.cli.auth_commands import register_auth_cli

        # Drop a fake token file that logout should delete.
        (auth_home / ".kiln").mkdir(mode=0o700)
        token_path = auth_home / ".kiln" / "auth_tokens.json"
        token_path.write_text(json.dumps({"access_token": "x"}))

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["logout"])
        assert r.exit_code == 0
        assert not token_path.exists()

    def test_logout_forgets_the_served_motion_plans(self, auth_home, monkeypatch):
        """Plans served to the signed-in account leave with it."""
        import click
        from click.testing import CliRunner
        from kiln.cli.auth_commands import register_auth_cli

        (auth_home / ".kiln").mkdir(mode=0o700)
        (auth_home / ".kiln" / "auth_tokens.json").write_text(json.dumps({"access_token": "x"}))
        forgotten = []
        monkeypatch.setattr("kiln.printers.motion_plan_cache.forget_all", lambda: forgotten.append(True) or 1)
        g = click.Group("kiln")
        register_auth_cli(g)
        assert CliRunner().invoke(g, ["logout"]).exit_code == 0
        assert forgotten == [True]

    def test_whoami_without_token_fails(self, auth_home):
        import click
        from click.testing import CliRunner
        from kiln.cli.auth_commands import register_auth_cli

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["whoami"])
        assert r.exit_code != 0
        assert "not signed in" in r.output.lower()

    def test_token_file_perms_are_0600(self, auth_home, monkeypatch):
        """Writing tokens lands at ~/.kiln/auth_tokens.json with 0600."""
        from kiln.cli import auth_commands

        auth_commands._write_tokens({"access_token": "abc"})
        path = auth_commands._tokens_path()
        assert path.exists()
        # The 0600 bits are POSIX-only.  Windows has no group/other
        # permission concept — os.chmod only toggles the read-only
        # attribute — so ``st_mode & 0o777`` always reports 0o666 there.
        # Assert the bits only where they are meaningful.
        if os.name != "nt":
            perms = os.stat(path).st_mode & 0o777
            assert perms == 0o600, f"expected 0600 perms, got 0o{perms:o}"


# =====================================================================
# CLI: link (no network required for the happy-path stubbing)
# =====================================================================


class TestLink:
    """``kiln link`` — CLI-initiated pairing.  The happy-path hits the
    network, but the "not signed in" failure mode is purely local and
    worth pinning: ships a clear message pointing at ``kiln signin``
    instead of a cryptic 401.

    ``kiln invite`` is a deprecated alias, exercised in
    ``TestInviteDeprecationAlias`` below.
    """

    def test_link_without_saved_session_fails_clearly(self, auth_home):
        import click
        from click.testing import CliRunner
        from kiln.cli.auth_commands import register_auth_cli

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["link"])
        assert r.exit_code != 0
        # The error message must guide the user back to `kiln signin`
        # (and NOT mention `kiln pair`, which would confuse someone
        # whose first step is just signing in).
        out = r.output.lower()
        assert "not signed in" in out
        assert "kiln signin" in out

    def test_link_with_empty_access_token_fails_clearly(self, auth_home):
        """A token file that exists but has an empty access_token
        (a bad pairing that wrote partial tokens) is treated the same
        as "no session" — fail before trying to POST the empty bearer
        to the API."""
        import json as _json
        import click
        from click.testing import CliRunner
        from kiln.cli.auth_commands import register_auth_cli

        (auth_home / ".kiln").mkdir(mode=0o700, exist_ok=True)
        (auth_home / ".kiln" / "auth_tokens.json").write_text(
            _json.dumps({"access_token": ""})
        )

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["link"])
        assert r.exit_code != 0
        assert "not signed in" in r.output.lower()

    def test_link_success_prints_code_and_url(self, auth_home, monkeypatch):
        """Happy path: with a valid saved session and a mocked server
        response, `kiln link` prints the code + verification URL so
        the user can type it into a browser tab.  The code is the
        hero of the output."""
        import json as _json
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        # Seed a valid saved session.
        (auth_home / ".kiln").mkdir(mode=0o700, exist_ok=True)
        (auth_home / ".kiln" / "auth_tokens.json").write_text(
            _json.dumps({
                "access_token": "fake-access-token",
                "refresh_token": "fake-refresh-token",
            })
        )

        # Mock the server response.  The invite endpoint returns a
        # short code + absolute expiration + the verify URL the
        # browser should visit.
        captured: dict = {}

        def fake_post(path, body, *, bearer=None, timeout=15.0):
            captured["path"] = path
            captured["body"] = body
            captured["bearer"] = bearer
            return {
                "success": True,
                "code": "KLN-ABCD-EFGH",
                "expires_at": "2099-01-01T00:10:00Z",
                "verify_url": "https://app.kiln3d.com/settings/agent",
            }

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["link"])
        assert r.exit_code == 0, r.output

        # The bearer MUST be forwarded so the server can resolve the
        # user; the refresh_token is in the body so the browser-side
        # claim can outlive the short-lived access_token.
        assert captured["path"] == "/api/auth/pairing/invite"
        assert captured["bearer"] == "fake-access-token"
        # ``client_name`` is always present (post-migration-028); the
        # auto-detector fills it when no --client flag is supplied.
        # The test harness' env may carry CLAUDE_CODE_* or similar
        # signals, so we assert shape + refresh_token, not an exact
        # value for client_name.
        assert captured["body"].get("refresh_token") == "fake-refresh-token"
        assert "client_name" in captured["body"]

        out = r.output
        assert "KLN-ABCD-EFGH" in out
        assert "app.kiln3d.com/settings/agent" in out

    def test_link_json_mode_emits_raw_server_body(self, auth_home, monkeypatch):
        """`kiln link --json` pipes the raw server body for scripts,
        so an automation can parse the code without screen-scraping
        the human-facing output."""
        import json as _json
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        (auth_home / ".kiln").mkdir(mode=0o700, exist_ok=True)
        (auth_home / ".kiln" / "auth_tokens.json").write_text(
            _json.dumps({"access_token": "tok", "refresh_token": "ref"})
        )

        body = {
            "success": True,
            "code": "KLN-WXYZ-1234",
            "expires_at": "2099-01-01T00:10:00Z",
            "verify_url": "https://app.kiln3d.com/settings/agent",
        }
        monkeypatch.setattr(
            auth_commands, "_http_post",
            lambda path, payload, *, bearer=None, timeout=15.0: body,
        )

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["link", "--json"])
        assert r.exit_code == 0, r.output
        # Click 8.2+ keeps stdout and stderr separate in CliRunner
        # results — ``r.stdout`` alone is parseable JSON.  That
        # mirrors the real `kiln link --json | jq ...` pipe, where
        # stderr status lines must not contaminate the payload.
        parsed = _json.loads(r.stdout)
        assert parsed == body


# =====================================================================
# CLI: invite (deprecated alias for link)
# =====================================================================


class TestInviteDeprecationAlias:
    """``kiln invite`` is the original name for what is now ``kiln link``.
    It survives as a hidden alias so existing scripts and muscle memory
    keep working.  The alias prints a stderr deprecation warning AND
    forwards every flag to ``auth_link`` unchanged."""

    def test_invite_alias_forwards_to_link(self, auth_home, monkeypatch):
        """`kiln invite` should mint a code via the SAME server endpoint
        as `kiln link`, with the SAME bearer + body shape.  Functionally
        indistinguishable from the canonical command.
        """
        import json as _json
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        (auth_home / ".kiln").mkdir(mode=0o700, exist_ok=True)
        (auth_home / ".kiln" / "auth_tokens.json").write_text(
            _json.dumps({
                "access_token": "tok",
                "refresh_token": "ref",
            })
        )

        captured: dict = {}

        def fake_post(path, body, *, bearer=None, timeout=15.0):
            captured["path"] = path
            captured["body"] = body
            captured["bearer"] = bearer
            return {
                "success": True,
                "code": "KLN-DEPR-ALIA",
                "expires_at": "2099-01-01T00:10:00Z",
                "verify_url": "https://app.kiln3d.com/settings/agent",
            }

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["invite"])
        assert r.exit_code == 0, r.output

        # Forwarded to the same endpoint with the same bearer.
        assert captured["path"] == "/api/auth/pairing/invite"
        assert captured["bearer"] == "tok"

        # Deprecation warning must surface (humans running interactively
        # see the rename hint).  Click ≥8.2 separates stdout/stderr in
        # CliRunner by default; we check the combined output here so the
        # test works on the click version actually installed.
        full = (r.output or "").lower()
        assert "kiln invite" in full
        assert "kiln link" in full
        assert "renamed" in full or "deprecat" in full

        # The code still surfaces — the alias is functionally
        # transparent to scripts that screen-scrape it.
        assert "KLN-DEPR-ALIA" in (r.output or "")

    def test_invite_alias_forwards_client_flag(self, auth_home, monkeypatch):
        """``kiln invite --client Cursor`` must reach the server with
        ``client_name = "Cursor"`` exactly as ``kiln link --client Cursor``
        does.  The deprecation warning prints, but the flag round-trips."""
        import json as _json
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        (auth_home / ".kiln").mkdir(mode=0o700, exist_ok=True)
        (auth_home / ".kiln" / "auth_tokens.json").write_text(
            _json.dumps({"access_token": "tok", "refresh_token": "ref"})
        )

        captured: dict = {}

        def fake_post(path, body, *, bearer=None, timeout=15.0):
            captured["body"] = body
            return {
                "success": True,
                "code": "KLN-FLAG-FRWD",
                "expires_at": "2099-01-01T00:10:00Z",
                "verify_url": "https://app.kiln3d.com/settings/agent",
            }

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["invite", "--client", "Cursor"])
        assert r.exit_code == 0, r.output
        assert captured["body"].get("client_name") == "Cursor"

    def test_invite_alias_is_hidden_from_help(self):
        """The deprecation alias must NOT appear in --help output so
        new users / docs converge on `kiln link`.  Click respects the
        ``hidden=True`` flag on the alias command itself, not on the
        registration call."""
        import click
        from click.testing import CliRunner
        from kiln.cli.auth_commands import register_auth_cli

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["--help"])
        assert r.exit_code == 0
        # `link` IS in the help output as the canonical name.
        assert "link" in r.output
        # `invite` is NOT — it's hidden.
        assert "invite" not in r.output


# =====================================================================
# CLI: _detect_client_name / _resolve_client_name + --client flag wiring
# =====================================================================
#
# Two paired machines on the same laptop both labelled "Adams-MBP" was
# the bug these tests pin.  The CLI now sends a ``client_name`` body
# field on every /claim and /invite call, captured by (in priority
# order) the explicit ``--client`` flag, env-var sniff, parent-process
# name, or an interactive TTY prompt.
#
# Each test isolates one rung of that ladder so a regression shows up
# on the exact rung that broke.


@pytest.fixture
def clear_client_env(monkeypatch):
    """Strip every env var the client-name detector reads, so tests
    start from a known-empty baseline.  Individual tests re-add the
    one signal they're exercising."""
    from kiln.cli import auth_commands

    for var, _label in auth_commands._CLIENT_NAME_ENV_SIGNALS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("VSCODE_PID", raising=False)
    # Defensive: nuke any stray CLAUDE_CODE_* prefix-match vars too.
    for key in list(os.environ.keys()):
        if key.startswith("CLAUDE_CODE_"):
            monkeypatch.delenv(key, raising=False)
    yield


class TestDetectClientName:
    """``_detect_client_name`` walks env → parent-process → fallback.

    We stub parent-process name resolution (``_sniff_client_from_parent_process``)
    to empty so env-var tests aren't contaminated by whichever binary
    ran the pytest process (zsh, bash, sh on CI, etc.).
    """

    def test_env_claude_desktop_wins(self, monkeypatch, clear_client_env):
        from kiln.cli import auth_commands

        monkeypatch.setenv("CLAUDE_DESKTOP_SESSION", "sess-abc")
        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        assert auth_commands._detect_client_name() == "Claude Desktop"

    def test_env_cursor_signal(self, monkeypatch, clear_client_env):
        from kiln.cli import auth_commands

        monkeypatch.setenv("CURSOR_EDITOR", "1")
        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        assert auth_commands._detect_client_name() == "Cursor"

    def test_env_claude_code_prefix_match(self, monkeypatch, clear_client_env):
        """Any ``CLAUDE_CODE_*`` env var with a non-empty value counts
        as Claude Code — new session-variable names ship faster than
        this ladder can be hand-updated."""
        from kiln.cli import auth_commands

        monkeypatch.setenv("CLAUDE_CODE_SOMETHING_NEW", "yes")
        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        assert auth_commands._detect_client_name() == "Claude Code"

    def test_env_claude_desktop_beats_claude_code(
        self, monkeypatch, clear_client_env,
    ):
        """Order matters.  A Claude Desktop session that happens to
        also set a CLAUDE_CODE_* env var is still semantically
        Claude Desktop."""
        from kiln.cli import auth_commands

        monkeypatch.setenv("CLAUDE_DESKTOP_SESSION", "sess")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "also-set")
        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        assert auth_commands._detect_client_name() == "Claude Desktop"

    def test_vscode_without_cursor(self, monkeypatch, clear_client_env):
        from kiln.cli import auth_commands

        monkeypatch.setenv("VSCODE_PID", "12345")
        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        assert auth_commands._detect_client_name() == "VS Code"

    def test_headless_empty_returns_unspecified_mcp(
        self, monkeypatch, clear_client_env,
    ):
        """stdin-not-a-TTY + no env + no proc hit → the MCP-subprocess
        default label."""
        from kiln.cli import auth_commands

        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        monkeypatch.setattr(auth_commands, "_is_stdin_tty", lambda: False)
        assert auth_commands._detect_client_name() == "Unspecified (MCP)"

    def test_tty_empty_returns_empty_string(
        self, monkeypatch, clear_client_env,
    ):
        """TTY + no signals → empty string.  The caller (``_resolve_
        client_name``) decides whether to prompt."""
        from kiln.cli import auth_commands

        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        monkeypatch.setattr(auth_commands, "_is_stdin_tty", lambda: True)
        assert auth_commands._detect_client_name() == ""


class TestResolveClientName:
    """``_resolve_client_name`` — explicit flag > detect > prompt."""

    def test_explicit_flag_wins_over_env(self, monkeypatch, clear_client_env):
        """``--client "Foo"`` must beat whatever the env would detect."""
        from kiln.cli import auth_commands

        monkeypatch.setenv("CLAUDE_DESKTOP_SESSION", "sess-abc")
        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        assert auth_commands._resolve_client_name("Foo") == "Foo"

    def test_explicit_empty_string_is_honored(
        self, monkeypatch, clear_client_env,
    ):
        """``--client ""`` means 'I don't want a label' — no prompt,
        no sniff, no fallback."""
        from kiln.cli import auth_commands

        monkeypatch.setenv("CLAUDE_DESKTOP_SESSION", "sess-abc")
        # Prompt must NOT be called.
        monkeypatch.setattr(
            auth_commands, "_prompt_for_client_name",
            lambda: pytest.fail("prompt invoked with explicit empty flag"),
        )
        assert auth_commands._resolve_client_name("") == ""

    def test_explicit_flag_is_40_char_capped(
        self, monkeypatch, clear_client_env,
    ):
        from kiln.cli import auth_commands

        long_name = "X" * 100
        result = auth_commands._resolve_client_name(long_name)
        assert len(result) == 40
        assert result == "X" * 40

    def test_no_flag_falls_through_to_prompt_on_tty(
        self, monkeypatch, clear_client_env,
    ):
        """No env + no proc + TTY → _prompt_for_client_name is called."""
        from kiln.cli import auth_commands

        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        monkeypatch.setattr(auth_commands, "_is_stdin_tty", lambda: True)
        called: dict[str, bool] = {"prompted": False}

        def fake_prompt() -> str:
            called["prompted"] = True
            return "PromptedValue"

        monkeypatch.setattr(
            auth_commands, "_prompt_for_client_name", fake_prompt,
        )
        result = auth_commands._resolve_client_name(None)
        assert called["prompted"] is True
        assert result == "PromptedValue"

    def test_no_flag_headless_returns_unspecified_mcp_without_prompt(
        self, monkeypatch, clear_client_env,
    ):
        """No env + no proc + non-TTY → 'Unspecified (MCP)', NOT prompt."""
        from kiln.cli import auth_commands

        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )
        monkeypatch.setattr(auth_commands, "_is_stdin_tty", lambda: False)

        def fail_prompt() -> str:
            pytest.fail("prompt should not be invoked in headless mode")

        monkeypatch.setattr(
            auth_commands, "_prompt_for_client_name", fail_prompt,
        )
        assert auth_commands._resolve_client_name(None) == "Unspecified (MCP)"


class TestPairForwardsClientName:
    """`kiln pair --client` forwards the resolved name in the request body."""

    def test_pair_sends_client_name_in_body(
        self, auth_home, monkeypatch, clear_client_env,
    ):
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        captured: dict = {}

        def fake_post(path, body, *, bearer=None, timeout=15.0):
            captured["path"] = path
            captured["body"] = body
            # Mimic a successful pairing response.
            return {
                "success": True,
                "access_token": "at",
                "refresh_token": "rt",
                "email": "adam@kiln3d.com",
                "auth_uid": "uid-1",
                "tier": "pro",
                "has_entitlement": True,
            }

        def fake_get(path, *, bearer=None, timeout=10.0):
            return (200, {})

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)
        monkeypatch.setattr(auth_commands, "_http_get", fake_get)
        # Pin the detector off so the --client flag is the only signal.
        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(
            g,
            ["pair", "KLN-ABCD-EFGH", "--client", "Claude Desktop"],
        )
        assert r.exit_code == 0, r.output
        assert captured["path"] == "/api/auth/pairing/claim"
        assert captured["body"].get("client_name") == "Claude Desktop"

    def test_pair_auto_detects_when_flag_omitted(
        self, auth_home, monkeypatch, clear_client_env,
    ):
        """No ``--client`` flag + a detectable env var → the auto-
        detected name rides in the body."""
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        monkeypatch.setenv("CURSOR_EDITOR", "1")
        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )

        captured: dict = {}

        def fake_post(path, body, *, bearer=None, timeout=15.0):
            captured["body"] = body
            return {
                "success": True,
                "access_token": "at",
                "refresh_token": "rt",
                "email": "adam@kiln3d.com",
                "auth_uid": "uid-1",
                "tier": "pro",
                "has_entitlement": True,
            }

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)
        monkeypatch.setattr(
            auth_commands, "_http_get",
            lambda path, *, bearer=None, timeout=10.0: (200, {}),
        )

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["pair", "KLN-ABCD-EFGH"])
        assert r.exit_code == 0, r.output
        assert captured["body"].get("client_name") == "Cursor"


class TestLinkForwardsClientName:
    """`kiln link --client` forwards the resolved name in the request body."""

    def test_link_sends_client_name_in_body(
        self, auth_home, monkeypatch, clear_client_env,
    ):
        import json as _json
        import click
        from click.testing import CliRunner
        from kiln.cli import auth_commands
        from kiln.cli.auth_commands import register_auth_cli

        # Seed a valid saved session — link needs a bearer to forward.
        (auth_home / ".kiln").mkdir(mode=0o700, exist_ok=True)
        (auth_home / ".kiln" / "auth_tokens.json").write_text(
            _json.dumps({"access_token": "tok", "refresh_token": "ref"})
        )

        captured: dict = {}

        def fake_post(path, body, *, bearer=None, timeout=15.0):
            captured["path"] = path
            captured["body"] = body
            return {
                "success": True,
                "code": "KLN-ABCD-EFGH",
                "expires_at": "2099-01-01T00:10:00Z",
                "verify_url": "https://app.kiln3d.com/settings/agent",
            }

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)
        monkeypatch.setattr(
            auth_commands, "_sniff_client_from_parent_process", lambda: "",
        )

        g = click.Group("kiln")
        register_auth_cli(g)
        r = CliRunner().invoke(g, ["link", "--client", "Codex"])
        assert r.exit_code == 0, r.output
        assert captured["path"] == "/api/auth/pairing/invite"
        assert captured["body"].get("client_name") == "Codex"
        # Refresh_token must still be there — the --client flag
        # augments, not replaces, the body shape.
        assert captured["body"].get("refresh_token") == "ref"


# =====================================================================
# Machine credentials: the sign-in doors ask for one, and the commands
# around a signed-in computer treat it as the computer's own
# =====================================================================


def _cli():
    import click
    from kiln.cli.auth_commands import register_auth_cli

    g = click.Group("kiln")
    register_auth_cli(g)
    return g


def _machine_file(auth_home, **extra) -> None:
    (auth_home / ".kiln").mkdir(mode=0o700, exist_ok=True)
    record = {
        "access_token": "kmt_h.c.m", "refresh_token": "kms_KLN-TEST-0001.secret",
        "email": "maker@example.com", "credential": "machine", "machine_id": "KLN-TEST-0001",
    }
    record.update(extra)
    (auth_home / ".kiln" / "auth_tokens.json").write_text(json.dumps(record))


class TestMachineCredentialDoors:
    def test_signin_asks_for_this_computers_own_credential_and_records_it(
        self, auth_home, monkeypatch, clear_client_env,
    ):
        from click.testing import CliRunner
        from kiln.cli import auth_commands

        sent: dict = {}

        def fake_post(path, payload, *, bearer=None, timeout=15.0):
            if path.endswith("/device/start"):
                sent["start"] = payload
                return {"success": True, "device_code": "dev-1", "user_code": "WXYZ-1234",
                        "verification_uri": "https://app.kiln3d.com/auth/device", "interval": 1, "expires_in": 900}
            return {"status": "success", "credential": "machine", "machine_id": "KLN-WXYZ-1234",
                    "access_token": "kmt_a.b.c", "refresh_token": "kms_KLN-WXYZ-1234.s", "expires_in": 900,
                    "email": "maker@example.com", "tier": "pro", "auth_uid": "uid-1", "has_entitlement": True}

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)
        monkeypatch.setattr(auth_commands.run_program, "open_url", lambda *a, **k: False)
        monkeypatch.setattr(auth_commands, "_hostname_label", lambda: "shop-pc")
        monkeypatch.setattr(auth_commands, "_sniff_client_from_parent_process", lambda: "")
        monkeypatch.setattr(auth_commands, "_is_stdin_tty", lambda: True)
        monkeypatch.setattr(auth_commands.time, "sleep", lambda s: None)

        r = CliRunner().invoke(_cli(), ["signin", "--no-browser"])
        assert r.exit_code == 0, r.output
        assert sent["start"] == {"credential": "machine", "machine_label": "shop-pc", "client_name": "Kiln CLI"}
        stored = json.loads((auth_home / ".kiln" / "auth_tokens.json").read_text())
        assert (stored["credential"], stored["machine_id"]) == ("machine", "KLN-WXYZ-1234")
        assert stored["refresh_token"] == "kms_KLN-WXYZ-1234.s"

    def test_pair_asks_for_a_machine_credential_too(self, auth_home, monkeypatch, clear_client_env):
        from click.testing import CliRunner
        from kiln.cli import auth_commands

        captured: dict = {}

        def fake_post(path, body, *, bearer=None, timeout=15.0):
            captured["body"] = body
            return {"success": True, "credential": "machine", "machine_id": "KLN-ABCD-EFGH",
                    "access_token": "kmt_a.b.c", "refresh_token": "kms_KLN-ABCD-EFGH.s",
                    "email": "maker@example.com", "auth_uid": "uid-1", "tier": "business", "has_entitlement": True}

        monkeypatch.setattr(auth_commands, "_http_post", fake_post)
        monkeypatch.setattr(auth_commands, "_http_get", lambda path, *, bearer=None, timeout=10.0: (200, {}))
        monkeypatch.setattr(auth_commands, "_hostname_label", lambda: "print-farm-1")
        r = CliRunner().invoke(_cli(), ["pair", "KLN-ABCD-EFGH", "--client", "Claude Code"])
        assert r.exit_code == 0, r.output
        body = captured["body"]
        assert (body["credential"], body["machine_label"], body["client_name"]) == ("machine", "print-farm-1", "Claude Code")
        stored = json.loads((auth_home / ".kiln" / "auth_tokens.json").read_text())
        assert stored["credential"] == "machine" and stored["machine_id"] == "KLN-ABCD-EFGH"

    def test_an_older_server_answering_with_a_session_is_stored_as_before(self, auth_home, monkeypatch, clear_client_env):
        from click.testing import CliRunner
        from kiln.cli import auth_commands

        monkeypatch.setattr(auth_commands, "_http_post", lambda path, body, *, bearer=None, timeout=15.0: {
            "success": True, "access_token": "eyJ.a.b", "refresh_token": "rt", "email": "m@example.com",
            "auth_uid": "uid-1", "tier": "free",
        })
        monkeypatch.setattr(auth_commands, "_http_get", lambda path, *, bearer=None, timeout=10.0: (200, {}))
        r = CliRunner().invoke(_cli(), ["pair", "KLN-ABCD-EFGH", "--client", "Cursor"])
        assert r.exit_code == 0, r.output
        stored = json.loads((auth_home / ".kiln" / "auth_tokens.json").read_text())
        assert "credential" not in stored and "machine_id" not in stored

    def test_signout_removes_the_computer_from_the_account(self, auth_home, monkeypatch):
        from click.testing import CliRunner
        from kiln import auth_session

        _machine_file(auth_home)
        asked: list = []

        def fake_json(path, body, *, bearer=""):
            asked.append((path, body))
            return 200, {"success": True, "revoked": True}

        monkeypatch.setattr(auth_session, "_post_json", fake_json)
        r = CliRunner().invoke(_cli(), ["signout"])
        assert r.exit_code == 0, r.output
        assert asked == [("/api/auth/machine/revoke", {"refresh_token": "kms_KLN-TEST-0001.secret"})]
        assert "removed from your Kiln account" in r.output
        assert not (auth_home / ".kiln" / "auth_tokens.json").exists()

    def test_signout_offline_still_signs_out_and_says_where_to_finish(self, auth_home):
        from click.testing import CliRunner

        _machine_file(auth_home)
        r = CliRunner().invoke(_cli(), ["signout"])  # the suite's stub: unreachable
        assert r.exit_code == 0, r.output
        assert "settings/agent" in r.output
        assert not (auth_home / ".kiln" / "auth_tokens.json").exists()

    def test_whoami_renews_first_and_names_the_machine(self, auth_home, monkeypatch):
        from click.testing import CliRunner
        from kiln import auth_session
        from kiln.cli import auth_commands

        _machine_file(auth_home)
        monkeypatch.setattr(auth_session, "resolve_session_bearer",
                            lambda *a, **k: auth_session.SessionBearer(token="kmt_fresh.x.y", state="refreshed"))
        seen: dict = {}

        def fake_get(path, *, bearer=None, timeout=10.0):
            seen["bearer"] = bearer
            return 200, {"success": True, "email": "maker@example.com", "tier": "pro", "credential": "machine",
                         "machine_id": "KLN-TEST-0001", "machine_label": "shop-pc"}

        monkeypatch.setattr(auth_commands, "_http_get", fake_get)
        r = CliRunner().invoke(_cli(), ["whoami"])
        assert r.exit_code == 0, r.output
        assert seen["bearer"] == "kmt_fresh.x.y", "whoami sends the renewed token, not the stale one"
        assert "Machine: shop-pc (KLN-TEST-0001)" in r.output

    def test_whoami_for_an_ended_sign_in_says_why(self, auth_home, monkeypatch):
        from click.testing import CliRunner
        from kiln import auth_session

        _machine_file(auth_home)
        monkeypatch.setattr(auth_session, "resolve_session_bearer", lambda *a, **k: auth_session.SessionBearer(
            token="", state="needs_signin", detail="This computer was removed from your Kiln account.",
        ))
        r = CliRunner().invoke(_cli(), ["whoami"])
        assert r.exit_code != 0
        assert "removed from your Kiln account" in r.output and "kiln signin" in r.output

    def test_whoami_never_writes_back_a_secret_renewed_while_it_asked(self, auth_home, monkeypatch):
        """Another Kiln process may renew the sign-in while whoami waits on
        the server.  Writing back the copy whoami read before the call would
        put the superseded secret on disk, and the next renewal would present
        it after the new pair was in use: a copy, to the server, which ends
        this computer's sign-in."""
        from click.testing import CliRunner
        from kiln import auth_session
        from kiln.cli import auth_commands

        _machine_file(auth_home, tier="free")
        monkeypatch.setattr(auth_session, "resolve_session_bearer",
                            lambda *a, **k: auth_session.SessionBearer(token="kmt_h.c.m", state="live"))

        def fake_get(path, *, bearer=None, timeout=10.0):
            _machine_file(auth_home, tier="free", access_token="kmt_renewed.c.m",
                          refresh_token="kms_KLN-TEST-0001.renewed")
            return 200, {"success": True, "email": "maker@example.com", "tier": "pro", "credential": "machine"}

        monkeypatch.setattr(auth_commands, "_http_get", fake_get)
        r = CliRunner().invoke(_cli(), ["whoami"])
        assert r.exit_code == 0, r.output
        stored = json.loads((auth_home / ".kiln" / "auth_tokens.json").read_text())
        assert stored["refresh_token"] == "kms_KLN-TEST-0001.renewed"
        assert stored["access_token"] == "kmt_renewed.c.m"
        assert stored["tier"] == "pro"

    @pytest.mark.parametrize("status", [401, 503])
    def test_whoami_during_an_auth_outage_does_not_say_sign_in_again(self, auth_home, monkeypatch, status):
        """The API answers ``auth_upstream_unavailable`` when it could not
        check the sign-in (a 401 for a session, a 503 for a machine
        credential): the servers did not answer, and the sign-in is fine."""
        from click.testing import CliRunner
        from kiln import auth_session
        from kiln.cli import auth_commands

        _machine_file(auth_home)
        monkeypatch.setattr(auth_session, "resolve_session_bearer",
                            lambda *a, **k: auth_session.SessionBearer(token="kmt_h.c.m", state="live"))
        monkeypatch.setattr(auth_commands, "_http_get", lambda path, *, bearer=None, timeout=10.0: (
            status, {"error": "auth_upstream_unavailable", "reason": "auth_upstream_unavailable"},
        ))
        r = CliRunner().invoke(_cli(), ["whoami"])
        assert r.exit_code != 0
        assert "kiln signin" not in r.output
        assert "auth_upstream_unavailable" not in r.output
        assert "didn't answer" in r.output

    def test_link_never_hands_a_machine_credential_to_a_browser(self, auth_home, monkeypatch):
        from click.testing import CliRunner
        from kiln.cli import auth_commands

        _machine_file(auth_home)

        def never(*a, **k):
            raise AssertionError("a machine credential was offered to the reverse-pair door")

        monkeypatch.setattr(auth_commands, "_http_post", never)
        r = CliRunner().invoke(_cli(), ["link", "--client", "Cursor"])
        assert r.exit_code != 0
        assert "can't sign a browser in" in r.output
