"""A printer with no USB stick takes its print job into internal storage, through its file port.

The X2D, P2S and H2 printers serve only a USB stick on their file server.
With no stick in, the job goes over the file port (6000) into the printer's
internal storage, and the print starts from ``brtc://emmc/<name>``.  A
working stick, a printer that has not reported its stick, and a printer that
says it cannot print from internal storage keep the file server.  A job that
cannot go in is said in words, and is never sent another way.

The file port is a real TLS server on loopback
(``tests/_loopback_bambu_file_port.py``) that answers as these printers do.
"""

from __future__ import annotations

import hashlib
import json
import socket
import ssl
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

import paho.mqtt.client as mqtt
import pytest

from kiln.printers import bambu_3mf
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import PrinterError
from tests._loopback_bambu_file_port import SERVER_TIMEOUT_S, PrinterFilePort
from tests._loopback_bambu_ftps import server_tls_context

X2D_SERIAL = "20P00A000000001"
P2S_SERIAL = "22E00A000000001"
H2D_SERIAL = "09400A000000001"
P1S_SERIAL = "01P00A000000001"
CODE = "12345678"
NAME = "part.gcode.3mf"

#: The same "no stick in" in each form a printer reports it.
NO_STICK = [{"aux": "0400"}, {"home_flag": 0x3}, {"sdcard": False}]
STICK_READY = {"aux": "1400"}


@pytest.fixture(scope="module")
def tls(tmp_path_factory: pytest.TempPathFactory) -> ssl.SSLContext:
    return server_tls_context(tmp_path_factory.mktemp("printer_cert"))


@pytest.fixture
def make_port(tls: ssl.SSLContext):
    started: list[PrinterFilePort] = []

    def _make(**kw: Any) -> PrinterFilePort:
        port = PrinterFilePort(tls, **{"access_code": CODE, **kw})
        port.start()
        started.append(port)
        return port

    yield _make
    for port in started:
        port.close()
        port.join(SERVER_TIMEOUT_S)


@pytest.fixture(autouse=True)
def _pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(tmp_path / "pins.json"))
    monkeypatch.delenv("KILN_BAMBU_TLS_MODE", raising=False)
    monkeypatch.delenv("KILN_BAMBU_TLS_FINGERPRINT", raising=False)


def _plate(path: Path, gcode: str = "; sliced\nG28\n") -> Path:
    """A sliced plate archive the upload door accepts."""
    import io

    from PIL import Image

    def png(w: int, h: int) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (w, h), (40, 120, 200)).save(buf, format="PNG")
        return buf.getvalue()

    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode)
        zf.writestr("Metadata/plate_1.json", json.dumps({"filament_colors": ["#2878C8"], "version": 2}))
        for slot, (w, h) in bambu_3mf._BAMBU_THUMBNAIL_SPECS.items():
            zf.writestr(slot, png(w, h))
        zf.writestr("Metadata/plate_no_light_1.png", png(512, 512))
    assert bambu_3mf.bambu_archive_problems(path) == []
    return path


@pytest.fixture
def plate(tmp_path: Path) -> Path:
    return _plate(tmp_path / NAME)


class _FileServerAsked(PrinterError):
    pass


def _adapter(serial: str, port: PrinterFilePort | None, report: dict[str, Any], **kw: Any) -> BambuAdapter:
    """An adapter whose file port is the loopback stand-in, whose file server
    records being asked, and whose MQTT is a recorder."""
    adapter = BambuAdapter(host="127.0.0.1", access_code=CODE, serial=serial, timeout=3, **kw)
    adapter.file_server_asked = 0  # type: ignore[attr-defined]

    def _ftp() -> Any:
        adapter.file_server_asked += 1  # type: ignore[attr-defined]
        raise _FileServerAsked("the file server was asked")

    adapter._ftp_connect = _ftp  # type: ignore[method-assign]
    adapter._mqtt_connected.set()
    adapter._connected = True
    adapter._mqtt_client = mock.MagicMock()
    adapter._mqtt_client.publish.return_value = mock.MagicMock(rc=mqtt.MQTT_ERR_SUCCESS)
    adapter._confirm_window_s = 0.0
    adapter._last_status = {"gcode_state": "running", **report}
    adapter._last_state_time = float("inf")
    adapter.file_port = port  # type: ignore[attr-defined]
    return adapter


_ROUTE: dict[str, int] = {}


@pytest.fixture(autouse=True)
def _route_file_port():
    """Send a connection to the printer's port 6000 to the stand-in the test made."""
    real = socket.create_connection

    def _connect(address: tuple[str, int], *args: Any, **kw: Any) -> socket.socket:
        if address[1] == 6000:
            if "port" not in _ROUTE:
                raise ConnectionRefusedError("nothing listens on the file port")
            return real(("127.0.0.1", _ROUTE["port"]), *args, **kw)
        return real(address, *args, **kw)

    with mock.patch.object(socket, "create_connection", _connect):
        yield
    _ROUTE.clear()


