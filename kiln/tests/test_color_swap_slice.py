"""A file of several filaments, sliced for a printer that holds one spool.

Wiring tests: Kiln's servers are faked at the bridge
(``kiln._pro_color_swap_bridge.plan_for``); nothing here reaches them.

- A slice that comes out in one filament for a printer read as holding one
  spool carries the plan's sentence and choices (``color_swaps``), asked
  once; no other slice asks.
- ``swap_spools=True`` slices the file in one filament with every stop the
  plan names written in at its height, leads the reply with them, and keeps
  them on the slice's record; a plan that cannot be had, says one spool
  cannot do it, or names a line Kiln does not write makes no file.
- Every slice door that hands the person's asks on carries the word.

The real-slice checks read what PrusaSlicer wrote and skip where it is not
installed.
"""

from __future__ import annotations

import ast
import os
import shutil
from pathlib import Path

import pytest

import kiln
from kiln import _pro_color_swap_bridge as bridge
from kiln import slicer as slicer_mod
from kiln.slicer import ColorSwapRefusal, SliceResult, owner_asks

RED, WHITE, BLUE = "#CC2222", "#EEEEEE", "#2244CC"


def _find(names: tuple[str, ...], mac: str) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


PRUSA = _find(("prusa-slicer", "PrusaSlicer", "prusaslicer"), "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer")
needs_prusa = pytest.mark.skipif(not PRUSA, reason="needs PrusaSlicer installed: this reads what it wrote")


def _plan(changes: list[dict] | None = None, *, ok: bool = True, why_not: str | None = None) -> dict:
    changes = changes if changes is not None else [
        {"after_mm": 4.0, "slot": 2, "color": WHITE, "color_words": "white", "lines": ["M600"]},
        {"after_mm": 8.0, "slot": 3, "color": BLUE, "color_words": "blue", "lines": ["M600"]},
    ]
    return {
        "schema": "color_swap_plan/1", "success": True, "kind": "by_height",
        "swap": {"ok": ok, "count": len(changes) if ok else 0,
                 "first": {"slot": 1, "color": RED, "color_words": "red"},
                 "changes": changes if ok else [], "why_not": why_not},
        "say": "One spool can print this in three colors if you swap it twice.",
        "choices": [{"id": "swap", "say": "Swap the spool twice."}, {"id": "one_color", "say": "Print it all in red."}],
        "stay_with_printer": True, "hides": None,
    }


def _serving(monkeypatch, answer: dict) -> list[dict]:
    asked: list[dict] = []

    def fake(request, *, asked_by_person=False):
        asked.append({"request": request, "asked_by_person": asked_by_person})
        return answer

    monkeypatch.setattr(bridge, "plan_for", fake)
    return asked


def _stacked(tmp_path: Path) -> Path:
    pytest.importorskip("trimesh")
    import trimesh

    from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

    band = tmp_path / "band.stl"
    trimesh.creation.box(extents=(20, 20, 4)).export(band)
    parts = [
        ColorPart(stl_path=str(band), extruder=1, name="bottom", color=RED, x=125, y=105, z=0),
        ColorPart(stl_path=str(band), extruder=2, name="middle", color=WHITE, x=125, y=105, z=4),
        ColorPart(stl_path=str(band), extruder=3, name="top", color=BLUE, x=125, y=105, z=8),
    ]
    out = tmp_path / "stacked.3mf"
    assert compose_multicolor_3mf(parts, str(out), printer_id="bambu_a1").get("success")
    return out


def _slice(tmp_path: Path, **kwargs) -> SliceResult:
    from kiln.slicer_profiles import resolve_slicer_profile

    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    return slicer_mod.slice_file(
        str(_stacked(tmp_path)), output_dir=str(out), profile=resolve_slicer_profile("prusa_mk4"),
        slicer_path=PRUSA, **kwargs,
    )


def _stops(text: str) -> list[tuple[float, float]]:
    """Each written stop as (Z of the layer it opens, Z of the layer before)."""
    lines = text.split("\n")
    seen: list[float] = []
    stops = []
    for line in lines:
        if line.startswith(";Z:"):
            seen.append(float(line[3:]))
        elif line.startswith("; kiln filament change:"):
            stops.append((seen[-1], seen[-2]))
    return stops


# ---------------------------------------------------------------------------
# The plan offered with a slice
# ---------------------------------------------------------------------------


