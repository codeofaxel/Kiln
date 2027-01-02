"""A printer whose file server holds no job folder keeps its jobs in the top folder.

On such a printer the file connection reaches only a USB stick, served as the
top folder, and none of ``/model``, ``/sdcard`` or ``/cache`` answers.  Kiln
stores the job there, lists it, reads it back, deletes it, and starts it with
the URL that names that folder.  A printer of an SD-card family missing its
folder is not such a printer, and a printer with a job folder is unchanged.

The file server is a real implicit-FTPS server on loopback
(``tests/_loopback_bambu_ftps.py``) behaving as vsftpd does.
"""

from __future__ import annotations

import io
import json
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
from tests._loopback_bambu_ftps import (
    SERVER_TIMEOUT_S,
    PrinterFileServer,
    connected_client,
    server_tls_context,
)

#: Serial prefixes Kiln maps to a model: an X2D, then printers that keep a job folder.
X2D_SERIAL = "20P00A000000001"
P1S_SERIAL = "01P00A000000001"
A1_SERIAL = "03900A000000001"
P2S_SERIAL = "22E00A000000001"

NAME = "part.gcode.3mf"


@pytest.fixture(scope="module")
def server_context(tmp_path_factory: pytest.TempPathFactory) -> ssl.SSLContext:
    return server_tls_context(tmp_path_factory.mktemp("printer_cert"))


@pytest.fixture
def make_server(server_context: ssl.SSLContext):
    started: list[PrinterFileServer] = []

    def _make(folders: set[str], *, writable: bool = True) -> PrinterFileServer:
        srv = PrinterFileServer(server_context, "answer_first", folders=folders, writable=writable)
        srv.start()
        started.append(srv)
        return srv

    yield _make
    for srv in started:
        srv.close()
        srv.join(SERVER_TIMEOUT_S)


