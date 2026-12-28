"""Tests for the web->printer bridge client's pure request handler.

Covers passthrough, the never-raise contract, and the print path's cloud->local
geometry resolution — no socket, cloud, or printer involved.
"""

import hashlib
import pathlib

import pytest

from kiln import print_consent
from kiln.bridge_client import handle_relay_request, observe_addresses
from kiln.print_consent import SOURCE_HOSTED_APPROVAL, SOURCE_HOSTED_DELEGATION


def _recording_caller(recorded):
    def call_tool(name, args):
        recorded.append((name, dict(args)))
        return {"ran": name}

    return call_tool


def _never_fetch(token):
    raise AssertionError("fetch_artifact should not be called")


def test_passthrough_tool_runs_and_reports_ok():
    recorded = []
    resp = handle_relay_request(
        {"request_id": "r1", "tool_name": "printer_status", "args": {"printer_name": "x"}},
        call_tool=_recording_caller(recorded),
        fetch_artifact=_never_fetch,
    )
    assert resp["ok"] is True
    assert resp["request_id"] == "r1"
    assert recorded == [("printer_status", {"printer_name": "x"})]


def test_tool_error_becomes_a_closed_error_not_a_raise():
    def boom(name, args):
        raise RuntimeError("printer offline")

    resp = handle_relay_request(
        {"request_id": "r2", "tool_name": "printer_status", "args": {}},
        call_tool=boom,
        fetch_artifact=_never_fetch,
    )
    assert resp["ok"] is False
    assert "printer offline" in resp["error"]["message"]
    assert resp["error"]["tool"] == "printer_status"


def test_print_resolves_cloud_artifact_to_a_local_path():
    recorded = []

    def fetch(token):
        assert token == "tok-123"
        return "/tmp/mesh.stl"

    resp = handle_relay_request(
        {
            "request_id": "r3",
            "tool_name": "slice_and_print",
            "args": {"cloud_artifact_token": "tok-123", "printer_name": "p1"},
        },
        call_tool=_recording_caller(recorded),
        fetch_artifact=fetch,
    )
    assert resp["ok"] is True
    name, args = recorded[0]
    assert name == "slice_and_print"
    assert args["input_path"] == "/tmp/mesh.stl"  # resolved geometry
    assert "cloud_artifact_token" not in args  # the cloud ref never reaches the tool


def test_print_fetch_failure_is_reported_not_raised():
    def fetch(token):
        raise RuntimeError("artifact expired")

    resp = handle_relay_request(
        {
            "request_id": "r4",
            "tool_name": "slice_and_print",
            "args": {"cloud_artifact_token": "gone"},
        },
        call_tool=_recording_caller([]),
        fetch_artifact=fetch,
    )
    assert resp["ok"] is False
    assert "artifact expired" in resp["error"]["message"]


def test_a_relayed_slice_and_print_naming_a_local_path_is_refused():
    # This test once asserted that a relayed ``input_path`` passed straight
    # through.  The web and the AI apps never send one: the bridge fills it
    # from the saved make it fetches.  A path a relayed call chooses would
    # let the server print any file already on this computer, so it is now
    # refused on this computer, before any fetch and before the tool.
    recorded = []
    resp = handle_relay_request(
        {
            "request_id": "r5",
            "tool_name": "slice_and_print",
            "args": {"input_path": "/local/a.stl"},
        },
        call_tool=_recording_caller(recorded),
        fetch_artifact=_never_fetch,
    )
    assert resp["ok"] is False
    assert resp["error"]["code"] == "BRIDGE_TOOL_REFUSED"
    assert recorded == []