@needs_prusa
def test_a_one_spool_printer_is_told_its_spool_not_to_install_a_slicer(tmp_path, monkeypatch) -> None:
    """The one-color line once sent a one-spool printer's owner to install
    a slicer that would not have helped; the swap plan is what does."""
    _serving(monkeypatch, _plan())
    result = _slice(tmp_path, one_feed=True)
    assert "This printer holds one spool, so Kiln sliced it for one filament." in result.message
    assert "OrcaSlicer" not in result.message and "Bambu Studio" not in result.message
    assert "One spool can print this in three colors" in result.message


@needs_prusa
def test_a_one_color_slice_for_a_one_spool_printer_carries_the_plans_question(tmp_path, monkeypatch) -> None:
    asked = _serving(monkeypatch, _plan())
    result = _slice(tmp_path, one_feed=True)
    assert result.success and result.multicolor_flattened is not None
    assert len(asked) == 1 and asked[0]["asked_by_person"] is False
    request = asked[0]["request"]
    assert request["printer"]["one_feed"] is True and request["printer"]["model"]
    assert [f["color"] for f in request["file"]["filaments"]] == [RED, WHITE, BLUE]
    swaps = result.color_swaps
    assert swaps["offered"] is True and swaps["say"] == _plan()["say"]
    assert [c["id"] for c in swaps["choices"]] == ["swap", "one_color"]
    assert "swap_spools" in swaps["how_to_swap"]
    assert _plan()["say"] in result.message
    assert result.to_dict()["color_swaps"] == swaps
    from kiln import print_lineage

    kept = print_lineage.resolve(result.output_path, local_paths=[result.output_path], keep_foreign=False)
    assert kept["color_swaps"] == {"offered": True, "swappable": True}
    # The start hold for the file sliced in one color names the swap choice.
    from kiln.printers import print_gate

    held = print_gate._colors_flattened_verdict(result.output_path, "stacked.gcode", None)
    assert held is not None and held["code"] == print_gate.COLORS_FLATTENED_CODE
    assert "`swap_spools` set to true" in held["reason"] and "stay at the printer" in held["reason"]


def test_the_start_hold_names_no_swap_choice_nobody_offered(tmp_path) -> None:
    from kiln.printers import print_gate
    from kiln.slicer import COLORS_FLATTENED_LINE

    path = tmp_path / "flat.gcode"
    path.write_text(COLORS_FLATTENED_LINE + '{"v":1,"in_file":3,"printed":1}\nG28\n', encoding="utf-8")
    held = print_gate._colors_flattened_verdict(str(path), "flat.gcode", None)
    assert held is not None and "swap_spools" not in held["reason"]


def _stub_slice(monkeypatch, tmp_path: Path, *, flattened: bool) -> Path:
    out = tmp_path / "stub.gcode"
    out.write_text(";LAYER_CHANGE\n;Z:0.2\nG1 Z0.2\n", encoding="utf-8")

    def fake(_input, **_kwargs):
        result = SliceResult(success=True, output_path=str(out), slicer="stub", message="Sliced.")
        if flattened:
            result.multicolor_flattened = {"colors_in_file": 3, "distinct_tools": 1, "said": "Sliced in ONE color."}
        return result

    monkeypatch.setattr(slicer_mod, "_slice_file", fake)
    return out


@pytest.mark.parametrize("one_feed, flattened", [(None, True), (False, True), (True, False)])
def test_no_other_slice_asks(tmp_path, monkeypatch, one_feed, flattened) -> None:
    asked = _serving(monkeypatch, _plan())
    _stub_slice(monkeypatch, tmp_path, flattened=flattened)
    # The file's facts would read: only the printer and the slice decide.
    monkeypatch.setattr(slicer_mod, "_swap_request", lambda *_a, **_k: {"schema": "color_swap_request/1"})
    result = slicer_mod.slice_file(str(tmp_path / "in.3mf"), one_feed=one_feed)
    assert asked == [] and result.color_swaps is None


def test_a_plan_that_did_not_come_is_said_and_offers_nothing(tmp_path, monkeypatch) -> None:
    miss = {"success": False, "planned": False, "error": "Kiln can't get that plan right now because this "
            "computer is offline, so it won't add any stops to this file.", "code": bridge.UNAVAILABLE_CODE,
            "why": "offline", "why_code": "SERVER_UNREACHABLE"}
    _serving(monkeypatch, miss)
    _stub_slice(monkeypatch, tmp_path, flattened=True)
    monkeypatch.setattr(slicer_mod, "_swap_request", lambda *_a, **_k: {"schema": "color_swap_request/1"})
    result = slicer_mod.slice_file(str(tmp_path / "in.3mf"), one_feed=True)
    assert result.color_swaps == {"offered": False, "said": miss["error"], "why": "offline",
                                  "why_code": "SERVER_UNREACHABLE"}
    assert miss["error"] in result.message


