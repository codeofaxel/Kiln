"""A picture a reply carries for the person reaches the chat as a picture.

What is pinned: a tool's reply that names pictures under ``pictures_to_show``
comes back, through the real ``tools/call`` handler a chat app calls, with
each picture as an image right after its credit line; the picture is fetched
only over https from a public host, only as a picture, only under the size
cap, and never on Kiln's shared servers; a picture that does not arrive stays
a link; the window and its verb are registered and the listed tools open it.
"""

from __future__ import annotations

import asyncio
import json
import socket

import pytest

from kiln import pictures_to_show as pts
from kiln.mcp_compat import FastMCP

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(pts.OPT_OUT_ENV, raising=False)
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    pts._reset_for_tests()
    yield
    pts._reset_for_tests()


def _server(reply: dict, name: str = "repair_guide") -> FastMCP:
    mcp = FastMCP("pictures-test")

    def tool() -> dict:
        """Stand-in for a tool whose reply carries pictures."""
        return json.loads(json.dumps(reply))

    tool.__name__ = name
    mcp.tool(name=name)(tool)
    pts.install(mcp)
    return mcp


def _client(mcp):
    try:
        from mcp import Client
    except ImportError:
        from mcp.shared.memory import create_connected_server_and_client_session

        return create_connected_server_and_client_session(mcp)
    return Client(mcp)


def _call(mcp, name: str = "repair_guide"):
    async def _one():
        async with _client(mcp) as client:
            return await client.call_tool(name, {})

    return asyncio.run(_one())


def _blocks(result) -> list[tuple[str, object]]:
    out = []
    for block in result.content:
        kind = getattr(block, "type", None)
        if kind == "text":
            out.append(("text", block.text))
        elif kind == "image":
            out.append(("image", getattr(block, "mimeType", None) or getattr(block, "mime_type", None)))
    return out


def _reply(*urls: str) -> dict:
    return {
        "success": True,
        "title": "Disconnect the cables",
        pts.PICTURES_KEY: [
            pts.picture(u, alt=f"what picture {i} shows", credit="Image: Maker, https://maker.example/guide")
            for i, u in enumerate(urls, start=1)
        ],
    }


class TestThroughTheRealHandler:
    def test_each_picture_rides_the_answer_after_its_credit(self, monkeypatch):
        """A/B: without the hook installed the answer is its text alone."""
        fetched = {"https://maker.example/a.png": (PNG, "image/png"), "https://maker.example/b.jpg": (JPEG, "image/jpeg")}
        monkeypatch.setattr(pts, "fetch", lambda url: fetched.get(url))
        result = _call(_server(_reply("https://maker.example/a.png", "https://maker.example/b.jpg")))
        blocks = _blocks(result)
        assert [k for k, _ in blocks] == ["text", "text", "image", "text", "image"]
        assert blocks[1][1].startswith("Picture 1 of 2: what picture 1 shows.")
        assert "Image: Maker, https://maker.example/guide" in blocks[1][1]
        assert blocks[2][1] == "image/png" and blocks[4][1] == "image/jpeg"

    def test_the_reply_keeps_every_link_and_gains_a_window_token(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: (PNG, "image/png"))
        result = _call(_server(_reply("https://maker.example/a.png")))
        sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
        picture = sc[pts.PICTURES_KEY][0]
        assert picture["url"] == "https://maker.example/a.png"
        assert pts._tokens[picture["window_token"]]["url"] == "https://maker.example/a.png"

    def test_a_picture_that_does_not_arrive_stays_a_link(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: None)
        result = _call(_server(_reply("https://maker.example/gone.png")))
        assert [k for k, _ in _blocks(result)] == ["text"]
        assert "https://maker.example/gone.png" in _blocks(result)[0][1]

    def test_at_most_four_pictures_ride_one_answer(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: (PNG, "image/png"))
        urls = [f"https://maker.example/{n}.png" for n in range(6)]
        result = _call(_server(_reply(*urls)))
        assert [k for k, _ in _blocks(result)].count("image") == pts.MAX_PICTURES_PER_ANSWER

    def test_a_reply_without_pictures_is_untouched(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: pytest.fail("nothing to fetch"))
        result = _call(_server({"success": True, "title": "no pictures here"}))
        assert [k for k, _ in _blocks(result)] == ["text"]

    def test_a_tool_not_on_the_list_never_makes_this_computer_fetch(self, monkeypatch):
        """Its reply may carry words someone else wrote (a listing, a file):
        a ``pictures_to_show`` there is data, not a request to fetch."""
        monkeypatch.setattr(pts, "fetch", lambda url: pytest.fail("an unlisted tool fetched"))
        result = _call(_server(_reply("https://maker.example/a.png"), name="search_models"), name="search_models")
        assert [k for k, _ in _blocks(result)] == ["text"]
        assert not pts._tokens

    def test_the_person_can_turn_pictures_off(self, monkeypatch):
        monkeypatch.setenv(pts.OPT_OUT_ENV, "1")
        monkeypatch.setattr(pts, "fetch", lambda url: pytest.fail("pictures are off"))
        result = _call(_server(_reply("https://maker.example/a.png")))
        assert [k for k, _ in _blocks(result)] == ["text"]


