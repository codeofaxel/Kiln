"""``fetch_from_printer``: copy a printer's own files onto this computer.

Through the registered tool door, with a stand-in printer and a stand-in for
Kiln's servers wired where the real served door sends its request, so the
real door (and its scrub of what the printer told it) runs:

* look, pick and copy: a listing, a short read, a pick by index, the copy
  byte for byte into a new dated folder, the servers' sentences as written;
* a pick is by index: an entry whose name the scrub rewrote is still copied
  under its own name;
* the servers' size limit and the public ceiling stop the copy cleanly;
* a look step the printer cannot do, or that fails, is sent back as failed;
* ``nothing`` is said and nothing is copied;
* every miss (offline, signed out, no answer, refused) copies nothing and
  says why once; Kiln's own servers refuse the tool; a one-printer refusal
  is answered in its own words before anything is asked;
* rules that take details out of a copy, files the person hands over,
  several printers, and the keep period for earlier folders.

Every path and every file here is a stand-in.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import kiln._pro_fetch_bridge as fetch_bridge
import kiln.server as srv
from kiln.plugins import printer_fetch_tools as pft
from kiln.printers.base import FolderEntry, PrinterError, write_capped
from kiln.registry import PrinterNotFoundError

SENTINEL = b"STAND-IN CONTENT 7f3a"


class _StandInMoonraker:
    """A printer holding a few stand-in files, keyed by path."""

    def __init__(self, files: dict[str, bytes], *, model: str = "bambu_a1", values: dict[str, str] | None = None):
        self.files = dict(files)
        self.model = model
        self.values = dict(values or {})
        self.calls: list[tuple[str, Any]] = []

    def declared_printer_model(self) -> str:
        return self.model

    def list_folder(self, where: dict[str, Any]) -> list[FolderEntry] | None:
        self.calls.append(("list", where))
        folder = where["path"].rstrip("/")
        names = sorted({p[len(folder) + 1:].split("/")[0] for p in self.files if p.startswith(folder + "/")})
        out = []
        for name in names:
            path = f"{folder}/{name}"
            is_file = path in self.files
            out.append(FolderEntry(name, len(self.files[path]) if is_file else None, not is_file, {"path": path}))
        return out

    def read_small_file(self, where: dict[str, Any], max_bytes: int) -> bytes | None:
        self.calls.append(("read", where))
        if where["path"] not in self.files:
            raise PrinterError("Kiln couldn't read that file: the printer has no file there.")
        return self.files[where["path"]][:max_bytes]

    def read_status_value(self, where: dict[str, Any]) -> str | None:
        self.calls.append(("value", where))
        return self.values.get(where.get("key"))

    def fetch_file(self, where: dict[str, Any], out: Any, max_bytes: int) -> int | None:
        self.calls.append(("fetch", where))
        data = self.files[where["path"]]
        return write_capped([data[i:i + 4] for i in range(0, len(data), 4)], out, max_bytes)


class _ElegooAdapter:
    """A stand-in printer with no way to list, read or copy a file: every step answers ``None``."""

    def declared_printer_model(self) -> str:
        return ""

    def list_folder(self, where: dict[str, Any]) -> None:
        return None

    def read_small_file(self, where: dict[str, Any], max_bytes: int) -> None:
        return None

    def read_status_value(self, where: dict[str, Any]) -> None:
        return None

    def fetch_file(self, where: dict[str, Any], out: Any, max_bytes: int) -> None:
        return None


class _Reply:
    status = 200

    def __init__(self, answer: Any) -> None:
        self._body = json.dumps(answer).encode()

    def __enter__(self) -> _Reply:
        return self

    def __exit__(self, *_a: Any) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


class _ServedDoor:
    """Kiln's servers, as the served door's request reaches them: answers by stage."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.raw: list[bytes] = []
        self.answers: dict[str, Any] = {}

    def urlopen(self, req: Any, timeout: float | None = None) -> _Reply:
        raw = req.data or b"{}"
        self.raw.append(raw)
        body = json.loads(raw)
        self.asked.append((req.full_url, body))
        answer = self.answers.get(body.get("stage"))
        if callable(answer):
            answer = answer(body)
        if isinstance(answer, BaseException):
            raise answer
        return _Reply(answer)

    def stages(self) -> list[str]:
        return [body.get("stage") for _url, body in self.asked]


