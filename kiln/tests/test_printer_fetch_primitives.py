"""The adapters' file primitives for ``fetch_from_printer``: reads, and only reads.

Each backend lists a folder, reads the start of a small file, copies a file
to an open file on this computer, and (Duet) reads one reported value.
Pinned per backend: what each answers, the size limit, the places it
refuses to read, and that every call it makes to the printer is a read
(an FTPS listing, ``SIZE`` or ``RETR``; an HTTP ``GET`` of a file or
listing).  A backend with no such primitive answers ``None``.

Every path here is a stand-in.
"""

from __future__ import annotations

import io
import json
import re
from typing import Any
from urllib.parse import unquote, urlparse

import pytest
import responses

from kiln.printers.base import FetchCapReached, PrinterError, head_of, where_parts, write_capped
from tests._fake_bambu_ftps import FakeBambuFTPS, bambu_on

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class TestSharedHelpers:
    @pytest.mark.parametrize("raw", ["/a/../b", "..", "a/b/..", "/a\r\nDELE /b", "/a\x00b", "a\\b", None, 7])
    def test_a_path_that_leaves_its_folder_or_hides_a_command_is_refused(self, raw):
        with pytest.raises(PrinterError):
            where_parts(raw)

    def test_a_plain_path_is_split_into_its_folders(self):
        assert where_parts("/a//b/./c d.txt") == ["a", "b", "c d.txt"]
        assert where_parts("") == []

    def test_write_capped_stops_before_the_byte_past_the_cap(self):
        out = io.BytesIO()
        assert write_capped([b"ab", b"cd"], out, 4) == 4 and out.getvalue() == b"abcd"
        out = io.BytesIO()
        with pytest.raises(FetchCapReached):
            write_capped([b"ab", b"cd", b"e"], out, 4)
        assert out.getvalue() == b"abcd"

    def test_head_of_reads_no_further_than_it_needs(self):
        pulled: list[bytes] = []

        def chunks():
            for piece in (b"abc", b"def", b"ghi"):
                pulled.append(piece)
                yield piece

        assert head_of(chunks(), 4) == b"abcd"
        assert pulled == [b"abc", b"def"]


# ---------------------------------------------------------------------------
# Bambu: FTPS on the card or stick
# ---------------------------------------------------------------------------

_READ_ONLY_FTP_VERBS = {"TYPE", "MLSD", "LIST", "NLST", "SIZE", "RETR"}


class _FileServer(FakeBambuFTPS):
    """The fake file server, with folders it can list three ways."""

    def __init__(self) -> None:
        super().__init__()
        self.folders: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.mlsd_answers = True
        self.list_answers = True
        self.sizes = True
        self.connections = 0

    def connect(self, host: str, port: int, timeout: float | None = None) -> str:
        self.connections += 1
        return super().connect(host, port, timeout)

    def mlsd(self, path: str = "", facts: Any = ()) -> Any:
        self.commands.append(f"MLSD {path}")
        if not self.mlsd_answers:
            raise __import__("ftplib").error_perm("500 Unknown command")
        if path not in self.folders:
            raise __import__("ftplib").error_perm("550 No such directory")
        yield from [(".", {"type": "cdir"}), ("..", {"type": "pdir"}), *self.folders[path]]

    def retrlines(self, cmd: str, callback: Any = None) -> str:
        self.commands.append(cmd)
        path = cmd.split(" ", 1)[1]
        if not self.list_answers:
            raise __import__("ftplib").error_perm("502 Command not implemented")
        for name, facts in self.folders.get(path, []):
            kind = "d" if facts.get("type") == "dir" else "-"
            callback(f"{kind}rw-r--r-- 1 root root {facts.get('size', '0')} Jan 01 00:00 {name}")
        return "226 ok"

    def nlst(self, path: str = "") -> list[str]:
        self.commands.append(f"NLST {path}")
        return [f"{path}/{name}" for name, _facts in self.folders.get(path, [])]

    def size(self, path: str) -> int:
        if not self.sizes:
            self.commands.append(f"SIZE {path}")
            raise __import__("ftplib").error_perm("502 Command not implemented")
        return super().size(path)


@pytest.fixture
def bambu(monkeypatch, tmp_path):
    server = _FileServer()
    server.folders["/x/y"] = [("a.txt", {"type": "file", "size": "5"}), ("sub dir", {"type": "dir"}),
                              ("b c.bin", {"type": "file", "size": "12"})]
    server.files["/x/y/a.txt"] = b"hello"
    server.files["/x/y/b c.bin"] = b"0123456789ab"
    return server, bambu_on(server, monkeypatch, tmp_path)


