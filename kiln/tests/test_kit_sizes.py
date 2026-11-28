"""A printer built in one of several sizes is never given a size nobody stated.

The Voron 2.4 and Trident are built in 250, 300 or 350 mm, and RatRig's
V-Core 3 in 200 to 500 mm.  Each printer keeps its own size, read off its own
configuration or chosen by its owner from the maker's list; until then every
door holds it to the smallest size and says so, with the one question.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml

from kiln import safety_profiles as sp
from kiln.printers import bed_fit, kit_bed

VORON_SIZES = {250: (250.0, 250.0, 210.0), 300: (300.0, 300.0, 260.0), 350: (350.0, 350.0, 310.0)}


@pytest.fixture(autouse=True)
def _own_stores(monkeypatch, tmp_path):
    """This machine's printer overrides, in a folder of the test's own."""
    store = tmp_path / "kiln_home"
    store.mkdir()
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setattr(sp, "_LOCAL_OVERRIDE_FILE", store / "local_printer_overrides.json")
    monkeypatch.setattr(sp, "_LEGACY_OVERRIDE_FILE", store / "community_profiles.json")
    monkeypatch.setattr(sp, "_LOCK_FILE", store / "locked_profiles.json")
    monkeypatch.setattr(sp, "_LOCAL_DIR", store)
    sp._local_overrides_loaded = False
    sp._local_override_cache.clear()
    yield store
    sp._local_overrides_loaded = False
    sp._local_override_cache.clear()


@pytest.fixture
def config(tmp_path, monkeypatch) -> Path:
    """Two saved Vorons on one computer, no size recorded for either."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "active_printer": "shed",
        "printers": {
            "shed": {"type": "moonraker", "host": "http://shed.local", "printer_model": "voron_2"},
            "loft": {"type": "moonraker", "host": "http://loft.local", "printer_model": "voron_2"},
        },
    }), encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: path)
    monkeypatch.setattr("kiln.printer_model_resolver._CONFIG_PATH", path)
    monkeypatch.setattr("kiln.printer_model_resolver._cache", (0.0, None))
    return path


def _saved(config: Path) -> dict[str, Any]:
    return yaml.safe_load(config.read_text(encoding="utf-8"))["printers"]


def _klipper_config(x: float, y: float, z: float) -> dict[str, Any]:
    """The stepper sections of a Klipper config, as Moonraker serves them."""
    return {
        "stepper_x": {"position_min": "0", "position_max": f"{x:g}"},
        "stepper_y": {"position_min": "0", "position_max": f"{y:g}"},
        "stepper_z": {"position_min": "-5", "position_max": f"{z:g}"},
    }


class TestUntilItSaysWhichSize:
    @pytest.mark.parametrize(("name", "smallest"), [
        ("voron_2", VORON_SIZES[250]),
        ("Voron 2.4", VORON_SIZES[250]),
        ("voron_trident", (250.0, 250.0, 250.0)),
        ("ratrig_vcore3", (200.0, 200.0, 200.0)),
    ])
    def test_a_kit_is_held_to_its_smallest_size_and_says_so(self, config, name, smallest):
        assert bed_fit.get_build_volume(name) == smallest
        bed = bed_fit.printer_bed(name)
        assert bed.volume == smallest and bed.source == bed_fit.BED_FROM_KIT_SMALLEST
        said = bed.to_dict()
        assert "smallest size" in said["said"] and "Never pick a size" in said["question"]

    def test_the_question_lists_every_size_and_how_to_record_one(self):
        asked = bed_fit.kit_size_question("voron_2", printer_name="shed")
        for x, bed in VORON_SIZES.items():
            assert f"{x} mm ([{bed[0]:g}, {bed[1]:g}, {bed[2]:g}])" in asked
        assert 'set_printer_model(printer_name="shed", printer_model="voron_2"' in asked

    @pytest.mark.parametrize(("name", "bed"), [
        ("voron_2_4_250", VORON_SIZES[250]),
        ("voron_2_4_350", VORON_SIZES[350]),
        ("Voron 2.4 300mm", VORON_SIZES[300]),
        ("voron_trident_350", (350.0, 350.0, 250.0)),
        ("ratrig_vcore3_500", (500.0, 500.0, 500.0)),
    ])
    def test_a_size_in_the_name_is_that_sizes_bed(self, name, bed):
        assert bed_fit.get_build_volume(name) == bed
        assert bed_fit.printer_bed(name).source == bed_fit.BED_FROM_CATALOGUE

    @pytest.mark.parametrize("name", ["voron_350", "voron_2_4_320", "ratrig_vcore3_350"])
    def test_a_size_that_names_no_one_size_is_no_bed(self, name):
        assert bed_fit.get_build_volume(name) is None

    def test_a_one_size_printer_is_untouched(self):
        assert bed_fit.get_build_volume("voron_0") == (120.0, 120.0, 120.0)
        assert bed_fit.kit_beds("voron_0") == ()


