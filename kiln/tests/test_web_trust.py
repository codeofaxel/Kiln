"""Kiln's connections to its own servers accept a certificate vouched for by
this computer's list or the bundled one, and nothing else.

The computer's list is stood in for by ``SSL_CERT_FILE``, which Python reads
as part of it, and the bundled one by pointing ``certifi`` at a test file.
Every server here is on this machine.
"""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
import json
import ssl
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import certifi
import pytest
from click.testing import CliRunner
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import kiln.bridge_client as bc
from kiln import web_trust
from kiln.cli import bridge_commands

EXPIRED = "certificate has expired"


def _name(text: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])


def _cert(subject, key, issuer, issuer_key, *, ca=True, expired=False) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    start, end = (now - dt.timedelta(900), now - dt.timedelta(30)) if expired else (
        now - dt.timedelta(20), now + dt.timedelta(300))
    built = (
        x509.CertificateBuilder().subject_name(_name(subject)).issuer_name(_name(issuer))
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(start).not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca, None), True)
        .add_extension(x509.KeyUsage(not ca, False, False, False, False, ca, ca, False, False), True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), False)
    )
    if not ca:
        built = built.add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
    return built.sign(issuer_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode()


class _Authority:
    """Two roots, the newer also signed by the older, as a real server's chain has.

    The server sends its own certificate and the newer root as signed by the
    older one.  ``expired_copy`` is an earlier signing of that same root.
    """

    def __init__(self, folder: Path) -> None:
        old, new, leaf, other = (ec.generate_private_key(ec.SECP256R1()) for _ in range(4))
        self.old_root = _cert("Old", old, "Old", old)
        self.new_root = _cert("New", new, "New", new)
        self.expired_copy = _cert("New", new, "Old", old, expired=True)
        self.stranger = _cert("Stranger", other, "Stranger", other)
        self._folder, self._key = folder, leaf
        self._link = _cert("New", new, "Old", old)
        self._good = _cert("localhost", leaf, "New", new, ca=False)
        self._stale = _cert("localhost", leaf, "New", new, ca=False, expired=True)

    def server_context(self, *, stale: bool = False) -> ssl.SSLContext:
        path = self._folder / f"server-{stale}.pem"
        key = self._key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        path.write_text(key + (self._stale if stale else self._good) + self._link)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(path)
        return context


@pytest.fixture(scope="module")
def authority(tmp_path_factory) -> _Authority:
    return _Authority(tmp_path_factory.mktemp("pki"))


@pytest.fixture
def lists(tmp_path, monkeypatch, authority):
    """Set what this computer's list and the bundled list hold."""
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(web_trust, "_opener_installed", False)
    monkeypatch.setattr(urllib.request, "_opener", None)

    def hold(*, computer=(), bundle=()):
        for name, certs in (("computer.pem", computer), ("bundle.pem", bundle)):
            (tmp_path / name).write_text("".join(certs) or authority.stranger)
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "computer.pem"))
        monkeypatch.setattr(certifi, "where", lambda: str(tmp_path / "bundle.pem"))

    return hold


@pytest.fixture
def site(authority):
    """An HTTPS server on this machine; ``site()`` is its address."""
    running = []

    class _Hello(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        refusal = 403

        def do_GET(self):  # noqa: N802
            self.send_response(self.refusal if self.headers.get("Upgrade") else 200)
            self.send_header("Content-Length", "5")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"hello")

        def log_message(self, *_a):
            pass

    class _Quiet(HTTPServer):
        def handle_error(self, *_a):
            pass

    def start(*, stale=False, host="localhost", refusal=403):
        _Hello.refusal = refusal
        server = _Quiet(("127.0.0.1", 0), _Hello)
        server.socket = authority.server_context(stale=stale).wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        running.append(server)
        return f"https://{host}:{server.server_port}/"

    yield start
    for server in running:
        server.shutdown()
        server.server_close()


