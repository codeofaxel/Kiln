"""A print relayed from the web answers in plain words when it cannot start.

Driven through the real executor (:func:`kiln.bridge_client.handle_relay_request`)
and, for the download, the real fetcher with only the network stood in: a
print that names no saved make, a saved make the servers will not hand over,
and a saved make that is not an STL.
"""

from __future__ import annotations

import io
import json
import shutil
import urllib.error
import zipfile
from pathlib import Path

import pytest

from kiln import bridge_client
from kiln.plain_words import technical_words


def _print(args, *, call_tool, fetch_artifact):
    resp = bridge_client.handle_relay_request(
        {"request_id": "r1", "tool_name": "slice_and_print", "args": args},
        call_tool=call_tool, fetch_artifact=fetch_artifact,
    )
    assert resp["request_id"] == "r1"
    return resp


def _the_print_tool(ran):
    """The print tool's own signature: a file to print is required."""

    def slice_and_print(input_path, printer_name=None, **_rest):
        ran.append(input_path)
        return {"success": True, "input_path": input_path}

    return lambda name, args: slice_and_print(**args)


def test_a_print_naming_no_saved_make_is_refused_before_the_print_tool_runs():
    ran: list[str] = []
    resp = _print({"printer_name": "garage"}, call_tool=_the_print_tool(ran),
                  fetch_artifact=lambda token: pytest.fail("nothing to download"))
    assert ran == []
    # The print's own refusal, not a failure on this computer.
    assert resp["ok"] is True
    error = resp["result"]["error"]
    assert resp["result"]["success"] is False and error["code"] == bridge_client.NO_MAKE_TO_PRINT_CODE
    assert technical_words(error["message"]) == [], error["message"]
    assert "Nothing was sent to the printer." in error["message"]


class _Refused:
    def __init__(self, status: int, body: dict) -> None:
        self.status, self.body = status, json.dumps(body).encode()

    def __call__(self, request, timeout=0):
        raise urllib.error.HTTPError(
            request.full_url, self.status, "Payment Required" if self.status == 402 else "Refused",
            {}, io.BytesIO(self.body),
        )


@pytest.mark.parametrize("status, body, code, says, retryable", [
    (402, {"success": False, "code": "KEEP_REQUIRED",
           "error": "Your file is ready — keeping it is what downloads it (free includes 3 keeps a month)."},
     "KEEP_REQUIRED", "keeping it is what downloads it", False),
    (401, {"error": "invalid_bearer", "hint": "run `kiln signin`"}, "KILN_AUTH_REJECTED", "sign-in", False),
    (404, {"error": "not_found"}, "NOT_FOUND", "isn't on your Kiln account", False),
    (503, {"error": "print_file_key_unavailable", "code": "PRINT_FILE_KEY_UNAVAILABLE",
           "message": "The print file is sealed and the key isn't here right now. Try again shortly.",
           "retryable": True},
     "PRINT_FILE_KEY_UNAVAILABLE", "Try again shortly", True),
], ids=["keep-wall", "signed-out", "make-gone", "sealed"])
def test_a_saved_make_the_servers_refuse_is_said_with_their_words_and_a_code(
    monkeypatch, status, body, code, says, retryable,
):
    monkeypatch.setattr(bridge_client, "_open_download", _Refused(status, body))
    ran: list[str] = []
    resp = _print({"cloud_artifact_token": "tok", "printer_name": "garage"}, call_tool=_the_print_tool(ran),
                  fetch_artifact=bridge_client._default_artifact_fetcher(lambda: "bearer"))
    assert ran == []
    assert resp["ok"] is True, resp            # a refusal, not a crash
    error = resp["result"]["error"]
    assert (error["code"], error["retryable"]) == (code, retryable)
    message = error["message"]
    assert says in message and "Nothing was sent to the printer." in message
    assert str(status) not in message and "HTTP" not in message and "Payment Required" not in message
    assert technical_words(message) == [], message


class _Download:
    def __init__(self, data: bytes, disposition: str | None) -> None:
        self.left = data
        self.headers = {"Content-Disposition": disposition} if disposition else {}

    def read(self, size=-1):
        out, self.left = self.left[:size] if size > 0 else self.left, self.left[size:] if size > 0 else b""
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _three_mf() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("3D/3dmodel.model", "<model/>")
    return buf.getvalue()


@pytest.mark.parametrize("data, disposition, ending", [
    (_three_mf(), 'inline; filename="model.3mf"', ".3mf"),
    (_three_mf(), None, ".3mf"),                                   # read from the bytes
    (b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", 'inline; filename="model.obj"', ".obj"),
    (b"solid x\nendsolid x\n", 'inline; filename="../../evil.sh"', ".stl"),   # never a name from the answer
], ids=["3mf-named", "3mf-sniffed", "obj-named", "hostile-name"])
def test_a_saved_make_is_kept_under_its_own_kind_inside_kilns_folder(monkeypatch, data, disposition, ending):
    from kiln.output_paths import kiln_temp_dir

    monkeypatch.setattr(bridge_client, "_open_download", lambda request, timeout=0: _Download(data, disposition))
    monkeypatch.setattr("kiln.served_makes.lay_notes_beside", lambda *a, **k: None)
    ran: list[str] = []
    resp = _print({"cloud_artifact_token": "tok"}, call_tool=_the_print_tool(ran),
                  fetch_artifact=bridge_client._default_artifact_fetcher(lambda: "bearer"))
    assert resp["ok"] is True and len(ran) == 1, resp
    path = Path(ran[0])
    try:
        assert path.name == f"model{ending}"
        assert path.parent.name.startswith("kiln-relay-")
        assert path.resolve().parent.parent == Path(kiln_temp_dir()).resolve()
        assert path.read_bytes() == data
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)
