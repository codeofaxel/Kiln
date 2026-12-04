"""A printer's file port on loopback: the port-6000 job upload, over real TLS.

It behaves as these printers are documented to: a sign-in frame answered
with four zero bytes (or refused with a refusal frame and a close), a session
frame answered with result 0, an upload start answered with the piece size,
the pieces taken with no answer between them, and one answer at the end.  It
checks every piece's number, offset and size and the whole file's MD5, and
keeps what it accepted in ``files`` by name.

A client that waits for an answer after a piece gets ``result -9203`` and a
closed connection once the next piece is late, as the printers do.  The
server takes connections one after another until :meth:`close`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import socket
import ssl
import struct
import threading
from typing import Any

SERVER_TIMEOUT_S = 10.0
#: How long the server waits for the next piece before calling the client out.
PIECE_GAP_S = 1.0

_HEADER = struct.Struct("<IIII")
SIGN_IN = 0x0101013F
SIGN_IN_ANSWER = 0x0001013F
REQUEST = 0x0102013F
ANSWER = 0x0002013F
REFUSED = 0x0003013F


class PrinterFilePort(threading.Thread):
    """The stand-in; ``files`` holds the jobs it accepted, ``requests`` every JSON request it read."""

    def __init__(
        self,
        context: ssl.SSLContext,
        *,
        access_code: str = "12345678",
        piece_kib: int = 255,
        start_result: int | None = None,
        start_offset: int = 0,
        final_result: int = 0,
    ) -> None:
        super().__init__(daemon=True)
        self._context = context
        self._code = access_code
        self._piece_kib = piece_kib
        self._start_result = start_result
        self._start_offset = start_offset
        self._final_result = final_result
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self.files: dict[str, bytes] = {}
        self.requests: list[dict[str, Any]] = []
        self.connections = 0
        self.failures: list[str] = []
        self._closing = threading.Event()

    def close(self) -> None:
        self._closing.set()
        with contextlib.suppress(OSError):
            self._listener.close()

    def run(self) -> None:
        while not self._closing.is_set():
            try:
                raw, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.connections += 1
            raw.settimeout(SERVER_TIMEOUT_S)
            try:
                with self._context.wrap_socket(raw, server_side=True) as conn:
                    self._serve(conn)
            except (OSError, ssl.SSLError, ValueError) as exc:
                self.failures.append(f"{type(exc).__name__}: {exc}")
            finally:
                with contextlib.suppress(OSError):
                    raw.close()

    # -- frames ---------------------------------------------------------

    @staticmethod
    def _exactly(conn: ssl.SSLSocket, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = conn.recv(count - len(data))
            if not chunk:
                raise ConnectionError("client closed")
            data += chunk
        return data

    def _frame(self, conn: ssl.SSLSocket) -> tuple[int, bytes]:
        length, kind, _number, zero = _HEADER.unpack(self._exactly(conn, _HEADER.size))
        if zero != 0:
            raise ValueError("header's last field is not zero")
        return kind, self._exactly(conn, length) if length else b""

    @staticmethod
    def _send(conn: ssl.SSLSocket, kind: int, payload: bytes) -> None:
        conn.sendall(_HEADER.pack(len(payload), kind, 1, 0) + payload)

    def _answer(self, conn: ssl.SSLSocket, body: dict[str, Any]) -> None:
        self._send(conn, ANSWER, json.dumps(body).encode())

    def _request(self, conn: ssl.SSLSocket) -> tuple[dict[str, Any], bytes]:
        kind, payload = self._frame(conn)
        if kind != REQUEST:
            raise ValueError(f"expected a request frame, got {kind:#x}")
        text, _, data = payload.partition(b"\n\n")
        body = json.loads(text)
        self.requests.append(body)
        return body, data

    # -- the conversation -----------------------------------------------

    def _serve(self, conn: ssl.SSLSocket) -> None:
        kind, payload = self._frame(conn)
        expected = b"bblp".ljust(8, b"\0") + self._code.encode().ljust(8, b"\0")
        if kind != SIGN_IN or payload != expected:
            self._send(conn, REFUSED, b"\xff\xff\xff\xff\x00\x00\x00\x00")
            return
        self._send(conn, SIGN_IN_ANSWER, b"\0\0\0\0")

        session, _ = self._request(conn)
        if session.get("mtype") != 12291 or session.get("req", {}).get("mtype") != 12289:
            raise ValueError("not a session request")
        self._answer(conn, {"mtype": 12291, "sequence": 0, "result": 0, "reply": {}})

        start, _ = self._request(conn)
        req = start.get("req", {})
        number = start.get("sequence")
        if start.get("cmdtype") != 5 or start.get("mtype") != 12289 or req.get("storage") != "emmc":
            raise ValueError("not an upload start")
        name, total = req["path"], req["total"]
        result = self._start_result
        if result is None:
            result = 19 if name in self.files else 1
        reply = {"chunk_size": self._piece_kib, "offset": self._start_offset}
        self._answer(conn, {"cmdtype": 5, "mtype": 12289, "result": result, "sequence": number, "reply": reply})
        if result not in (1, 19):
            return

        received = b""
        expected_piece = 0
        while True:
            conn.settimeout(PIECE_GAP_S if expected_piece else SERVER_TIMEOUT_S)
            try:
                body, data = self._request(conn)
            except TimeoutError:
                self._answer(conn, {"cmdtype": 5, "mtype": 12289, "result": -9203, "sequence": number})
                return
            conn.settimeout(SERVER_TIMEOUT_S)
            piece = body.get("req", {})
            ok = (
                body.get("cmdtype") == 5
                and body.get("sequence") == number
                and piece.get("frag_id") == expected_piece
                and piece.get("offset") == len(received)
                and piece.get("size") == len(data)
                and len(data) <= self._piece_kib * 1024
            )
            if not ok:
                self._answer(conn, {"cmdtype": 5, "mtype": 12289, "result": -1, "sequence": number})
                return
            received += data
            expected_piece += 1
            if "file_md5" in piece:
                break
        good = len(received) == total and piece["file_md5"] == hashlib.md5(received).hexdigest()
        final = self._final_result if good else -2
        if final == 0:
            self.files[name] = received
        self._answer(conn, {"cmdtype": 5, "mtype": 12289, "result": final, "sequence": number})