class TestHandshake403NamesTheFix:
    """A 403 loop with a dead session must say `kiln signin` — once the
    resolver is CERTAIN that is the problem.  A loop of bare "HTTP 403"
    lines names nothing a person can act on.

    The resolver's fast path judges by the token's clock, and the clock
    cannot see a session revoked server-side (``exp`` still in the
    future; the auth server says ``session_not_found``).  So a SUSTAINED
    refusal asks the server once — one refresh exchange — and a session
    it will not renew is said once and retried in minutes.
    """

    class _Refused(Exception):
        def __str__(self):
            return "server rejected WebSocket connection: HTTP 403"

    def _refusing_relay(self, monkeypatch):
        import types

        refused = self._Refused

        class _FailingConnect:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                raise refused()

            async def __aexit__(self, *a):
                return False

        fake_ws = types.SimpleNamespace(connect=_FailingConnect)
        monkeypatch.setitem(__import__("sys").modules, "websockets", fake_ws)

    def _drive(self, monkeypatch, caplog, client, iterations):
        """Run *client* through *iterations* refusals; return log text + sleeps."""
        import asyncio
        import logging

        import kiln.bridge_client as bc

        sleeps: list[float] = []

        async def _passes():
            async def _sleep(s):
                sleeps.append(s)
                if len(sleeps) >= iterations:
                    client._stop = True

            monkeypatch.setattr(bc.asyncio, "sleep", _sleep)
            await client.run()

        with caplog.at_level(logging.DEBUG, logger="kiln.bridge_client"):
            asyncio.run(_passes())
        return caplog.text, sleeps

    def _run(self, monkeypatch, caplog, *, plain, verified, iterations):
        """A session-bearer bridge through *iterations* refusals.

        *plain* is what the resolver answers when asked by the clock alone,
        *verified* what it answers when asked to check with the server.
        Returns the log text, the sleeps taken, and how many times the
        server was asked.
        """
        import kiln.bridge_client as bc
        from kiln.auth_session import SessionBearer

        self._refusing_relay(monkeypatch)
        asked_server: list[bool] = []
        on_file: list[str] = []  # the real resolver persists a rejection

        def _resolve(*a, verify=False, **k):
            if verify:
                asked_server.append(True)
                state = verified
                if state == "needs_signin":
                    on_file.append(state)
            else:
                state = on_file[-1] if on_file else plain
            token = "tok" if state in ("live", "refreshed", "degraded") else ""
            return SessionBearer(
                token=token, state=state, detail="Your Kiln session has expired."
            )

        monkeypatch.setattr("kiln.auth_session.resolve_session_bearer", _resolve)
        # The bearer the loop presents is the session's, not a pinned
        # license: a pinned license is never asked about.
        monkeypatch.setattr(bc, "_read_license", lambda **k: "tok")

        client = bc.BridgeClient.__new__(bc.BridgeClient)
        client._pinned_license = None
        client._url = "wss://unit.invalid/api/bridge/connect"
        client._stop = False
        text, sleeps = self._drive(monkeypatch, caplog, client, iterations)
        return text, sleeps, len(asked_server)

    def test_a_dead_session_is_written_to_the_state_file_for_local_readers(
        self, monkeypatch, caplog, tmp_path
    ):
        """The log says `kiln signin`; if the state file said only
        ``connected: false``, ``kiln bridge status`` could not tell this
        from a dropped network."""
        import kiln.bridge_client as bc

        monkeypatch.setattr(bc, "_STATE_FILE", str(tmp_path / "bridge.state"))
        self._run(
            monkeypatch, caplog, plain="needs_signin", verified="needs_signin", iterations=1
        )
        st = bc.read_bridge_state()
        assert st["connected"] is False
        assert st["refusal"] == bc.REFUSAL_SESSION_EXPIRED
        assert st["refusal_detail"] == "Your Kiln session has expired."

    def test_a_refusal_that_is_not_the_session_writes_no_reason(
        self, monkeypatch, caplog, tmp_path
    ):
        import kiln.bridge_client as bc

        monkeypatch.setattr(bc, "_STATE_FILE", str(tmp_path / "bridge.state"))
        self._run(
            monkeypatch, caplog, plain="live", verified="refreshed", iterations=4
        )
        assert "refusal" not in bc.read_bridge_state()

    def test_a_suspended_account_is_said_by_name_with_no_signin_advice(
        self, monkeypatch, caplog, tmp_path
    ):
        """The relay's refusal of a suspended account must not read as an
        expired sign-in: a state file saying session_expired and a log saying
        `kiln signin` would not help."""
        import kiln.bridge_client as bc

        monkeypatch.setattr(bc, "_STATE_FILE", str(tmp_path / "bridge.state"))
        monkeypatch.setattr("kiln.auth_session.rejected_reason", lambda *a, **k: "account_suspended")
        text, sleeps, asked = self._run(
            monkeypatch, caplog, plain="needs_signin", verified="needs_signin", iterations=2
        )
        st = bc.read_bridge_state()
        assert st["refusal"] == bc.REFUSAL_ACCOUNT_SUSPENDED
        assert "kiln signin" not in text
        assert "check again" in text and text.count("check again") == 1
        assert sleeps == [bc.SIGNED_OUT_RETRY_S] * 2

    def test_needs_signin_is_said_in_plain_words(self, monkeypatch, caplog):
        text, sleeps, asked = self._run(
            monkeypatch, caplog, plain="needs_signin", verified="needs_signin", iterations=1
        )
        assert "kiln signin" in text
        assert asked == 0, "a verdict already on file needs no exchange"

    def test_a_sustained_403_on_a_clock_live_session_asks_the_server_once(
        self, monkeypatch, caplog
    ):
        """Today's case: the clock says live, the relay says no, the
        server, asked, says the session is gone.  Said once; then minutes."""
        import kiln.bridge_client as bc

        text, sleeps, asked = self._run(
            monkeypatch, caplog, plain="live", verified="needs_signin", iterations=4
        )
        assert asked == 1, "one exchange per outage, not one per refusal"
        assert text.count("kiln signin") == 1, "said once, not per retry"
        # The first refusal alone is not sustained: ordinary backoff.
        assert sleeps[0] == 1.0
        # From the verdict on, the storm stops: minutes between attempts.
        assert sleeps[1:] == [bc.SIGNED_OUT_RETRY_S] * 3
        assert bc.SIGNED_OUT_RETRY_S >= 60.0

    def test_a_live_session_gets_no_false_signin_advice(self, monkeypatch, caplog):
        """A 403 while the session is fine (server-side refusal, an outage)
        must NOT tell the user to sign in — chasing the wrong fix hides the
        real one.  The server IS asked, once, and its renewal is the proof
        the session is fine; the reconnect keeps the ordinary backoff."""
        text, sleeps, asked = self._run(
            monkeypatch, caplog, plain="live", verified="refreshed", iterations=4
        )
        assert asked == 1
        assert "kiln signin" not in text
        assert "renewed the session" in text
        assert max(sleeps) <= 60.0

    def test_a_probe_that_got_no_verdict_is_asked_again_after_the_retry_interval(
        self, monkeypatch, caplog
    ):
        """The server, asked, did not answer (a proxy 502, a 429, a network
        blip): that is not a verdict, and treating it as "probed" left a
        dead session retrying every 60 s for ever with no "run kiln signin".
        The question is put again once the signed-out retry interval has
        been slept away, and the second answer is a verdict."""
        import kiln.bridge_client as bc
        from kiln.auth_session import SessionBearer

        self._refusing_relay(monkeypatch)
        verified = iter(["degraded", "needs_signin"])
        asked: list[bool] = []

        def _resolve(*a, verify=False, **k):
            if verify:
                asked.append(True)
                state = next(verified, "needs_signin")
            else:
                state = "needs_signin" if len(asked) >= 2 else "live"
            token = "tok" if state in ("live", "refreshed", "degraded") else ""
            return SessionBearer(token=token, state=state, detail="Your Kiln session has expired.")

        monkeypatch.setattr("kiln.auth_session.resolve_session_bearer", _resolve)
        monkeypatch.setattr(bc, "_read_license", lambda **k: "tok")
        client = bc.BridgeClient.__new__(bc.BridgeClient)
        client._pinned_license = None
        client._url = "wss://unit.invalid/api/bridge/connect"
        client._stop = False
        text, sleeps = self._drive(monkeypatch, caplog, client, 12)

        assert len(asked) == 2, f"asked {len(asked)} times; sleeps {sleeps}"
        assert "kiln signin" in text
        assert text.count("kiln signin") == 1
        # The re-ask waited the signed-out interval out, not a single backoff.
        first_answer = sleeps.index(bc.SIGNED_OUT_RETRY_S)
        assert sum(sleeps[1:first_answer]) >= bc.SIGNED_OUT_RETRY_S
        # And from the verdict on, the storm stops.
        assert sleeps[first_answer:] == [bc.SIGNED_OUT_RETRY_S] * len(sleeps[first_answer:])

    def test_a_pinned_license_is_never_asked_about(self, monkeypatch, caplog):
        import kiln.bridge_client as bc

        self._refusing_relay(monkeypatch)
        asked = []
        monkeypatch.setattr(
            "kiln.auth_session.resolve_session_bearer",
            lambda *a, **k: asked.append(k) or None,
        )
        client = bc.BridgeClient.__new__(bc.BridgeClient)
        client._pinned_license = "unit-test-license"
        client._url = "wss://unit.invalid/api/bridge/connect"
        client._stop = False

        text, sleeps = self._drive(monkeypatch, caplog, client, 3)

        assert asked == []
        assert "kiln signin" not in text
        assert sleeps == [1.0, 2.0, 4.0]


