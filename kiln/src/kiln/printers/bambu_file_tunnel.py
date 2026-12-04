"""Sends a print job into a Bambu Lab printer's internal storage over its file port.

A printer that keeps print jobs in internal storage takes a job on TCP port
6000, inside TLS: a sign-in frame, a session frame, then one upload on a single
request number.  The printer answers the upload once before the first piece
(the piece size, and whether a job of that name is replaced) and once after
the last.  The pieces go back to back with no read between them, and the last
one carries the MD5 of the whole file.  The print is then started over MQTT
with :func:`internal_job_url`.

Every frame is a 16-byte little-endian header (payload length, frame kind,
frame number, zero) followed by its payload, written as two separate writes.
A request or answer payload is one JSON object; a piece adds a blank line and
the piece's bytes after it.

:func:`send_job` takes a socket whose TLS handshake (and certificate check) the
caller has already done, so the adapter's own TLS policy governs this port as
it governs the others.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import ssl
import struct
import time
from dataclasses import dataclass
from typing import Any

FILE_PORT = 6000
USERNAME = "bblp"

_HEADER = struct.Struct("<IIII")
_SIGN_IN = 0x0101013F
_SIGN_IN_ANSWER = 0x0001013F
_REQUEST = 0x0102013F
_REFUSED = 0x0003013F
_REFUSED_PAYLOAD = b"\xff\xff\xff\xff"
_SESSION_KIND = 12291
_CALL_KIND = 12289
_UPLOAD = 5
_UPLOAD_NUMBER = 1
#: An upload answer: finished, carry on sending, or carry on and replace the job kept under that name.
_DONE, _GO_ON, _REPLACES = 0, 1, 19
#: The printer states its piece size in units of this many bytes.
_PIECE_UNIT = 1024
#: Sign-in fields are padded with NUL bytes to this length.
_FIELD = 8
#: No answer on this port is larger; a bigger length means the stream is not this protocol.
_MAX_ANSWER = 1 << 20
_PIECE_BREAK = b"\n\n"

#: Where a failure happened, in the order a send meets them.
SIGN_IN, SESSION, START, SEND, FINISH = "sign_in", "session", "start", "send", "finish"


class FileTunnelError(Exception):
    """The printer's file port refused the job or the connection broke off.

    *stage* is one of :data:`SIGN_IN`, :data:`SESSION`, :data:`START`,
    :data:`SEND`, :data:`FINISH`; *result* is the printer's own result number
    when it gave one.
    """

    def __init__(self, message: str, *, stage: str, result: int | None = None) -> None:
        super().__init__(message)
        self.stage = stage
        self.result = result


@dataclass(frozen=True)
class SentJob:
    """A job the printer accepted into internal storage."""

    name: str
    size: int
    md5: str
    replaced: bool


def internal_job_url(name: str) -> str:
    """The address an MQTT print start gives for a job in internal storage."""
    return f"brtc://emmc/{name}"


def sign_in_payload(access_code: str) -> bytes:
    """The 16-byte sign-in payload: user name, then access code, each NUL-padded to eight bytes."""
    user = USERNAME.encode("ascii")
    try:
        code = access_code.encode("ascii")
    except UnicodeEncodeError as exc:
        raise FileTunnelError(
            "the access code holds characters a printer access code never has", stage=SIGN_IN
        ) from exc
    if not code or len(code) > _FIELD:
        raise FileTunnelError(f"the access code must be 1 to {_FIELD} characters", stage=SIGN_IN)
    return user.ljust(_FIELD, b"\0") + code.ljust(_FIELD, b"\0")


def file_md5(path: str) -> str:
    """Lowercase hex MD5 of the file at *path*."""
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class _Link:
    """One signed-in connection: numbered frames out, whole frames in."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._number = 0

    def send(self, kind: int, payload: bytes, *, stage: str) -> None:
        self._number += 1
        try:
            self._sock.sendall(_HEADER.pack(len(payload), kind, self._number, 0))
            self._sock.sendall(payload)
        except (OSError, ssl.SSLError) as exc:
            raise FileTunnelError("the connection broke while sending", stage=stage) from exc

    def send_json(self, body: dict[str, Any], *, stage: str, tail: bytes = b"") -> None:
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send(_REQUEST, data + (_PIECE_BREAK + tail if tail else b""), stage=stage)

    def _exactly(self, count: int, deadline: float, *, stage: str) -> bytes:
        chunks: list[bytes] = []
        wanted = count
        while wanted:
            left = deadline - time.monotonic()
            if left <= 0:
                raise FileTunnelError("the printer stopped answering", stage=stage)
            try:
                self._sock.settimeout(left)
                chunk = self._sock.recv(wanted)
            except TimeoutError as exc:
                raise FileTunnelError("the printer stopped answering", stage=stage) from exc
            except (OSError, ssl.SSLError) as exc:
                raise FileTunnelError("the connection broke while waiting for the printer", stage=stage) from exc
            if not chunk:
                raise FileTunnelError("the printer closed the connection", stage=stage)
            chunks.append(chunk)
            wanted -= len(chunk)
        return b"".join(chunks)

    def frame(self, deadline: float, *, stage: str) -> tuple[int, bytes]:
        length, kind, _number, _zero = _HEADER.unpack(self._exactly(_HEADER.size, deadline, stage=stage))
        if length > _MAX_ANSWER:
            raise FileTunnelError("the printer's answer was not one Kiln can read", stage=stage)
        return kind, self._exactly(length, deadline, stage=stage) if length else b""

    def answer(self, deadline: float, *, stage: str, wanted: Any) -> dict[str, Any]:
        """The next JSON answer *wanted* accepts; frames it does not are skipped."""
        while True:
            kind, payload = self.frame(deadline, stage=stage)
            if kind == _REFUSED:
                raise FileTunnelError("the printer refused the request", stage=stage)
            try:
                body = json.loads(payload.split(_PIECE_BREAK, 1)[0].decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(body, dict) and wanted(body):
                return body


def _result(body: dict[str, Any]) -> int | None:
    value = body.get("result")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _is_upload_answer(body: dict[str, Any]) -> bool:
    return body.get("cmdtype") == _UPLOAD and body.get("sequence") == _UPLOAD_NUMBER


def send_job(
    sock: socket.socket,
    access_code: str,
    local_path: str,
    name: str,
    *,
    answer_timeout: float = 10.0,
    finish_timeout: float = 120.0,
) -> SentJob:
    """Put the file at *local_path* into the printer's internal storage as *name*.

    Returns once the printer reports the whole job received and its MD5
    checked; raises :class:`FileTunnelError` otherwise.  The caller owns
    *sock* and closes it.
    """
    size = os.path.getsize(local_path)
    if size <= 0:
        raise FileTunnelError("the file is empty", stage=START)
    md5 = file_md5(local_path)
    link = _Link(sock)

    link.send(_SIGN_IN, sign_in_payload(access_code), stage=SIGN_IN)
    kind, payload = link.frame(time.monotonic() + answer_timeout, stage=SIGN_IN)
    if kind != _SIGN_IN_ANSWER or payload.startswith(_REFUSED_PAYLOAD):
        raise FileTunnelError("the printer turned down the sign-in", stage=SIGN_IN)

    link.send_json(
        {
            "sequence": 0,
            "mtype": _SESSION_KIND,
            "req": {"t_av": 0, "mtype": _CALL_KIND, "peer_t": 3, "pid": "", "ver": ""},
        },
        stage=SESSION,
    )
    session = link.answer(
        time.monotonic() + answer_timeout, stage=SESSION, wanted=lambda b: b.get("mtype") == _SESSION_KIND
    )
    if _result(session) != _DONE:
        raise FileTunnelError("the printer would not open a file session", stage=SESSION, result=_result(session))

    link.send_json(
        {
            "mtype": _CALL_KIND,
            "cmdtype": _UPLOAD,
            "sequence": _UPLOAD_NUMBER,
            "req": {"type": "model", "storage": "emmc", "path": name, "total": size},
        },
        stage=START,
    )
    opened = link.answer(time.monotonic() + answer_timeout, stage=START, wanted=_is_upload_answer)
    result = _result(opened)
    if result not in (_GO_ON, _REPLACES):
        raise FileTunnelError("the printer would not take the job", stage=START, result=result)
    reply = opened.get("reply") if isinstance(opened.get("reply"), dict) else {}
    piece_units = reply.get("chunk_size")
    if not isinstance(piece_units, int) or isinstance(piece_units, bool) or piece_units <= 0:
        raise FileTunnelError("the printer gave no piece size", stage=START, result=result)
    if reply.get("offset", 0) != 0:
        raise FileTunnelError("the printer asked to resume an earlier upload", stage=START, result=result)
    piece = piece_units * _PIECE_UNIT

    sock.settimeout(answer_timeout)
    with open(local_path, "rb") as fh:
        offset = 0
        number = 0
        while offset < size:
            data = fh.read(min(piece, size - offset))
            if not data:
                raise FileTunnelError("the file got shorter while it was being sent", stage=SEND)
            req: dict[str, Any] = {"frag_id": number, "offset": offset, "size": len(data)}
            if offset + len(data) >= size:
                req["file_md5"] = md5
            link.send_json(
                {"mtype": _CALL_KIND, "cmdtype": _UPLOAD, "sequence": _UPLOAD_NUMBER, "req": req},
                stage=SEND,
                tail=data,
            )
            offset += len(data)
            number += 1

    finished = link.answer(
        time.monotonic() + finish_timeout,
        stage=FINISH,
        wanted=lambda b: _is_upload_answer(b) and _result(b) != _GO_ON,
    )
    if _result(finished) != _DONE:
        raise FileTunnelError("the printer did not keep the job", stage=FINISH, result=_result(finished))
    return SentJob(name=name, size=size, md5=md5, replaced=result == _REPLACES)
