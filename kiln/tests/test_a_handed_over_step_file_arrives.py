"""A CAD file a served tool hands over is saved on this computer.

Kiln's servers name each file an answer hands over: where it sits in the
answer, its format and a token.  An exact CAD file (STEP) is one of the
formats saved, wherever in the answer it is named, and its path here takes
the place of the servers' path.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kiln import served_makes

TOKEN_A = "QzN57tLRbyH2N-ZAHsJrK3vJX_k51thF"
TOKEN_B = "Zk81mPq4tLRbyH2N-ZAHsJrK3vJX_k5a"
STEP_A = b"ISO-10303-21;\nHEADER;\n/* part a */\nENDSEC;\nEND-ISO-10303-21;\n"
STEP_B = b"ISO-10303-21;\nHEADER;\n/* part b */\nENDSEC;\nEND-ISO-10303-21;\n"


class _Response:
    def __init__(self, status: int = 200, content: bytes = b""):
        self.status_code, self.content = status, content


@pytest.fixture
def servers(monkeypatch, tmp_path):
    import httpx

    files = {f"/api/artifact/{TOKEN_A}": STEP_A, f"/api/artifact/{TOKEN_B}": STEP_B}

    def get(url, **_kwargs):
        path = url.split("api.kiln3d.com", 1)[-1]
        return _Response(content=files[path]) if path in files else _Response(status=404)

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    monkeypatch.setattr(served_makes, "_bearer", lambda: "bearer-token")
    monkeypatch.setattr(served_makes, "_api_base", lambda: "https://api.kiln3d.com")
    monkeypatch.setattr(served_makes, "files_dir", lambda: tmp_path / "files")
    monkeypatch.setattr(httpx, "get", get)
    return files


def test_each_parts_cad_file_named_inside_an_answer_is_saved_here(servers, tmp_path):
    answer = {
        "success": True,
        "parts": [
            {"design_id": "size-s", "step_path": "/srv/kiln_scratch/a/edited.step"},
            {"design_id": "size-m", "step_path": "/srv/kiln_scratch/b/edited.step"},
        ],
        "files": [
            {"at": ["parts", 0, "step_path"], "filename": "edited.step", "format": "step", "artifact_token": TOKEN_A},
            {"at": ["parts", 1, "step_path"], "filename": "edited.step", "format": "step", "artifact_token": TOKEN_B},
        ],
    }
    served_makes._bring_files(answer, None)

    first, second = (Path(part["step_path"]) for part in answer["parts"])
    assert first != second, "two parts' files share one name"
    assert first.suffix == second.suffix == ".step"
    assert first.parent == tmp_path / "files"
    assert (first.read_bytes(), second.read_bytes()) == (STEP_A, STEP_B)
    assert all(item["on_this_computer"] is True for item in answer["files"])


def test_a_cad_file_the_servers_do_not_send_keeps_its_entry_and_says_so(servers):
    answer = {
        "success": True,
        "step_path": "/srv/kiln_scratch/c/edited.step",
        "files": [{"at": ["step_path"], "filename": "edited.step", "format": "step",
                   "artifact_token": "Aa11mPq4tLRbyH2N-ZAHsJrK3vJX_k5b"}],
    }
    served_makes._bring_files(answer, None)

    assert answer["files"][0]["on_this_computer"] is False
    assert answer["step_path"] == "/srv/kiln_scratch/c/edited.step"
