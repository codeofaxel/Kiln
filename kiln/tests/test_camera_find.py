"""A camera that is its own device beside a printer: found, shown, kept on a yes.

Covers the answer one address gives, which addresses may be asked, the
search, the camera check and keep through the registered tool and the
terminal command, the record a keep writes, every refusal, and that neither
changes the plate's record.  A loopback stand-in plays the camera and a
stand-in program cuts its picture; nothing off this machine is asked.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import stat
import threading
from pathlib import Path
from unittest import mock

import pytest
from click.testing import CliRunner

from kiln import _pro_camera_bridge, camera_find, plate_state
from kiln.cli import config as kiln_config
from kiln.printers.prusalink import PrusaLinkAdapter

_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 300 + b"\xff\xd9"
_SDP_VIDEO = "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=live\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
_SDP_SOUND = "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=live\r\nm=audio 0 RTP/AVP 0\r\n"
_SWITCH = "Turn on the camera's local stream in its maker's app."
_PRINTER = "mk4"
_PRINTER_HOST = "http://192.168.50.20"


class _Camera:
    """A loopback stand-in for a camera's stream server; ``kind`` picks how it answers."""

    def __init__(self, kind: str = "video", path: str = "/live") -> None:
        self.kind, self.path = kind, path
        self.asked: list[str] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _Camera:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(1)
                with contextlib.suppress(OSError):
                    self._talk(conn)

    def _talk(self, conn: socket.socket) -> None:
        buffer = b""
        while not self._stop.is_set():
            while b"\r\n\r\n" not in buffer:
                chunk = conn.recv(2048)
                if not chunk:
                    return
                buffer += chunk
            request, _, buffer = buffer.partition(b"\r\n\r\n")
            first = request.decode("latin-1").split("\r\n")[0]
            self.asked.append(first)
            verb, target = first.split()[0], first.split()[1]
            cseq = next((line.split(":")[1].strip() for line in request.decode().split("\r\n") if line.lower().startswith("cseq")), "0")
            if self.kind == "web":
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                return
            if verb == "OPTIONS":
                conn.sendall(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nPublic: OPTIONS, DESCRIBE\r\n\r\n".encode())
                continue
            if not target.endswith(self.path):
                conn.sendall(f"RTSP/1.0 404 Not Found\r\nCSeq: {cseq}\r\n\r\n".encode())
                continue
            if self.kind == "locked":
                conn.sendall(f"RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\nWWW-Authenticate: Basic realm=\"cam\"\r\n\r\n".encode())
                continue
            body = _SDP_VIDEO if self.kind == "video" else _SDP_SOUND
            head = f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nContent-Type: application/sdp\r\nContent-Length: {len(body)}\r\n\r\n"
            conn.sendall((head + body).encode())


def _route(port: int, path: str = "/live") -> camera_find.Route:
    return camera_find.Route("rtsp", port, path, _SWITCH)


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Mk4(PrusaLinkAdapter):
    """The real adapter on a printer whose own software lists no camera."""

    def _ask_camera_list(self) -> bool:
        return False


@pytest.fixture
def printer(tmp_path, monkeypatch):
    """A saved Prusa with no camera, its config in a folder of this test's own."""
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(kiln_config, "get_config_path", lambda: path)
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    kiln_config.save_printer(_PRINTER, "prusalink", _PRINTER_HOST, api_key="key", printer_model="prusa_mk4", probe=False)
    adapter = _Mk4(host=_PRINTER_HOST, api_key="key")
    adapter.declare_printer_model("prusa_mk4")
    return adapter


@pytest.fixture
def cutter(tmp_path, monkeypatch):
    """A stand-in for the program that cuts a picture; records the address it was handed."""
    seen = tmp_path / "cut.log"
    frame = tmp_path / "frame.bin"
    frame.write_bytes(_JPEG)
    program = tmp_path / "standin-cutter"
    program.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"open({str(seen)!r}, 'a').write(sys.argv[sys.argv.index('-i') + 1] + '\\n')\n"
        f"sys.stdout.buffer.write(open({str(frame)!r}, 'rb').read())\n",
        encoding="utf-8",
    )
    program.chmod(program.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr("kiln.printers.base.find_ffmpeg", lambda: str(program))
    monkeypatch.setattr("kiln.output_paths.kiln_temp_dir", lambda: str(tmp_path))
    return seen


@pytest.fixture
def served(monkeypatch):
    """Kiln's servers say where this model's camera answers; ``served(port)`` sets it, ``served(None)`` takes it away."""

    def say(port: int | None, path: str = "/live") -> None:
        find = None if port is None else {"scheme": "rtsp", "port": port, "path": path, "switch_on": _SWITCH}
        monkeypatch.setattr(_pro_camera_bridge, "stream_route", lambda model: find)
        monkeypatch.setattr(_pro_camera_bridge, "kept_route", lambda model: find)
        monkeypatch.setattr(_pro_camera_bridge, "last_miss", lambda model: None)

    return say


@pytest.fixture
def beside(monkeypatch):
    """The addresses beside the printer are this machine's loopback, and nothing else."""
    monkeypatch.setattr(camera_find, "addresses_near", lambda host: ["127.0.0.1"])


@pytest.fixture
def door(monkeypatch, printer):
    from kiln import server as srv

    monkeypatch.setattr(srv, "_video_route_block_for", lambda name: None)
    monkeypatch.setattr(srv, "_get_adapter", lambda: printer)
    registry = mock.Mock()
    registry.get.return_value = printer
    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    return srv


def _saved_entry() -> dict:
    import yaml

    return yaml.safe_load(kiln_config.get_config_path().read_text())["printers"][_PRINTER]


# ---------------------------------------------------------------------------
# One address
# ---------------------------------------------------------------------------


class TestStreamAnswers:
    def test_a_stream_with_video_is_video(self):
        with _Camera("video") as cam:
            assert camera_find.stream_answers("127.0.0.1", _route(cam.port)) == camera_find.VIDEO
            assert [line.split()[0] for line in cam.asked] == ["OPTIONS", "DESCRIBE"]

    def test_only_a_description_is_asked_for_never_the_video(self):
        with _Camera("video") as cam:
            camera_find.stream_answers("127.0.0.1", _route(cam.port))
            assert not [line for line in cam.asked if line.split()[0] in ("SETUP", "PLAY")]

    def test_a_stream_behind_a_login_is_locked(self):
        with _Camera("locked") as cam:
            assert camera_find.stream_answers("127.0.0.1", _route(cam.port)) == camera_find.LOCKED

    def test_a_stream_with_no_video_is_other(self):
        with _Camera("sound") as cam:
            assert camera_find.stream_answers("127.0.0.1", _route(cam.port)) == camera_find.OTHER

    def test_another_path_on_the_same_server_is_other(self):
        with _Camera("video", path="/elsewhere") as cam:
            assert camera_find.stream_answers("127.0.0.1", _route(cam.port)) == camera_find.OTHER

    def test_a_web_server_is_other(self):
        with _Camera("web") as cam:
            assert camera_find.stream_answers("127.0.0.1", _route(cam.port)) == camera_find.OTHER

    def test_nothing_listening_is_silent(self):
        assert camera_find.stream_answers("127.0.0.1", _route(_closed_port())) == camera_find.SILENT

    def test_a_server_that_never_answers_is_silent_within_its_wait(self):
        with socket.socket() as mute:
            mute.bind(("127.0.0.1", 0))
            mute.listen(1)
            said = camera_find.stream_answers("127.0.0.1", _route(mute.getsockname()[1]), answer_timeout=0.3)
        assert said == camera_find.SILENT


# ---------------------------------------------------------------------------
# Which addresses may be asked
# ---------------------------------------------------------------------------


class TestAddressesNear:
    @pytest.mark.parametrize("host", ["192.168.1.50", "http://192.168.1.50", "http://192.168.1.50:8080/", "192.168.1.50:80"])
    def test_a_private_address_gives_its_own_neighbors(self, host):
        near = camera_find.addresses_near(host)
        assert len(near) == 253 and "192.168.1.50" not in near
        assert all(address.startswith("192.168.1.") for address in near)

    @pytest.mark.parametrize("host", ["8.8.8.8", "https://203.0.113.9", "127.0.0.1", "localhost", "", "::1", "[fe80::1]"])
    def test_anything_else_gives_none(self, host):
        assert camera_find.addresses_near(host) == []

    def test_a_name_that_does_not_resolve_gives_none(self, monkeypatch):
        monkeypatch.setattr(socket, "gethostbyname", mock.Mock(side_effect=OSError("no such name")))
        assert camera_find.addresses_near("printer.local") == []

    def test_a_name_is_judged_by_the_address_it_resolves_to(self, monkeypatch):
        monkeypatch.setattr(socket, "gethostbyname", lambda name: "10.1.2.3")
        assert len(camera_find.addresses_near("http://printer.local")) == 253
        monkeypatch.setattr(socket, "gethostbyname", lambda name: "93.184.216.34")
        assert camera_find.addresses_near("http://printer.example") == []


# ---------------------------------------------------------------------------
# The search
# ---------------------------------------------------------------------------


class TestFindNear:
    def test_it_finds_the_camera_beside_the_printer(self, printer, beside):
        with _Camera("video") as cam:
            search = camera_find.find_near(_PRINTER_HOST, _route(cam.port))
        assert [f.address for f in search.found] == ["127.0.0.1"]
        assert search.found[0].url == f"rtsp://127.0.0.1:{cam.port}/live"
        assert search.asked == 1 and search.why == ""

    def test_a_printer_off_any_private_network_is_not_searched(self, printer, monkeypatch):
        asked = []
        monkeypatch.setattr(camera_find, "stream_answers", lambda *a, **k: asked.append(a) or camera_find.VIDEO)
        search = camera_find.find_near("https://printer.example.com", _route(554))
        assert search.why == "not_local" and search.found == () and asked == []

    def test_a_locked_camera_is_counted_not_found(self, printer, beside):
        with _Camera("locked") as cam:
            search = camera_find.find_near(_PRINTER_HOST, _route(cam.port))
        assert search.found == () and search.locked == 1

    def test_kilns_servers_never_search(self, printer, beside, monkeypatch):
        monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
        asked = []
        monkeypatch.setattr(camera_find, "stream_answers", lambda *a, **k: asked.append(a) or camera_find.VIDEO)
        with pytest.raises(RuntimeError, match="Kiln's servers are not on it"):
            camera_find.find_near(_PRINTER_HOST, _route(554))
        assert asked == []

    def test_a_camera_another_printer_already_uses_is_named(self, printer, beside):
        with _Camera("video") as cam:
            kiln_config.save_printer(
                "other", "prusalink", "http://192.168.50.21", api_key="k", printer_model="prusa_mk4",
                camera_stream_url=f"rtsp://127.0.0.1:{cam.port}/live", probe=False, set_active=False,
            )
            search = camera_find.find_near(_PRINTER_HOST, _route(cam.port))
        assert search.found[0].saved_for == "other"

    def test_the_whole_search_stops_at_its_time_limit(self, printer, monkeypatch):
        import time

        monkeypatch.setattr(camera_find, "addresses_near", lambda host: [f"127.0.0.{n}" for n in range(1, 200)])
        monkeypatch.setattr(camera_find, "stream_answers", lambda *a, **k: time.sleep(0.4) or camera_find.SILENT)
        began = time.monotonic()
        search = camera_find.find_near(_PRINTER_HOST, _route(554), budget=0.5)
        assert time.monotonic() - began < 3.0 and search.asked < 199


# ---------------------------------------------------------------------------
# The tool door
# ---------------------------------------------------------------------------


class TestTheCheckDoor:
    def test_a_camera_beside_the_printer_is_found_and_shown(self, door, served, beside, cutter, tmp_path):
        with _Camera("video") as cam:
            served(cam.port)
            reply = door.webcam_stream(printer_name=_PRINTER, action="check")
        assert reply["success"] is True, reply
        found = reply["nearby"]["found"]
        assert [row["address"] for row in found] == ["127.0.0.1"]
        assert Path(found[0]["picture"]).read_bytes() == _JPEG
        assert cutter.read_text().strip() == f"rtsp://127.0.0.1:{cam.port}/live"
        assert "a person has to look" in reply["summary"]
        assert 'action "keep"' in reply["next_step"] and "Only after they say yes" in reply["next_step"]

    def test_the_check_saves_nothing(self, door, served, beside, cutter, printer):
        with _Camera("video") as cam:
            served(cam.port)
            door.webcam_stream(printer_name=_PRINTER, action="check")
        assert "camera_stream_url" not in _saved_entry() and camera_find.KEPT_FIELD not in _saved_entry()
        assert printer.external_camera is None

    def test_nothing_found_says_what_to_turn_on_and_how_to_look_again(self, door, served, beside):
        served(_closed_port())
        reply = door.webcam_stream(printer_name=_PRINTER, action="check")
        assert reply["success"] is True and reply["nearby"]["found"] == []
        assert "none answered as this printer's camera" in reply["summary"]
        assert reply["next_step"].startswith(_SWITCH)
        assert 'action "check" again' in reply["next_step"] and "camera_stream_url" in reply["next_step"]

    def test_a_camera_behind_a_login_is_named_before_the_switch(self, door, served, beside):
        with _Camera("locked") as cam:
            served(cam.port)
            reply = door.webcam_stream(printer_name=_PRINTER, action="check")
        assert reply["nearby"]["found"] == [] and "asks for a login" in reply["summary"]
        assert reply["next_step"].startswith("Kiln can't look through a camera that asks for a login.")
        assert _SWITCH in reply["next_step"]

    def test_the_pictures_of_several_cameras_are_taken_at_the_same_time(self, monkeypatch, tmp_path):
        import time

        def slow_cut(url, **_kw):
            time.sleep(0.6)
            return _JPEG

        monkeypatch.setattr("kiln.printers.base.find_ffmpeg", lambda: "cutter")
        monkeypatch.setattr("kiln.printers.base.capture_rtsp_frame", slow_cut)
        monkeypatch.setattr("kiln.output_paths.kiln_temp_dir", lambda: str(tmp_path))
        cameras = [camera_find.Found(f"10.0.0.{n}", f"rtsp://10.0.0.{n}/live") for n in (20, 30, 40)]
        began = time.monotonic()
        pictures = camera_find._pictures(cameras, label="mk4")
        took = time.monotonic() - began
        assert sorted(pictures) == ["10.0.0.20", "10.0.0.30", "10.0.0.40"]
        assert all(Path(path).read_bytes() == _JPEG for path in pictures.values())
        assert took < 1.2, f"three pictures took {took:.2f} s, one after another"

    def test_a_model_with_no_such_camera_is_refused_as_before(self, door, served):
        served(None)
        reply = door.webcam_stream(printer_name=_PRINTER, action="check")
        assert reply["success"] is False and reply["error"]["code"] == "NO_CAMERA_CHECK"

    def test_no_answer_from_kilns_servers_is_said_and_nothing_is_asked(self, door, monkeypatch, beside):
        from kiln.served_answer import Miss

        monkeypatch.setattr(_pro_camera_bridge, "stream_route", lambda model: None)
        monkeypatch.setattr(_pro_camera_bridge, "last_miss", lambda model: Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED"))
        asked = []
        monkeypatch.setattr(camera_find, "stream_answers", lambda *a, **k: asked.append(a) or camera_find.VIDEO)
        reply = door.webcam_stream(printer_name=_PRINTER, action="check")
        assert reply["success"] is True and asked == []
        assert "Kiln is signed out" in reply["summary"] and "sign in" in reply["summary"]
        assert reply["nearby"]["why"] == "signed_out" and "camera_stream_url" in reply["next_step"]

    def test_without_the_camera_program_the_reply_offers_the_add_on(self, door, served, beside, monkeypatch):
        monkeypatch.setattr("kiln.printers.base.find_ffmpeg", lambda: None)
        with _Camera("video") as cam:
            served(cam.port)
            reply = door.webcam_stream(printer_name=_PRINTER, action="check")
        assert reply["nearby"]["found"][0]["picture"] is None
        assert reply["nearby"]["camera_addon"]["status"] in ("needed", "no_build")

    def test_a_printer_with_a_camera_of_its_own_is_not_searched(self, door, served, beside, printer, monkeypatch):
        monkeypatch.setattr(printer, "_ask_camera_list", lambda: True)
        searched = []
        monkeypatch.setattr(camera_find, "look_beside", lambda *a, **k: searched.append(a))
        served(554)
        door.webcam_stream(printer_name=_PRINTER, action="check")
        assert searched == []

    def test_hosted_refuses_before_any_printer_is_touched(self, door, monkeypatch):
        monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
        monkeypatch.setattr(door, "_get_registry", mock.Mock(side_effect=AssertionError("registry read")))
        for action in ("check", "keep"):
            reply = door.webcam_stream(printer_name=_PRINTER, action=action, camera_address="127.0.0.1")
            assert reply["success"] is False and reply["error"]["code"] == "LOCAL_ONLY"


class TestTheKeepDoor:
    def test_a_yes_saves_the_camera_with_how_it_was_found_and_who_said_so(self, door, served, beside, cutter, printer):
        with _Camera("video") as cam:
            served(cam.port)
            reply = door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="127.0.0.1")
            assert reply["success"] is True, reply
            entry = _saved_entry()
            assert entry["camera_stream_url"] == f"rtsp://127.0.0.1:{cam.port}/live"
            kept = entry[camera_find.KEPT_FIELD]
            assert kept["how"] == camera_find.HOW_FOUND and kept["by"] == camera_find.BY_AGENT and kept["said_at"]
            assert entry["host"] == _PRINTER_HOST and entry["api_key"] == "key" and entry["printer_model"] == "prusa_mk4"

    def test_every_picture_reader_then_sees_through_it(self, door, served, beside, cutter, printer):
        with _Camera("video") as cam:
            served(cam.port)
            assert plate_state.look(printer).camera is None
            door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="127.0.0.1")
            assert printer.snapshot_source == "user_supplied" and printer.has_camera is True
            assert printer.get_snapshot() == _JPEG
            shot = door.printer_snapshot(printer_name=_PRINTER)
            assert shot["success"] is True and shot["camera_source"] == "user_supplied"
            assert plate_state.camera_of(printer) == "user_supplied"

    def test_a_keep_changes_nothing_about_the_plate(self, door, served, beside, cutter, printer):
        plate_state.mark_occupied(printer, None, note="a part is on it")
        before = plate_state.read(printer).to_dict()
        with _Camera("video") as cam:
            served(cam.port)
            door.webcam_stream(printer_name=_PRINTER, action="check")
            door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="127.0.0.1")
        assert plate_state.read(printer).to_dict() == before and plate_state.read(printer).occupied

    def test_an_address_not_beside_the_printer_is_refused(self, door, served, beside):
        served(554)
        reply = door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="10.9.9.9")
        assert reply["success"] is False and reply["error"]["code"] == "CAMERA_NOT_KEPT"
        assert "not beside this printer" in reply["error"]["message"] and "camera_stream_url" not in _saved_entry()

    def test_an_address_that_is_not_answering_is_refused(self, door, served, beside):
        served(_closed_port())
        reply = door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="127.0.0.1")
        assert reply["error"]["code"] == "CAMERA_NOT_KEPT" and "not answering as a camera" in reply["error"]["message"]
        assert "camera_stream_url" not in _saved_entry()

    def test_a_camera_behind_a_login_is_refused_in_those_words(self, door, served, beside):
        with _Camera("locked") as cam:
            served(cam.port)
            reply = door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="127.0.0.1")
        message = reply["error"]["message"]
        assert reply["error"]["code"] == "CAMERA_NOT_KEPT" and "asks for a login" in message
        assert "not answering" not in message and "camera_stream_url" not in _saved_entry()

    def test_another_printers_camera_is_refused(self, door, served, beside):
        with _Camera("video") as cam:
            served(cam.port)
            kiln_config.save_printer(
                "other", "prusalink", "http://192.168.50.21", api_key="k", printer_model="prusa_mk4",
                camera_stream_url=f"rtsp://127.0.0.1:{cam.port}/live", probe=False, set_active=False,
            )
            reply = door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="127.0.0.1")
        assert reply["error"]["code"] == "CAMERA_NOT_KEPT" and "already saved as other's camera" in reply["error"]["message"]

    def test_a_later_check_finds_the_kept_camera_and_asks_for_nothing(self, door, served, beside, cutter):
        with _Camera("video") as cam:
            served(cam.port)
            door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="127.0.0.1")
            reply = door.webcam_stream(printer_name=_PRINTER, action="check")
        assert reply["nearby"]["found"][0]["saved_for"] == _PRINTER
        assert "its saved camera answered at 127.0.0.1" in reply["summary"] and reply["next_step"] == ""

    def test_keep_names_an_address(self, door, served):
        served(554)
        reply = door.webcam_stream(printer_name=_PRINTER, action="keep")
        assert reply["error"]["code"] == "VALIDATION_ERROR"

    def test_a_camera_typed_by_hand_later_takes_the_record_with_it(self, door, served, beside, cutter):
        with _Camera("video") as cam:
            served(cam.port)
            door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="127.0.0.1")
        kiln_config.save_printer(_PRINTER, "prusalink", _PRINTER_HOST, camera_stream_url="rtsp://192.168.50.77/live", probe=False)
        entry = _saved_entry()
        assert entry["camera_stream_url"] == "rtsp://192.168.50.77/live" and camera_find.KEPT_FIELD not in entry