class TestTheWindow:
    def test_the_listed_tool_opens_the_window_and_the_verb_is_the_windows_alone(self):
        mcp = _server(_reply("https://maker.example/a.png"))
        tools = mcp._tool_manager._tools
        assert tools["repair_guide"].meta["ui"]["resourceUri"] == pts.PICTURES_RESOURCE_URI
        verb = tools[pts.PICTURE_VERB]
        assert verb.meta["ui"]["visibility"] == ["app"]

    def test_the_verb_hands_the_window_the_picture_its_token_stands_for(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: (PNG, "image/png") if url == "https://maker.example/a.png" else None)
        mcp = _server(_reply("https://maker.example/a.png"))
        token = pts._mint({"url": "https://maker.example/a.png"})

        async def _one():
            async with _client(mcp) as client:
                return await client.call_tool(pts.PICTURE_VERB, {"window_token": token})

        result = asyncio.run(_one())
        sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
        assert sc["data_uri"].startswith("data:image/png;base64,")

    def test_an_unknown_token_fetches_nothing(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: pytest.fail("no address to fetch"))
        mcp = _server(_reply("https://maker.example/a.png"))

        async def _one():
            async with _client(mcp) as client:
                return await client.call_tool(pts.PICTURE_VERB, {"window_token": "not-a-token"})

        result = asyncio.run(_one())
        sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
        assert sc["success"] is False

    def test_the_window_loads_nothing_beyond_itself(self):
        assert pts.PANEL_CSP == {"connectDomains": [], "resourceDomains": []}
        assert "pictures_to_show" in pts.PANEL_HTML and "kiln_picture" in pts.PANEL_HTML

    def test_kilns_shared_servers_install_nothing(self, monkeypatch):
        monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
        mcp = FastMCP("hosted")
        out = pts.install(mcp)
        assert out["hook"] is False and out["verb"] is False
        assert pts.PICTURE_VERB not in mcp._tool_manager._tools


def _resolve_to(monkeypatch, *addresses: str):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, (a, 443)) for a in addresses])


def _answers(monkeypatch, *hops):
    """The server's answers, one per GET, and the (url, address) each GET used."""
    asked = []
    queue = list(hops)

    def _get(url, address, deadline, method="GET"):
        asked.append((url, address))
        return queue.pop(0)

    monkeypatch.setattr(pts, "_get", _get)
    return asked


NOT_PUBLIC = [
    "http://maker.example/a.png", "file:///etc/hosts", "javascript:alert(1)", "data:image/png;base64,AA", "ftp://maker.example/a.png",
    "https://192.168.1.1/a.png", "https://10.0.0.5:8443/a", "https://127.0.0.1/a.png", "https://[::1]/a.png", "https://2130706433/a.png",
    "https://127.1/a.png", "https://0x7f.1/a.png", "https://printer.local/a.png", "https://PRINTER.LOCAL./a.png", "https://nas.lan/a.png",
    "https://localhost/a.png", "https://printer/a.png", "https://maker.example@inside.example/a.png", "https://maker.example\\@x.example/a.png",
    "https://maker.example:port/a.png", "https://", "", None, 7,
]