def _route(port: PrinterFilePort | None) -> None:
    if port is not None:
        _ROUTE["port"] = port.port


def _starts(adapter: BambuAdapter) -> list[dict[str, Any]]:
    published = [json.loads(c.args[1]).get("print", {}) for c in adapter._mqtt_client.publish.call_args_list]
    return [p for p in published if p.get("command") in ("project_file", "gcode_file")]


class TestNoStickGoesToInternalStorage:
    @pytest.mark.parametrize("report", NO_STICK, ids=["aux", "home_flag", "sdcard"])
    @pytest.mark.parametrize("serial", [X2D_SERIAL, P2S_SERIAL, H2D_SERIAL], ids=["x2d", "p2s", "h2d"])
    def test_the_job_goes_in_and_starts_from_internal_storage(
        self, make_port, plate: Path, serial: str, report: dict[str, Any]
    ) -> None:
        port = make_port()
        _route(port)
        adapter = _adapter(serial, port, report)
        result = adapter.upload_file(str(plate))
        assert result.success, result.message
        assert port.files == {NAME: plate.read_bytes()}
        assert adapter.file_server_asked == 0
        assert "internal storage" in result.message and "report_issue" in result.message

        started = adapter.start_print(NAME, local_file_path=str(plate))
        assert started.success, started.message
        [command] = _starts(adapter)
        assert command["command"] == "project_file"
        assert command["url"] == f"brtc://emmc/{NAME}"
        assert command["file"] == NAME
        assert command["md5"] == hashlib.md5(plate.read_bytes()).hexdigest()

    def test_a_job_larger_than_a_piece_arrives_whole(self, make_port, tmp_path: Path) -> None:
        port = make_port(piece_kib=1)
        _route(port)
        big = _plate(tmp_path / NAME, gcode="; sliced\n" + "G1 X1 Y1 E0.1\n" * 4000)
        assert big.stat().st_size > 3 * 1024
        adapter = _adapter(X2D_SERIAL, port, NO_STICK[0])
        assert adapter.upload_file(str(big)).success
        assert port.files[NAME] == big.read_bytes()
        pieces = [r["req"] for r in port.requests if "frag_id" in r.get("req", {})]
        assert len(pieces) > 3 and ["file_md5" in p for p in pieces].count(True) == 1

    def test_a_job_of_the_same_name_is_replaced(self, make_port, plate: Path) -> None:
        port = make_port()
        port.files[NAME] = b"an older job"
        _route(port)
        result = _adapter(X2D_SERIAL, port, NO_STICK[0]).upload_file(str(plate))
        assert result.success and "replaced" in result.message
        assert port.files[NAME] == plate.read_bytes()

    def test_the_job_is_listed_and_found_by_the_preflight(self, make_port, plate: Path) -> None:
        port = make_port()
        _route(port)
        adapter = _adapter(X2D_SERIAL, port, NO_STICK[0])
        adapter.upload_file(str(plate))
        files = adapter.list_files()
        assert [f.name for f in files] == [NAME]
        assert files[0].size_bytes == plate.stat().st_size
        assert adapter.file_server_asked == 0

    def test_read_back_and_size_say_nothing_and_delete_says_why(self, make_port, plate: Path) -> None:
        port = make_port()
        _route(port)
        adapter = _adapter(X2D_SERIAL, port, NO_STICK[0])
        adapter.upload_file(str(plate))
        assert adapter.read_print_file(NAME) is None
        assert adapter.print_file_identity(NAME) is None
        with pytest.raises(PrinterError, match="printer's screen"):
            adapter.delete_file(NAME)
        assert adapter.file_server_asked == 0

    def test_a_start_with_no_upload_this_session_names_internal_storage(self, make_port) -> None:
        adapter = _adapter(X2D_SERIAL, None, NO_STICK[0])
        assert adapter.start_print(NAME).success
        [command] = _starts(adapter)
        assert command["url"] == f"brtc://emmc/{NAME}"

    def test_bare_gcode_is_refused_before_anything_is_sent(self, make_port, tmp_path: Path) -> None:
        port = make_port()
        _route(port)
        gcode = tmp_path / "part.gcode"
        gcode.write_text("G28\n")
        adapter = _adapter(X2D_SERIAL, port, NO_STICK[0])
        with pytest.raises(PrinterError, match="wrap_gcode_as_3mf"):
            adapter.upload_file(str(gcode))
        assert port.connections == 0 and adapter.file_server_asked == 0
        result = adapter._start_print_impl("part.gcode")
        assert not result.success and result.refused_before_send
        assert _starts(adapter) == []