# ---------------------------------------------------------------------------
# The other doors a person meets a missing camera at
# ---------------------------------------------------------------------------


class TestThePointer:
    def test_a_look_at_the_plate_says_how_to_get_a_camera(self, served, printer):
        served(554)
        why = plate_state.look(printer).why
        assert "no camera Kiln can read" in why and _SWITCH.rstrip(".") in why and 'action "check"' in why

    def test_a_snapshot_refusal_says_it_too(self, door, served):
        served(554)
        reply = door.printer_snapshot(printer_name=_PRINTER)
        assert reply["error"]["code"] == "NO_WEBCAM" and _SWITCH.rstrip(".") in reply["error"]["message"]

    def test_a_model_with_no_such_camera_gets_the_old_words(self, door, served, printer):
        served(None)
        assert plate_state.look(printer).why == "this printer has no camera Kiln can read, and none is registered for it"
        assert camera_find.pointer(printer) == ""

    def test_a_printer_that_has_a_camera_gets_none(self, served, printer):
        served(554)
        printer.set_external_camera(stream_url="rtsp://192.168.50.77/live")
        assert camera_find.pointer(printer) == ""

    def test_adding_the_printer_says_it(self, served, printer):
        from kiln.camera_check import camera_setup_line

        served(554)
        _handshake, line = camera_setup_line(printer, door="cli")
        assert line.startswith("Camera: ") and _SWITCH.rstrip(".") in line and "stream --check" in line

    def test_adding_a_printer_with_no_such_camera_says_what_it_said_before(self, served, printer):
        from kiln.camera_check import camera_setup_line

        served(None)
        _handshake, line = camera_setup_line(printer, door="cli")
        assert _SWITCH.rstrip(".") not in line and "stream --check" not in line