class TestOnlyAPublicAddressIsShown:
    @pytest.mark.parametrize("url", NOT_PUBLIC)
    def test_anything_else_never_enters_a_reply_and_is_never_asked_for(self, monkeypatch, url):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("looked up"))
        assert pts.public_link(url) is None
        assert pts.picture(url, alt="a", credit="c") is None
        assert "page_url" not in pts.picture("https://maker.example/a.png", alt="a", credit="c", page_url=url)
        assert pts.pictures_in({pts.PICTURES_KEY: [{"url": url}]}) == []
        if isinstance(url, str):
            assert pts.still_there(url, timeout_s=1.0) == "not_showable"

    @pytest.mark.parametrize("url", ["https://maker.example/a.png", "https://maker.example/线缆.png", "https://93.184.216.34/a.png", "https://maker.example:8443/a?b=c"])
    def test_a_public_one_is_kept_as_written(self, url):
        assert pts.public_link(url) == url

    def test_a_reply_that_carries_one_leaves_without_it(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: (PNG, "image/png"))
        reply = _reply("https://maker.example/a.png")
        reply[pts.PICTURES_KEY].append({"url": "javascript:alert(1)", "alt": "x", "credit": "c"})
        result = _call(_server(reply))
        sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
        assert [p["url"] for p in sc[pts.PICTURES_KEY]] == ["https://maker.example/a.png"]


class TestIsItStillThere:
    @pytest.mark.parametrize(("status", "said"), [(200, "live"), (404, "gone"), (410, "gone"), (500, "unverified")])
    def test_what_the_site_answers(self, monkeypatch, status, said):
        _resolve_to(monkeypatch, "93.184.216.34")
        _answers(monkeypatch, (status, None, b""))
        assert pts.still_there("https://maker.example/a.png", timeout_s=1.0) == said

    @pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254"])
    def test_a_name_that_leads_inside_is_never_asked(self, monkeypatch, address):
        _resolve_to(monkeypatch, address)
        asked = _answers(monkeypatch)
        assert pts.still_there("https://maker.example/a.png", timeout_s=1.0) == "not_showable"
        assert asked == []

    @pytest.mark.parametrize("onward", ["http://maker.example/b.png", "https://192.168.1.1/admin", "https://printer.local/x"])
    def test_a_redirect_is_held_to_the_same_rule(self, monkeypatch, onward):
        _resolve_to(monkeypatch, "93.184.216.34")
        asked = _answers(monkeypatch, (302, onward, b""))
        assert pts.still_there("https://maker.example/a.png", timeout_s=1.0) == "not_showable"
        assert len(asked) == 1

    def test_a_name_that_cannot_be_looked_up_is_not_called_unsafe(self, monkeypatch):
        _resolve_to(monkeypatch)
        assert pts.still_there("https://maker.example/a.png", timeout_s=1.0) == "unverified"