class TestEachPrinterKeepsItsOwnSize:
    def test_two_vorons_of_two_sizes_on_one_computer(self, config):
        kit_bed.remember("shed", VORON_SIZES[350], kind=sp.BED_FROM_PRINTER, where="printer.cfg")
        kit_bed.remember("loft", VORON_SIZES[250], kind=sp.BED_FROM_OWNER)
        assert bed_fit.printer_bed("shed").volume == VORON_SIZES[350]
        assert bed_fit.printer_bed("loft").volume == VORON_SIZES[250]
        # Asked by the model alone, the two disagree: the smallest stands in.
        assert bed_fit.printer_bed("voron_2").source == bed_fit.BED_FROM_KIT_SMALLEST
        assert sp.list_local_printer_overrides() == [], "the size is kept apart from the printer's limits"

    def test_a_model_every_printer_agrees_on_is_that_size(self, config):
        kit_bed.remember("shed", VORON_SIZES[300], kind=sp.BED_FROM_OWNER)
        kit_bed.remember("loft", VORON_SIZES[300], kind=sp.BED_FROM_OWNER)
        assert bed_fit.get_build_volume("voron_2") == VORON_SIZES[300]

    def test_a_new_model_takes_the_old_size_away(self, config):
        from kiln.cli.config import set_printer_model

        kit_bed.remember("shed", VORON_SIZES[350], kind=sp.BED_FROM_OWNER)
        set_printer_model("shed", "voron_trident")
        assert "kit_bed_mm" not in _saved(config)["shed"]


class TestThePrinterSaysWhichSize:
    @staticmethod
    def _voron(monkeypatch, klipper: dict[str, Any] | None, gcode: bytes) -> Any:
        import kiln.server as server
        from tests.test_moonraker_hands_its_file_back import _printer

        adapter, fake = _printer()
        adapter.set_safety_profile("voron_2")
        fake.hold("jobs/part.gcode", gcode)
        if klipper is None:
            def _unreadable() -> Any:
                raise OSError("no config")
            adapter.get_printer_config = _unreadable
        else:
            adapter.get_printer_config = lambda: klipper
        monkeypatch.setattr(server, "_get_registry", lambda: mock.Mock(list_all=lambda: {"shed": adapter}))
        return adapter, fake

    @staticmethod
    def _start(adapter: Any) -> Any:
        with mock.patch("kiln.heater_check_readings.note_print_started"), \
                mock.patch("kiln.print_evidence.note_start_firmware"):
            return adapter.start_print("jobs/part.gcode")

    @staticmethod
    def _wide() -> bytes:
        from tests.test_moonraker_hands_its_file_back import _sliced

        return _sliced("G28\nM190 S60\nM109 S215\nG21\nG90\nM83\n;LAYER_CHANGE\n;Z:0.2\nG1 Z.2 F3000\n"
                       "G1 X10 Y100\nG1 X280 Y100 E9\n")

    def test_its_own_configuration_states_the_size_at_the_first_start(self, config, monkeypatch):
        adapter, fake = self._voron(monkeypatch, _klipper_config(350, 350, 310), self._wide())
        assert self._start(adapter).success is True and fake.started == ["jobs/part.gcode"]
        shed = _saved(config)["shed"]
        assert shed["kit_bed_mm"] == list(VORON_SIZES[350]) and shed["kit_bed_source"] == sp.BED_FROM_PRINTER
        assert "kit_bed_mm" not in _saved(config)["loft"], "only the printer that said it"
        assert bed_fit.printer_bed("shed").said == "the bed this printer's own configuration states"

    def test_a_part_wider_than_a_250_voron_is_refused_on_one(self, config, monkeypatch):
        """The 300 mm bed was everyone's before: this part fit it and was
        started on a 250 mm Voron.  Its own configuration says 250."""
        adapter, fake = self._voron(monkeypatch, _klipper_config(250, 250, 210), self._wide())
        assert self._start(adapter).success is False and fake.started == []
        assert _saved(config)["shed"]["kit_bed_mm"] == list(VORON_SIZES[250])

    def test_unread_it_is_judged_against_the_smallest(self, config, monkeypatch):
        from tests.test_moonraker_hands_its_file_back import HOMED

        adapter, fake = self._voron(monkeypatch, None, HOMED)
        assert self._start(adapter).success is True, "a part every size holds still starts"
        adapter, fake = self._voron(monkeypatch, None, self._wide())
        assert self._start(adapter).success is False and fake.started == []
        assert "kit_bed_mm" not in _saved(config)["shed"]