# ---------------------------------------------------------------------------
# A relayed start carries the hosted authority — the person's approval, or
# the delegation an agent prints under — and the bridge turns it into the
# consent the local gate reads, after checking the bytes are the ones approved.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_consent_leaks():
    print_consent._reset_for_tests()
    yield
    print_consent._reset_for_tests()


def _mesh(tmp_path: pathlib.Path) -> tuple[str, str]:
    path = tmp_path / "jar.stl"
    path.write_bytes(b"\x00" * 84 + b"\x01" * 50)
    return str(path), hashlib.sha256(path.read_bytes()).hexdigest()


def _approval(sha: str, **over):
    block = {
        "kind": "approval",
        "id": "apv_1",
        "grantor": "account:acct_123",
        "said_go_by": "account:acct_123",
        "file_sha256": sha,
        "printer_name": "garage",
        "door": "web_stage",
        "until": 4102444800.0,
    }
    block.update(over)
    return block


def _consent_seen_by_tool(seen):
    def call_tool(name, args):
        seen.append((name, dict(args), print_consent._current.get()))
        return {"ran": name}

    return call_tool


def test_a_relayed_approval_becomes_the_consent_for_the_call(tmp_path):
    path, sha = _mesh(tmp_path)
    seen = []
    resp = handle_relay_request(
        {
            "request_id": "r6",
            "tool_name": "slice_and_print",
            "args": {
                "cloud_artifact_token": "tok",
                "printer_name": "garage",
                "print_authority": _approval(sha),
            },
        },
        call_tool=_consent_seen_by_tool(seen),
        fetch_artifact=lambda _t: path,
    )
    assert resp["ok"] is True, resp
    name, args, consent = seen[0]
    assert "print_authority" not in args  # never reaches the tool's signature
    assert consent is not None
    assert consent.source == SOURCE_HOSTED_APPROVAL
    assert consent.identity == "account:acct_123#apv_1"
    assert consent.printer_name == "garage"
    assert consent.door == "web_stage"
    assert consent.matches(file_name=path, printer_name="garage")
    # The yes lives exactly as long as the call.
    assert print_consent._current.get() is None