def _get(url: str) -> bytes:
    with web_trust.urlopen(urllib.request.Request(url), timeout=5) as answer:
        return answer.read()


def _why_not(url: str) -> str:
    with pytest.raises(urllib.error.URLError) as caught:
        _get(url)
    return web_trust.certificate_refusal(caught.value)


def test_an_expired_copy_on_the_computer_does_not_hide_the_current_one(lists, site, authority):
    lists(computer=[authority.expired_copy, authority.old_root], bundle=[authority.old_root, authority.new_root])
    url = site()
    with pytest.raises(urllib.error.URLError) as caught:
        urllib.request.urlopen(url, timeout=5, context=ssl.create_default_context())
    assert web_trust.certificate_refusal(caught.value) == EXPIRED  # the computer's list alone
    assert _get(url) == b"hello"


def test_a_root_only_the_bundle_holds_is_enough(lists, site, authority):
    lists(bundle=[authority.new_root])
    assert _get(site()) == b"hello"


def test_a_root_only_the_computer_holds_is_enough(lists, site, authority):
    lists(computer=[authority.new_root])
    assert _get(site()) == b"hello"


def test_an_unreadable_bundle_leaves_the_computers_own_list(lists, site, authority, monkeypatch):
    lists(computer=[authority.new_root])
    monkeypatch.setattr(certifi, "where", lambda: "/no/such/file.pem")
    assert _get(site()) == b"hello"


def _damage_the_computers_list(monkeypatch):
    """Reading the computer's own list fails, as one malformed certificate in it makes it."""
    def unreadable(self, *_a, **_k):
        raise ssl.SSLError("[ASN1] nested asn1 error")

    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", unreadable)


def test_an_unreadable_computer_list_leaves_the_bundle(lists, site, authority, monkeypatch):
    lists(bundle=[authority.new_root])
    _damage_the_computers_list(monkeypatch)
    assert _get(site()) == b"hello"


def test_an_unreadable_computer_list_never_turns_the_check_off(lists, site, authority, monkeypatch):
    lists()
    _damage_the_computers_list(monkeypatch)
    context = web_trust.web_context()
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert _why_not(site())
    monkeypatch.setattr(certifi, "where", lambda: "/no/such/file.pem")
    with pytest.raises(OSError):
        web_trust.web_context()


def test_a_certificate_nobody_vouches_for_is_refused(lists, site):
    lists()
    assert _why_not(site())


def test_a_server_whose_own_certificate_expired_is_refused(lists, site, authority):
    lists(bundle=[authority.new_root])
    assert _why_not(site(stale=True)) == EXPIRED


def test_a_certificate_made_out_to_another_name_is_refused(lists, site, authority):
    lists(bundle=[authority.new_root])
    assert "127.0.0.1" in _why_not(site(host="127.0.0.1"))


def test_the_bundle_kiln_ships_with_holds_the_roots_its_servers_use():
    held = {dict(part[0] for part in c["subject"]).get("commonName") for c in web_trust.web_context().get_ca_certs()}
    assert {"ISRG Root X1", "ISRG Root X2"} <= held


def test_another_failure_is_not_called_a_certificate_one():
    assert web_trust.certificate_refusal(OSError("no route")) == ""
    assert web_trust.certificate_refusal(None) == ""


# ---------------------------------------------------------------------------
# the bridge and the checkup, over the real websocket client
# ---------------------------------------------------------------------------