def _verbs(server: _FileServer) -> set[str]:
    return {c.split(" ", 1)[0] for c in server.commands}


class TestBambu:
    def test_a_folder_is_listed_over_mlsd_with_folders_marked(self, bambu):
        server, adapter = bambu
        entries = adapter.list_folder({"path": "/x/y/"})
        assert [(e.name, e.size_bytes, e.is_dir) for e in entries] == [
            ("a.txt", 5, False), ("sub dir", None, True), ("b c.bin", 12, False),
        ]
        assert entries[2].where == {"path": "/x/y/b c.bin"}
        assert _verbs(server) <= _READ_ONLY_FTP_VERBS

    def test_without_mlsd_the_listing_is_read_with_names_that_hold_spaces(self, bambu):
        server, adapter = bambu
        server.mlsd_answers = False
        entries = adapter.list_folder({"path": "/x/y"})
        assert [(e.name, e.size_bytes, e.is_dir) for e in entries] == [
            ("a.txt", 5, False), ("sub dir", 0, True), ("b c.bin", 12, False),
        ]
        assert _verbs(server) <= _READ_ONLY_FTP_VERBS

    def test_without_mlsd_or_list_the_names_are_listed(self, bambu):
        server, adapter = bambu
        server.mlsd_answers = server.list_answers = False
        entries = adapter.list_folder({"path": "/x/y"})
        assert [(e.name, e.size_bytes) for e in entries] == [("a.txt", None), ("sub dir", None), ("b c.bin", None)]

    def test_a_folder_that_is_not_there_is_said(self, bambu):
        _server, adapter = bambu
        with pytest.raises(PrinterError, match="nothing at that place"):
            adapter.list_folder({"path": "/nope"})

    def test_a_small_read_stops_at_its_size(self, bambu):
        server, adapter = bambu
        assert adapter.read_small_file({"path": "/x/y/b c.bin"}, 4) == b"0123"
        assert adapter.read_small_file({"path": "/x/y/a.txt"}, 64) == b"hello"
        assert _verbs(server) <= _READ_ONLY_FTP_VERBS

    def test_a_copy_is_byte_for_byte(self, bambu):
        server, adapter = bambu
        out = io.BytesIO()
        assert adapter.fetch_file({"path": "/x/y/b c.bin"}, out, 100) == 12
        assert out.getvalue() == b"0123456789ab"
        assert _verbs(server) <= _READ_ONLY_FTP_VERBS

    def test_a_file_the_printer_sizes_past_the_cap_is_never_read(self, bambu):
        server, adapter = bambu
        with pytest.raises(FetchCapReached):
            adapter.fetch_file({"path": "/x/y/b c.bin"}, io.BytesIO(), 5)
        assert not server.reads()

    def test_a_file_that_grows_past_the_cap_while_copying_stops(self, bambu):
        server, adapter = bambu
        server.sizes = False
        with pytest.raises(FetchCapReached):
            adapter.fetch_file({"path": "/x/y/b c.bin"}, io.BytesIO(), 5)

    @pytest.mark.parametrize("where", [{"path": "/x/../etc"}, {"path": "/x\r\nDELE /x/y/a.txt"}, {}, "not a place"])
    def test_a_place_kiln_does_not_read_is_refused_before_any_connection(self, bambu, where):
        server, adapter = bambu
        with pytest.raises(PrinterError):
            adapter.read_small_file(where, 8)
        assert server.connections == 0 and server.commands == []


# ---------------------------------------------------------------------------
# HTTP backends: every request is a GET, of a file or a listing
# ---------------------------------------------------------------------------


def _paths(rsps: responses.RequestsMock) -> list[tuple[str, str]]:
    return [(call.request.method, unquote(urlparse(call.request.url).path)) for call in rsps.calls]