class TestTheOwnerSaysWhichSize:
    def _set(self, config: Path, bed: list[float], model: str = "Voron 2.4", printer: str = "shed") -> dict[str, Any]:
        from kiln.printer_setup import set_printer_model

        return set_printer_model(model, printer_name=printer, bed_mm=bed, bed_source="the size its owner built",
                                 bed_confirmed=True, config_path=config)

    def test_one_of_the_makers_sizes_is_kept_on_that_printer(self, config):
        out = self._set(config, [300, 300, 260])
        assert out["success"], out
        assert _saved(config)["shed"]["kit_bed_mm"] == list(VORON_SIZES[300])
        assert bed_fit.printer_bed("shed").volume == VORON_SIZES[300]
        assert sp.list_local_printer_overrides() == [], "its limits stay its own"

    @pytest.mark.parametrize("bed", [[320, 320, 300], [300, 300, 300], [350, 350, 350]])
    def test_a_size_the_maker_does_not_build_is_refused(self, config, bed):
        out = self._set(config, bed)
        assert out["code"] == "NOT_ONE_OF_ITS_SIZES" and "kit_bed_mm" not in _saved(config)["shed"]

    def test_a_one_size_printers_bed_is_still_the_catalogues(self, config):
        assert self._set(config, [130, 130, 130], model="Voron 0")["code"] == "BED_IS_THE_CATALOGUES"


class TestKilnsServers:
    def test_the_install_sends_each_printers_size(self, config):
        from kiln.served_steps import _kit_size_fact

        kit_bed.remember("shed", VORON_SIZES[350], kind=sp.BED_FROM_PRINTER, where="printer.cfg [stepper_x]")
        fact: dict[str, Any] = {}
        _kit_size_fact(_saved(config)["shed"], fact)
        assert fact == {"kit_bed_mm": list(VORON_SIZES[350]), "kit_bed_source": sp.BED_FROM_PRINTER}

    def test_a_call_from_that_install_is_judged_by_its_printers_size(self, config, monkeypatch):
        from kiln import callers_printers

        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        facts = {"printers": [
            {"name": "shed", "model": "voron_2", "kit_bed_mm": list(VORON_SIZES[350]), "kit_bed_source": "printer"},
            {"name": "loft", "model": "voron_2", "kit_bed_mm": list(VORON_SIZES[250]), "kit_bed_source": "owner"},
        ]}
        with callers_printers.serving(facts):
            assert bed_fit.printer_bed("shed").volume == VORON_SIZES[350]
            assert bed_fit.printer_bed("loft").volume == VORON_SIZES[250]
            assert bed_fit.printer_bed("voron_2").source == bed_fit.BED_FROM_KIT_SMALLEST

    def test_the_servers_own_saved_printers_are_never_read(self, config, monkeypatch):
        kit_bed.remember("shed", VORON_SIZES[350], kind=sp.BED_FROM_OWNER)
        kit_bed.remember("loft", VORON_SIZES[350], kind=sp.BED_FROM_OWNER)
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        assert bed_fit.get_build_volume("voron_2") == VORON_SIZES[250]


