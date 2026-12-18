"""Tests for the pre-print impossibility gate (kiln.printers.print_gate).

These exercise the REAL bed_fit validators and each material's record (made
up here) so a regression in the deterministic block/soft-pass behavior is
caught.  Geometry is built with trimesh boxes — fast, no slicer/OpenSCAD.
"""
from __future__ import annotations

import pytest

from kiln.printers import print_gate as pg

# Import base FIRST (mirrors the working import order) then the gate.
from kiln.printers.base import PrinterAdapter, PrintResult
from kiln.printers.print_gate import evaluate_pre_print_gate as G

trimesh = pytest.importorskip("trimesh")


def _box(size_mm: float, path: str) -> str:
    """A cube of *size_mm*, sitting on the bed (origin at corner)."""
    m = trimesh.creation.box(extents=[size_mm, size_mm, size_mm])
    m.apply_translation([size_mm / 2, size_mm / 2, size_mm / 2])
    m.export(path)
    return path


@pytest.fixture
def big(tmp_path) -> str:
    return _box(400.0, str(tmp_path / "big.stl"))  # 400mm > the synthetic 220mm bed


@pytest.fixture
def small(tmp_path) -> str:
    return _box(100.0, str(tmp_path / "small.stl"))


@pytest.fixture(autouse=True)
def _clear_overrides():
    """Isolate the module-level override grants between tests."""
    pg._oversize_grants.clear()
    yield
    pg._oversize_grants.clear()


@pytest.fixture(autouse=True)
def _a_hot_material(material_records):
    """Polycarbonate's made-up range sits above every synthetic hotend here."""
    material_records("polycarbonate", print_temp_range_c=[333, 444])


class TestFitVerdict:
    def test_oversize_is_blocked(self, big):
        r = G(big, "kilntest_open")
        assert r["blocked"] is True
        assert r["code"] == "EXCEEDS_BED"
        assert r["suggestions"]

    def test_normal_passes(self, small):
        assert G(small, "kilntest_open")["blocked"] is False

    def test_override_converts_block_to_allowed(self, big):
        r = G(big, "kilntest_open", allow_oversize=True)
        assert r["blocked"] is False
        assert r.get("overridden") is True


    def test_the_gate_does_not_judge_whether_the_part_prints(self, tmp_path):
        """The print gate is fit and temperature only.  The printability
        verdict reaches the print door's reply through the pre-print check
        (gate_for_print's ``validation`` block), and a second reading at
        start would be a second place for the two to drift."""
        import numpy as np

        cone = trimesh.creation.cone(radius=10, height=20, sections=48)
        cone.apply_transform(trimesh.transformations.rotation_matrix(np.pi, [1, 0, 0]))
        cone.apply_translation((50, 50, 20))  # on the bed: the gate's fit is not the question
        path = str(tmp_path / "cone.stl")
        cone.export(path)
        r = G(path, "kilntest_open")
        assert r["blocked"] is False, r
        assert not [k for k in r if k.startswith("printability")], r


class TestNeverFalseBlocks:
    def test_unknown_printer_soft_passes(self, big):
        # build volume unknown -> we cannot prove impossibility -> allow
        assert G(big, "totally_unknown_printer_zzz")["blocked"] is False

    def test_missing_file_soft_passes(self):
        assert G("/no/such/file.stl", "kilntest_open")["blocked"] is False

    def test_no_printer_soft_passes(self, big):
        assert G(big, None)["blocked"] is False


class TestTempCeiling:
    def test_too_hot_material_blocked(self, small):
        # polycarbonate's made-up range starts above the synthetic lined row's hotend
        r = G(small, "kilntest_ptfe", material_id="polycarbonate")
        assert r["blocked"] is True
        assert r["code"] == "MATERIAL_EXCEEDS_HOTEND"

    @pytest.mark.parametrize("material", ["pla", "nylon"])
    def test_reachable_material_passes(self, small, material):
        assert G(small, "kilntest_ptfe", material_id=material)["blocked"] is False

    def test_unknown_material_soft_passes(self, small):
        assert G(small, "kilntest_ptfe", material_id="unobtanium_x")["blocked"] is False

    def test_temp_override(self, small):
        r = G(small, "kilntest_ptfe", material_id="polycarbonate", allow_oversize=True)
        assert r["blocked"] is False and r.get("overridden") is True


class TestOverrideGrant:
    def test_grant_is_per_printer_and_expiring(self):
        pg.grant_oversize_override("kilntest_open", ttl_seconds=300)
        assert pg._override_active("kilntest_open") is True
        assert pg._override_active("prusa_mk4") is False
        # case-insensitive key
        assert pg._override_active("KILNTEST_OPEN") is True

    def test_grant_expires(self):
        pg.grant_oversize_override("expiretest", ttl_seconds=-1)  # already expired
        assert pg._override_active("expiretest") is False