class TestLookAtPlate:
    """The registered ``look_at_plate`` tool, before a camera is kept and after."""

    @pytest.fixture
    def look(self, monkeypatch, printer):
        import kiln.server as srv
        from kiln.plugins import homing_tools

        tools: dict = {}

        class _MCP:
            def tool(self, *_a, **_k):
                return lambda fn: tools.setdefault(fn.__name__, fn)

        monkeypatch.setattr(srv, "_check_auth", lambda scope: None)
        monkeypatch.setattr(srv, "_resolve_control_target", lambda name=None: (printer, _PRINTER))
        homing_tools._HomingToolsPlugin().register(_MCP())
        return tools["look_at_plate"]

    def test_with_no_camera_the_refusal_says_what_to_turn_on(self, look, served):
        served(554)
        reply = look()
        assert reply["success"] is False
        assert _SWITCH.rstrip(".") in reply["error"]["message"] and 'action "check"' in reply["error"]["message"]

    def test_once_kept_it_hands_over_the_cameras_picture_and_judges_nothing(self, look, door, served, beside, cutter, printer, tmp_path):
        from tests.test_plate_camera import _png

        (tmp_path / "frame.bin").write_bytes(_png())
        plate_state.mark_occupied(printer, None, note="a part is on it")
        with _Camera("video") as cam:
            served(cam.port)
            door.webcam_stream(printer_name=_PRINTER, action="keep", camera_address="127.0.0.1")
            answer, _picture = look()
        assert answer["success"] is True and Path(answer["snapshot_path"]).read_bytes() == _png()
        assert plate_state.read(printer).occupied, "a picture alone settles nothing about the plate"