def _png(width: int, height: int) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (40, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def sliced_plate(tmp_path: Path) -> Path:
    """A sliced plate archive the upload door accepts."""
    path = tmp_path / NAME
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_1.gcode", "; sliced\nG28\n")
        zf.writestr("Metadata/plate_1.json", json.dumps({"filament_colors": ["#2878C8"], "version": 2}))
        for slot, (width, height) in bambu_3mf._BAMBU_THUMBNAIL_SPECS.items():
            zf.writestr(slot, _png(width, height))
        zf.writestr("Metadata/plate_no_light_1.png", _png(512, 512))
    assert bambu_3mf.bambu_archive_problems(path) == []
    return path


def _adapter(serial: str, server: PrinterFileServer) -> BambuAdapter:
    """An adapter whose file connection is the loopback server and whose MQTT is a recorder."""
    adapter = BambuAdapter(host="127.0.0.1", access_code="12345678", serial=serial, timeout=3)
    adapter._ftp_connect = lambda: connected_client(server)  # type: ignore[method-assign]
    adapter._mqtt_connected.set()
    adapter._connected = True
    adapter._mqtt_client = mock.MagicMock()
    adapter._mqtt_client.publish.return_value = mock.MagicMock(rc=mqtt.MQTT_ERR_SUCCESS)
    adapter._confirm_window_s = 0.0
    adapter._last_status = {"gcode_state": "running"}
    adapter._last_state_time = float("inf")
    return adapter


def _published(adapter: BambuAdapter) -> list[dict[str, Any]]:
    return [json.loads(call.args[1])["print"] for call in adapter._mqtt_client.publish.call_args_list]


def _start_commands(adapter: BambuAdapter) -> list[dict[str, Any]]:
    return [p for p in _published(adapter) if p.get("command") in ("project_file", "gcode_file")]


class TestTheTopFolderIsTheStorage:
    def test_the_upload_lands_in_the_top_folder(self, make_server, sliced_plate: Path) -> None:
        server = make_server({"/"})
        result = _adapter(X2D_SERIAL, server).upload_file(str(sliced_plate))
        assert result.success
        assert server.files == {f"/{NAME}": sliced_plate.read_bytes()}

    def test_printer_files_lists_the_job(self, make_server) -> None:
        server = make_server({"/"})
        server.files[f"/{NAME}"] = b"job"
        files = _adapter(X2D_SERIAL, server).list_files()
        assert [(f.name, f.path) for f in files] == [(NAME, f"/{NAME}")]

    @pytest.mark.parametrize("asked_as", [NAME, f"/{NAME}"])
    def test_read_back_size_and_delete_reach_the_job(self, make_server, asked_as: str) -> None:
        server = make_server({"/"})
        server.files[f"/{NAME}"] = b"the printer's own bytes"
        adapter = _adapter(X2D_SERIAL, server)
        assert adapter.read_print_file(asked_as) == b"the printer's own bytes"
        assert adapter.print_file_identity(asked_as)[0] == len(b"the printer's own bytes")
        assert adapter.delete_file(asked_as) is True
        assert server.files == {}

    def test_a_path_below_the_top_folder_is_still_refused(self, make_server) -> None:
        server = make_server({"/"})
        with pytest.raises(PrinterError, match="inside the printer storage"):
            _adapter(X2D_SERIAL, server).delete_file("/elsewhere/part.gcode.3mf")

    def test_the_start_names_the_job_where_the_upload_put_it(self, make_server, sliced_plate: Path) -> None:
        server = make_server({"/"})
        adapter = _adapter(X2D_SERIAL, server)
        assert adapter.upload_file(str(sliced_plate)).success
        result = adapter.start_print(NAME)
        assert result.success, result.message
        [command] = _start_commands(adapter)
        assert command["command"] == "project_file"
        assert command["url"] == f"ftp://{NAME}"

    def test_a_start_after_listing_names_the_top_folder(self, make_server) -> None:
        """A job already on the stick, started by name after the files were listed."""
        server = make_server({"/"})
        server.files[f"/{NAME}"] = b"job"
        adapter = _adapter(X2D_SERIAL, server)
        adapter.list_files()
        adapter._start_print_impl(NAME)
        [command] = _start_commands(adapter)
        assert command["url"] == f"ftp://{NAME}"

    def test_bare_gcode_there_is_refused_before_anything_is_sent(self, make_server, tmp_path: Path) -> None:
        server = make_server({"/"})
        gcode = tmp_path / "part.gcode"
        gcode.write_text("G28\n")
        adapter = _adapter(X2D_SERIAL, server)
        assert adapter.upload_file(str(gcode)).success
        result = adapter._start_print_impl("part.gcode")
        assert not result.success and result.refused_before_send
        assert "wrap_gcode_as_3mf" in result.message
        assert _start_commands(adapter) == []

    def test_no_stick_is_said_in_words(self, make_server, sliced_plate: Path) -> None:
        server = make_server({"/"}, writable=False)
        with pytest.raises(PrinterError) as caught:
            _adapter(X2D_SERIAL, server).upload_file(str(sliced_plate))
        assert "USB stick" in str(caught.value)
        assert "553" not in str(caught.value).split("\n")[0]
        assert server.files == {}


class TestPrintersWithAJobFolderAreUnchanged:
    def test_an_sd_card_printer_missing_its_folder_never_takes_the_top_folder(
        self, make_server, sliced_plate: Path,
    ) -> None:
        """A missing folder on an SD-card family means the card is not ready."""
        server = make_server({"/"})
        with pytest.raises(PrinterError):
            _adapter(P1S_SERIAL, server).upload_file(str(sliced_plate))
        assert f"/{NAME}" not in server.files

    @pytest.mark.parametrize(
        ("serial", "folder", "url"),
        [
            (A1_SERIAL, "/model", f"file:///sdcard/model/{NAME}"),
            (P1S_SERIAL, "/sdcard", f"file:///sdcard/model/{NAME}"),
            (P1S_SERIAL, "/cache", f"file:///sdcard/cache/{NAME}"),
            (P2S_SERIAL, "/cache", f"ftp://cache/{NAME}"),
        ],
    )
    def test_the_job_folder_and_its_url(
        self, make_server, sliced_plate: Path, serial: str, folder: str, url: str,
    ) -> None:
        server = make_server({"/", folder})
        adapter = _adapter(serial, server)
        assert adapter.upload_file(str(sliced_plate)).success
        assert set(server.files) == {f"{folder}/{NAME}"}
        assert adapter.start_print(NAME).success
        [command] = _start_commands(adapter)
        assert command["url"] == url