class _FakeAdapter(PrinterAdapter):
    """Minimal adapter to exercise the Template Method without hardware."""

    printer_id = "kilntest_open"

    def __init__(self) -> None:
        self.impl_calls: list[str] = []

    def _start_print_impl(self, file_name: str, **kwargs) -> PrintResult:
        self.impl_calls.append(file_name)
        return PrintResult(success=True, message="IMPL")


# allow instantiation without implementing every other abstractmethod
_FakeAdapter.__abstractmethods__ = frozenset()


class _EnderAdapter(_FakeAdapter):
    """Fake adapter reporting as the synthetic lined row (260C hotend ceiling) for temp tests."""

    printer_id = "kilntest_ptfe"


_EnderAdapter.__abstractmethods__ = frozenset()


class TestTemplateMethodBackstop:
    def test_block_does_not_call_impl(self, big):
        a = _FakeAdapter()
        r = a.start_print(big)
        assert r.success is False
        assert a.impl_calls == []  # gate fired before delegation

    def test_valid_delegates_to_impl(self, small):
        a = _FakeAdapter()
        r = a.start_print(small)
        assert r.success is True and r.message == "IMPL"
        assert a.impl_calls == [small]

    def test_override_lets_oversize_through(self, big):
        a = _FakeAdapter()
        pg.grant_oversize_override("kilntest_open", ttl_seconds=300)
        r = a.start_print(big)
        assert r.success is True and a.impl_calls == [big]

    def test_fails_open_if_gate_raises(self, small, monkeypatch):
        a = _FakeAdapter()

        def boom(*args, **kwargs):
            raise RuntimeError("gate exploded")

        monkeypatch.setattr(pg, "run_adapter_gate", boom)
        r = a.start_print(small)
        assert r.success is True and a.impl_calls == [small]  # never block on a gate bug


class TestSwarmFixes:
    """Regressions for the adversarial-verify findings."""

    def test_resume_mode_soft_passes_oversize(self, big):
        # A resume Kiln made for the job the printer reports paused
        # is committed + already validated -> never re-gated, even though
        # `big` is oversize. (false-block fix)
        from kiln.printers.base import PrinterState, PrinterStatus

        from tests._kiln_resume import made_by_kiln

        a = _FakeAdapter()
        a.get_state = lambda: PrinterState(state=PrinterStatus.PAUSED, connected=True)
        made_by_kiln(a, big)
        assert pg.run_adapter_gate(a, big, {"resume_from_paused": True}) is None
        # ...and a resume Kiln made, started by the name it was saved under
        made_by_kiln(a, "/tmp/foo_resume_plate.3mf")
        assert pg.run_adapter_gate(a, "/tmp/foo_resume_plate.3mf", {}) is None

    def test_a_resume_claim_on_an_idle_printer_is_gated_like_a_new_print(self, big):
        # This test used to assert the claim alone soft-passed.  The flag and
        # the name are whatever the caller chose, so on a printer with no
        # paused job the oversize file is judged and blocked like any other.
        from kiln.printers.base import PrinterState, PrinterStatus

        a = _FakeAdapter()
        a.get_state = lambda: PrinterState(state=PrinterStatus.IDLE, connected=True)
        assert pg.run_adapter_gate(a, big, {"resume_from_paused": True}) is not None

    def test_override_is_single_use(self, big):
        a = _FakeAdapter()
        pg.grant_oversize_override("kilntest_open", ttl_seconds=300)
        assert a.start_print(big).success is True   # 1st: override rescues, grant consumed
        assert a.start_print(big).success is False  # 2nd: grant gone -> blocked again

    def test_ams_material_string_is_normalized(self, small):
        # "POLYCARBONATE " (uppercase + trailing space) must still resolve and block
        a = _EnderAdapter()
        blocked = pg.run_adapter_gate(a, small, {"material": "POLYCARBONATE "})
        assert blocked is not None and blocked["code"] == "MATERIAL_EXCEEDS_HOTEND"

    def test_temp_verdict_handles_zero_and_equality(self, monkeypatch, material_records):
        # Two regressions in one: (a) a [0, X] range must NOT be dropped by a
        # falsy check, and (b) min == max must PASS (printer can just reach it),
        # never false-block.
        class _Mat:
            material_id = "x"
            thermal: dict = {}

        class _Printer:
            def __init__(self, mx):
                self.max_hotend_temp_c = mx

        import kiln.design_intelligence as di

        # min == max -> reachable -> NOT blocked (strict ">")
        monkeypatch.setattr(di, "get_printer_design_profile", lambda pid: _Printer(260))
        monkeypatch.setattr(di, "get_material_profile", lambda mid: _Mat())
        material_records("x", print_temp_range_c=[260, 310])
        assert pg._temp_verdict("kilntest_ptfe", "x")[0] is False  # 260 > 260 is False

        # strictly above -> blocked
        material_records("x", print_temp_range_c=[270, 310])
        assert pg._temp_verdict("kilntest_ptfe", "x")[0] is True

        # zero min survives extraction (and 0 < 260 -> not blocked)
        material_records("x", print_temp_range_c=[0, 300])
        assert pg._temp_verdict("kilntest_ptfe", "x")[0] is False