class TestMoonraker:
    HOST = "http://192.0.2.20"

    @pytest.fixture
    def adapter(self):
        from kiln.printers.moonraker import MoonrakerAdapter

        return MoonrakerAdapter(host=self.HOST, api_key="stand-in-key", retries=1)

    @responses.activate
    def test_a_root_is_listed_and_a_folder_inside_it_is_kept_to(self, adapter):
        responses.get(f"{self.HOST}/server/files/list", json={"result": [
            {"path": "a.txt", "size": 3, "modified": 1.0},
            {"path": "sub/b.txt", "size": 4, "modified": 1.0},
            {"path": "sub/deeper/c.txt", "size": 5, "modified": 1.0},
            {"path": "subway.txt", "size": 6, "modified": 1.0},
        ]})
        everything = adapter.list_folder({"root": "x"})
        assert [e.name for e in everything] == ["a.txt", "sub/b.txt", "sub/deeper/c.txt", "subway.txt"]
        inside = adapter.list_folder({"root": "x", "path": "sub"})
        assert [(e.name, e.size_bytes, e.where) for e in inside] == [
            ("b.txt", 4, {"root": "x", "path": "sub/b.txt"}),
            ("deeper/c.txt", 5, {"root": "x", "path": "sub/deeper/c.txt"}),
        ]
        assert responses.calls[0].request.params == {"root": "x"}
        assert responses.calls[0].request.headers["X-Api-Key"] == "stand-in-key"

    @responses.activate
    def test_a_file_is_read_and_copied_with_gets_only(self, adapter):
        responses.get(f"{self.HOST}/server/files/x/sub%20dir/a.txt", body=b"0123456789")
        assert adapter.read_small_file({"root": "x", "path": "sub dir/a.txt"}, 4) == b"0123"
        out = io.BytesIO()
        assert adapter.fetch_file({"root": "x", "path": "sub dir/a.txt"}, out, 100) == 10
        assert out.getvalue() == b"0123456789"
        assert {m for m, _p in _paths(responses.mock)} == {"GET"}

    @responses.activate
    def test_a_file_past_the_cap_stops(self, adapter):
        responses.get(f"{self.HOST}/server/files/x/a.txt", body=b"0123456789")
        with pytest.raises(FetchCapReached):
            adapter.fetch_file({"root": "x", "path": "a.txt"}, io.BytesIO(), 4)

    @responses.activate
    def test_a_file_that_is_not_there_is_said(self, adapter):
        responses.get(f"{self.HOST}/server/files/x/a.txt", status=404)
        with pytest.raises(PrinterError, match="no file by that name"):
            adapter.fetch_file({"root": "x", "path": "a.txt"}, io.BytesIO(), 4)

    @pytest.mark.parametrize("where", [{"root": "../x", "path": "a"}, {"root": "x y", "path": "a"},
                                       {"root": "x", "path": "../a"}, {"root": "x"}, {"path": "a"}])
    def test_a_place_kiln_does_not_read_is_refused_before_any_request(self, adapter, where):
        with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
            with pytest.raises(PrinterError):
                adapter.fetch_file(where, io.BytesIO(), 4)
            assert not rsps.calls


class TestOctoPrint:
    HOST = "http://192.0.2.30"

    @pytest.fixture
    def adapter(self):
        from kiln.printers.octoprint import OctoPrintAdapter

        return OctoPrintAdapter(host=self.HOST, api_key="stand-in-key", retries=1)

    @responses.activate
    def test_a_download_is_read_and_copied_with_the_key(self, adapter):
        responses.get(f"{self.HOST}/downloads/x/y%20z.txt", body=b"0123456789")
        assert adapter.read_small_file({"download": "x/y z.txt"}, 3) == b"012"
        out = io.BytesIO()
        assert adapter.fetch_file({"download": "x/y z.txt"}, out, 100) == 10 and out.getvalue() == b"0123456789"
        assert all(call.request.headers["X-Api-Key"] == "stand-in-key" for call in responses.calls)
        assert {m for m, _p in _paths(responses.mock)} == {"GET"}

    @responses.activate
    def test_a_redirect_is_never_followed_with_the_key(self, adapter):
        responses.get(f"{self.HOST}/downloads/x/y.txt", status=302, headers={"Location": "http://192.0.2.99/steal"})
        with pytest.raises(PrinterError, match="OctoPrint did not send it"):
            adapter.fetch_file({"download": "x/y.txt"}, io.BytesIO(), 100)
        assert len(responses.calls) == 1

    @responses.activate
    def test_a_missing_file_is_said(self, adapter):
        responses.get(f"{self.HOST}/downloads/x/y.txt", status=404)
        with pytest.raises(PrinterError, match="OctoPrint has no file there"):
            adapter.read_small_file({"download": "x/y.txt"}, 3)

    def test_it_has_no_folder_listing_or_values(self, adapter):
        assert adapter.list_folder({"download": "x"}) is None
        assert adapter.read_status_value({"key": "a"}) is None

    @pytest.mark.parametrize("where", [{"download": "../x"}, {"download": ""}, {"download": "x/\ny"}, {}])
    def test_a_place_kiln_does_not_read_is_refused_before_any_request(self, adapter, where):
        with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
            with pytest.raises(PrinterError):
                adapter.read_small_file(where, 3)
            assert not rsps.calls