class TestTheGcodeBounds:
    def test_an_unknown_size_is_warned_only_past_every_size(self, config):
        from kiln.gcode import _bed_for_bounds

        assert _bed_for_bounds(sp.get_profile("voron_2"), "voron_2") == VORON_SIZES[350]

    def test_a_known_size_is_the_bounds(self, config):
        from kiln.gcode import _bed_for_bounds, validate_gcode_for_printer

        kit_bed.remember("shed", VORON_SIZES[250], kind=sp.BED_FROM_PRINTER)
        kit_bed.remember("loft", VORON_SIZES[250], kind=sp.BED_FROM_PRINTER)
        assert _bed_for_bounds(sp.get_profile("voron_2"), "voron_2") == VORON_SIZES[250]
        said = " ".join(validate_gcode_for_printer(["G1 X280 Y10 F3000"], "voron_2").warnings)
        assert "X280" in said and "250" in said


class TestTheAccountCarriesIt:
    def test_each_printers_size_goes_up_with_its_announcement(self, config):
        from kiln.machine_repair_courier import _kit_size_of

        kit_bed.remember("shed", VORON_SIZES[350], kind=sp.BED_FROM_PRINTER, where="printer.cfg")
        assert _kit_size_of("shed") == {"kit_bed_mm": list(VORON_SIZES[350]), "kit_bed_source": sp.BED_FROM_PRINTER}
        assert _kit_size_of("loft") == {}

    def test_an_answer_given_on_the_web_comes_down_to_that_printer(self, config):
        from kiln.machine_repair_courier import _take_kit_sizes

        code = "id:" + "a" * 24
        taken = _take_kit_sizes({code: {"kit_bed": {"bed_mm": list(VORON_SIZES[300]), "source": "owner"}}},
                                {code: {"name": "shed"}})
        assert taken == 1 and _saved(config)["shed"]["kit_bed_mm"] == list(VORON_SIZES[300])
        assert "kit_bed_mm" not in _saved(config)["loft"]

    def test_what_the_printer_said_itself_is_never_overwritten(self, config):
        from kiln.machine_repair_courier import _take_kit_sizes

        kit_bed.remember("shed", VORON_SIZES[350], kind=sp.BED_FROM_PRINTER, where="printer.cfg")
        code = "id:" + "a" * 24
        assert _take_kit_sizes({code: {"kit_bed": {"bed_mm": list(VORON_SIZES[250]), "source": "owner"}}},
                               {code: {"name": "shed"}}) == 0
        assert _saved(config)["shed"]["kit_bed_mm"] == list(VORON_SIZES[350])

    def test_a_web_call_reads_the_callers_account(self, monkeypatch):
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        reads: list[int] = []

        def account() -> dict[str, Any]:
            reads.append(1)
            return {"voron_2": [{"bed_mm": list(VORON_SIZES[350]), "source": "owner"}]}

        with kit_bed.serving_account(account):
            assert bed_fit.printer_bed("voron_2").volume == VORON_SIZES[350]
            assert bed_fit.get_build_volume("voron_0") == (120.0, 120.0, 120.0)
            assert bed_fit.get_build_volume("Voron 2.4") == VORON_SIZES[350]
        assert reads == [1], "read once, and only when a printer built in several sizes came up"
        assert bed_fit.get_build_volume("voron_2") == VORON_SIZES[250], "nothing held outside the call"


