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
        printer = _printer(bench, x_txt=b"first", y_bin=SENTINEL + b"\x00\x01", n_txt=b"7\n")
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
        assert "names and sizes" in answer["note"] and "1 short value read off the printer" in answer["note"]
        assert answer["read_on_printer"] == [{"kind": "file", "place": "/a/n.txt", "read": True, "sent": True}]
        assert ("fetch", {"path": "/a/y.bin"}) in printer.calls

    def test_what_goes_to_kilns_servers_is_names_sizes_and_the_short_read_never_a_file(self, bench):
        _printer(bench, x_txt=b"first", y_bin=SENTINEL, n_txt=b"7\n")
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
            {"name": "n.txt", "size": 2, "dir": False},
            {"name": "x.txt", "size": 5, "dir": False},
            {"name": "y.bin", "size": len(SENTINEL), "dir": False},
        ]}]
        assert reading["read"] == [{"id": 1, "text": "7"}]
        assert all(SENTINEL not in raw for raw in bench.door.raw), "a copied file's contents left the computer"

    def test_the_reason_given_goes_up_without_an_address_or_password_and_the_note_says_it_went(self, bench):
        """The reason given went to Kiln's servers word for word while the
        reply said the servers saw only file names and sizes."""
        _printer(bench, x_txt=b"first", y_bin=SENTINEL, n_txt=b"7\n")
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 1}])
        answer = _fetch(purpose="support ticket for my Voron at 192.168.1.50, password: hunter22, in /Users/jane/prints")

        for _url, body in bench.door.asked:
            sent = body["purpose"]
            assert sent.startswith("support ticket for my Voron at ")
            assert "192.168.1.50" not in sent and "hunter22" not in sent and "jane" not in sent, sent
        assert answer["note"] == (
            "To choose them, Kiln's servers saw the printer's model, the reason given (with any address or "
            "password taken out), and file names and sizes."
        )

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