def test_an_agent_starting_under_the_print_the_person_approved_at_its_asking_is_named(tmp_path):
    """A person's one-print approval answered to an agent's question: the
    yes is the person's, the start is the agent's, and the clearance says
    both — never the person alone."""
    path, sha = _mesh(tmp_path)
    seen = []
    resp = handle_relay_request(
        {
            "request_id": "r6b",
            "tool_name": "slice_and_print",
            "args": {
                "cloud_artifact_token": "tok",
                "printer_name": "garage",
                "print_authority": _approval(sha, said_go_by="agent:openclaw/igor#K7Q2"),
            },
        },
        call_tool=_consent_seen_by_tool(seen),
        fetch_artifact=lambda _t: path,
    )
    assert resp["ok"] is True, resp
    _, _, consent = seen[0]
    assert consent.source == SOURCE_HOSTED_APPROVAL
    assert consent.identity == "agent:openclaw/igor#K7Q2 under account:acct_123#apv_1"


def test_a_call_that_names_no_printer_gets_a_consent_aimed_at_none(tmp_path):
    """The gate matches a consent against the printer the call is aimed at; the
    hosted server already held the record to the printer it was made
    for, so a call aimed at the default printer is not refused for
    naming none."""
    path, sha = _mesh(tmp_path)
    seen = []
    resp = handle_relay_request(
        {
            "request_id": "r6c",
            "tool_name": "slice_and_print",
            "args": {"cloud_artifact_token": "tok", "print_authority": _approval(sha, printer_name="default")},
        },
        call_tool=_consent_seen_by_tool(seen),
        fetch_artifact=lambda _t: path,
    )
    assert resp["ok"] is True, resp
    consent = seen[0][2]
    assert consent.printer_name is None
    assert consent.matches(file_name=path, printer_name=None)