@pytest.fixture
def bridge_home(tmp_path, monkeypatch):
    monkeypatch.setattr(bc, "_STATE_FILE", str(tmp_path / "bridge.state"))
    monkeypatch.setattr(bc.BridgeClient, "_start_warm_up", lambda self: None)
    monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path))
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _run_bridge(authority, monkeypatch) -> dict:
    """Dial a relay on this machine once; the state file after the outcome."""
    from websockets.asyncio.server import serve

    seen: list[dict] = []

    async def scenario():
        async def relay(ws):
            await ws.wait_closed()

        async with serve(relay, "127.0.0.1", 0, ssl=authority.server_context()) as server:
            port = server.sockets[0].getsockname()[1]
            url = f"wss://localhost:{port}/api/bridge/connect"
            monkeypatch.setenv("KILN_RELAY_URL", url)
            client = bc.BridgeClient(license_key="lic", call_tool=lambda *_a: None, fetch_artifact=lambda _t: "")
            write = bc.write_bridge_state
            settled = asyncio.Event()

            def note(**facts):
                write(**facts)
                seen.append(bc.read_bridge_state())
                if len(seen) == 2:  # the first says "running", the second how the dial went
                    settled.set()

            monkeypatch.setattr(bc, "write_bridge_state", note)
            running = asyncio.create_task(client.run())
            try:
                await asyncio.wait_for(settled.wait(), 10)
            finally:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)

    asyncio.run(scenario())
    return seen[1]


def test_the_bridge_connects_past_an_expired_copy_on_the_computer(lists, authority, bridge_home, monkeypatch):
    lists(computer=[authority.expired_copy, authority.old_root], bundle=[authority.old_root, authority.new_root])
    assert _run_bridge(authority, monkeypatch)["connected"] is True


def test_a_bridge_that_cannot_trust_the_server_says_so_in_words(lists, authority, bridge_home, monkeypatch, caplog):
    old_only = [authority.expired_copy, authority.old_root]
    lists(computer=old_only, bundle=[authority.old_root])
    state = _run_bridge(authority, monkeypatch)
    assert state["connected"] is False
    assert (state["refusal"], state["refusal_detail"]) == (bc.REFUSAL_CERTIFICATE, EXPIRED)
    assert "couldn't confirm the security certificate" in caplog.text

    monkeypatch.setattr(bridge_commands, "_running_pid", lambda: 4242)
    monkeypatch.setattr(bridge_commands, "_running_supervisor_pid", lambda: None)
    monkeypatch.setattr(bridge_commands, "_service_installed", lambda: True)
    monkeypatch.setattr(bridge_commands, "_latest_published_version", lambda: None)
    monkeypatch.setattr(
        bridge_commands, "_resolve_bearer", lambda **_k: type("B", (), {"token": "tok", "detail": ""})())
    said = CliRunner().invoke(bridge_commands.bridge, ["status"]).output
    assert "on, but it can't connect" in said and "date and time" in said and EXPIRED in said
    assert "signed out" not in said and "SSL" not in said


def _websockets_version() -> tuple[int, ...]:
    from importlib.metadata import version

    return tuple(int(part) for part in version("websockets").split(".")[:2])


@pytest.fixture
def signed_in(bridge_home):
    from kiln.auth_session import _tokens_path

    path = _tokens_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"access_token": "tok"}))


def test_the_checkup_asks_nothing_on_a_signed_out_computer(bridge_home, monkeypatch):
    monkeypatch.setenv("KILN_RELAY_URL", "wss://127.0.0.1:9/never")
    assert bc.web_connection_check() is None


def test_the_checkup_passes_when_the_server_answers_even_with_a_no(lists, site, authority, signed_in, monkeypatch):
    lists(bundle=[authority.new_root])
    monkeypatch.setenv("KILN_RELAY_URL", site().replace("https", "wss"))  # turns a websocket away, as the relay does
    line = bc.web_connection_check()
    assert line["ok"] and not line.get("warn"), line


def test_the_checkup_fails_on_the_bridges_own_certificate_trouble(lists, site, authority, signed_in, monkeypatch):
    lists(computer=[authority.expired_copy, authority.old_root], bundle=[authority.old_root])
    monkeypatch.setenv("KILN_RELAY_URL", site().replace("https", "wss"))
    line = bc.web_connection_check()
    assert line["ok"] is False
    assert EXPIRED in line["detail"] and "date and time" in line["detail"]


