"""A model file found on this computer by its name, for a request from the web
or an AI app: where it may look, what its answer carries, and what it refuses.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from kiln import bridge_client, found_models

STL = b"solid s\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\nendloop\nendfacet\nendsolid s\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A person's home folder: Downloads, Documents, a private folder, Kiln's own."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KILN_HOME", str(tmp_path / ".kiln"))
    monkeypatch.setattr(found_models, "_library", lambda: [])
    monkeypatch.setattr(found_models, "_library_dir", lambda: None)
    monkeypatch.setattr(found_models, "_picture", lambda path, out: None)
    for leaf in ("Downloads", "Documents", "Desktop", "Private", ".kiln/served/kept"):
        (tmp_path / leaf).mkdir(parents=True)
    found_models._reset_for_tests()
    yield tmp_path
    found_models._reset_for_tests()


def _put(home: Path, rel: str, data: bytes = STL) -> Path:
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class TestWhereItLooks:
    def test_a_named_folder_is_read_only_when_named(self, home):
        _put(home, "Downloads/phone stand v2.stl")
        assert found_models.find("phone stand")["code"] == found_models.NOTHING_FOUND_CODE
        found = found_models.find("my phone stand again", "Downloads")
        assert [m["name"] for m in found["matches"]] == ["phone stand v2.stl"]

    def test_kilns_own_folder_is_always_read(self, home):
        _put(home, ".kiln/served/kept/phone-stand.3mf")
        assert [m["name"] for m in found_models.find("phone stand")["matches"]] == ["phone-stand.3mf"]

    def test_a_file_anywhere_else_is_never_found(self, home):
        _put(home, "Private/phone stand.stl")
        _put(home, "phone stand.stl")
        for folder in ("", "downloads", "desktop", "documents"):
            assert found_models.find("phone stand", folder)["code"] == found_models.NOTHING_FOUND_CODE

    @pytest.mark.parametrize("folder", ["/etc", "..", "~/Private", "Private", "Downloads/../Private", "C:\\Users"])
    def test_a_folder_not_offered_is_refused_before_anything_is_read(self, home, folder, monkeypatch):
        _put(home, "Private/phone stand.stl")
        read = []
        monkeypatch.setattr(found_models, "_search", lambda *a: read.append(a) or [])
        assert found_models.find("phone stand", folder)["code"] == found_models.FOLDER_NOT_OFFERED_CODE
        assert read == []

    def test_a_link_out_of_the_folder_is_not_followed(self, home):
        _put(home, "Private/phone stand.stl")
        os.symlink(home / "Private", home / "Downloads" / "shortcut")
        os.symlink(home / "Private" / "phone stand.stl", home / "Downloads" / "phone stand.stl")
        assert found_models.find("phone stand", "downloads")["code"] == found_models.NOTHING_FOUND_CODE

    def test_only_model_files_are_found(self, home):
        _put(home, "Documents/taxes 2025.pdf", b"%PDF")
        _put(home, "Documents/taxes.stl.txt", b"x")
        assert found_models.find("taxes", "documents")["code"] == found_models.NOTHING_FOUND_CODE

    def test_hidden_folders_are_not_read(self, home):
        _put(home, "Documents/.secret/phone stand.stl")
        assert found_models.find("phone stand", "documents")["code"] == found_models.NOTHING_FOUND_CODE

    def test_a_name_too_short_to_name_a_file_looks_for_nothing(self, home):
        _put(home, "Downloads/a.stl")
        for name in ("", "a", "my", "*", "the file"):
            assert found_models.find(name, "downloads")["code"] == found_models.NAME_NEEDED_CODE


class TestWhatTheAnswerCarries:
    def test_no_folder_and_no_path_leaves(self, home):
        _put(home, "Downloads/deep/er/phone stand.stl")
        answer = found_models.find("phone stand", "downloads")
        assert answer["success"] is True
        text = json.dumps(answer)
        assert str(home) not in text and "deep" not in text and "Downloads" not in text
        assert set(answer["matches"][0]) == {"choice", "pick", "name", "size_bytes", "changed_at", "picture"}
        assert found_models._painting.acquire(blocking=False), "the painter was left held"
        found_models._painting.release()

    def test_nothing_found_reads_the_same_whatever_the_reason(self, home):
        _put(home, "Private/phone stand.stl")
        (home / "Desktop").rmdir()
        answers = [
            found_models.find("phone stand", "downloads"),   # an empty folder
            found_models.find("phone stand", "desktop"),     # a folder that is not there
            found_models.find("phone stand"),                # a file that exists where Kiln may not look
            found_models.find("nosuchthing", "documents"),
        ]
        assert all(a == answers[0] for a in answers)

    def test_at_most_four_are_shown_newest_first(self, home):
        for n in range(6):
            path = _put(home, f"Downloads/bracket {n}.stl")
            os.utime(path, (1000 + n, 1000 + n))
        answer = found_models.find("bracket", "downloads")
        assert [m["name"] for m in answer["matches"]] == [f"bracket {n}.stl" for n in (5, 4, 3, 2)]
        assert answer["more"] == 2

    def test_searches_are_capped_per_hour(self, home):
        for _ in range(found_models.MOST_SEARCHES_PER_HOUR):
            found_models.find("phone stand", "downloads")
        assert found_models.find("phone stand", "downloads")["code"] == found_models.TOO_MANY_SEARCHES_CODE


class TestPictures:
    def test_a_search_made_while_one_is_painting_goes_out_without_pictures(self, home, monkeypatch):
        _put(home, "Downloads/phone stand.stl")
        painted = []
        monkeypatch.setattr(found_models, "_picture", lambda path, out: painted.append(path) or b"\x89PNG")
        assert found_models._painting.acquire(blocking=False)
        try:
            busy = found_models.find("phone stand", "downloads")
        finally:
            found_models._painting.release()
        assert busy["matches"][0]["picture"] == "none" and painted == []
        free = found_models.find("phone stand", "downloads")
        assert free["matches"][0]["picture"] == "attached" and len(painted) == 1

    def test_no_picture_is_made_of_a_very_large_file(self, home, monkeypatch):
        _put(home, "Downloads/phone stand.stl")
        monkeypatch.setattr(found_models, "PICTURE_MAX_BYTES", 4)
        monkeypatch.setattr(found_models, "_picture", lambda path, out: pytest.fail("not painted"))
        assert found_models.find("phone stand", "downloads")["matches"][0]["picture"] == "none"


class TestSendingThePickedOne:
    @pytest.fixture
    def sent(self, monkeypatch):
        calls = []

        def upload(route, path, data, key, *, on_miss=None):
            calls.append((route, Path(path).name, dict(data or {}), Path(path).read_bytes()))
            return "tok_" + "a" * 20, ""

        from kiln import served_makes

        monkeypatch.setattr(served_makes, "_upload", upload)
        return calls

    def test_the_picked_file_is_sent_to_the_account(self, home, sent):
        _put(home, "Downloads/phone stand.stl")
        pick = found_models.find("phone stand", "downloads")["matches"][0]["pick"]
        answer = found_models.hand_over(pick)
        assert answer == {"success": True, "artifact_token": "tok_" + "a" * 20, "name": "phone stand.stl", "size_bytes": len(STL)}
        assert sent == [("/api/view/mesh", "phone stand.stl", {"source": "1"}, STL)]

    @pytest.mark.parametrize("pick", ["", "nope", "/etc/passwd", "../../Private/phone stand.stl", "~/Private/phone stand.stl"])
    def test_a_pick_this_computer_did_not_give_sends_nothing(self, home, sent, pick):
        _put(home, "Private/phone stand.stl")
        target = pick.replace("~", str(home))
        assert found_models.hand_over(target)["code"] == found_models.PICK_NOT_FOUND_CODE
        assert sent == []

    def test_a_file_changed_since_it_was_shown_is_not_sent(self, home, sent):
        path = _put(home, "Downloads/phone stand.stl")
        pick = found_models.find("phone stand", "downloads")["matches"][0]["pick"]
        path.write_bytes(STL + b"\n")
        assert found_models.hand_over(pick)["code"] == found_models.PICK_NOT_FOUND_CODE
        assert sent == []

    def test_a_file_moved_out_of_the_folder_behind_a_link_is_not_sent(self, home, sent):
        path = _put(home, "Downloads/phone stand.stl")
        pick = found_models.find("phone stand", "downloads")["matches"][0]["pick"]
        stat = path.stat()
        secret = _put(home, "Private/phone stand.stl")
        os.utime(secret, (stat.st_atime, stat.st_mtime))
        path.unlink()
        os.symlink(secret, path)
        os.utime(secret, (stat.st_atime, stat.st_mtime))
        assert found_models.hand_over(pick)["code"] == found_models.PICK_NOT_FOUND_CODE
        assert sent == []

    def test_a_pick_stops_working(self, home, sent, monkeypatch):
        _put(home, "Downloads/phone stand.stl")
        pick = found_models.find("phone stand", "downloads")["matches"][0]["pick"]
        real = found_models.time.time
        monkeypatch.setattr(found_models.time, "time", lambda: real() + found_models.HANDLE_LIFE_S + 1)
        assert found_models.hand_over(pick)["code"] == found_models.PICK_NOT_FOUND_CODE
        assert sent == []


class TestOverTheBridge:
    def test_the_bridge_runs_it_with_its_three_arguments_only(self):
        assert bridge_client.BRIDGE_ARGUMENTS["find_model_file"] == frozenset({"name", "folder", "pick"})
        ran = []
        answer = bridge_client.handle_relay_request(
            {"request_id": "r1", "tool_name": "find_model_file", "args": {"name": "phone stand", "folder": "downloads"}},
            call_tool=lambda tool, args: ran.append((tool, args)) or {"success": True, "matches": []},
            fetch_artifact=lambda token: pytest.fail("nothing is fetched"),
        )
        assert answer["ok"] is True and ran == [("find_model_file", {"name": "phone stand", "folder": "downloads"})]

    @pytest.mark.parametrize("argument", ["path", "file_path", "input_path", "root", "depth"])
    def test_an_argument_that_names_a_place_is_refused(self, argument):
        answer = bridge_client.handle_relay_request(
            {"request_id": "r2", "tool_name": "find_model_file", "args": {"name": "x", argument: "/etc"}},
            call_tool=lambda tool, args: pytest.fail("nothing runs"),
            fetch_artifact=lambda token: pytest.fail("nothing is fetched"),
        )
        assert answer["ok"] is False and answer["error"]["code"] == bridge_client.BRIDGE_REFUSED_CODE