class TestSliceLayerTemp:
    """check_material_temp — the public slice-layer temperature gate."""

    def test_blocks_unreachable_material(self):
        v = pg.check_material_temp("kilntest_ptfe", "polycarbonate")
        assert v is not None and v["code"] == "MATERIAL_EXCEEDS_HOTEND"
        assert "force_print_oversize" in v["override_hint"]

    def test_allows_reachable_material(self):
        assert pg.check_material_temp("kilntest_ptfe", "pla") is None

    def test_normalizes_material_string(self):
        assert pg.check_material_temp("kilntest_ptfe", " POLYCARBONATE ") is not None

    def test_soft_passes_without_printer_or_material(self):
        assert pg.check_material_temp(None, "polycarbonate") is None
        assert pg.check_material_temp("kilntest_ptfe", None) is None


# ---------------------------------------------------------------------------
# A file that already lives on the printer is read back and inspected
# ---------------------------------------------------------------------------
#
# A .gcode.3mf already on the printer's SD card -- raw PrusaSlicer output
# wrapped without a start block -- can be started by name.  The upload door
# refuses that file class; a start-by-name door with nothing local to
# inspect that soft-passes lets the printer heat, never home, never purge,
# and roll the first extrusion into a log under the nozzle.  These pin the
# rule: when no local copy exists, the gate asks the adapter for the
# printer's copy and runs the same checks on it.

_NO_HOMING = (
    "; generated by PrusaSlicer 2.9.4\n"
    "M190 S65\nM104 S220\nM109 S220\nG21\nG90\nM83\nM107\n"
    ";LAYER_CHANGE\n;Z:0.2\n"
    "G1 Z.4 F24000\nG1 X114.658 Y114.939\nG1 Z.2\n"
    ";TYPE:Skirt/Brim\nG1 F3000\nG1 X116.4 Y113.37 E.06961\n"
)
_HOMED = ";===== machine: A1 =====\nG28\n" + _NO_HOMING


def _tile_slots() -> dict[str, bytes]:
    """The preview family a Bambu plate must carry (see bambu_3mf) — so
    these copies are judged on their G-code, which is what they test."""
    import io

    from PIL import Image

    from kiln.printers.bambu_3mf import _BAMBU_THUMBNAIL_SPECS, _REQUIRED_TILE_SLOTS

    out = {}
    for slot in _REQUIRED_TILE_SLOTS:
        b = io.BytesIO()
        Image.new("RGB", _BAMBU_THUMBNAIL_SPECS[slot], (90, 90, 90)).save(b, format="PNG")
        out[slot] = b.getvalue()
    b = io.BytesIO()
    Image.new("RGB", (512, 512), (90, 90, 90)).save(b, format="PNG")
    out["Metadata/plate_no_light_1.png"] = b.getvalue()  # the slicer's own witness
    return out


def _threemf_bytes(gcode: str) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode)
        for name, data in _tile_slots().items():
            zf.writestr(name, data)
    return buf.getvalue()


class _ReadsBackAdapter(_FakeAdapter):
    """A fake whose printer storage holds one file, served by read_print_file."""

    def __init__(self, data: bytes | None) -> None:
        super().__init__()
        self._data = data
        self.read_calls: list[str] = []

    def read_print_file(self, file_name: str) -> bytes | None:
        self.read_calls.append(file_name)
        return self._data


_ReadsBackAdapter.__abstractmethods__ = frozenset()


