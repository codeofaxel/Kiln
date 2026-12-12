"""Kiln's notes on a slice that irons.

A slice whose file irons carries an ``ironing`` block: the surfaces ironed and
the sentences Kiln's servers send back for the file's own ironing passes.
These tests read the passes off G-code in each slicer's spelling, and pin the
courier: what it sends, what it relays, that a file with no ironing asks
nothing, and that a call with no notes leaves the slice alone and says why.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kiln import _pro_ironing_bridge as bridge
from kiln.ironing_passes import ironing_passes, ironing_type_of

_PRUSA = """;LAYER_CHANGE
;Z:0.2
;TYPE:Solid infill
G1 F6000
G1 X0 Y0 E1
G1 X100 Y0 E1
;LAYER_CHANGE
;Z:5
;TYPE:Top solid infill
G1 X0 Y0 E1
;TYPE:Ironing
G1 F900
G1 X60 Y0 E.01
G1 X60 Y0.1
G1 X0 Y0.1 E.01
;TYPE:Custom
G1 X200 Y200 F9000
; ironing = 1
; ironing_type = top
"""

_BAMBU = _PRUSA.replace(";Z:", "; Z_HEIGHT: ").replace(";LAYER_CHANGE", "; CHANGE_LAYER").replace(
    ";TYPE:", "; FEATURE: ",
).replace("; ironing = 1\n", "")


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(bridge, "_service_down_until", 0.0)


@pytest.mark.parametrize("text", [_PRUSA, _BAMBU], ids=["prusaslicer", "bambustudio"])
def test_the_passes_are_each_ironed_layers_height_seconds_and_path(text):
    """120 mm of ironing at 15 mm/s is 8 s; the 0.1 mm step between the two
    lines takes time and lays nothing."""
    ((height, seconds, path),) = ironing_passes(text)
    assert (height, path) == (5.0, 120.0)
    assert seconds == pytest.approx(120.1 / 15.0, abs=0.1)


def test_a_file_that_does_not_iron_has_no_passes_and_no_type():
    plain = _PRUSA.replace(";TYPE:Ironing", ";TYPE:Top solid infill").replace("; ironing = 1", "; ironing = 0")
    assert ironing_passes(plain) == []
    assert ironing_type_of({"ironing": "0", "ironing_type": "top"}) is None
    assert ironing_type_of({"ironing_type": "no ironing"}) is None
    assert ironing_type_of({"ironing": "1", "ironing_type": "topmost"}) == "topmost"
    assert ironing_type_of({"ironing_type": "top"}) == "top"


def _sliced(tmp_path, text=_PRUSA):
    path = tmp_path / "part.gcode"
    path.write_text(text)
    return SimpleNamespace(output_path=str(path), filament=SimpleNamespace(material="PETG"), ironing=None)


def test_a_slice_that_irons_carries_the_servers_sentences(tmp_path, monkeypatch):
    asked = {}

    def served(tool, **kwargs):
        asked.update(tool=tool, **kwargs)
        return {"success": True, "cautions": ["A caution."], "advice": ["Ironing adds about 1 min to this print."]}

    monkeypatch.setattr("kiln.server._pro_api_call", served)
    result = _sliced(tmp_path)
    bridge.note_ironing(result)
    assert result.ironing == {"surfaces": "top", "says": ["A caution.", "Ironing adds about 1 min to this print."]}
    assert asked["tool"] == "ironing_advice" and asked["_asked_by_user"] is False
    assert (asked["material"], asked["ironing_type"]) == ("PETG", "top")
    assert asked["passes"] == [[5.0, pytest.approx(8.0, abs=0.1), 120.0]]


def test_a_plan_the_servers_name_is_relayed_once(tmp_path, monkeypatch):
    monkeypatch.setattr("kiln.server._pro_api_call", lambda tool, **kw: {
        "success": True, "cautions": [], "advice_gated": {"says": "A plan says more.", "upgrade_url": "https://kiln3d.com/pricing"},
    })
    result = _sliced(tmp_path)
    bridge.note_ironing(result)
    assert result.ironing == {"surfaces": "top", "says": [], "upgrade_hint": "A plan says more. https://kiln3d.com/pricing"}


def test_a_slice_that_does_not_iron_asks_nothing(tmp_path, monkeypatch):
    def served(tool, **kwargs):
        raise AssertionError("a slice with no ironing asked the servers")

    monkeypatch.setattr("kiln.server._pro_api_call", served)
    result = _sliced(tmp_path, _PRUSA.replace(";TYPE:Ironing", ";TYPE:Top solid infill"))
    bridge.note_ironing(result)
    assert result.ironing is None


def _raise(exc):
    def served(tool, **kwargs):
        raise exc
    return served


@pytest.mark.parametrize("served, words", [
    (_raise(ConnectionError("no route")), ("left out",)),
    (lambda tool, **kw: {"success": False, "code": "ACCOUNT_REQUIRED", "error": "Sign in."}, ("free Kiln account",)),
    (lambda tool, **kw: {"success": False, "code": "INVALID_INPUT", "error": "Each ironing pass is three numbers."}, ("left out",)),
    (lambda tool, **kw: None, ("left out",)),
], ids=["no_answer", "signed_out", "refused", "empty"])
def test_a_call_with_no_notes_leaves_the_slice_alone_and_says_why(tmp_path, monkeypatch, served, words):
    monkeypatch.setattr("kiln.server._pro_api_call", served)
    result = _sliced(tmp_path)
    bridge.note_ironing(result)
    assert result.ironing["surfaces"] == "top" and result.ironing["says"] == []
    line = result.ironing["not_read"]
    assert all(word in line for word in words), line
    assert "fine" not in line.lower() and "\n" not in line


def test_the_block_rides_every_slice_reply(tmp_path):
    from kiln.slicer import SliceResult

    block = {"surfaces": "top", "says": ["A caution."]}
    assert SliceResult(success=True, ironing=block).to_dict()["ironing"] == block
    assert "ironing" not in SliceResult(success=True).to_dict()