# ---------------------------------------------------------------------------
# The person's word: swap_spools
# ---------------------------------------------------------------------------


@needs_prusa
def test_swap_spools_slices_one_filament_with_each_stop_at_its_height(tmp_path, monkeypatch) -> None:
    from tests import _stated_files as files

    asked = _serving(monkeypatch, _plan())
    result = _slice(tmp_path, swap_spools=True, one_feed=None)
    assert result.success and asked[0]["asked_by_person"] is True
    text = Path(result.output_path).read_text(encoding="utf-8", errors="replace")
    assert files.gcode_tools_that_print(text) <= {0}, "one filament: the person swaps it"
    stops = _stops(text)
    assert len(stops) == 2 and text.count("\nM600\n") == 2
    for (z, below), after in zip(stops, (4.0, 8.0), strict=True):
        # The first layer above the band's top, and nothing printed above it
        # in the color before.
        assert below <= after + 1e-3 < z
        assert z - after <= 0.31
    swaps = result.color_swaps
    assert swaps["asked"] is True and [s["color_words"] for s in swaps["stops"]] == ["white", "blue"]
    assert [s["z_mm"] for s in swaps["stops"]] == [pytest.approx(z) for z, _below in stops]
    assert result.message.startswith("Load red to start. The print stops 2 times for spool swaps: before layer ")
    assert "put in white" in result.message and "put in blue" in result.message
    assert result.multicolor_flattened is None and "ONE color" not in result.message
    assert "kiln_colors_flattened" not in text, "its colors are swapped in, not lost: no start hold for that"
    from kiln import print_lineage

    kept = print_lineage.resolve(result.output_path, local_paths=[result.output_path], keep_foreign=False)
    assert kept["color_swaps"]["asked"] is True
    assert [s["z_mm"] for s in kept["color_swaps"]["stops"]] == [s["z_mm"] for s in swaps["stops"]]
    assert kept["color_swaps"]["first"]["color_words"] == "red"


@pytest.mark.parametrize("answer, said", [
    (_plan(ok=False, why_not="The blue band prints beside the red one, so no height splits them."),
     "no height splits them"),
    ({"success": False, "planned": False, "error": "Kiln can't get that plan right now because Kiln is signed out.",
      "code": bridge.UNAVAILABLE_CODE, "why": "signed_out"}, "Kiln is signed out"),
    (_plan([{"after_mm": 4.0, "lines": ["M600", "M104 S0"], "color": WHITE, "color_words": "white"}]),
     "names a stop Kiln does not write"),
    (_plan([{"after_mm": 8.0, "lines": ["M600"]}, {"after_mm": 4.0, "lines": ["M600"]}]),
     "names a stop Kiln does not write"),
])
def test_a_refused_plan_makes_no_file(tmp_path, monkeypatch, answer, said) -> None:
    _serving(monkeypatch, answer)
    monkeypatch.setattr(slicer_mod, "_swap_request", lambda *_a, **_k: {"schema": "color_swap_request/1"})
    sliced: list[str] = []
    monkeypatch.setattr(slicer_mod, "_slice_file", lambda path, **_k: sliced.append(path))
    with pytest.raises(ColorSwapRefusal) as refused:
        slicer_mod.slice_file(str(tmp_path / "in.3mf"), swap_spools=True)
    assert said in str(refused.value) and "no file" in str(refused.value)
    assert sliced == [], "nothing is sliced on a refused plan"


def test_stops_that_cannot_be_written_take_the_file_away(tmp_path, monkeypatch) -> None:
    _serving(monkeypatch, _plan([{"after_mm": 40.0, "lines": ["M600"], "color": WHITE, "color_words": "white"}]))
    monkeypatch.setattr(slicer_mod, "_swap_request", lambda *_a, **_k: {"schema": "color_swap_request/1"})
    out = _stub_slice(monkeypatch, tmp_path, flattened=True)
    with pytest.raises(ColorSwapRefusal) as refused:
        slicer_mod.slice_file(str(tmp_path / "in.3mf"), swap_spools=True)
    assert "kept no file" in str(refused.value)
    assert not out.exists()