class _Bearer:
    token = "stand-in-bearer"
    state = "ok"
    detail = ""


class _NoBearer:
    token = ""
    state = "none"
    detail = ""


@pytest.fixture
def bench(monkeypatch, tmp_path):
    from kiln import auth_session

    srv._ensure_internal_tool_plugins_registered()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("kiln.terms.is_current", lambda *a, **k: True)
    monkeypatch.setattr(srv, "_tool_limiter", srv._ToolRateLimiter())
    printers: dict[str, Any] = {}

    def resolve(name: str | None = None) -> Any:
        key = name or "default"
        if key not in printers:
            raise PrinterNotFoundError(key)
        return printers[key]

    monkeypatch.setattr(srv, "_resolve_adapter", resolve)
    monkeypatch.setattr(srv, "_resolve_effective_printer_name", lambda name=None: name or "default")
    door = _ServedDoor()
    monkeypatch.setattr(auth_session, "resolve_api_bearer", lambda: _Bearer())
    monkeypatch.setattr(urllib.request, "urlopen", door.urlopen)
    monkeypatch.setattr(srv, "_heartbeat_device_header", lambda: {})
    fetch_bridge._reset_for_tests()
    yield SimpleNamespace(home=home, printers=printers, door=door, root=home / "Downloads" / "Kiln")
    fetch_bridge._reset_for_tests()


def _fetch(**args: Any) -> dict[str, Any]:
    return asyncio.run(srv.mcp._tool_manager.call_tool("fetch_from_printer", args))


def _look_and_pick(bench: Any, *, look: list[dict[str, Any]], fetch: list[dict[str, Any]], **pick: Any) -> None:
    bench.door.answers["look"] = {"success": True, "stage": "look", "look": look, "say": ["Look-stage sentence."]}
    bench.door.answers["pick"] = {"success": True, "stage": "pick", "fetch": fetch, "say": ["Pick-stage sentence."], **pick}


def _printer(bench: Any, name: str = "default", **files: bytes) -> _StandInMoonraker:
    printer = _StandInMoonraker({f"/a/{k.replace('_', '.')}": v for k, v in files.items()})
    bench.printers[name] = printer
    return printer