def test_a_relayed_delegation_names_the_agent_and_carries_its_scope(tmp_path):
    path, sha = _mesh(tmp_path)
    seen = []
    resp = handle_relay_request(
        {
            "request_id": "r7",
            "tool_name": "slice_and_print",
            "args": {
                "cloud_artifact_token": "tok",
                "printer_name": "garage",
                "print_authority": _approval(
                    sha, kind="delegation", id="dlg_9",
                    said_go_by="agent:openclaw/igor#K7Q2",
                    printers=["garage", "workshop"],
                ),
            },
        },
        call_tool=_consent_seen_by_tool(seen),
        fetch_artifact=lambda _t: path,
    )
    assert resp["ok"] is True, resp
    _, _, consent = seen[0]
    assert consent.source == SOURCE_HOSTED_DELEGATION
    assert consent.identity == "agent:openclaw/igor#K7Q2 under account:acct_123#dlg_9"
    assert consent.scope == ("garage", "workshop")
    assert consent.expires_at == 4102444800.0


def test_bytes_other_than_the_approved_ones_are_refused_before_the_tool(tmp_path):
    path, _sha = _mesh(tmp_path)
    seen = []
    resp = handle_relay_request(
        {
            "request_id": "r8",
            "tool_name": "slice_and_print",
            "args": {
                "cloud_artifact_token": "tok",
                "printer_name": "garage",
                "print_authority": _approval("ab" * 32),
            },
        },
        call_tool=_consent_seen_by_tool(seen),
        fetch_artifact=lambda _t: path,
    )
    assert resp["ok"] is False
    assert seen == []
    assert "approved" in resp["error"]["message"].lower()


def test_a_relayed_call_without_authority_runs_with_no_consent(tmp_path):
    """Unchanged: the local gate then refuses it in its own words."""
    path, _sha = _mesh(tmp_path)
    seen = []
    resp = handle_relay_request(
        {
            "request_id": "r9",
            "tool_name": "slice_and_print",
            "args": {"cloud_artifact_token": "tok", "printer_name": "garage"},
        },
        call_tool=_consent_seen_by_tool(seen),
        fetch_artifact=lambda _t: path,
    )
    assert resp["ok"] is True
    assert seen[0][2] is None


def test_a_malformed_authority_is_dropped_not_trusted(tmp_path):
    path, sha = _mesh(tmp_path)
    seen = []
    resp = handle_relay_request(
        {
            "request_id": "r10",
            "tool_name": "slice_and_print",
            "args": {
                "cloud_artifact_token": "tok",
                "printer_name": "garage",
                "print_authority": _approval(sha, kind="wish"),
            },
        },
        call_tool=_consent_seen_by_tool(seen),
        fetch_artifact=lambda _t: path,
    )
    assert resp["ok"] is True
    assert "print_authority" not in seen[0][1]
    assert seen[0][2] is None


# ---------------------------------------------------------------------------
# Showing the relay this machine's other side
# ---------------------------------------------------------------------------


def test_the_bridge_shows_each_address_family_it_has_and_shrugs_at_the_rest():
    import socket

    asked = []

    def post(family):
        asked.append(family)
        if family == socket.AF_INET6:
            raise OSError("no IPv6 here")
        return True

    shown = observe_addresses("https://api.example", "bearer", "nonce-1", post=post)
    assert asked == [socket.AF_INET, socket.AF_INET6]
    assert shown == {"v4": True, "v6": False}