# ---------------------------------------------------------------------------
# The terminal
# ---------------------------------------------------------------------------


def _cli():
    from kiln.cli.main import cli

    return cli


class TestTheTerminal:
    def test_json_carries_what_was_found(self, served, beside, cutter, printer):
        with _Camera("video") as cam:
            served(cam.port)
            with mock.patch("kiln.cli.main._get_adapter_from_ctx", return_value=printer):
                result = CliRunner().invoke(_cli(), ["--printer", _PRINTER, "stream", "--check", "--json"])
        assert result.exit_code == 0, result.output
        nearby = json.loads(result.output)["data"]["nearby"]
        assert [row["address"] for row in nearby["found"]] == ["127.0.0.1"]
        assert "camera_stream_url" not in _saved_entry()

    def test_a_yes_at_the_terminal_keeps_it_as_the_persons_own_word(self, served, beside, cutter, printer, monkeypatch):
        monkeypatch.setattr("kiln.cli.main._sharing_confirmable", lambda: True)
        with _Camera("video") as cam:
            served(cam.port)
            with mock.patch("kiln.cli.main._get_adapter_from_ctx", return_value=printer), mock.patch(
                "kiln.cli.main.click.confirm", return_value=True
            ) as asked:
                result = CliRunner().invoke(_cli(), ["--printer", _PRINTER, "stream", "--check"])
            assert result.exit_code == 0, result.output
            assert "Does it show this printer's plate?" in asked.call_args[0][0]
            assert _saved_entry()[camera_find.KEPT_FIELD]["by"] == camera_find.BY_PERSON
            assert f"Saved as {_PRINTER}'s camera" in result.output

    def test_a_no_keeps_nothing(self, served, beside, cutter, printer, monkeypatch):
        monkeypatch.setattr("kiln.cli.main._sharing_confirmable", lambda: True)
        with _Camera("video") as cam:
            served(cam.port)
            with mock.patch("kiln.cli.main._get_adapter_from_ctx", return_value=printer), mock.patch(
                "kiln.cli.main.click.confirm", return_value=False
            ):
                result = CliRunner().invoke(_cli(), ["--printer", _PRINTER, "stream", "--check"])
        assert "Kiln saved nothing." in result.output and "camera_stream_url" not in _saved_entry()

    def test_with_nobody_at_the_terminal_nothing_is_asked_or_kept(self, served, beside, cutter, printer):
        with _Camera("video") as cam:
            served(cam.port)
            with mock.patch("kiln.cli.main._get_adapter_from_ctx", return_value=printer), mock.patch(
                "kiln.cli.main.click.confirm", side_effect=AssertionError("asked")
            ):
                result = CliRunner().invoke(_cli(), ["--printer", _PRINTER, "stream", "--check"])
        assert result.exit_code == 0, result.output
        assert "stream --check` at a terminal" in result.output and "camera_stream_url" not in _saved_entry()

    def test_nothing_found_prints_the_switch_sentence(self, served, beside, printer):
        served(_closed_port())
        with mock.patch("kiln.cli.main._get_adapter_from_ctx", return_value=printer):
            result = CliRunner().invoke(_cli(), ["--printer", _PRINTER, "stream", "--check"])
        assert result.exit_code == 0, result.output
        assert _SWITCH in result.output and "stream --check` again" in result.output