class TestLookPickAndCopy:
    def test_the_picked_file_is_copied_byte_for_byte_and_said(self, bench):
        printer = _printer(bench, x_txt=b"first", y_bin=SENTINEL + b"\x00\x01", n_txt=b"latest=7\n")
        _look_and_pick(
            bench,
            look=[{"id": 0, "op": "list", "where": {"path": "/a"}},
                  {"id": 1, "op": "read", "where": {"path": "/a/n.txt"}, "max_bytes": 64}],
            fetch=[{"from": 0, "entry": 2, "about": "What the stand-in file is."}],
        )
        answer = _fetch(purpose="support")

        assert answer["success"] is True, answer
        folder = Path(answer["folder"])
        assert folder.parent == bench.root / "default"
        assert (folder / "y.bin").read_bytes() == SENTINEL + b"\x00\x01"
        assert answer["files"] == [{
            "name": "y.bin", "size_bytes": len(SENTINEL) + 2, "path": str(folder / "y.bin"),
            "about": "What the stand-in file is.",
        }]
        assert answer["say"] == ["Look-stage sentence.", "Pick-stage sentence."]
        assert "on this computer only" in answer["message"] and "sent none of them anywhere" in answer["message"]
        assert "names and sizes" in answer["note"] and "1 short piece of text" in answer["note"]
        assert ("fetch", {"path": "/a/y.bin"}) in printer.calls

    def test_what_goes_to_kilns_servers_is_names_sizes_and_the_short_read_never_a_file(self, bench):
        _printer(bench, x_txt=b"first", y_bin=SENTINEL, n_txt=b"latest=7\n")
        _look_and_pick(
            bench,
            look=[{"id": 0, "op": "list", "where": {"path": "/a"}},
                  {"id": 1, "op": "read", "where": {"path": "/a/n.txt"}, "max_bytes": 64}],
            fetch=[{"from": 0, "entry": 1}],
        )
        _fetch(purpose="support")

        assert bench.door.stages() == ["look", "pick"]
        for url, body in bench.door.asked:
            assert url.endswith("/api/tools/printer_fetch_plan")
            assert body["backend"] == "moonraker" and body["printer_model"] == "bambu_a1"
            assert body["purpose"] == "support"
            assert "batch" not in body and "handed" not in body
        reading = bench.door.asked[1][1]["printer_reading"]
        assert reading["found"] == [{"id": 0, "entries": [
            {"name": "n.txt", "size": 9, "dir": False},
            {"name": "x.txt", "size": 5, "dir": False},
            {"name": "y.bin", "size": len(SENTINEL), "dir": False},
        ]}]
        assert reading["read"] == [{"id": 1, "text": "latest=7\n"}]
        assert all(SENTINEL not in raw for raw in bench.door.raw), "a copied file's contents left the computer"

    def test_a_pick_is_by_index_so_an_entry_the_scrub_renamed_is_still_copied_under_its_own_name(self, bench):
        printer = _StandInMoonraker({"/a/at 192.168.7.21 copy.txt": SENTINEL, "/a/b.txt": b"other"})
        bench.printers["default"] = printer
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}])
        answer = _fetch()

        sent = bench.door.asked[1][1]["printer_reading"]["found"][0]["entries"][0]["name"]
        assert "192.168.7.21" not in sent, "the served door sent an address it should have taken out"
        folder = Path(answer["folder"])
        assert (folder / "at 192.168.7.21 copy.txt").read_bytes() == SENTINEL

    def test_a_folder_is_made_only_when_a_file_is_copied_and_carries_the_marker(self, bench):
        _printer(bench, x_txt=b"first")
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}])
        answer = _fetch()
        marker = json.loads((Path(answer["folder"]) / pft.MARKER_NAME).read_text())
        assert marker["made_by"] == pft.MARKER_MAKER
        assert abs(datetime.fromisoformat(marker["made_at"]).timestamp() - time.time()) < 60

    def test_a_named_place_is_copied_under_a_plain_name(self, bench):
        _printer(bench, x_txt=SENTINEL)
        _look_and_pick(bench, look=[], fetch=[{"where": {"path": "/a/x.txt"}, "name": "../../.hidden\\x.txt", "about": "A."}])
        answer = _fetch()
        assert answer["files"][0]["name"] == "x.txt"
        assert Path(answer["files"][0]["path"]).parent == Path(answer["folder"])