def test_the_relay_observe_frame_is_answered_off_to_the_side_never_as_a_tool(monkeypatch):
    import asyncio

    from kiln import bridge_client
    from kiln.bridge_client import BridgeClient

    observed = []
    monkeypatch.setattr(
        bridge_client, "observe_addresses",
        lambda api, bearer, nonce, **kw: observed.append((api, bearer, nonce)) or {"v4": True, "v6": False},
    )
    ran = []
    sent = []

    class _WS:
        async def send(self, text):
            sent.append(text)

    client = BridgeClient(
        license_key="bearer-x",
        call_tool=lambda name, args: ran.append(name) or {"ok": True},
        fetch_artifact=_never_fetch,
    )

    async def scenario():
        t1 = client._dispatch_frame(_WS(), {"observe_nonce": "nonce-1"})
        t2 = client._dispatch_frame(_WS(), {"request_id": "r1", "tool_name": "printer_status", "args": {}})
        assert client._dispatch_frame(_WS(), ["not", "a", "frame"]) is None
        await asyncio.gather(t1, t2)

    asyncio.run(scenario())
    assert observed == [("https://api.kiln3d.com", "bearer-x", "nonce-1")]
    assert ran == ["printer_status"]
    assert len(sent) == 1  # the tool's reply; the observation sends nothing down the socket


# ---------------------------------------------------------------------------
# Naming this install on the socket
# ---------------------------------------------------------------------------


def test_the_handshake_names_this_install_the_way_an_ask_does(monkeypatch):
    """A window a person opens on this machine is granted to its install id,
    the one an approval ask names.  The relay can let it cover the prints it
    brings here only when the socket says which install this is; a machine
    with no id sends no header rather than an empty one."""
    from kiln.bridge_client import BridgeClient

    client = BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=_never_fetch)
    install = "0123456789abcdef" * 2
    monkeypatch.setattr("kiln.device.get_device_fingerprint", lambda: install)
    assert client._auth_headers()["X-Kiln-Heartbeat-Device"] == install
    monkeypatch.setattr("kiln.device.get_device_fingerprint", lambda: "")
    assert "X-Kiln-Heartbeat-Device" not in client._auth_headers()


def test_the_handshake_says_which_computer_this_is_and_what_it_runs(monkeypatch):
    """The relay keeps one presence row per computer and the web page lists
    them by name, so a reader can see that THEIR PC dropped while a Mac on the
    same account stayed up.  That needs the socket to carry a name a person
    recognizes and the platform the page should speak to for it -- in the
    header shape an HTTP handshake can carry (printable ASCII, bounded) and
    with macOS's ``.local`` suffix dropped, since nobody calls their machine
    that.  A computer with no readable name sends no header at all."""
    from kiln import bridge_client
    from kiln.bridge_client import BridgeClient

    client = BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=_never_fetch)
    monkeypatch.setattr("socket.gethostname", lambda: "Adams-MacBook-Pro.local")
    monkeypatch.setattr("sys.platform", "darwin")
    headers = client._auth_headers()
    assert headers["X-Kiln-Device-Name"] == "Adams-MacBook-Pro"
    assert headers["X-Kiln-Device-Platform"] == "macos"

    monkeypatch.setattr("socket.gethostname", lambda: "DESKTOP-éTUDE" + "x" * 100)
    monkeypatch.setattr("sys.platform", "win32")
    headers = client._auth_headers()
    # Header-safe: non-ASCII and control characters dropped, length bounded.
    assert headers["X-Kiln-Device-Name"].startswith("DESKTOP-TUDE")
    assert len(headers["X-Kiln-Device-Name"]) == bridge_client._DEVICE_NAME_MAX
    assert headers["X-Kiln-Device-Name"].isascii()
    assert headers["X-Kiln-Device-Platform"] == "windows"

    monkeypatch.setattr("sys.platform", "linux")
    assert client._auth_headers()["X-Kiln-Device-Platform"] == "linux"

    def no_name():
        raise OSError("no hostname")

    monkeypatch.setattr("socket.gethostname", no_name)
    monkeypatch.setattr("sys.platform", "freebsd14")
    headers = client._auth_headers()
    assert "X-Kiln-Device-Name" not in headers
    assert "X-Kiln-Device-Platform" not in headers
    # The identity the relay files the row under is unchanged by any of this.
    assert headers["X-Kiln-Device-Fingerprint"]