def test_the_checkup_warns_when_nothing_answers(lists, signed_in, monkeypatch):
    lists()
    monkeypatch.setenv("KILN_RELAY_URL", "wss://127.0.0.1:9/never")
    line = bc.web_connection_check()
    assert line["ok"] and line["warn"] and "didn't answer" in line["detail"]


@pytest.mark.parametrize(("status", "says"), [
    (502, "aren't taking connections"), (503, "aren't taking connections"), (429, "aren't taking connections"),
    (200, "sign-in page"), (404, "sign-in page"),
])
def test_the_checkup_warns_when_the_answer_is_not_the_servers_own_no(
    lists, site, authority, signed_in, monkeypatch, status, says,
):
    lists(bundle=[authority.new_root])
    monkeypatch.setenv("KILN_RELAY_URL", site(refusal=status).replace("https", "wss"))
    line = bc.web_connection_check()
    assert line.get("warn") and says in line["detail"], line


@pytest.fixture
def proxy():
    """A proxy on this machine that answers every connection with one status."""
    running = []

    def start(status):
        class _No(BaseHTTPRequestHandler):
            def do_CONNECT(self):  # noqa: N802
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_a):
                pass

        server = HTTPServer(("127.0.0.1", 0), _No)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        running.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server in running:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("status", [403, 407])
def test_the_checkup_warns_when_a_proxy_refuses(lists, proxy, signed_in, monkeypatch, status):
    if _websockets_version() < (15,):
        pytest.skip("this websockets release does not use the computer's proxy")
    lists()
    monkeypatch.setenv("HTTPS_PROXY", proxy(status))
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("KILN_RELAY_URL", "wss://relay.invalid/api/bridge/connect")
    line = bc.web_connection_check()
    assert line.get("warn") and "proxy" in line["detail"] and "relay.invalid" in line["detail"], line


def test_the_checkup_names_a_socks_proxy_and_its_step_works(lists, site, authority, signed_in, monkeypatch):
    if _websockets_version() < (15,):
        pytest.skip("this websockets release does not use the computer's proxy")
    try:
        import python_socks  # noqa: F401
    except ImportError:
        pass
    else:
        pytest.skip("a SOCKS proxy works here")
    lists(bundle=[authority.new_root])
    monkeypatch.setenv("KILN_RELAY_URL", site().replace("https", "wss"))
    monkeypatch.setenv("HTTPS_PROXY", "socks5h://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    line = bc.web_connection_check()
    assert line.get("warn") and "SOCKS proxy" in line["detail"] and "online" not in line["detail"], line
    monkeypatch.setenv("NO_PROXY", "localhost")  # what the sentence says to do
    assert not bc.web_connection_check().get("warn")


# ---------------------------------------------------------------------------
# every door
# ---------------------------------------------------------------------------

#: The places that open a secure connection with rules of their own.
_OWN_RULES = {
    "web_trust.py": "the shared rule itself",
    "printers/bambu.py": "a printer on the person's network",
    "printers/moonraker.py": "a printer on the person's network",
    "printers/octoprint_terminal.py": "a printer on the person's network",
    "printers/base.py": "a camera address the person gave",
    "cli/main.py": "a camera or a notify address the person gave",
}


def _opens_its_own(tree: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called = ast.unparse(node.func)
        bare_socket = called == "websockets.connect" and not any(k.arg in (None, "ssl") for k in node.keywords)
        if bare_socket or called.endswith("create_default_context") or called == "urllib.request.urlopen":
            lines.append(node.lineno)
    return lines


def test_every_other_door_to_the_internet_uses_the_shared_rule():
    package = Path(web_trust.__file__).parent
    found = {
        path.relative_to(package).as_posix(): lines
        for path in package.rglob("*.py")
        if (lines := _opens_its_own(ast.parse(path.read_text(encoding="utf-8"))))
    }
    assert {name: lines for name, lines in found.items() if name not in _OWN_RULES} == {}
    assert set(_OWN_RULES) == set(found), "a listed place no longer opens its own connection"