class TestLimits:
    def test_the_servers_limit_stops_the_copy_cleanly_and_says_so(self, bench):
        printer = _StandInMoonraker({"/a/one.txt": b"12345", "/a/two.txt": b"1234567890", "/a/three.txt": b"1"})
        printer.list_folder = lambda where: [  # no sizes listed: the limit is found while copying
            FolderEntry(n, None, False, {"path": f"/a/{n}"}) for n in ("one.txt", "two.txt", "three.txt")
        ]
        bench.printers["default"] = printer
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}],
                       fetch=[{"from": 0, "entry": i} for i in range(3)], max_total_bytes=8)
        answer = _fetch()

        folder = Path(answer["folder"])
        assert [f["name"] for f in answer["files"]] == ["one.txt"]
        assert answer["skipped"] == [
            {"name": "two.txt", "why": pft._OVER_LIMIT},
            {"name": "three.txt", "why": pft._AFTER_LIMIT},
        ]
        assert sorted(p.name for p in folder.iterdir()) == [pft.MARKER_NAME, "one.txt"], "a part file was left behind"

    def test_a_listed_size_past_the_limit_is_never_asked_for(self, bench):
        printer = _printer(bench, big_bin=b"x" * 50)
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}],
                       fetch=[{"from": 0, "entry": 0}], max_total_bytes=10)
        answer = _fetch()
        assert answer["success"] is False and answer["skipped"] == [{"name": "big.bin", "why": pft._OVER_LIMIT}]
        assert not any(call[0] == "fetch" for call in printer.calls)
        assert not bench.root.exists(), "a folder was made for nothing"

    def test_the_public_ceiling_holds_whatever_the_servers_allow(self, bench, monkeypatch):
        monkeypatch.setattr(pft, "FETCH_CEILING_BYTES", 6)
        _printer(bench, a_txt=b"1234", b_txt=b"5678")
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}],
                       fetch=[{"from": 0, "entry": 0}, {"from": 0, "entry": 1}], max_total_bytes=10**12)
        answer = _fetch()
        assert [f["name"] for f in answer["files"]] == ["a.txt"]
        assert answer["skipped"][0]["why"] == pft._OVER_LIMIT


class TestLookSteps:
    def test_a_step_the_printer_cannot_do_or_that_fails_is_sent_back_as_failed(self, bench):
        printer = _printer(bench, x_txt=b"first")
        printer.values = {"state.x": "on"}
        _look_and_pick(
            bench,
            look=[{"id": 0, "op": "read", "where": {"path": "/a/missing.txt"}},
                  {"id": 1, "op": "value", "where": {"key": "state.y"}},
                  {"id": 2, "op": "value", "where": {"key": "state.x"}},
                  {"id": 3, "op": "rewind"}],
            fetch=[],
        )
        answer = _fetch()
        reading = bench.door.asked[1][1]["printer_reading"]
        assert reading["value"] == [{"id": 2, "text": "on"}]
        failed = {f["id"]: f["why"] for f in reading["failed"]}
        assert failed[0] == "Kiln couldn't read that file: the printer has no file there"
        assert failed[1] == pft._CANNOT_LOOK["value"]
        assert failed[3] == pft._UNKNOWN_STEP
        assert answer["success"] is True and answer["files"] == []

    def test_a_printer_with_no_way_to_read_files_says_so_and_copies_nothing(self, bench):
        bench.printers["default"] = _ElegooAdapter()
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}],
                       fetch=[{"where": {"path": "/a/x.txt"}, "name": "x.txt"}])
        answer = _fetch()
        assert bench.door.asked[0][1]["backend"] == "elegoo"
        assert bench.door.asked[1][1]["printer_reading"]["failed"] == [{"id": 0, "why": pft._CANNOT_LOOK["list"]}]
        assert answer["success"] is False and answer["skipped"] == [{"name": "x.txt", "why": pft._CANNOT_COPY}]
        assert not (bench.root / "default").exists(), "an empty folder was left behind"

    def test_nothing_is_said_as_written_and_nothing_is_asked_or_copied(self, bench):
        printer = _printer(bench, x_txt=b"first")
        bench.door.answers["look"] = {"success": True, "stage": "look", "look": [], "nothing": "This printer keeps nothing to copy.", "say": []}
        answer = _fetch()
        assert answer["success"] is True and answer["message"] == "This printer keeps nothing to copy."
        assert bench.door.stages() == ["look"] and printer.calls == [] and not bench.root.exists()


def _miss_cases() -> list[Any]:
    gone = urllib.error.URLError(socket.gaierror(socket.EAI_NONAME, "no such host"))
    refused = urllib.error.HTTPError(
        "https://api.kiln3d.com/api/tools/printer_fetch_plan", 403, "Forbidden", {}, None,
    )
    refused.read = lambda: json.dumps({"status": "error", "code": "PLAN_SAYS_NO", "error": "That plan does not include this."}).encode()  # type: ignore[method-assign]
    return [
        pytest.param("offline", gone, id="offline"),
        pytest.param("unanswered", ConnectionResetError("reset"), id="unanswered"),
        pytest.param("refused", refused, id="refused"),
        pytest.param("signed_out", None, id="signed_out"),
    ]