class TestDuet:
    HOST = "http://192.0.2.40"
    _READS = {"/rr_connect", "/rr_filelist", "/rr_download", "/rr_model", "/rr_status"}

    @pytest.fixture
    def adapter(self):
        from kiln.printers.duet import DuetAdapter

        return DuetAdapter(host=self.HOST, retries=1)

    def _connect(self) -> None:
        responses.get(f"{self.HOST}/rr_connect", json={"err": 0, "sessionKey": 7})

    def _read_only(self) -> None:
        calls = _paths(responses.mock)
        assert {m for m, _p in calls} == {"GET"} and {p for _m, p in calls} <= self._READS

    @responses.activate
    def test_a_folder_is_listed_page_by_page_with_folders_marked(self, adapter):
        self._connect()
        responses.get(f"{self.HOST}/rr_filelist", match=[responses.matchers.query_param_matcher({"dir": "0:/x", "first": "0"})],
                      json={"dir": "0:/x", "first": 0, "files": [{"type": "f", "name": "a.txt", "size": 3}], "next": 1})
        responses.get(f"{self.HOST}/rr_filelist", match=[responses.matchers.query_param_matcher({"dir": "0:/x", "first": "1"})],
                      json={"dir": "0:/x", "first": 1, "files": [{"type": "d", "name": "sub"}], "next": 0})
        entries = adapter.list_folder({"path": "0:/x/"})
        assert [(e.name, e.size_bytes, e.is_dir, e.where) for e in entries] == [
            ("a.txt", 3, False, {"path": "0:/x/a.txt"}), ("sub", None, True, {"path": "0:/x/sub"}),
        ]
        self._read_only()

    @responses.activate
    def test_a_folder_that_is_not_there_is_said(self, adapter):
        self._connect()
        responses.get(f"{self.HOST}/rr_filelist", json={"err": 2})
        with pytest.raises(PrinterError, match="no folder there"):
            adapter.list_folder({"path": "0:/nope"})

    @responses.activate
    def test_a_file_is_read_and_copied(self, adapter):
        self._connect()
        responses.get(f"{self.HOST}/rr_download", body=b"0123456789", content_type="application/octet-stream")
        assert adapter.read_small_file({"path": "0:/x/a.txt"}, 4) == b"0123"
        out = io.BytesIO()
        assert adapter.fetch_file({"path": "0:/x/a.txt"}, out, 100) == 10 and out.getvalue() == b"0123456789"
        assert responses.calls[-1].request.params == {"name": "0:/x/a.txt"}
        self._read_only()

    @responses.activate
    def test_the_boards_error_reply_is_never_saved_as_the_file(self, adapter):
        self._connect()
        responses.get(f"{self.HOST}/rr_download", json={"err": 1})
        with pytest.raises(PrinterError, match="no file there"):
            adapter.fetch_file({"path": "0:/x/a.txt"}, io.BytesIO(), 100)

    @responses.activate
    def test_a_json_file_is_still_a_file(self, adapter):
        self._connect()
        responses.get(f"{self.HOST}/rr_download", json={"err": 1, "other": "a file that happens to be JSON"})
        out = io.BytesIO()
        assert adapter.fetch_file({"path": "0:/x/a.json"}, out, 1000) > 0
        assert json.loads(out.getvalue())["other"] == "a file that happens to be JSON"

    @responses.activate
    def test_a_reported_value_is_read_as_text(self, adapter, monkeypatch):
        monkeypatch.setattr(adapter, "_generation", lambda: 3)
        self._connect()
        responses.get(f"{self.HOST}/rr_model", match=[responses.matchers.query_param_matcher({"key": "a.b[0].c", "flags": "d99"})],
                      json={"key": "a.b[0].c", "result": "0:/x/y.txt"})
        responses.get(f"{self.HOST}/rr_model", match=[responses.matchers.query_param_matcher({"key": "a.d", "flags": "d99"})],
                      json={"key": "a.d", "result": {"on": True}})
        assert adapter.read_status_value({"key": "a.b[0].c"}) == "0:/x/y.txt"
        assert adapter.read_status_value({"key": "a.d"}) == '{"on": true}'
        self._read_only()

    def test_older_firmware_reports_no_value(self, adapter, monkeypatch):
        monkeypatch.setattr(adapter, "_generation", lambda: 2)
        assert adapter.read_status_value({"key": "a.b"}) is None

    @pytest.mark.parametrize("where", [{"path": "/x"}, {"path": "0:/x/../sys"}, {"path": "0:/x\n"}, {"key": "a b"}, {}])
    def test_a_place_kiln_does_not_read_is_refused_before_any_request(self, adapter, where):
        with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
            with pytest.raises(PrinterError):
                if "key" in where:
                    adapter.read_status_value(where)
                else:
                    adapter.fetch_file(where, io.BytesIO(), 4)
            assert not rsps.calls


