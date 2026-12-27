"""A stand-in for a printer camera that sends a video stream.

It answers the way such a printer does: over an encrypted connection, with a
certificate it signed itself, asking for the printer's login, then sending one
small H.264 picture over and over.  A real program can cut a real picture out
of it, so a test can run the program instead of standing in for it.
"""

from __future__ import annotations

import base64
import contextlib
import socket
import ssl
import struct
import tempfile
import threading
from pathlib import Path

from tests._fake_bambu_camera import _self_signed_cert

#: One 64 by 64 picture as an H.264 encoder writes it: its two parameter sets, then the picture.
_SEQUENCE_SET = base64.b64decode("Z0LACtxCbARAAAADAEAAAAMAg8SJ4A==")
_PICTURE_SET = base64.b64decode("aM4PLIA=")
_PICTURE = base64.b64decode("ZYiEBLxGKAAIRMcAATxY4AApZScnJ1111111111114A=")

_DESCRIPTION = (
    "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=camera\r\nt=0 0\r\na=control:*\r\n"
    "m=video 0 RTP/AVP 96\r\nc=IN IP4 0.0.0.0\r\na=rtpmap:96 H264/90000\r\n"
    "a=fmtp:96 packetization-mode=1;profile-level-id=42C00A;sprop-parameter-sets="
    f"{base64.b64encode(_SEQUENCE_SET).decode()},{base64.b64encode(_PICTURE_SET).decode()}\r\n"
    "a=control:track1\r\n"
)


class FakeStreamCamera:
    """Serve the picture to every viewer that opens the connection and signs in."""

    def __init__(self, access_code: str = "12345678") -> None:
        self._login = f"bblp:{access_code}"
        #: What reached the camera, in order: ``"turned away"`` for a viewer
        #: that would not take its certificate, else each request's name.
        self.seen: list[str] = []
        self._stop = threading.Event()
        cert, key = _self_signed_cert(Path(tempfile.mkdtemp(prefix="fake-stream-camera-")))
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(str(cert), str(key))
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def __enter__(self) -> FakeStreamCamera:
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        with contextlib.suppress(OSError):
            self._sock.close()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                raw, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(raw,), daemon=True).start()

    def _handle(self, raw: socket.socket) -> None:
        try:
            conn = self._ctx.wrap_socket(raw, server_side=True)
        except (ssl.SSLError, OSError):
            self.seen.append("turned away")
            raw.close()
            return
        with conn, contextlib.suppress(OSError):
            self._answer(conn)

    def _answer(self, conn: ssl.SSLSocket) -> None:
        buffer, signed_in = b"", False
        while not self._stop.is_set():
            while b"\r\n\r\n" not in buffer:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buffer += chunk
            head, buffer = buffer.split(b"\r\n\r\n", 1)
            first, *lines = head.decode("utf-8", "replace").split("\r\n")
            asked = first.split()[0]
            fields = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines)}
            answer = f"RTSP/1.0 200 OK\r\nCSeq: {fields.get('cseq', '0')}\r\n"
            login = fields.get("authorization", "").removeprefix("Basic ")
            signed_in = signed_in or (bool(login) and base64.b64decode(login).decode() == self._login)
            if asked != "OPTIONS" and not signed_in:
                conn.sendall(
                    answer.replace("200 OK", "401 Unauthorized").encode()
                    + b'WWW-Authenticate: Basic realm="camera"\r\n\r\n'
                )
                continue
            self.seen.append(asked)
            body = ""
            if asked == "OPTIONS":
                answer += "Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n"
            elif asked == "DESCRIBE":
                body = _DESCRIPTION
                answer += f"Content-Type: application/sdp\r\nContent-Length: {len(body)}\r\n"
            elif asked == "SETUP":
                answer += "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\nSession: 1\r\n"
            else:
                answer += "Session: 1\r\n"
            conn.sendall(f"{answer}\r\n{body}".encode())
            if asked == "PLAY":
                threading.Thread(target=self._send_pictures, args=(conn,), daemon=True).start()
            elif asked == "TEARDOWN":
                return

    def _send_pictures(self, conn: ssl.SSLSocket) -> None:
        number = 0
        units = (_SEQUENCE_SET, _PICTURE_SET, _PICTURE)
        with contextlib.suppress(OSError, ValueError):
            for shown in range(300):
                for unit in units:
                    last = 0x80 if unit is units[-1] else 0
                    packet = struct.pack("!BBHII", 0x80, 96 | last, number & 0xFFFF, shown * 9000, 7) + unit
                    conn.sendall(b"$\0" + struct.pack("!H", len(packet)) + packet)
                    number += 1
                if self._stop.wait(0.1):
                    return