# ---------------------------------------------------------------------------
# What Kiln's servers said, kept on this computer
# ---------------------------------------------------------------------------


class TestTheServedRoute:
    @pytest.fixture(autouse=True)
    def _no_local_copy(self, monkeypatch, tmp_path):
        monkeypatch.setattr(_pro_camera_bridge, "LOCAL_MODULE", "kiln_pro_is_not_installed_here.camera_fitment")
        monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
        os.makedirs(tmp_path / "home", exist_ok=True)
        _pro_camera_bridge._reset_for_tests()

    def test_one_answer_carries_the_word_and_the_route_and_both_are_kept(self, monkeypatch):
        find = {"scheme": "rtsp", "port": 554, "path": "/live", "switch_on": _SWITCH}
        asks = []
        monkeypatch.setattr(
            "kiln.server._pro_api_call",
            lambda tool, **kw: asks.append((tool, kw.get("printer_id"))) or {"success": True, "word": "add_on", "find": find},
        )
        assert _pro_camera_bridge.stream_route("prusa_mk4") == find
        assert _pro_camera_bridge.catalog_word("prusa_mk4") == "add_on"
        assert _pro_camera_bridge.kept_route("prusa_mk4") == find
        assert asks == [("camera_fitment", "prusa_mk4")]

    def test_only_the_model_is_sent(self, monkeypatch):
        sent = []
        monkeypatch.setattr("kiln.server._pro_api_call", lambda tool, **kw: sent.append(kw) or {"success": True, "word": "none"})
        assert _pro_camera_bridge.stream_route("prusa_mk4") is None
        assert set(sent[0]) == {"_timeout", "_asked_by_user", "printer_id"}

    def test_a_model_told_it_has_none_is_not_asked_again(self, monkeypatch):
        asks = []
        monkeypatch.setattr("kiln.server._pro_api_call", lambda tool, **kw: asks.append(tool) or {"success": True, "word": "none"})
        assert _pro_camera_bridge.stream_route("ender3") is None and _pro_camera_bridge.stream_route("ender3") is None
        assert len(asks) == 1

    @pytest.mark.parametrize(
        "find",
        [{"scheme": "rtsp", "port": "554", "path": "/live", "switch_on": "x"}, {"scheme": "rtsp", "port": 554, "path": "/live"}, "rtsp://x/live", 7],
    )
    def test_an_answer_that_is_not_a_route_is_none(self, monkeypatch, find):
        monkeypatch.setattr("kiln.server._pro_api_call", lambda tool, **kw: {"success": True, "word": "add_on", "find": find})
        assert _pro_camera_bridge.stream_route("prusa_mk4") is None

    def test_signed_out_says_why(self, monkeypatch):
        monkeypatch.setattr(
            "kiln.server._pro_api_call",
            lambda tool, **kw: {"success": False, "status": "error", "code": "KILN_ACCOUNT_NOT_PAIRED", "error": "Sign in."},
        )
        assert _pro_camera_bridge.stream_route("prusa_mk4") is None
        assert _pro_camera_bridge.why_unanswered("prusa_mk4") == "signed_out"
        assert _pro_camera_bridge.last_miss("prusa_mk4").cause == "signed_out"


class TestARouteKilnCanAsk:
    @pytest.mark.parametrize(
        "find",
        [
            {"scheme": "http", "port": 80, "path": "/live", "switch_on": "x"},
            {"scheme": "rtsp", "port": 0, "path": "/live", "switch_on": "x"},
            {"scheme": "rtsp", "port": 554, "path": "live", "switch_on": "x"},
            {"scheme": "rtsp", "port": 554, "path": "/live@10.0.0.1", "switch_on": "x"},
            {"scheme": "rtsp", "port": 554, "path": "/live\r\nX: y", "switch_on": "x"},
            {"scheme": "rtsp", "port": 554, "path": "/live", "switch_on": ""},
            None,
        ],
    )
    def test_anything_else_is_not_a_route(self, find):
        assert camera_find.Route.read(find) is None

    def test_the_default_port_is_left_out_of_the_address(self):
        assert _route(554).url("192.168.1.9") == "rtsp://192.168.1.9/live"
        assert _route(8554).url("192.168.1.9") == "rtsp://192.168.1.9:8554/live"