class TestMisses:
    @pytest.mark.parametrize(("cause", "failure"), _miss_cases())
    def test_a_miss_copies_nothing_and_says_why_once(self, bench, monkeypatch, cause, failure):
        printer = _printer(bench, x_txt=b"first")
        if failure is None:
            from kiln import auth_session

            monkeypatch.setattr(auth_session, "resolve_api_bearer", lambda: _NoBearer())
        else:
            bench.door.answers["look"] = failure
        answer = _fetch()
        assert answer["success"] is False and answer["why"] == cause
        message = answer["error"]["message"]
        assert message.count("Kiln can't ask them right now because") == 1 and "copied nothing" in message
        if cause == "refused":
            assert message.endswith("That plan does not include this.")
        assert printer.calls == [] and not bench.root.exists()

    def test_after_no_answer_kiln_leaves_the_servers_alone_and_says_when_it_asks_again(self, bench):
        _printer(bench, x_txt=b"first")
        bench.door.answers["look"] = ConnectionResetError("reset")
        _fetch()
        again = _fetch()
        assert len(bench.door.asked) == 1, "asked the silent servers again at once"
        assert again["error"]["message"].endswith("Wait about 5 minutes and try again.")


class TestRefusals:
    def test_kilns_own_servers_refuse_it_before_anything_is_asked(self, bench):
        from kiln.runtime_env import hosted_multitenant

        _printer(bench, x_txt=b"first")
        with hosted_multitenant(True):
            answer = _fetch()
        assert answer["success"] is False and answer["error"]["code"] == "HOSTED_UNAVAILABLE"
        assert bench.door.asked == []

    def test_a_one_printer_refusal_is_said_in_its_own_words_before_anything_is_asked(self, bench, monkeypatch):
        from kiln.printers import engagement

        _printer(bench, x_txt=b"first")
        verdict = {"code": "TIER_SINGLE_PRINTER_LIMIT", "action": "list_folder", "reason": "Kiln is working with the voron.",
                   "suggestions": []}
        monkeypatch.setattr(engagement, "refusal_ahead", lambda adapter, action: verdict)
        answer = _fetch()
        assert answer["success"] is False and answer["error"]["code"] == "TIER_SINGLE_PRINTER_LIMIT"
        assert answer["refusal"]["code"] == "TIER_SINGLE_PRINTER_LIMIT"
        assert bench.door.asked == []

    def test_a_printer_kiln_does_not_know_is_said(self, bench):
        answer = _fetch(printer_name="nobody")
        assert answer["success"] is False and "nobody" in answer["error"]["message"]
        assert bench.door.asked == []