class TestAnotherPrintersSizeNeverStandsIn:
    """Two printers of one model, one with a size and one without: the one
    without is held to the smallest, never to its neighbour's size."""

    def test_by_model_one_printer_without_a_size_means_the_smallest(self, config):
        kit_bed.remember("shed", VORON_SIZES[350], kind=sp.BED_FROM_PRINTER, where="printer.cfg")
        assert bed_fit.get_build_volume("voron_2") == VORON_SIZES[250]
        assert bed_fit.printer_bed("loft").source == bed_fit.BED_FROM_KIT_SMALLEST
        assert bed_fit.printer_bed("shed").volume == VORON_SIZES[350]

    def test_the_print_gate_judges_the_printer_it_starts_on(self, config, monkeypatch):
        import kiln.server as server
        from tests.test_moonraker_hands_its_file_back import _printer

        kit_bed.remember("shed", VORON_SIZES[350], kind=sp.BED_FROM_PRINTER, where="printer.cfg")
        adapter, fake = _printer()
        adapter.set_safety_profile("voron_2")
        fake.hold("jobs/part.gcode", TestThePrinterSaysWhichSize._wide())

        def _unreadable() -> Any:
            raise OSError("no config")

        adapter.get_printer_config = _unreadable
        monkeypatch.setattr(server, "_get_registry", lambda: mock.Mock(list_all=lambda: {"loft": adapter}))
        assert TestThePrinterSaysWhichSize._start(adapter).success is False and fake.started == []

    def test_the_accounts_record_lists_a_printer_with_no_size(self, monkeypatch):
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        held = {"voron_2": [{"bed_mm": list(VORON_SIZES[350]), "source": "printer"}, {"bed_mm": None, "source": None}]}
        with kit_bed.serving_account(lambda: held):
            assert bed_fit.get_build_volume("voron_2") == VORON_SIZES[250]

    def test_a_size_the_maker_does_not_build_is_no_size_unless_the_printer_said_it(self, config):
        from kiln.cli.config import set_printer_kit_bed

        set_printer_kit_bed("shed", [320, 320, 300], source=sp.BED_FROM_OWNER)
        set_printer_kit_bed("loft", [345, 345, 300], source=sp.BED_FROM_PRINTER)
        assert bed_fit.printer_bed("shed").source == bed_fit.BED_FROM_KIT_SMALLEST
        assert bed_fit.printer_bed("loft").volume == (345.0, 345.0, 300.0)

    def test_the_account_is_never_taken_as_the_printers_own_word(self, config):
        from kiln.machine_repair_courier import _take_kit_sizes

        code = "id:" + "a" * 24
        assert _take_kit_sizes({code: {"kit_bed": {"bed_mm": [320, 320, 300], "source": "printer"}}},
                               {code: {"name": "shed"}}) == 0
        assert _take_kit_sizes({code: {"kit_bed": {"bed_mm": list(VORON_SIZES[300]), "source": "printer"}}},
                               {code: {"name": "shed"}}) == 1
        assert _saved(config)["shed"]["kit_bed_source"] == sp.BED_FROM_OWNER


class TestThePrintersOwnLimitsWin:
    """A size its owner chose is the maker's stock limits; a printer set up to
    reach further says so in its own configuration, and Kiln reads it."""

    @staticmethod
    def _tall() -> bytes:
        from tests.test_moonraker_hands_its_file_back import _sliced

        return _sliced("G28\nM190 S60\nM109 S215\nG21\nG90\nM83\n;LAYER_CHANGE\n;Z:0.2\nG1 Z.2 F3000\n"
                       "G1 X100 Y100\nG1 X120 Y100 E1\n;LAYER_CHANGE\n;Z:270\nG1 Z270\nG1 X130 Y100 E1\n")

    def test_a_printer_set_up_to_reach_further_prints_what_its_stock_size_would_refuse(self, config, monkeypatch):
        from kiln.printer_setup import set_printer_model

        out = set_printer_model("Voron 2.4", printer_name="shed", bed_mm=[300, 300, 260],
                                bed_source="the size its owner built", bed_confirmed=True, config_path=config)
        assert out["success"] and bed_fit.printer_bed("shed").volume == VORON_SIZES[300]
        adapter, fake = TestThePrinterSaysWhichSize._voron(monkeypatch, _klipper_config(300, 300, 290), self._tall())
        assert TestThePrinterSaysWhichSize._start(adapter).success is True and fake.started == ["jobs/part.gcode"]
        shed = _saved(config)["shed"]
        assert shed["kit_bed_mm"] == [300.0, 300.0, 290.0] and shed["kit_bed_source"] == sp.BED_FROM_PRINTER

    def test_the_stock_size_says_how_to_reach_further(self, config):
        kit_bed.remember("shed", VORON_SIZES[300], kind=sp.BED_FROM_OWNER)
        said = bed_fit.printer_bed("shed").said
        assert "as its maker ships it" in said and "reads its own settings" in said
        kit_bed.remember("shed", (300.0, 300.0, 290.0), kind=sp.BED_FROM_PRINTER, where="printer.cfg")
        assert bed_fit.printer_bed("shed").said == "the bed this printer's own configuration states"
