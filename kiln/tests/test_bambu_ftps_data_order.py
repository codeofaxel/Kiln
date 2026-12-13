"""Kiln's file connection works with both kinds of printer file server.

Both orders of data-connection handshake (``tests/_loopback_bambu_ftps.py``)
are real servers on loopback speaking implicit FTPS with real TLS, so what is
tested is the order Kiln's client uses, against Kiln's own client class.
"""

from __future__ import annotations

import io
import ssl
from unittest import mock

import pytest

from kiln.printers.bambu import BambuAdapter
from tests._loopback_bambu_ftps import (
    SERVER_TIMEOUT_S,
    STYLES,
    PrinterFileServer,
    connected_client,
    server_tls_context,
)


@pytest.fixture(scope="module")
def server_context(tmp_path_factory: pytest.TempPathFactory) -> ssl.SSLContext:
    return server_tls_context(tmp_path_factory.mktemp("printer_cert"))


@pytest.fixture(params=STYLES)
def server(request: pytest.FixtureRequest, server_context: ssl.SSLContext) -> PrinterFileServer:
    srv = PrinterFileServer(server_context, request.param)
    srv.listing = [b"part.gcode.3mf"]
    srv.start()
    yield srv
    srv.close()
    srv.join(SERVER_TIMEOUT_S)


class TestBothKindsOfFileServer:
    def test_upload_reaches_the_printer(self, server: PrinterFileServer) -> None:
        payload = bytes(range(256)) * 4096  # 1 MiB
        ftp = connected_client(server)
        try:
            ftp.storbinary("STOR /sdcard/part.gcode.3mf", io.BytesIO(payload))
        finally:
            ftp.close()
        assert server.received.get("/sdcard/part.gcode.3mf") == payload

    def test_listing_falls_back_from_an_unknown_mlsd(self, server: PrinterFileServer) -> None:
        adapter = BambuAdapter(
            host="127.0.0.1", access_code="12345678", serial="01S00A000000001", timeout=3,
        )
        with mock.patch.object(adapter, "_ftp_connect", return_value=connected_client(server)):
            files = adapter.list_files()
        assert [f.name for f in files] == ["part.gcode.3mf"]
        verbs = [c.split(" ")[0] for c in server.commands]
        assert "MLSD" in verbs and "NLST" in verbs
        assert verbs.index("MLSD") < verbs.index("NLST")