class TestRulesOnACopy:
    def test_rules_change_lines_of_the_copy_only_and_say_how_many(self, bench):
        printer = _printer(bench, s_txt=b"keep=1\r\ncode=abc123\r\nother=2\r\ncode=zz\r\n\xff\xfeend\n")
        original = printer.files["/a/s.txt"]
        _look_and_pick(
            bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}],
            scrub=[{"fetch": 0, "pattern": r"code=\S+", "replace": "code=[taken out]", "about": "Stand-in codes."},
                   {"fetch": 0, "pattern": r"never-there", "replace": "", "about": "A rule that changes nothing."}],
        )
        answer = _fetch()
        entry = answer["files"][0]
        assert Path(entry["path"]).read_bytes() == b"keep=1\r\ncode=[taken out]\r\nother=2\r\ncode=[taken out]\r\n\xff\xfeend\n"
        assert entry["scrubbed"] == [{"about": "Stand-in codes.", "lines_changed": 2},
                                     {"about": "A rule that changes nothing.", "lines_changed": 0}]
        assert printer.files["/a/s.txt"] == original

    def test_a_replacement_is_plain_text(self, tmp_path):
        copy = tmp_path / "c.txt"
        copy.write_bytes(b"code=abc\n")
        pft.scrub_copy(copy, [{"pattern": r"code=(\w+)", "replace": r"\1 \g<9> \q", "about": "A."}])
        assert copy.read_bytes() == b"\\1 \\g<9> \\q\n"

    def test_an_archive_or_binary_copy_is_left_alone_and_said(self, tmp_path):
        rule = [{"pattern": "a", "replace": "b", "about": "A."}]
        archive = tmp_path / "x.zip"
        archive.write_bytes(b"PK\x03\x04aaaa")
        binary = tmp_path / "x.dat"
        binary.write_bytes(b"aaa\x00aaa")
        disguised = tmp_path / "x.txt"
        disguised.write_bytes(b"\x1f\x8baaa")
        for path, kind in ((archive, "an archive"), (binary, "not text"), (disguised, "an archive")):
            before = path.read_bytes()
            report = pft.scrub_copy(path, rule)
            assert path.read_bytes() == before
            assert report["scrubbed"] == [] and report["scrub_notes"] == [f"the file is {kind}, so no rule was applied to it"]

    def test_an_unusable_rule_is_skipped_and_said(self, tmp_path):
        copy = tmp_path / "c.txt"
        copy.write_bytes(b"aaa\n")
        report = pft.scrub_copy(copy, [
            {"pattern": "a" * (pft.MAX_PATTERN_CHARS + 1), "replace": "b", "about": "Too long."},
            {"pattern": "(", "replace": "b", "about": "Unreadable."},
            {"pattern": "a", "replace": "b", "about": "Fine."},
        ])
        assert copy.read_bytes() == b"bbb\n"
        assert report["scrubbed"] == [{"about": "Fine.", "lines_changed": 1}]
        assert report["scrub_notes"] == [
            f"Too long: not applied, because its pattern is missing or longer than {pft.MAX_PATTERN_CHARS} characters",
            "Unreadable: not applied, because its pattern could not be read",
        ]

    def test_a_line_past_the_line_limit_is_left_as_it_is(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pft, "MAX_SCRUB_LINE_BYTES", 8)
        copy = tmp_path / "c.txt"
        copy.write_bytes(b"code=1\ncode=1234567890123\ncode=2\n")
        report = pft.scrub_copy(copy, [{"pattern": r"code=\d+", "replace": "x", "about": "A."}])
        assert copy.read_bytes() == b"x\ncode=1234567890123\nx\n"
        assert report["scrubbed"] == [{"about": "A.", "lines_changed": 2}]
        assert report["scrub_notes"] == ["1 line(s) longer than 0 KB were left as they are"]


class TestHandedFiles:
    def test_a_handed_file_is_copied_never_changed_and_only_its_name_and_size_go_up(self, bench, tmp_path):
        _printer(bench, x_txt=b"first")
        handed = tmp_path / "from the stick" / "at 192.168.7.21 a.txt"
        handed.parent.mkdir()
        handed.write_bytes(SENTINEL + b"\ncode=abc\n")
        _look_and_pick(bench, look=[], fetch=[{"handed": 0, "about": "Handed over."}],
                       scrub=[{"fetch": 0, "pattern": "code=abc", "replace": "code=x", "about": "A."}])
        answer = _fetch(files=[str(handed)])

        look_body = bench.door.asked[0][1]
        assert look_body["handed"] == [{"name": look_body["handed"][0]["name"], "size": len(SENTINEL) + 10}]
        assert "192.168.7.21" not in look_body["handed"][0]["name"]
        assert "handed" not in bench.door.asked[1][1]
        copy = Path(answer["files"][0]["path"])
        assert copy.parent == Path(answer["folder"]) and copy.read_bytes() == SENTINEL + b"\ncode=x\n"
        assert handed.read_bytes() == SENTINEL + b"\ncode=abc\n", "the person's own file was changed"
        assert all(SENTINEL not in raw for raw in bench.door.raw)

    def test_a_missing_handed_file_is_refused_in_plain_words_before_anything_is_asked(self, bench, tmp_path):
        _printer(bench, x_txt=b"first")
        answer = _fetch(files=[str(tmp_path / "not-there.txt")])
        assert answer["success"] is False and answer["error"]["code"] == "FILE_NOT_FOUND"
        assert answer["error"]["message"].startswith("Kiln can't find the file you handed over at ")
        assert bench.door.asked == []