class TestALapsedSignInStillNamesItsAccount:
    """A bridge whose session the server has refused must not dial in with
    an EMPTY bearer.  An empty bearer names nobody, so the relay can record
    no reason and every door says "Kiln Bridge is offline" while the
    program runs fine.  The handshake carries the lapsed session's token,
    so the relay can say whose sign-in lapsed."""

    def _client(self, monkeypatch, tmp_path, tokens):
        import json

        import kiln.bridge_client as bc

        monkeypatch.delenv("KILN_LICENSE_KEY", raising=False)
        monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path))  # no config.yaml license either
        if tokens is not None:
            (tmp_path / ".kiln").mkdir(exist_ok=True)
            (tmp_path / ".kiln" / "auth_tokens.json").write_text(json.dumps(tokens))
        client = bc.BridgeClient.__new__(bc.BridgeClient)
        client._pinned_license = None
        return client

    def test_a_refused_session_is_still_presented_to_the_relay(self, monkeypatch, tmp_path):
        client = self._client(
            monkeypatch,
            tmp_path,
            {
                "access_token": "head.claims.sig",
                "refresh_token": "",
                "refresh_rejected_at": "2026-10-19T01:00:00Z",
                "email": "someone@example.com",
            },
        )
        assert client._auth_headers()["Authorization"] == "Bearer head.claims.sig"

    def test_a_machine_never_signed_in_presents_nothing(self, monkeypatch, tmp_path):
        client = self._client(monkeypatch, tmp_path, None)
        assert client._auth_headers()["Authorization"] == "Bearer "

    def test_a_pinned_license_is_presented_as_given(self, monkeypatch, tmp_path):
        client = self._client(monkeypatch, tmp_path, None)
        client._pinned_license = "lic-123"
        assert client._auth_headers()["Authorization"] == "Bearer lic-123"


# ---------------------------------------------------------------------------
# One bearer resolve per connect attempt
# ---------------------------------------------------------------------------


def test_the_bearer_is_resolved_exactly_once_per_connect_attempt(monkeypatch, tmp_path):
    """A resolve can be a refresh exchange with the server.  Two per attempt
    -- a signed-in check and again in ``_auth_headers`` -- is, on the first
    attempt, the difference between dialling now and dialling after a second
    round trip.  The token must still be fresh
    on EVERY attempt, though: a bridge runs for days and a session token for
    an hour."""
    import asyncio
    import sys
    import types

    import kiln.bridge_client as bc

    monkeypatch.setattr(bc, "_STATE_FILE", str(tmp_path / "bridge.state"))
    client = bc.BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=_never_fetch)

    resolves: list[int] = []
    tokens = iter(["tok-1", "tok-2", "tok-3"])
    monkeypatch.setattr(client, "_bearer", lambda: resolves.append(1) or next(tokens))

    presented: list[str] = []

    def connect(url, additional_headers, **_tls):
        presented.append(additional_headers["Authorization"])
        raise OSError("relay unreachable")

    monkeypatch.setitem(sys.modules, "websockets", types.SimpleNamespace(connect=connect))

    sleeps: list[float] = []

    async def _sleep(s):
        sleeps.append(s)
        if len(sleeps) >= 3:
            client._stop = True

    monkeypatch.setattr(bc.asyncio, "sleep", _sleep)
    asyncio.run(client.run())

    assert len(sleeps) == 3  # three attempts
    assert len(resolves) == 3, "one resolve per attempt (was two: 1 + 2 x 3 = 7)"
    # And each attempt presented ITS OWN resolve -- never a cached one.
    assert presented == ["Bearer tok-1", "Bearer tok-2", "Bearer tok-3"]


# ---------------------------------------------------------------------------
# Announcing this computer's printers, so the relay routes by printer
# ---------------------------------------------------------------------------


class _Registry:
    def __init__(self, names):
        self._names = list(names)

    def list_names(self):
        return sorted(self._names)

    def aliases_of(self, name):
        # Every name here is its own printer.
        return [name] if name in self._names else []