class TestFileOnPrinterIsRead:
    def test_no_homing_on_the_printer_copy_is_refused(self):
        a = _ReadsBackAdapter(_threemf_bytes(_NO_HOMING))
        r = a.start_print("kiln_part2_disc_25x5.gcode.3mf")
        assert r.success is False
        assert a.impl_calls == []
        assert a.read_calls == ["kiln_part2_disc_25x5.gcode.3mf"]
        assert "G28" in r.message and "kiln_part2_disc_25x5.gcode.3mf" in r.message
        assert "delete" in r.message.lower()

    def test_homed_printer_copy_is_allowed(self):
        a = _ReadsBackAdapter(_threemf_bytes(_HOMED))
        r = a.start_print("good.gcode.3mf")
        assert r.success is True and a.impl_calls == ["good.gcode.3mf"]

    def test_bare_gcode_on_the_printer_is_read_the_same_way(self):
        a = _ReadsBackAdapter(_NO_HOMING.encode())
        r = a.start_print("raw.gcode")
        assert r.success is False and a.impl_calls == []

    def test_backend_that_answers_none_for_this_file_soft_passes(self):
        a = _ReadsBackAdapter(None)
        r = a.start_print("unknown.gcode.3mf")
        assert r.success is True and a.impl_calls == ["unknown.gcode.3mf"]

    def test_default_adapter_has_no_reader_and_soft_passes(self):
        a = _FakeAdapter()
        assert a.read_print_file("x.gcode.3mf") is None
        assert a.start_print("x.gcode.3mf").success is True

    def test_a_reader_that_fails_refuses_and_names_the_cause(self):
        # A capable backend that cannot read the file back refuses.  A file
        # Kiln cannot look at is one it cannot vouch for.
        class _Broken(_ReadsBackAdapter):
            def read_print_file(self, file_name: str) -> bytes | None:
                self.read_calls.append(file_name)
                raise RuntimeError("ftp down")

        _Broken.__abstractmethods__ = frozenset()
        a = _Broken(None)
        r = a.start_print("x.gcode.3mf")
        assert r.success is False and a.impl_calls == []
        assert "ftp down" in r.message and "x.gcode.3mf" in r.message
        assert "printer's own screen" in r.message
        assert "force_print_oversize" in r.message
        assert a.read_calls == ["x.gcode.3mf", "x.gcode.3mf"]  # one retry, then refuse

    def test_a_reader_that_recovers_on_the_retry_is_judged_normally(self):
        class _Flaky(_ReadsBackAdapter):
            def read_print_file(self, file_name: str) -> bytes | None:
                self.read_calls.append(file_name)
                if len(self.read_calls) == 1:
                    raise RuntimeError("550 busy")
                return self._data

        _Flaky.__abstractmethods__ = frozenset()
        good = _Flaky(_threemf_bytes(_HOMED))
        assert good.start_print("ok.gcode.3mf").success is True
        bad = _Flaky(_threemf_bytes(_NO_HOMING))
        r = bad.start_print("bad.gcode.3mf")
        assert r.success is False and "G28" in r.message

    def test_an_empty_read_back_refuses(self):
        a = _ReadsBackAdapter(b"")
        r = a.start_print("empty.gcode.3mf")
        assert r.success is False and "empty" in r.message

    def test_read_back_failure_is_rescued_by_the_single_use_override(self):
        class _Broken(_ReadsBackAdapter):
            def read_print_file(self, file_name: str) -> bytes | None:
                raise RuntimeError("ftp down")

        _Broken.__abstractmethods__ = frozenset()
        a = _Broken(None)
        pg.grant_oversize_override("kilntest_open", ttl_seconds=300)
        assert a.start_print("x.gcode.3mf").success is True and a.impl_calls == ["x.gcode.3mf"]
        # consumed: the next start is refused again
        assert a.start_print("x.gcode.3mf").success is False

    def test_an_oversized_printer_copy_is_refused_through_the_same_path(self):
        class _TooBig(_ReadsBackAdapter):
            def read_print_file(self, file_name: str) -> bytes | None:
                from kiln.printers.base import PrinterError

                raise PrinterError(f"{file_name} is larger than the 256 MB read-back cap")

        _TooBig.__abstractmethods__ = frozenset()
        a = _TooBig(None)
        r = a.start_print("huge.gcode.3mf")
        assert r.success is False and a.impl_calls == []
        assert "read-back cap" in r.message and "force_print_oversize" in r.message

    def test_read_back_failure_verdict_shape(self):
        class _Broken(_ReadsBackAdapter):
            def read_print_file(self, file_name: str) -> bytes | None:
                raise RuntimeError("ftp down")

        _Broken.__abstractmethods__ = frozenset()
        blocked = pg.run_adapter_gate(_Broken(None), "x.gcode.3mf", {})
        assert blocked["code"] == "READ_BACK_FAILED" and blocked["inspected"] == "none"
        assert blocked["blocked"] is True and blocked["suggestions"]

    def test_local_copy_wins_over_the_printer_copy(self, tmp_path):
        local = tmp_path / "bad.gcode.3mf"
        local.write_bytes(_threemf_bytes(_NO_HOMING))
        a = _ReadsBackAdapter(_threemf_bytes(_HOMED))
        r = a.start_print("bad.gcode.3mf", local_file_path=str(local))
        assert r.success is False and a.read_calls == []

    def test_gate_reports_where_it_looked(self):
        a = _ReadsBackAdapter(_threemf_bytes(_NO_HOMING))
        blocked = pg.run_adapter_gate(a, "x.gcode.3mf", {})
        assert blocked and blocked["code"] == "NO_HOMING_SEQUENCE"
        assert blocked["inspected"] == "printer_copy"