class TestSeveralPrinters:
    def test_each_printer_gets_its_own_folder_and_the_count_goes_to_both_asks(self, bench):
        _printer(bench, "a", x_txt=b"from a")
        _printer(bench, "b", x_txt=b"from b")
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}])
        answer = _fetch(printer_names=["a", "b"])

        assert answer["success"] is True and [p["printer"] for p in answer["printers"]] == ["a", "b"]
        assert [body["batch"] for _url, body in bench.door.asked] == [2, 2, 2, 2]
        for reply, data in zip(answer["printers"], (b"from a", b"from b"), strict=True):
            assert Path(reply["files"][0]["path"]).read_bytes() == data
        assert answer["printers"][0]["folder"] != answer["printers"][1]["folder"]

    def test_a_refusal_for_one_printer_is_shown_as_written_and_the_others_go_on(self, bench):
        _printer(bench, "a", x_txt=b"from a")
        _printer(bench, "b", x_txt=b"from b")
        refusal = urllib.error.HTTPError("https://api.kiln3d.com/x", 403, "Forbidden", {}, None)
        refusal.read = lambda: json.dumps({"status": "error", "code": "PLAN_SAYS_NO", "error": "One printer at a time on this plan."}).encode()  # type: ignore[method-assign]
        seen: list[str] = []

        def look(body: dict[str, Any]) -> Any:
            seen.append("look")
            if len(seen) == 1:
                return refusal
            return {"success": True, "stage": "look", "look": [{"id": 0, "op": "list", "where": {"path": "/a"}}]}

        bench.door.answers["look"] = look
        bench.door.answers["pick"] = {"success": True, "stage": "pick", "fetch": [{"from": 0, "entry": 0}]}
        answer = _fetch(printer_names=["a", "b"])
        first, second = answer["printers"]
        assert first["success"] is False and first["error"]["message"].endswith("One printer at a time on this plan.")
        assert second["success"] is True and Path(second["files"][0]["path"]).read_bytes() == b"from b"

    def test_all_means_every_registered_machine(self, bench, monkeypatch):
        _printer(bench, "a", x_txt=b"from a")
        monkeypatch.setattr(srv, "_get_registry", lambda: SimpleNamespace(list_machines=lambda: ["a"]))
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}])
        answer = _fetch(printer_names="all")
        assert [p["printer"] for p in answer["printers"]] == ["a"]
        assert bench.door.asked[0][1]["batch"] == 1

    def test_the_public_ceiling_is_one_budget_across_the_printers(self, bench, monkeypatch):
        monkeypatch.setattr(pft, "FETCH_CEILING_BYTES", 6)
        _printer(bench, "a", x_txt=b"1234")
        _printer(bench, "b", x_txt=b"5678")
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}])
        first, second = _fetch(printer_names=["a", "b"])["printers"]
        assert [f["name"] for f in first["files"]] == ["x.txt"]
        assert second["success"] is False and second["skipped"] == [{"name": "x.txt", "why": pft._OVER_LIMIT}]

    def test_one_printer_and_a_list_together_are_refused(self, bench):
        answer = _fetch(printer_name="a", printer_names=["b"])
        assert answer["success"] is False and answer["error"]["code"] == "INVALID_ARGS"


def _marked(root: Path, printer: str, name: str, *, days_old: float) -> Path:
    folder = root / printer / name
    folder.mkdir(parents=True)
    made = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat(timespec="seconds")
    (folder / pft.MARKER_NAME).write_text(json.dumps({"made_by": pft.MARKER_MAKER, "made_at": made}))
    (folder / "kept.txt").write_text("stand-in")
    return folder


