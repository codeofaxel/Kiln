"""Kiln's file connection works with both kinds of printer file server.

Kiln sends a transfer command on the control connection and opens a TLS data
connection beside it.  Printer file servers differ in which they wait for:

* ``answer_first`` answers the command (150) and only then starts TLS on the
  data connection.  vsftpd, which the P2S runs, works this way, and answers
  MLSD with ``500 Unknown command.``
* ``handshake_first`` starts TLS on the data connection as soon as it is
  accepted, and answers the command only after that handshake.

Both are real servers on loopback speaking implicit FTPS with real TLS, so what
is tested is the order Kiln's client uses, against Kiln's own client class.
"""

from __future__ import annotations

import datetime
import io
import socket
import ssl
import threading
from unittest import mock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from kiln.printers.bambu import BambuAdapter, _ImplicitFTP_TLS

#: Long enough for a loopback handshake, short enough that a client waiting on
#: a server that waits on it fails the test quickly.
CLIENT_TIMEOUT_S = 3.0
SERVER_TIMEOUT_S = 10.0
STYLES = ("answer_first", "handshake_first")


@pytest.fixture(scope="module")
def server_context(tmp_path_factory: pytest.TempPathFactory) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "printer")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    folder = tmp_path_factory.mktemp("printer_cert")
    cert_path, key_path = folder / "cert.pem", folder / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    return ctx


class PrinterFileServer(threading.Thread):
    """One control connection; passive data connections in the given style."""

    def __init__(self, ctx: ssl.SSLContext, style: str) -> None:
        super().__init__(daemon=True)
        self.ctx = ctx
        self.style = style
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.listing = [b"part.gcode.3mf"]
        self.received: dict[str, bytes] = {}
        self.commands: list[str] = []
        self._data_listener: socket.socket | None = None
        self._early: threading.Thread | None = None
        self._early_conn: list[ssl.SSLSocket] = []

    # -- control connection ------------------------------------------------
    def run(self) -> None:
        try:
            raw, _ = self.listener.accept()
            raw.settimeout(SERVER_TIMEOUT_S)
            ctl = self.ctx.wrap_socket(raw, server_side=True)
            reader = ctl.makefile("rb")
            self._say(ctl, "220 ready")
            while True:
                line = reader.readline()
                if not line:
                    break
                command = line.decode().strip()
                self.commands.append(command)
                verb, _, arg = command.partition(" ")
                verb = verb.upper()
                if verb == "QUIT":
                    self._say(ctl, "221 bye")
                    break
                if verb == "USER":
                    self._say(ctl, "331 password please")
                elif verb == "PASS":
                    self._say(ctl, "230 logged in")
                elif verb in ("PBSZ", "PROT", "TYPE"):
                    self._say(ctl, "200 ok")
                elif verb == "CWD":
                    self._say(ctl, "250 ok")
                elif verb == "PASV":
                    self._open_passive(ctl)
                elif verb in ("NLST", "STOR"):
                    self._transfer(ctl, verb, arg)
                else:
                    self._close_passive()
                    self._say(ctl, "500 Unknown command.")
        except (OSError, ssl.SSLError):
            pass
        finally:
            self.listener.close()

    @staticmethod
    def _say(ctl: ssl.SSLSocket, reply: str) -> None:
        ctl.sendall(reply.encode() + b"\r\n")

    # -- data connections --------------------------------------------------
    def _open_passive(self, ctl: ssl.SSLSocket) -> None:
        self._data_listener = socket.create_server(("127.0.0.1", 0))
        self._data_listener.settimeout(SERVER_TIMEOUT_S)
        port = self._data_listener.getsockname()[1]
        if self.style == "handshake_first":
            self._early_conn = []
            self._early = threading.Thread(target=self._accept_and_handshake, daemon=True)
            self._early.start()
        self._say(ctl, f"227 Entering Passive Mode (127,0,0,1,{port // 256},{port % 256}).")

    def _accept_and_handshake(self) -> None:
        try:
            self._early_conn.append(self._accept_data())
        except (OSError, ssl.SSLError):
            pass

    def _accept_data(self) -> ssl.SSLSocket:
        assert self._data_listener is not None
        raw, _ = self._data_listener.accept()
        raw.settimeout(SERVER_TIMEOUT_S)
        return self.ctx.wrap_socket(raw, server_side=True)

    def _close_passive(self) -> None:
        if self._data_listener is not None:
            self._data_listener.close()
            self._data_listener = None

    def _transfer(self, ctl: ssl.SSLSocket, verb: str, arg: str) -> None:
        if self.style == "answer_first":
            self._say(ctl, "150 Here it comes.")
            data = self._accept_data()
        else:
            assert self._early is not None
            self._early.join(SERVER_TIMEOUT_S)
            if not self._early_conn:
                self._say(ctl, "425 Can't open data connection.")
                return
            data = self._early_conn[0]
            self._say(ctl, "150 Here it comes.")
        if verb == "NLST":
            data.sendall(b"".join(name + b"\r\n" for name in self.listing))
        else:
            chunks = []
            while chunk := data.recv(65536):
                chunks.append(chunk)
            self.received[arg] = b"".join(chunks)
        try:
            data.unwrap()
        except (OSError, ssl.SSLError):
            pass
        data.close()
        self._close_passive()
        self._say(ctl, "226 Transfer complete.")


def _client_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _connected_client(server: PrinterFileServer) -> _ImplicitFTP_TLS:
    ftp = _ImplicitFTP_TLS(context=_client_context())
    ftp.connect("127.0.0.1", server.port, timeout=CLIENT_TIMEOUT_S)
    ftp.login("bblp", "12345678")
    ftp.prot_p()
    return ftp


@pytest.fixture(params=STYLES)
def server(request: pytest.FixtureRequest, server_context: ssl.SSLContext) -> PrinterFileServer:
    srv = PrinterFileServer(server_context, request.param)
    srv.start()
    yield srv
    srv.join(SERVER_TIMEOUT_S)


class TestBothKindsOfFileServer:
    def test_upload_reaches_the_printer(self, server: PrinterFileServer) -> None:
        payload = bytes(range(256)) * 4096  # 1 MiB
        ftp = _connected_client(server)
        try:
            ftp.storbinary("STOR /sdcard/part.gcode.3mf", io.BytesIO(payload))
        finally:
            ftp.close()
        assert server.received.get("/sdcard/part.gcode.3mf") == payload

    def test_listing_falls_back_from_an_unknown_mlsd(self, server: PrinterFileServer) -> None:
        adapter = BambuAdapter(
            host="127.0.0.1", access_code="12345678", serial="01S00A000000001", timeout=3,
        )
        with mock.patch.object(adapter, "_ftp_connect", return_value=_connected_client(server)):
            files = adapter.list_files()
        assert [f.name for f in files] == ["part.gcode.3mf"]
        verbs = [c.split(" ")[0] for c in server.commands]
        assert "MLSD" in verbs and "NLST" in verbs
        assert verbs.index("MLSD") < verbs.index("NLST")