class TestTheFetch:
    def test_a_picture_from_a_public_host_arrives(self, monkeypatch):
        _resolve_to(monkeypatch, "93.184.216.34")
        asked = _answers(monkeypatch, (200, None, JPEG))
        assert pts.fetch("https://maker.example/a.jpg") == (JPEG, "image/jpeg")
        assert asked == [("https://maker.example/a.jpg", "93.184.216.34")]

    @pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "192.168.1.20", "169.254.169.254", "::1"])
    def test_a_host_on_this_computer_or_its_network_is_never_fetched(self, monkeypatch, address):
        _resolve_to(monkeypatch, address)
        asked = _answers(monkeypatch, (200, None, JPEG))
        assert pts.fetch("https://maker.example/a.jpg") is None
        assert asked == []

    def test_one_private_address_among_public_ones_is_enough_to_refuse(self, monkeypatch):
        _resolve_to(monkeypatch, "93.184.216.34", "10.0.0.5")
        asked = _answers(monkeypatch, (200, None, JPEG))
        assert pts.fetch("https://maker.example/a.jpg") is None
        assert asked == []

    def test_plain_http_is_never_fetched(self, monkeypatch):
        _resolve_to(monkeypatch, "93.184.216.34")
        asked = _answers(monkeypatch, (200, None, JPEG))
        assert pts.fetch("http://maker.example/a.jpg") is None
        assert asked == []

    def test_a_redirect_is_checked_like_the_first_address(self, monkeypatch):
        addresses = {"maker.example": "93.184.216.34", "inside.example": "10.0.0.5", "cdn.example": "93.184.216.35"}
        monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [(None, None, None, None, (addresses[host], 443))])
        for onward in ("https://inside.example/x.jpg", "http://cdn.example/x.jpg"):
            asked = _answers(monkeypatch, (302, onward, b""), (200, None, JPEG))
            assert pts.fetch("https://maker.example/a.jpg") is None
            assert asked == [("https://maker.example/a.jpg", "93.184.216.34")], onward
        asked = _answers(monkeypatch, (301, "https://cdn.example/x.jpg", b""), (200, None, PNG))
        assert pts.fetch("https://maker.example/a.jpg") == (PNG, "image/png")
        assert asked[1] == ("https://cdn.example/x.jpg", "93.184.216.35")

    def test_a_chain_of_redirects_ends(self, monkeypatch):
        _resolve_to(monkeypatch, "93.184.216.34")
        _answers(monkeypatch, *[(302, "https://maker.example/again.jpg", b"")] * (pts.MAX_REDIRECTS + 1))
        assert pts.fetch("https://maker.example/a.jpg") is None

    def test_the_connection_goes_to_the_address_that_was_checked(self, monkeypatch):
        """Not to a second answer for the same name: the host is asked once."""
        _resolve_to(monkeypatch, "93.184.216.34")
        dialed = []

        def _dial(target, timeout=None):
            dialed.append(target)
            raise OSError("stop here")

        monkeypatch.setattr(socket, "create_connection", _dial)
        assert pts.fetch("https://maker.example/a.jpg") is None
        assert dialed == [("93.184.216.34", 443)]

    def test_an_answer_that_is_not_a_picture_stays_a_link(self, monkeypatch):
        _resolve_to(monkeypatch, "93.184.216.34")
        _answers(monkeypatch, (200, None, b"not a picture"))
        assert pts.fetch("https://maker.example/a.jpg") is None

    @pytest.mark.parametrize("answer", [(402, None, b""), (403, None, b""), (429, None, b""), (200, None, b"<!DOCTYPE html><p>Are you a person?")])
    def test_a_site_that_will_not_serve_kiln_is_asked_once(self, monkeypatch, answer):
        _resolve_to(monkeypatch, "93.184.216.34")
        asked = _answers(monkeypatch, answer)
        assert pts.fetch("https://maker.example/a.jpg") == pts.REFUSED
        assert len(asked) == 1

    def test_a_picture_over_the_cap_stays_a_link(self, monkeypatch):
        _resolve_to(monkeypatch, "93.184.216.34")
        _answers(monkeypatch, (200, None, PNG + b"\x00" * pts.MAX_PICTURE_BYTES))
        assert pts.fetch("https://maker.example/a.png") is None

    def test_a_name_in_the_makers_own_language_goes_out_percent_encoded(self):
        assert pts.wire_url("https://maker.example/线缆.png") == "https://maker.example/%E7%BA%BF%E7%BC%86.png"


def _plain_context() -> type:
    """A stand-in for the encryption: what these tests measure is the bytes."""
    import ssl

    class Plain(socket.socket):
        def do_handshake(self) -> None:
            pass

    class Context:
        # Python 3.11 reads these two when an https connection is made.
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def load_verify_locations(self, **_kwargs):
            pass

        def set_alpn_protocols(self, _names):
            pass

        def wrap_socket(self, sock, **_kwargs):
            plain = Plain(fileno=sock.detach())
            plain.settimeout(0.5)
            return plain

    return Context


def test_a_site_that_sends_a_byte_at_a_time_is_cut_off_at_the_deadline(monkeypatch):
    """Each byte arrives well inside a socket's own timeout, which starts again
    with every byte, so only a deadline over the whole fetch ends it."""
    import ssl
    import threading
    import time

    server = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def drip() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(4096)
            try:
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 88\r\n\r\n\x89PNG\r\n\x1a\n")
                for _ in range(80):
                    if stop.wait(0.05):
                        return
                    conn.sendall(b"x")
            except OSError:
                return

    thread = threading.Thread(target=drip, daemon=True)
    thread.start()
    monkeypatch.setattr(ssl, "create_default_context", _plain_context())
    monkeypatch.setattr(pts, "FETCH_TIMEOUT_S", 0.5)
    monkeypatch.setattr(pts, "_public_address", lambda url: "127.0.0.1")
    began = time.monotonic()
    try:
        assert pts.fetch(f"https://localhost:{server.getsockname()[1]}/p.png") is None
        assert time.monotonic() - began < 2.5
    finally:
        stop.set()
        server.close()
        thread.join(5)