class TestKeepPeriod:
    @pytest.fixture
    def shelf(self, bench):
        _printer(bench, x_txt=b"first")
        old = _marked(bench.root, "default", "old", days_old=40)
        young = _marked(bench.root, "default", "young", days_old=2)
        unmarked = bench.root / "default" / "mine"
        unmarked.mkdir(parents=True)
        (unmarked / "kept.txt").write_text("the person's own")
        os.utime(unmarked, (time.time() - 90 * 86400,) * 2)
        foreign = bench.root / "default" / "other"
        foreign.mkdir()
        (foreign / pft.MARKER_NAME).write_text(json.dumps({"made_by": "someone else", "made_at": "2020-01-01T00:00:00+00:00"}))
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}], keep_days=30)
        return SimpleNamespace(old=old, young=young, unmarked=unmarked, foreign=foreign)

    def test_older_marked_folders_are_listed_and_nothing_is_removed(self, bench, shelf):
        answer = _fetch()
        assert [f["folder"] for f in answer["older_folders"]] == [str(shelf.old)]
        assert "only if you say so" in answer["older_note"]
        assert all(p.exists() for p in (shelf.old, shelf.young, shelf.unmarked, shelf.foreign))

    def test_with_the_persons_yes_only_old_marked_folders_go_to_the_trash(self, bench, shelf, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        (bench.home / ".Trash").mkdir()
        answer = _fetch(delete_expired=True)
        assert answer["removed"] == [{"folder": str(shelf.old), "how": "moved to the Trash"}]
        assert not shelf.old.exists() and (bench.home / ".Trash" / "default old" / "kept.txt").exists()
        assert shelf.young.exists() and shelf.unmarked.exists() and shelf.foreign.exists()
        assert Path(answer["folder"]).exists(), "the folder this call made was removed"

    def test_with_no_trash_the_old_marked_folder_is_deleted_and_said(self, bench, shelf, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        answer = _fetch(delete_expired=True)
        assert answer["removed"] == [{"folder": str(shelf.old), "how": "deleted"}]
        assert not shelf.old.exists() and shelf.young.exists() and shelf.unmarked.exists()

    def test_on_linux_it_goes_to_the_freedesktop_trash_with_its_record(self, bench, shelf, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setenv("XDG_DATA_HOME", str(bench.home / "share"))
        answer = _fetch(delete_expired=True)
        assert answer["removed"] == [{"folder": str(shelf.old), "how": "moved to the trash"}]
        trash = bench.home / "share" / "Trash"
        assert (trash / "files" / "default old" / "kept.txt").exists()
        assert "Path=" in (trash / "info" / "default old.trashinfo").read_text()

    def test_a_symlinked_folder_is_never_followed(self, bench, shelf, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "platform", "win32")
        elsewhere = _marked(tmp_path / "elsewhere", "p", "old", days_old=90)
        os.symlink(elsewhere, bench.root / "default" / "linked")
        _fetch(delete_expired=True)
        assert elsewhere.exists() and (elsewhere / "kept.txt").exists()

    def test_no_keep_period_removes_nothing_even_with_a_yes(self, bench, shelf):
        bench.door.answers["pick"] = {k: v for k, v in bench.door.answers["pick"].items() if k != "keep_days"}
        answer = _fetch(delete_expired=True)
        assert answer["removed"] == [] and shelf.old.exists()


class TestNames:
    @pytest.mark.parametrize(("raw", "expected"), [
        ("a.txt", "a.txt"),
        ("../../x.txt", "x.txt"),
        ("dir\\sub\\y.txt", "y.txt"),
        (".hidden", "hidden"),
        ("", "fallback"),
        ("CON.txt", "_CON.txt"),
        ("a:b*c?.txt", "a_b_c_.txt"),
        ("x" * 300 + ".txt", "x" * 116 + ".txt"),
    ])
    def test_a_name_from_outside_becomes_one_plain_file_name(self, raw, expected):
        assert pft.safe_name(raw, "fallback") == expected