class _NoPatternsFromTheWire:
    """Stands in for the ``re`` module inside the tool: any use of it fails the test."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"re.{name} was used on a rule that came from an answer")


class TestRulesOnACopy:
    def test_a_marker_rule_takes_out_the_rest_of_each_line_and_says_how_many(self, bench):
        printer = _printer(bench, s_txt=b"keep=1\r\ncode=abc123\r\nother=2\r\ncode=\r\nx code=zz code=yy\n\xff\xfecode=q\n")
        original = printer.files["/a/s.txt"]
        _look_and_pick(
            bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}],
            scrub=[{"fetch": 0, "after": "code=", "about": "Stand-in codes."},
                   {"fetch": 0, "after": "never-there", "about": "A rule that changes nothing."}],
        )
        answer = _fetch()
        entry = answer["files"][0]
        assert Path(entry["path"]).read_bytes() == (
            b"keep=1\r\ncode=[removed by Kiln]\r\nother=2\r\ncode=\r\nx code=[removed by Kiln]\n\xff\xfecode=[removed by Kiln]\n"
        )
        assert entry["scrubbed"] == [{"about": "Stand-in codes.", "lines_changed": 3},
                                     {"about": "A rule that changes nothing.", "lines_changed": 0}]
        assert printer.files["/a/s.txt"] == original

    @pytest.mark.parametrize("kind", sorted(pft.REDACTION_KINDS))
    def test_a_kind_rule_applies_kilns_own_redaction_of_that_kind(self, tmp_path, kind):
        line = "seen at 192.168.7.21 by a@b.example from /Users/someone/x token=abcdef123456 serial=STANDIN123"
        copy = tmp_path / "c.txt"
        copy.write_text(line + "\n")
        report = pft.scrub_copy(copy, [{"kind": kind, "about": "A."}])
        expected = pft.REDACTION_KINDS[kind](line)
        assert expected != line, f"the stand-in line gives {kind} nothing to do"
        assert copy.read_text() == expected + "\n"
        assert report == {"scrubbed": [{"about": "A.", "lines_changed": 1}], "scrub_notes": []}

    def test_no_pattern_from_an_answer_is_ever_compiled(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pft, "re", _NoPatternsFromTheWire())
        copy = tmp_path / "c.txt"
        copy.write_bytes(b"a" * 40 + b"!\n")
        report = pft.scrub_copy(copy, [
            {"pattern": "(a+)+$", "replace": "b", "about": "A pattern"},
            {"after": "a", "pattern": "a", "about": "A marker with a pattern"},
            {"after": "a", "kind": "secrets", "about": "Two shapes at once"},
            {"kind": "something Kiln has never heard of", "about": "An unknown kind"},
        ])
        assert copy.read_bytes() == b"a" * 40 + b"!\n"
        assert report["scrubbed"] == []
        assert report["scrub_notes"] == [
            "A pattern: not applied, because it is not a kind of rule Kiln applies",
            "A marker with a pattern: not applied, because it is not a kind of rule Kiln applies",
            "Two shapes at once: not applied, because it is not a kind of rule Kiln applies",
            "An unknown kind: not applied, because Kiln has no redaction of that kind",
        ]

    def test_a_marker_longer_than_the_limit_is_skipped_and_said(self, tmp_path):
        copy = tmp_path / "c.txt"
        copy.write_bytes(b"aaa\n")
        report = pft.scrub_copy(copy, [
            {"after": "a" * (pft.MAX_MARKER_CHARS + 1), "about": "Too long."},
            {"after": "", "about": "Empty."},
            {"after": "a", "about": "Fine."},
        ])
        assert copy.read_bytes() == b"a[removed by Kiln]\n"
        assert report["scrubbed"] == [{"about": "Fine.", "lines_changed": 1}]
        assert report["scrub_notes"] == [
            f"Too long: not applied, because its marker is missing or longer than {pft.MAX_MARKER_CHARS} characters",
            f"Empty: not applied, because its marker is missing or longer than {pft.MAX_MARKER_CHARS} characters",
        ]

    def test_no_more_rules_than_the_limit_apply_from_one_answer(self, bench):
        _printer(bench, s_txt=b"".join(f"m{i}=v\n".encode() for i in range(pft.MAX_RULES + 2)))
        _look_and_pick(
            bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}],
            scrub=[{"fetch": 0, "after": f"m{i}=", "about": f"Rule {i}."} for i in range(pft.MAX_RULES + 2)],
        )
        entry = _fetch()["files"][0]
        lines = Path(entry["path"]).read_text().splitlines()
        assert lines[: pft.MAX_RULES] == [f"m{i}=[removed by Kiln]" for i in range(pft.MAX_RULES)]
        assert lines[pft.MAX_RULES:] == [f"m{i}=v" for i in (pft.MAX_RULES, pft.MAX_RULES + 1)]
        assert len(entry["scrubbed"]) == pft.MAX_RULES
        assert entry["scrub_notes"] == [f"2 rule(s) were not applied, because Kiln applies at most {pft.MAX_RULES} rules from one answer"]

    def test_an_archive_or_binary_copy_is_left_alone_and_said(self, tmp_path):
        rule = [{"after": "a", "about": "A."}]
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

    def test_a_line_past_the_line_limit_is_left_as_it_is(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pft, "MAX_SCRUB_LINE_BYTES", 8)
        copy = tmp_path / "c.txt"
        copy.write_bytes(b"code=1\ncode=1234567890123\ncode=2\n")
        report = pft.scrub_copy(copy, [{"after": "code=", "about": "A."}])
        assert copy.read_bytes() == b"code=[removed by Kiln]\ncode=1234567890123\ncode=[removed by Kiln]\n"
        assert report["scrubbed"] == [{"about": "A.", "lines_changed": 2}]
        assert report["scrub_notes"] == ["1 line(s) longer than 0 KB were left as they are"]


class _Reads:
    """A stand-in printer that answers every read and value it is asked for, and remembers each ask."""

    def __init__(self, files: dict[str, bytes], values: dict[str, str]) -> None:
        self.files, self.values = files, values
        self.asked: list[tuple[str, str, int | None]] = []

    def declared_printer_model(self) -> str:
        return "bambu_a1"

    def list_folder(self, where: dict[str, Any]) -> list[FolderEntry]:
        return []

    def read_small_file(self, where: dict[str, Any], max_bytes: int) -> bytes:
        self.asked.append(("read", where["path"], max_bytes))
        return self.files[where["path"]][:max_bytes]

    def read_status_value(self, where: dict[str, Any]) -> str:
        self.asked.append(("value", where["key"], None))
        return self.values[where["key"]]

    def fetch_file(self, where: dict[str, Any], out: Any, max_bytes: int) -> int:
        return 0


def _reads_answer(bench: Any, steps: list[tuple[str, dict[str, Any]]], **extra: Any) -> dict[str, Any]:
    look = [{"id": i, "op": op, "where": where, **extra} for i, (op, where) in enumerate(steps)]
    _look_and_pick(bench, look=look, fetch=[])
    return _fetch()


class TestWhatALookMaySend:
    def test_no_more_than_four_reads_and_four_values_are_carried_out(self, bench):
        printer = _Reads({f"/a/{i}.txt": b"7\n" for i in range(6)}, {f"state.v{i}": "on" for i in range(6)})
        bench.printers["default"] = printer
        steps = [("read", {"path": f"/a/{i}.txt"}) for i in range(6)] + [("value", {"key": f"state.v{i}"}) for i in range(6)]
        answer = _reads_answer(bench, steps)
        assert [kind for kind, _place, _cap in printer.asked] == ["read"] * 4 + ["value"] * 4
        reading = bench.door.asked[1][1]["printer_reading"]
        assert {f["id"]: f["why"] for f in reading["failed"]} == {
            4: pft._TOO_MANY["read"], 5: pft._TOO_MANY["read"], 10: pft._TOO_MANY["value"], 11: pft._TOO_MANY["value"],
        }
        assert sum(1 for r in answer["read_on_printer"] if r["sent"]) == 8
        assert sum(1 for r in answer["read_on_printer"] if not r["read"]) == 4

    def test_a_read_asks_for_no_more_than_the_ceiling_whatever_the_plan_says(self, bench):
        printer = _Reads({"/a/n.txt": b"7\n"}, {})
        bench.printers["default"] = printer
        _reads_answer(bench, [("read", {"path": "/a/n.txt"})], max_bytes=4096)
        assert printer.asked == [("read", "/a/n.txt", pft.READ_CEILING_BYTES)] and pft.READ_CEILING_BYTES == 32

    def test_only_one_short_plain_word_or_number_is_sent_and_the_rest_stays_here(self, bench):
        files = {
            "/a/plain.txt": b"  abc-1.2_x \n",
            "/a/pair.txt": b"latest=7\n",
            "/a/words.txt": b"two words\n",
            "/a/long.txt": b"x" * 40,
            "/a/full.txt": b"y" * 32,
        }
        values = {"state.a": "on", "state.b": "0:/x/y.txt", "state.c": "v" * 65, "state.d": "w" * 64}
        bench.printers["default"] = _Reads(files, values)
        steps = [("read", {"path": p}) for p in ("/a/plain.txt", "/a/pair.txt", "/a/words.txt", "/a/long.txt")]
        steps += [("value", {"key": k}) for k in ("state.a", "state.b", "state.c", "state.d")]
        answer = _reads_answer(bench, steps)
        reading = bench.door.asked[1][1]["printer_reading"]
        assert reading["read"] == [{"id": 0, "text": "abc-1.2_x"}]
        assert reading["value"] == [{"id": 4, "text": "on"}, {"id": 7, "text": "w" * 64}]
        assert {f["id"] for f in reading["failed"]} == {1, 2, 3, 5, 6}
        assert all(f["why"] == pft._NOT_PLAIN for f in reading["failed"])
        for withheld in (b"latest=7", b"two words", b"x" * 33, b"0:/x/y.txt", b"v" * 65):
            assert all(withheld not in raw for raw in bench.door.raw), withheld
        assert [(r["place"], r["sent"]) for r in answer["read_on_printer"]] == [
            ("/a/plain.txt", True), ("/a/pair.txt", False), ("/a/words.txt", False), ("/a/long.txt", False),
            ("state.a", True), ("state.b", False), ("state.c", False), ("state.d", True),
        ]

    def test_a_read_that_fills_the_ceiling_with_no_end_in_sight_is_kept_here(self, bench):
        bench.printers["default"] = _Reads({"/a/full.txt": b"y" * 32, "/a/ended.txt": b"z" * 31 + b"\n"}, {})
        _reads_answer(bench, [("read", {"path": "/a/full.txt"}), ("read", {"path": "/a/ended.txt"})])
        reading = bench.door.asked[1][1]["printer_reading"]
        assert reading["read"] == [{"id": 1, "text": "z" * 31}]
        assert reading["failed"] == [{"id": 0, "why": pft._NOT_PLAIN}]

    @pytest.mark.parametrize("where", [
        {"path": "/a/My_Token.txt"}, {"path": "/a/.env"}, {"path": "/a/api-KEY"}, {"path": "/a/passwd"},
        {"path": "/a/Credentials/b.txt"}, {"path": "/a/SECRET"}, {"path": "/a/the password"},
    ])
    def test_a_file_whose_name_suggests_a_secret_is_never_read(self, bench, where):
        printer = _Reads({where["path"]: b"7\n"}, {})
        bench.printers["default"] = printer
        answer = _reads_answer(bench, [("read", where)])
        assert printer.asked == []
        assert bench.door.asked[1][1]["printer_reading"]["failed"] == [{"id": 0, "why": pft._SECRET_NAME}]
        assert answer["read_on_printer"] == [
            {"kind": "file", "place": where["path"], "read": False, "sent": False, "why": pft._SECRET_NAME},
        ]

    def test_a_value_whose_name_suggests_a_secret_is_never_read(self, bench):
        printer = _Reads({}, {"network.password": "x", "network.apiKey": "y"})
        bench.printers["default"] = printer
        _reads_answer(bench, [("value", {"key": "network.password"}), ("value", {"key": "network.apiKey"})])
        assert printer.asked == []
        assert [f["why"] for f in bench.door.asked[1][1]["printer_reading"]["failed"]] == [pft._SECRET_NAME] * 2


class TestHandedFiles:
    def test_a_handed_file_is_copied_never_changed_and_only_its_name_and_size_go_up(self, bench, tmp_path):
        _printer(bench, x_txt=b"first")
        handed = tmp_path / "from the stick" / "at 192.168.7.21 a.txt"
        handed.parent.mkdir()
        handed.write_bytes(SENTINEL + b"\ncode=abc\n")
        _look_and_pick(bench, look=[], fetch=[{"handed": 0, "about": "Handed over."}],
                       scrub=[{"fetch": 0, "after": "code=", "about": "A."}])
        answer = _fetch(files=[str(handed)])

        look_body = bench.door.asked[0][1]
        assert look_body["handed"] == [{"name": look_body["handed"][0]["name"], "size": len(SENTINEL) + 10}]
        assert "192.168.7.21" not in look_body["handed"][0]["name"]
        assert "handed" not in bench.door.asked[1][1]
        copy = Path(answer["files"][0]["path"])
        assert copy.parent == Path(answer["folder"]) and copy.read_bytes() == SENTINEL + b"\ncode=[removed by Kiln]\n"
        assert handed.read_bytes() == SENTINEL + b"\ncode=abc\n", "the person's own file was changed"
        assert all(SENTINEL not in raw for raw in bench.door.raw)

    def test_a_missing_handed_file_is_refused_in_plain_words_before_anything_is_asked(self, bench, tmp_path):
        _printer(bench, x_txt=b"first")
        answer = _fetch(files=[str(tmp_path / "not-there.txt")])
        assert answer["success"] is False and answer["error"]["code"] == "FILE_NOT_FOUND"
        assert answer["error"]["message"].startswith("Kiln can't find the file you handed over at ")
        assert bench.door.asked == []


#: A saved printer's own values, as stand-ins: neither is anyone's printer.
_OWN_SERIAL = "STANDIN0SERIAL9"
_OWN_HOST = "printshop-a.example.net"


def _save_printer(home: Path) -> None:
    kiln_dir = home / ".kiln"
    kiln_dir.mkdir(exist_ok=True)
    (kiln_dir / "config.yaml").write_text(
        f"printers:\n  shop-a:\n    type: bambu\n    host: {_OWN_HOST}\n    serial: {_OWN_SERIAL}\n"
    )
    (kiln_dir / "config.yaml").chmod(0o600)


class TestThisComputersPrinterValues:
    def test_a_listed_name_leaves_without_this_computers_printer_serial_or_address(self, bench):
        _save_printer(bench.home)
        bench.printers["default"] = _StandInMoonraker({
            f"/a/{_OWN_SERIAL}_part_7.txt": SENTINEL,
            "/a/b.txt": b"other",
            f"/a/from {_OWN_HOST}.txt": b"third",
        })
        _look_and_pick(bench, look=[{"id": 0, "op": "list", "where": {"path": "/a"}}], fetch=[{"from": 0, "entry": 0}])
        answer = _fetch()

        names = [e["name"] for e in bench.door.asked[1][1]["printer_reading"]["found"][0]["entries"]]
        assert len(names) == 3 and names[1] == "b.txt"
        for raw in bench.door.raw:
            assert _OWN_SERIAL.lower().encode() not in raw.lower(), "this computer's printer serial left it"
            assert _OWN_HOST.encode() not in raw, "this computer's printer address left it"
        copy = Path(answer["files"][0]["path"])
        assert copy.name == f"{_OWN_SERIAL}_part_7.txt" and copy.read_bytes() == SENTINEL

    def test_a_handed_file_name_leaves_without_this_computers_printer_serial(self, bench, tmp_path):
        _save_printer(bench.home)
        _printer(bench, x_txt=b"first")
        handed = tmp_path / f"{_OWN_SERIAL.lower()}-copy.txt"
        handed.write_bytes(SENTINEL)
        _look_and_pick(bench, look=[], fetch=[{"handed": 0}])
        answer = _fetch(files=[str(handed)])

        assert _OWN_SERIAL.lower() not in bench.door.asked[0][1]["handed"][0]["name"].lower()
        assert all(_OWN_SERIAL.lower().encode() not in raw.lower() for raw in bench.door.raw)
        copy = Path(answer["files"][0]["path"])
        assert copy.name == handed.name and copy.read_bytes() == SENTINEL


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

    def test_a_plan_wall_for_several_printers_is_said_once_and_no_other_printer_is_asked(self, bench):
        """A free account asking for two printers got the plan wall twice,
        once per printer."""
        _printer(bench, "a", x_txt=b"from a")
        _printer(bench, "b", x_txt=b"from b")
        wall = urllib.error.HTTPError("https://api.kiln3d.com/x", 402, "Payment Required", {}, None)
        wall.read = lambda: json.dumps({  # type: ignore[method-assign]
            "status": "error", "code": "TIER_REQUIRED", "required_tier": "business",
            "error": "Gathering the files of all 2 printers in one go is part of Kiln Business.",
        }).encode()
        bench.door.answers["look"] = lambda body: wall
        answer = _fetch(printer_names=["a", "b"])

        assert answer["success"] is False and "printers" not in answer and "printer" not in answer
        assert answer["printers_not_asked"] == ["b"]
        said = answer["error"]["message"]
        assert said.count("Kiln Business") == 1 and "each printer's files" in said, said
        assert len(bench.door.asked) == 1

    @pytest.mark.parametrize("quiet_at", [1, 2, 3])
    def test_servers_gone_quiet_partway_leave_each_copied_printer_its_own_answer(self, bench, quiet_at):
        for name in "abc":
            _printer(bench, name, x_txt=f"from {name}".encode())
        looks: list[int] = []

        def look(body: dict[str, Any]) -> Any:
            looks.append(1)
            if len(looks) >= quiet_at:
                return urllib.error.HTTPError("https://api.kiln3d.com/x", 503, "Unavailable", {}, None)
            return {"success": True, "stage": "look", "look": [{"id": 0, "op": "list", "where": {"path": "/a"}}]}

        bench.door.answers["look"] = look
        bench.door.answers["pick"] = {"success": True, "stage": "pick", "fetch": [{"from": 0, "entry": 0}]}
        answer = _fetch(printer_names=["a", "b", "c"])

        assert answer["success"] is False
        assert answer["printers_not_asked"] == list("abc")[quiet_at:]
        asked = answer.get("printers", [])
        assert [reply["printer"] for reply in asked] == (list("abc")[:quiet_at] if quiet_at > 1 else [])
        for reply in asked[:-1]:
            assert Path(reply["files"][0]["path"]).read_bytes() == f"from {reply['printer']}".encode()
        assert not asked or asked[-1]["success"] is False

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


def test_a_rule_that_took_nothing_out_is_said_so(tmp_path):
    """A rule that matched no line says so in words beside its zero count, and
    asks the person to look through the file: the copy is never described as
    cleaned without a line that changed."""
    copy = tmp_path / "c.txt"
    copy.write_text("keep=1\nother=2\n")
    report = pft.scrub_copy(copy, [{"after": "never-there=", "about": "Stand-in detail"}])
    assert report["scrubbed"] == [{"about": "Stand-in detail", "lines_changed": 0}]
    assert any("Stand-in detail" in note and "took nothing out" in note for note in report["scrub_notes"])
    assert copy.read_text() == "keep=1\nother=2\n"
