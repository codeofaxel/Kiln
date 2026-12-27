"""What this computer's real installers say about a package index, and what Kiln makes of it.

A small index on this computer stands in for the package index: one that
holds builds for other computers only, and ones an installer cannot read (a
sign-in page, a network that refuses, a line that drops).  The installers are
the real ones, so a new version of either that words things another way fails
here, not on a person's computer.
"""

from __future__ import annotations

import http.server
import importlib.util
import os
import shutil
import sys
import threading

import pytest

from kiln import self_update

PACKAGE = "a-part-for-kiln"
#: Computers this is not one of, as a wheel's name tags them.
ELSEWHERE = ("musllinux_1_2_armv7l", "macosx_11_0_arm64") if sys.platform == "win32" else ("win_amd64", "win_arm64")


class _Index(http.server.BaseHTTPRequestHandler):
    kind = ""

    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 -- the name the server calls
        if self.kind == "drops the line":
            self.connection.close()
            return
        page, status = "", 200
        if self.kind == "builds for other computers":
            names = [f"{PACKAGE.replace('-', '_')}-1.0-py3-none-{tag}.whl" for tag in ELSEWHERE]
            page = "".join(f'<a href="/{name}">{name}</a>\n' for name in names)
        elif self.kind == "a sign-in page":
            page = '<p>Welcome to the hotel. <a href="/login">Sign in</a></p>'
        else:
            status = int(self.kind)
        body = f"<!DOCTYPE html><html><body>{page}</body></html>".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def index(monkeypatch):
    """Point both installers at an index of the kind asked for."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Index)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_address[1]}/simple"
    for name in ("PIP_INDEX_URL", "UV_INDEX_URL", "UV_DEFAULT_INDEX"):
        monkeypatch.setenv(name, address)
    for name, value in {"PIP_CONFIG_FILE": os.devnull, "PIP_RETRIES": "0", "PIP_NO_CACHE_DIR": "1",
                        "PIP_DISABLE_PIP_VERSION_CHECK": "1", "UV_HTTP_RETRIES": "0", "UV_NO_CACHE": "1"}.items():
        monkeypatch.setenv(name, value)
    yield lambda kind: setattr(_Index, "kind", kind)
    server.shutdown()
    server.server_close()


def _run(installer: str, tmp_path):
    if installer == "pip" and importlib.util.find_spec("pip") is None:
        pytest.skip("this Python has no pip")
    uv = shutil.which("uv")
    if installer == "uv" and not uv:
        pytest.skip("this computer has no uv")
    argvs = self_update.installer_argvs(
        PACKAGE, target=tmp_path / "into",
        find_spec=lambda name: object() if installer == "pip" and name == "pip" else None,
        which=lambda name: uv if installer == "uv" and name == "uv" else None,
    )
    argvs = [argv for argv in argvs if (argv[0] == sys.executable) == (installer == "pip")]
    assert len(argvs) == 1
    return self_update.run_installer(argvs, timeout=60)


@pytest.mark.parametrize("installer", ["pip", "uv"])
def test_an_index_that_holds_builds_for_other_computers_only_is_no_build_for_this_one(index, tmp_path, installer):
    index("builds for other computers")
    run = _run(installer, tmp_path)
    assert (run.ok, run.no_build, run.offline) == (False, True, False), run.tail


@pytest.mark.parametrize("kind", ["a sign-in page", "drops the line", "403", "404", "503"])
@pytest.mark.parametrize("installer", ["pip", "uv"])
def test_an_index_that_cannot_be_read_says_nothing_about_this_computer(index, tmp_path, installer, kind):
    index(kind)
    run = _run(installer, tmp_path)
    assert (run.ok, run.no_build) == (False, False), run.tail
    if installer == "pip":
        assert run.offline, run.tail