def test_a_binary_slice_takes_no_stops_and_keeps_no_file(tmp_path, monkeypatch) -> None:
    from kiln.binary_gcode import _MAGIC

    _serving(monkeypatch, _plan([{"after_mm": 0.1, "lines": ["M600"]}]))
    monkeypatch.setattr(slicer_mod, "_swap_request", lambda *_a, **_k: {"schema": "color_swap_request/1"})
    out = _stub_slice(monkeypatch, tmp_path, flattened=True)
    out.write_bytes(_MAGIC + b"\x00" * 32 + b";LAYER_CHANGE\n;Z:0.2\n")
    with pytest.raises(ColorSwapRefusal) as refused:
        slicer_mod.slice_file(str(tmp_path / "in.3mf"), swap_spools=True)
    assert "binary G-code" in str(refused.value)
    assert not out.exists()


def test_the_persons_word_is_handed_on_only_when_given() -> None:
    assert owner_asks(swap_spools=True) == {"swap_spools": True}
    assert owner_asks() == {} and owner_asks(swap_spools="yes") == {}


# ---------------------------------------------------------------------------
# Every door
# ---------------------------------------------------------------------------

#: Doors that hand the person's asks on without the swap word, and why.
WITHOUT_SWAPS = {
    ("server.py", "design_to_gcode_pipeline"): "makes its own part in one filament",
    ("server.py", "run_benchmark"): "prints Kiln's own test pieces",
    ("server.py", "multi_copy_print"): "copies of one part; a stop would stop every copy",
    ("pipelines.py", "benchmark"): "prints Kiln's own test pieces",
    ("scheduler.py", "_run_fill_job"): "fills a plate with copies of one part, nobody asked in the moment",
    ("bridge_client.py", "owner_words"): "relays the words the person's own door already gave",
    ("estimate_tools.py", "slice_and_estimate"): "an estimate: no file is printed",
    ("estimate_tools.py", "estimate_print_time"): "an estimate: no file is printed",
    ("recovery_tools.py", "plan_multi_copy_split"): "copies of one part across printers",
    ("generation_ai_tools.py", "generate_and_print"): "a generated part in one filament",
    ("smart_print_tools.py", "retry_print_with_fix"): "reprints a finished print with one fix",
    ("design_rebuild_tools.py", "rebuild_design"): "rebuilds Kiln's own part in one filament",
    ("main.py", "generate_and_print_cmd"): "a generated part in one filament",
}
#: Single calls inside a door that does carry the word, by their own text.
CALLS_WITHOUT_SWAPS = {
    ("main.py", "owner_asks(soft_nozzle_confirmed)"): "copies in colors on a filament changer, which "
    "`--swap-spools` does not combine with",
}


def _owner_asks_calls() -> list[tuple[str, list[str], ast.Call, list[ast.AST]]]:
    calls = []
    for path in Path(kiln.__file__).parent.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "owner_asks" not in text:
            continue
        tree = ast.parse(text)
        funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) in (
                "owner_asks", "_owner_asks",
            ):
                around = sorted((f for f in funcs if f.lineno <= node.lineno <= f.end_lineno), key=lambda f: f.lineno)
                calls.append((path.name, [f.name for f in around], node, around))
    return calls


def test_every_slice_door_carries_the_persons_word() -> None:
    calls = _owner_asks_calls()
    assert len(calls) >= 20, "the doors were not found"
    dropped = []
    for file_name, names, call, around in calls:
        if names and names[-1] == "_owner_asks" and file_name == "pipelines.py":
            continue  # the pipelines' own import of the shared helper
        if any((file_name, name) in WITHOUT_SWAPS for name in names):
            continue
        if (file_name, ast.unparse(call)) in CALLS_WITHOUT_SWAPS:
            continue
        passed = {kw.arg for kw in call.keywords}
        params = {a.arg for f in around for a in (*f.args.args, *f.args.kwonlyargs)}
        if "swap_spools" not in passed or "swap_spools" not in params:
            dropped.append(f"{file_name}:{call.lineno} ({'.'.join(names)})")
    assert not dropped, f"slice doors that drop `swap_spools`: {dropped}"


def test_every_decided_door_still_exists() -> None:
    seen = {(file_name, name) for file_name, names, _call, _around in _owner_asks_calls() for name in names}
    assert set(WITHOUT_SWAPS) <= seen, sorted(set(WITHOUT_SWAPS) - seen)


def test_the_command_line_takes_the_word() -> None:
    from click.testing import CliRunner

    from kiln.cli.main import cli

    out = CliRunner().invoke(cli, ["slice", "--help"]).output
    assert "--swap-spools" in out