def test_the_announce_frame_carries_exactly_the_registry_names(monkeypatch):
    """A person with a PC (MK4) and a Mac (A1) on one account: the relay
    can only send the MK4 call to the PC if the PC says it has the MK4.
    The frame is what the registry says, no more and no less -- and an
    empty registry is announced as empty, which the relay reads as "no
    printers here", not as "unknown"."""
    import asyncio
    import json

    import kiln.registry as registry_mod
    from kiln.bridge_client import BridgeClient

    client = BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=_never_fetch)
    monkeypatch.setattr(registry_mod, "get_printer_registry", lambda: _Registry(["mk4", "a1"]))
    sent = []

    class _WS:
        async def send(self, text):
            sent.append(json.loads(text))

    ws = _WS()
    client._ws = ws
    asyncio.run(client._announce_when_ready(ws))
    assert sent == [{"announce": {"printers": ["a1", "mk4"], "asks_with_plate": True}}]
    assert client._announced == ("a1", "mk4")

    monkeypatch.setattr(registry_mod, "get_printer_registry", lambda: _Registry([]))
    asyncio.run(client._announce_if_changed(ws))
    assert sent[-1] == {"announce": {"printers": [], "asks_with_plate": True}}
    # Unchanged: nothing more goes down the socket.
    asyncio.run(client._announce_if_changed(ws))
    assert len(sent) == 2


def test_the_printers_header_names_the_registry_and_is_omitted_when_empty_or_unknown(monkeypatch):
    import kiln.registry as registry_mod
    from kiln.bridge_client import BridgeClient

    client = BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=_never_fetch)
    monkeypatch.setattr(registry_mod, "get_printer_registry", lambda: _Registry(["MK4", "a1"]))
    assert client._auth_headers()["X-Kiln-Printers"] == "MK4,a1"  # the registry's own order

    monkeypatch.setattr(registry_mod, "get_printer_registry", lambda: _Registry([]))
    assert "X-Kiln-Printers" not in client._auth_headers()

    # Before the tools have loaded the registry is empty for the wrong
    # reason; the header says nothing rather than "no printers".
    waiting = BridgeClient(license_key="lic", fetch_artifact=_never_fetch)
    monkeypatch.setattr(registry_mod, "get_printer_registry", lambda: _Registry(["MK4"]))
    assert waiting._printers() is None
    assert "X-Kiln-Printers" not in waiting._auth_headers()



class _Printer:
    """A printer as the registry tells machines apart: by serial."""

    name = "bambu"

    def __init__(self, serial):
        self.serial = serial


def test_one_printer_is_announced_once_though_the_registry_also_holds_the_alias(monkeypatch):
    """The registry holds the active printer under its saved name AND under
    ``default``.  The announce names each printer once: the alias is left
    out when its machine has a saved name, and every saved name stays, so a
    call naming any of them still routes to this computer."""
    import kiln.registry as registry_mod
    from kiln.bridge_client import BridgeClient

    garage, bench = _Printer("01P00A1"), _Printer("01P00B2")
    reg = registry_mod.PrinterRegistry()
    reg.register("Garage", garage)
    reg.register("default", garage)
    reg.register("Bench", bench)
    monkeypatch.setattr(registry_mod, "get_printer_registry", lambda: reg)
    client = BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=_never_fetch)
    assert client._printers() == ("Bench", "Garage")
    assert client._auth_headers()["X-Kiln-Printers"] == "Bench,Garage"


def test_the_alias_is_announced_when_it_is_the_printers_only_name(monkeypatch):
    """An install that never saved a name has its printer under ``default``
    alone; leaving it out would announce "no printers" for a computer that
    has one."""
    import kiln.registry as registry_mod
    from kiln.bridge_client import BridgeClient

    reg = registry_mod.PrinterRegistry()
    reg.register("default", _Printer("01P00A1"))
    reg.register("Bench", _Printer("01P00B2"))
    monkeypatch.setattr(registry_mod, "get_printer_registry", lambda: reg)
    client = BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=_never_fetch)
    assert client._printers() == ("Bench", "default")


def test_stop_closes_the_open_socket_cleanly():
    """`kiln bridge disable` sends SIGTERM; on POSIX that lands here and the
    relay gets a proper close frame (code 1000) instead of waiting for the
    kernel to notice the process is gone."""
    import asyncio

    from kiln.bridge_client import BridgeClient

    client = BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=_never_fetch)
    closed = []

    class _WS:
        async def close(self, code=1000):
            closed.append(code)

    async def scenario():
        client._loop = asyncio.get_running_loop()
        client._ws = _WS()
        client.stop()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert client._stop is True
    assert closed == [1000]
    # With no socket open, stop is just the flag.
    idle = BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=_never_fetch)
    idle.stop()
    assert idle._stop is True
