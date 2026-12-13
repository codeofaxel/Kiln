"""A printer's file server on loopback: implicit FTPS with real TLS.

Kiln sends a transfer command on the control connection and opens a TLS data
connection beside it.  Printer file servers differ in which they wait for:

* ``answer_first`` answers the command (150) and only then starts TLS on the
  data connection.  vsftpd works this way, and answers MLSD with
  ``500 Unknown command.``
* ``handshake_first`` starts TLS on the data connection as soon as it is
  accepted, and answers the command only after that handshake.

The server keeps a small file system: which folders exist (``folders``;
``None`` answers every folder), whether a file can be stored at all
(``writable``), and the files it holds (``files``, keyed by full path).  It
serves control connections one after another until :meth:`close`.
"""

from __future__ import annotations

import contextlib
import datetime
import posixpath
import socket
import ssl
import threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from kiln.printers.bambu import _ImplicitFTP_TLS

#: Long enough for a loopback handshake, short enough that a client waiting on
#: a server that waits on it fails the test quickly.
CLIENT_TIMEOUT_S = 3.0
SERVER_TIMEOUT_S = 10.0
STYLES = ("answer_first", "handshake_first")


def server_tls_context(folder: Path) -> ssl.SSLContext:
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


def client_tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def connected_client(server: PrinterFileServer) -> _ImplicitFTP_TLS:
    """Kiln's own client class, logged in to *server* with a protected data channel."""
    ftp = _ImplicitFTP_TLS(context=client_tls_context())
    ftp.connect("127.0.0.1", server.port, timeout=CLIENT_TIMEOUT_S)
    ftp.login("bblp", "12345678")
    ftp.prot_p()
    return ftp


def _folder(arg: str) -> str:
    path = posixpath.normpath(arg.strip() or "/")
    return "/" if path in ("/", "//") else path


class PrinterFileServer(threading.Thread):
    """Control connections one after another; passive data connections in the given style."""

    def __init__(
        self,
        ctx: ssl.SSLContext,
        style: str,
        *,
        folders: set[str] | None = None,
        writable: bool = True,
    ) -> None:
        super().__init__(daemon=True)
        self.ctx = ctx
        self.style = style
        self.folders = folders
        self.writable = writable
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.2)
        self.port = self.listener.getsockname()[1]
        #: When set, NLST answers these names whatever folder it is asked about.
        self.listing: list[bytes] | None = None
        self.files: dict[str, bytes] = {}
        self.received: dict[str, bytes] = {}
        self.commands: list[str] = []
        self._closing = threading.Event()
        self._data_listener: socket.socket | None = None
        self._early: threading.Thread | None = None
        self._early_conn: list[ssl.SSLSocket] = []

    def close(self) -> None:
        self._closing.set()

    # -- what exists -------------------------------------------------------
    def _is_folder(self, path: str) -> bool:
        return self.folders is None or _folder(path) in self.folders

    def _names_in(self, folder: str) -> list[bytes]:
        if self.listing is not None:
            return list(self.listing)
        return [
            posixpath.basename(path).encode()
            for path in sorted(self.files)
            if posixpath.dirname(path) == _folder(folder)
        ]

    # -- control connections -----------------------------------------------
    def run(self) -> None:
        try:
            while not self._closing.is_set():
                try:
                    raw, _ = self.listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                self._session(raw)
        finally:
            self.listener.close()

    def _session(self, raw: socket.socket) -> None:
        try:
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
                if not self._answer(ctl, verb.upper(), arg):
                    break
        except (OSError, ssl.SSLError):
            pass
        finally:
            self._close_passive()
            raw.close()

    def _answer(self, ctl: ssl.SSLSocket, verb: str, arg: str) -> bool:
        if verb == "QUIT":
            self._say(ctl, "221 bye")
            return False
        if verb == "USER":
            self._say(ctl, "331 password please")
        elif verb == "PASS":
            self._say(ctl, "230 logged in")
        elif verb in ("PBSZ", "PROT", "TYPE"):
            self._say(ctl, "200 ok")
        elif verb == "CWD":
            self._say(ctl, "250 ok" if self._is_folder(arg) else "550 Failed to change directory.")
        elif verb == "PASV":
            self._open_passive(ctl)
        elif verb == "SIZE":
            found = self.files.get(arg)
            self._say(ctl, f"213 {len(found)}" if found is not None else "550 Could not get file size.")
        elif verb == "MDTM":
            self._say(ctl, "213 20261130120000" if arg in self.files else "550 Could not get file modification time.")
        elif verb == "DELE":
            if self.files.pop(arg, None) is None:
                self._say(ctl, "550 Delete operation failed.")
            else:
                self._say(ctl, "250 Delete operation successful.")
        elif verb == "STOR" and not (self.writable and self._is_folder(posixpath.dirname(arg))):
            self._close_passive()
            self._say(ctl, "553 Could not create file.")
        elif verb == "RETR" and arg not in self.files:
            self._close_passive()
            self._say(ctl, "550 Failed to open file.")
        elif verb in ("NLST", "STOR", "RETR"):
            self._transfer(ctl, verb, arg)
        else:
            self._close_passive()
            self._say(ctl, "500 Unknown command.")
        return True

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
        with contextlib.suppress(OSError, ssl.SSLError):
            self._early_conn.append(self._accept_data())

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
            names = self._names_in(arg) if self._is_folder(arg) else []
            data.sendall(b"".join(name + b"\r\n" for name in names))
        elif verb == "RETR":
            data.sendall(self.files[arg])
        else:
            chunks = []
            while chunk := data.recv(65536):
                chunks.append(chunk)
            self.received[arg] = self.files[arg] = b"".join(chunks)
        with contextlib.suppress(OSError, ssl.SSLError):
            data.unwrap()
        data.close()
        self._close_passive()
        self._say(ctl, "226 Transfer complete.")