class TestTheFileServerKeepsEveryOtherCase:
    @pytest.mark.parametrize(
        ("serial", "report"),
        [
            (X2D_SERIAL, STICK_READY),
            (X2D_SERIAL, {}),  # the printer has not reported its stick
            (X2D_SERIAL, {"aux": "0400", "fun2": "B7B76"}),  # it says it cannot print from internal storage
            (P1S_SERIAL, {"sdcard": False}),  # an SD-card printer with no card
        ],
        ids=["stick-ready", "stick-unreported", "printer-says-no", "sd-card-family"],
    )
    def test_the_upload_goes_to_the_file_server(
        self, make_port, plate: Path, serial: str, report: dict[str, Any]
    ) -> None:
        port = make_port()
        _route(port)
        adapter = _adapter(serial, port, report)
        with pytest.raises(_FileServerAsked):
            adapter.upload_file(str(plate))
        assert adapter.file_server_asked == 1
        assert port.connections == 0

    def test_the_printers_own_word_reaches_a_family_kiln_does_not_list(self, make_port, plate: Path) -> None:
        """An unmapped serial that reports printing from internal storage, with no stick in."""
        port = make_port()
        _route(port)
        adapter = _adapter("ZZZ00A000000001", port, {"aux": "0400", "fun2": "10000B7B77"})
        assert adapter.upload_file(str(plate)).success
        assert port.files == {NAME: plate.read_bytes()}


class TestAFailureIsSaidAndNeverSentAnotherWay:
    def test_a_wrong_access_code(self, make_port, plate: Path) -> None:
        port = make_port(access_code="87654321")
        _route(port)
        adapter = _adapter(X2D_SERIAL, port, NO_STICK[0])
        with pytest.raises(PrinterError) as caught:
            adapter.upload_file(str(plate))
        words = str(caught.value)
        assert "access code" in words and "did not send the file any other way" in words
        assert "report_issue" in words
        assert port.files == {} and adapter.file_server_asked == 0

    def test_the_printer_turns_the_job_down(self, make_port, plate: Path) -> None:
        port = make_port(start_result=17)
        _route(port)
        adapter = _adapter(X2D_SERIAL, port, NO_STICK[0])
        with pytest.raises(PrinterError) as caught:
            adapter.upload_file(str(plate))
        assert "would not take" in str(caught.value)
        assert "17" in caught.value.detail and "17" not in str(caught.value)
        assert port.files == {} and adapter.file_server_asked == 0

    def test_an_upload_the_printer_wants_to_resume_is_not_guessed_at(self, make_port, plate: Path) -> None:
        port = make_port(start_offset=1024)
        _route(port)
        adapter = _adapter(X2D_SERIAL, port, NO_STICK[0])
        with pytest.raises(PrinterError, match="resume"):
            adapter.upload_file(str(plate))
        assert port.files == {}

    def test_the_printer_does_not_keep_it(self, make_port, plate: Path) -> None:
        port = make_port(final_result=-1)
        _route(port)
        with pytest.raises(PrinterError, match="didn't finish"):
            _adapter(X2D_SERIAL, port, NO_STICK[0]).upload_file(str(plate))

    def test_nothing_answers_on_the_file_port(self, plate: Path) -> None:
        adapter = _adapter(X2D_SERIAL, None, NO_STICK[0])
        with pytest.raises(PrinterError) as caught:
            adapter.upload_file(str(plate))
        assert "file port" in str(caught.value) and "firewall" in str(caught.value)
        assert adapter.file_server_asked == 0

    def test_a_certificate_other_than_the_pinned_one_is_refused(self, make_port, plate: Path) -> None:
        port = make_port()
        _route(port)
        adapter = _adapter(X2D_SERIAL, port, NO_STICK[0], tls_fingerprint="ab" * 32)
        with pytest.raises(PrinterError, match="fingerprint mismatch"):
            adapter.upload_file(str(plate))
        assert port.files == {} and port.requests == []


class TestTheDoorsReachIt:
    """The tools a person already calls, with nothing new to call."""

    def test_the_upload_and_printer_files_tools(self, make_port, plate: Path) -> None:
        from kiln import server

        port = make_port()
        _route(port)
        adapter = _adapter(X2D_SERIAL, port, NO_STICK[0])
        with mock.patch.object(server, "_get_adapter", return_value=adapter), mock.patch.object(
            server, "_resolve_adapter", return_value=adapter
        ):
            sent = server.upload_file(str(plate))
            assert sent["success"], sent
            assert port.files == {NAME: plate.read_bytes()}
            listed = server.printer_files()
        assert NAME in json.dumps(listed)
        assert adapter.file_server_asked == 0