class TestPrusaLink:
    HOST = "http://192.0.2.50"

    @pytest.fixture
    def adapter(self):
        from kiln.printers.prusalink import PrusaLinkAdapter

        return PrusaLinkAdapter(host=self.HOST, api_key="stand-in-key", retries=1)

    @responses.activate
    def test_a_file_is_read_and_copied_with_the_key_and_gets_only(self, adapter):
        responses.get(f"{self.HOST}/usb/a%20b.txt", body=b"0123456789")
        assert adapter.read_small_file({"path": "/usb/a b.txt"}, 2) == b"01"
        out = io.BytesIO()
        assert adapter.fetch_file({"path": "/usb/a b.txt"}, out, 100) == 10 and out.getvalue() == b"0123456789"
        assert all(call.request.headers["X-Api-Key"] == "stand-in-key" for call in responses.calls)
        assert {m for m, _p in _paths(responses.mock)} == {"GET"}

    @responses.activate
    def test_a_redirect_is_never_followed_and_a_missing_file_is_said(self, adapter):
        responses.get(f"{self.HOST}/usb/a.txt", status=301, headers={"Location": "http://192.0.2.99/steal"})
        responses.get(f"{self.HOST}/usb/b.txt", status=404)
        with pytest.raises(PrinterError, match="Prusa Link did not send it"):
            adapter.fetch_file({"path": "/usb/a.txt"}, io.BytesIO(), 100)
        with pytest.raises(PrinterError, match="no file there"):
            adapter.fetch_file({"path": "/usb/b.txt"}, io.BytesIO(), 100)
        assert len(responses.calls) == 2

    def test_it_has_no_folder_listing_or_values(self, adapter):
        assert adapter.list_folder({"path": "/usb"}) is None
        assert adapter.read_status_value({"key": "a"}) is None


# ---------------------------------------------------------------------------
# Backends with none of it, and the classes that may not grow a write
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("module, name", [
    ("kiln.printers.elegoo", "ElegooAdapter"),
    ("kiln.printers.creality", "CrealityAdapter"),
    ("kiln.printers.serial_adapter", "SerialPrinterAdapter"),
])
def test_a_backend_without_the_primitives_answers_none(module, name):
    cls = getattr(__import__(module, fromlist=[name]), name)
    bare = object.__new__(cls)
    assert bare.list_folder({"path": "/a"}) is None
    assert bare.read_small_file({"path": "/a/b.txt"}, 8) is None
    assert bare.read_status_value({"key": "a"}) is None
    assert bare.fetch_file({"path": "/a/b.txt"}, io.BytesIO(), 8) is None


_PRIMITIVES = ("list_folder", "read_small_file", "read_status_value", "fetch_file")
_NEVER_IN_A_PRIMITIVE = re.compile(
    r"rr_gcode|rr_delete|rr_upload|rr_move|rr_mkdir|/server/files/zip|rollover|\.post\(|\.delete\(|\.put\(|"
    r"\"POST\"|\"DELETE\"|\"PUT\"|STOR |DELE |RNFR|RNTO|MKD |RMD |SITE |APPE ",
)


@pytest.mark.parametrize("module", ["bambu", "moonraker", "octoprint", "duet", "prusalink"])
def test_no_primitive_holds_a_call_that_can_change_the_printer(module):
    """Read from each primitive's own source and the helpers it names."""
    import inspect

    mod = __import__(f"kiln.printers.{module}", fromlist=["x"])
    cls = next(c for _n, c in inspect.getmembers(mod, inspect.isclass) if c.__module__ == mod.__name__ and hasattr(c, "fetch_file") and "fetch_file" in c.__dict__)
    names = [n for n in (*_PRIMITIVES, "_fetch_path", "_fetch_place", "_download", "_file_chunks", "_folder_entries", "_ftp_done")
             if n in cls.__dict__]
    for name in names:
        source = inspect.getsource(inspect.unwrap(getattr(cls, name)))
        assert not _NEVER_IN_A_PRIMITIVE.search(source), f"{cls.__name__}.{name}"