@pytest.mark.parametrize(("sent", "arrives"), [(80, True), (40, False)])
def test_a_picture_cut_short_by_the_far_end_is_no_picture(monkeypatch, sent, arrives):
    """A read returns what came when the far end hangs up early, and half a
    picture still starts like one: shown, or fingerprinted, it would read as
    the maker having changed it."""
    import ssl
    import threading

    server = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 88\r\n\r\n\x89PNG\r\n\x1a\n" + b"x" * sent)

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    monkeypatch.setattr(ssl, "create_default_context", _plain_context())
    monkeypatch.setattr(pts, "_public_address", lambda url: "127.0.0.1")
    try:
        assert (pts.fetch(f"https://localhost:{server.getsockname()[1]}/p.png") is not None) is arrives
    finally:
        server.close()
        thread.join(5)


def test_a_lookup_that_hangs_is_not_waited_for(monkeypatch):
    import threading
    import time

    release = threading.Event()
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: release.wait(20) and [])
    monkeypatch.setattr(pts, "LOOKUP_TIMEOUT_S", 0.2)
    began = time.monotonic()
    try:
        assert pts.fetch("https://maker.example/p.png") is None
        assert time.monotonic() - began < 5
    finally:
        release.set()


@pytest.fixture
def browsers_only(monkeypatch):
    """A stand-in site that refuses some requests: its address, and each request's (method, name)."""
    import ssl
    import threading

    server = socket.create_server(("127.0.0.1", 0))
    asked: list[tuple[str, str]] = []

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                head = conn.recv(4096).decode("latin-1")
                name = next((x.split(":", 1)[1].strip() for x in head.splitlines() if x.lower().startswith("user-agent:")), "")
                asked.append((head.split(" ", 1)[0], name))
                status = "200 OK" if "Mozilla" in name else "402 Payment Required"
                body = PNG if "Mozilla" in name and head.startswith("GET") else b""
                conn.sendall(f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    monkeypatch.setattr(ssl, "create_default_context", _plain_context())
    monkeypatch.setattr(pts, "_public_address", lambda url: "127.0.0.1")
    yield f"https://maker.example:{server.getsockname()[1]}/a.png", asked
    server.close()


KILNS_NAME = "kiln3d/"
PAGE = "https://maker.example/guide"


def test_a_step_whose_picture_the_site_refuses_carries_the_link_and_its_warning(browsers_only, monkeypatch):
    import kiln.server as srv
    from kiln import _pro_guide_bridge as bridge
    from kiln.plugins import repair_guide_tools as rg

    url, asked = browsers_only
    guide = {"vendor": "prusa", "source_url": PAGE, "power_off_warning": "Turn it off.",
             "steps": [{"n": 1, "title": "Lift", "do": "Lift it.", "warning": "Sharp edge.", "image_url": url, "image_alt": "the part"}]}
    monkeypatch.setattr(bridge, "find_guide", lambda *a, **k: {"slug": "made-up", "guide": guide, "start_at_step": 1})
    monkeypatch.setattr(srv, "_check_auth", lambda *a, **k: None)
    monkeypatch.delenv("KILN_REPAIR_GUIDE_PROBE", raising=False)
    rg._picture_status_cache.clear()
    out = rg.repair_guide("prusa_mk4", topic="nozzle", step=1, power_off_confirmed=True)
    assert out["kiln_note"] == f"Prusa Research's site did not let Kiln fetch this picture; open it on their page: {PAGE}"
    assert out["do"] == "Lift it." and out["warning"] == "Sharp edge."
    assert pts.PICTURES_KEY not in out and "image_url" not in out
    assert [method for method, _ in asked] == ["HEAD"] and asked[0][1].startswith(KILNS_NAME)


def test_a_picture_refused_as_the_answer_leaves_is_replaced_by_its_page(browsers_only):
    url, asked = browsers_only
    reply = {"success": True, "warning": "Sharp edge.",
             pts.PICTURES_KEY: [pts.picture(url, alt="the part", credit="Image: Maker", page_url=PAGE)]}
    result = _call(_server(reply))
    line = f"The maker's site did not let Kiln fetch this picture; open it on their page: {PAGE}"
    assert ("text", line) in _blocks(result) and "image" not in [k for k, _ in _blocks(result)]
    sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    assert sc["kiln_note"] == line and sc[pts.PICTURES_KEY] == [] and sc["warning"] == "Sharp edge."
    assert [method for method, _ in asked] == ["GET"] and asked[0][1].startswith(KILNS_NAME)


def test_the_guide_bridge_says_who_fetches_the_pictures():
    from kiln import _pro_guide_bridge as bridge

    said = " ".join((bridge.__doc__ or "").split())
    assert "never fetched here or anywhere in public Kiln" not in said
    assert "kiln.pictures_to_show" in said and "never kept" in said
