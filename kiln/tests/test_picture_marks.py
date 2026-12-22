"""Marks a picture carries are drawn on the picture this computer fetched.

What is pinned: a picture that comes with marks reaches the chat with a box
drawn where each mark says and a band of words under it; the marks are drawn
only on the exact picture they were placed on, and a picture that differs is
shown untouched and says so; marks that cannot be drawn never reach a reply;
the window's verb hands back the same marked picture; the repair guide passes
a step's marks through.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json

import pytest
from PIL import Image

from kiln import picture_marks
from kiln import pictures_to_show as pts
from kiln.mcp_compat import FastMCP

URL = "https://maker.example/step.png"
MARKS = [
    {"tag": "A", "box": [0.25, 0.25, 0.75, 0.75], "says": "The cover. Take out its two screws."},
    {"maker": "1", "says": "The latch the maker numbered 1.", "color": "green"},
]


def _photo(color=(40, 60, 80)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (400, 200), color).save(buffer, format="PNG")
    return buffer.getvalue()


PHOTO = _photo()
OTHER = _photo((41, 60, 80))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(pts.OPT_OUT_ENV, raising=False)
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    pts._reset_for_tests()
    yield
    pts._reset_for_tests()


def _entry(marks=MARKS, fingerprint=None) -> dict:
    return pts.picture(
        URL, alt="the cover", credit="Image: Maker, https://maker.example/guide",
        marks=marks, marks_fingerprint=fingerprint or picture_marks.fingerprint(PHOTO),
    )


def _server(reply: dict) -> FastMCP:
    mcp = FastMCP("marks-test")

    def repair_guide() -> dict:
        """Stand-in for a tool whose reply carries a marked picture."""
        return json.loads(json.dumps(reply))

    mcp.tool(name="repair_guide")(repair_guide)
    pts.install(mcp)
    return mcp


def _client(mcp):
    try:
        from mcp import Client
    except ImportError:
        from mcp.shared.memory import create_connected_server_and_client_session

        return create_connected_server_and_client_session(mcp)
    return Client(mcp)


def _call(mcp, name="repair_guide", args=None):
    async def _one():
        async with _client(mcp) as client:
            return await client.call_tool(name, args or {})

    return asyncio.run(_one())


def _image(result) -> Image.Image:
    block = next(b for b in result.content if getattr(b, "type", None) == "image")
    return Image.open(io.BytesIO(base64.b64decode(block.data)))


def _texts(result) -> str:
    return " ".join(b.text for b in result.content if getattr(b, "type", None) == "text")


def _structured(result) -> dict:
    return getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)


def _yellow(pixel) -> bool:
    r, g, b = pixel[:3]
    return r > 200 and g > 170 and b < 90


class TestDrawnOnThePictureTheyWerePlacedOn:
    def test_the_box_lands_where_the_mark_says_and_the_words_go_under(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: (PHOTO, "image/png"))
        result = _call(_server({"success": True, pts.PICTURES_KEY: [_entry()]}))
        shown = _image(result).convert("RGB")
        photo_h = round(200 * shown.width / 400)
        assert shown.width == picture_marks.WIDTH
        assert shown.height > photo_h, "no band of words under the picture"
        left, top = round(0.25 * shown.width), round(0.25 * photo_h)
        right, bottom = round(0.75 * shown.width), round(0.75 * photo_h)
        middle_y, middle_x = (top + bottom) // 2, (left + right) // 2
        assert _yellow(shown.getpixel((left + 3, middle_y)))
        assert _yellow(shown.getpixel((right - 3, middle_y)))
        assert _yellow(shown.getpixel((middle_x, top + 3)))
        assert _yellow(shown.getpixel((middle_x, bottom - 3)))
        # Nothing is drawn over the middle of the picture.
        assert not _yellow(shown.getpixel((middle_x, middle_y)))
        entry = _structured(result)[pts.PICTURES_KEY][0]
        assert entry["marks_drawn"] is True
        assert "Kiln's" in _texts(result)

    def test_a_picture_that_changed_is_shown_untouched_and_says_so(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: (OTHER, "image/png"))
        result = _call(_server({"success": True, pts.PICTURES_KEY: [_entry()]}))
        block = next(b for b in result.content if getattr(b, "type", None) == "image")
        assert base64.b64decode(block.data) == OTHER
        assert _structured(result)[pts.PICTURES_KEY][0]["marks_drawn"] is False
        assert "shown without them" in _texts(result)

    def test_a_picture_without_marks_is_untouched_and_says_nothing_of_marks(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: (PHOTO, "image/png"))
        plain = pts.picture(URL, alt="the cover", credit="Image: Maker")
        result = _call(_server({"success": True, pts.PICTURES_KEY: [plain]}))
        block = next(b for b in result.content if getattr(b, "type", None) == "image")
        assert base64.b64decode(block.data) == PHOTO
        assert "marks_drawn" not in _structured(result)[pts.PICTURES_KEY][0]

    def test_the_window_gets_the_same_marked_picture(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: (PHOTO, "image/png"))
        mcp = _server({"success": True, pts.PICTURES_KEY: [_entry()]})
        token = _structured(_call(mcp))[pts.PICTURES_KEY][0]["window_token"]
        got = _structured(_call(mcp, pts.PICTURE_VERB, {"window_token": token}))
        assert got["data_uri"].startswith("data:image/jpeg;base64,")
        shown = Image.open(io.BytesIO(base64.b64decode(got["data_uri"].split(",", 1)[1])))
        assert shown.height > round(200 * shown.width / 400)


class TestWhichPicturesRideTheAnswer:
    def test_a_marked_picture_past_the_fourth_still_rides_in_the_replys_order(self, monkeypatch):
        monkeypatch.setattr(pts, "fetch", lambda url: (PHOTO, "image/png"))
        plain = [pts.picture(f"https://maker.example/{n}.png", alt=f"plain {n}", credit="c") for n in range(5)]
        marked = _entry()
        result = _call(_server({"success": True, pts.PICTURES_KEY: plain + [marked]}))
        lines = [b.text for b in result.content if getattr(b, "type", None) == "text" and b.text.startswith("Picture")]
        assert len(lines) == pts.MAX_PICTURES_PER_ANSWER
        assert [line.split(": ", 1)[1].split(".")[0] for line in lines] == ["plain 0", "plain 1", "plain 2", "the cover"]
        assert _structured(result)[pts.PICTURES_KEY][5]["marks_drawn"] is True

    def test_a_number_the_maker_drew_in_yellow_gets_a_yellow_chip(self):
        marks = [{"maker": "3", "says": "The opening the maker numbered 3.", "color": "yellow"}]
        shown = Image.open(io.BytesIO(picture_marks.draw(PHOTO, marks))).convert("RGB")
        photo_h = round(200 * shown.width / 400)
        assert _yellow(shown.getpixel((26 + 6, photo_h + 26 + 24)))
        red = [{"maker": "3", "says": "The opening the maker numbered 3."}]
        plain = Image.open(io.BytesIO(picture_marks.draw(PHOTO, red))).convert("RGB")
        assert not _yellow(plain.getpixel((26 + 6, photo_h + 26 + 24)))


class TestMarksThatCannotBeDrawn:
    @pytest.mark.parametrize("bad", [
        [{"tag": "A", "box": [0.5, 0.2, 0.4, 0.8], "says": "backwards"}],
        [{"tag": "A", "box": [0.1, 0.2, 1.4, 0.8], "says": "off the picture"}],
        [{"tag": "A", "box": [0.1, 0.2, 0.4], "says": "three numbers"}],
        [{"tag": "A", "box": [0.1, 0.2, 0.4, 0.8], "says": ""}],
        [{"tag": "A", "box": [0.1, 0.2, 0.4, 0.8], "says": "x" * (picture_marks.MAX_WORDS + 1)}],
        [{"says": "neither a box nor a number"}],
        [{"tag": "A", "box": [0.1, 0.2, 0.4, 0.8], "says": "ok", "tag_at": "inside"}],
        [{"tag": "A", "box": [0.1, 0.2, 0.4, 0.8], "says": "ok"}] * (picture_marks.MAX_MARKS + 1),
        "A",
    ])
    def test_never_reach_a_reply(self, bad):
        entry = _entry(marks=bad)
        assert "marks" not in entry and "marks_fingerprint" not in entry
        assert picture_marks.draw(PHOTO, bad) is None

    def test_marks_without_a_fingerprint_are_left_out(self):
        entry = pts.picture(URL, alt="a", credit="c", marks=MARKS)
        assert "marks" not in entry

    def test_bytes_that_are_not_a_picture_come_back_as_they_were(self):
        junk = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        entry = _entry(fingerprint=picture_marks.fingerprint(junk))
        assert pts.as_shown(entry, junk, "image/png") == (junk, "image/png", False)


class TestTheRepairGuidePassesMarksThrough:
    def test_a_steps_marks_ride_its_picture(self, monkeypatch):
        from kiln.plugins import repair_guide_tools as rg

        monkeypatch.setattr(rg, "picture_status", lambda url: "live")
        guide = {"steps": [{
            "n": 1, "title": "Open the cover", "do": "Take out the two screws.",
            "images": [
                {"url": URL, "alt": "the cover", "marks": MARKS, "sha256": picture_marks.fingerprint(PHOTO)},
                {"url": "https://maker.example/plain.png", "alt": "the cover, off"},
            ],
        }]}
        block = rg._step_block(guide, 1, maker="Maker", source_url="https://maker.example/guide")
        first, second = block[pts.PICTURES_KEY]
        assert first["marks"] == MARKS
        assert first["marks_fingerprint"] == picture_marks.fingerprint(PHOTO)
        assert "marks" not in second


@pytest.mark.parametrize(("marks", "fingerprint"), [
    ([{**MARKS[0], "says": "x" * (picture_marks.MAX_WORDS + 1)}], "0" * 64),
    (MARKS, None),
])
def test_marks_that_cannot_be_used_are_said_to_be_missing(marks, fingerprint):
    entry = pts.picture(URL, alt="a", credit="c", note="A sibling model.", marks=marks, marks_fingerprint=fingerprint)
    assert "marks" not in entry
    assert entry["note"] == f"A sibling model. {pts.MARKS_LEFT_OUT}"
    assert "note" not in pts.picture(URL, alt="a", credit="c")
