"""A printer's own name finds its row at every door that resolves printers.

Kiln resolved a printer name in five places -- the catalogue matcher behind
the compatibility and safety doors, the bed-fit candidates behind the build
volume and the motion gate, the slicer-profile hint table, and the write-time
declared-model check -- and each had grown its own rules.  They disagreed:
"Bambu Lab A1" found its build volume and its slicer profile but not its
compatibility row or its safety profile, which fell back to the generic one;
"Bambu Lab X1 Carbon" found its slicer profile and not its build volume;
"AON3D Hylo", written exactly as its own row writes it, found no door at
all.

The corpus here is DERIVED from the catalogue -- every row's id, every model
its display name lists, and the way Bambu Lab and Prusa owners write the
maker's name -- so a printer added tomorrow is checked the day it lands, and
a door that stops agreeing with the others fails here rather than in a
customer's slice.

A/B: against the tree before the fix, every door-level test below fails
(the counts above); each mutation the docstrings name was run and failed.
"""

from __future__ import annotations

import pytest

from kiln import catalog_keys
from kiln.catalog_keys import listed_names, printer_key_candidates, resolve_printer_key
from kiln.printers.bed_fit import _load_printer_intelligence

GENERIC_ROWS = {"default", "klipper_generic"}
#: The session fixture's synthetic printers (``tests/fixtures/
#: printer_catalogue_test.json``) ride in the roster copy this test reads,
#: but in no other surface -- and one of them is roster-only on purpose, a
#: catalogued printer whose record is served, which without kiln-pro and a
#: sign-in resolves to the generic floor (test_pro_catalogue_bridge proves
#: the served path).  Every door is held to the REAL rows.
SYNTHETIC_PREFIX = "kilntest_"


def _rows() -> dict[str, dict]:
    return {
        k: v
        for k, v in _load_printer_intelligence().items()
        if not k.startswith("_") and k not in GENERIC_ROWS and isinstance(v, dict)
        and not k.startswith(SYNTHETIC_PREFIX)
    }


def _names_for(key: str, row: dict) -> list[str]:
    """Every spelling of one row this test holds every door to."""
    # The key run together, as an owner or an app writes it ("bambuh2s", "BambuH2S").
    names = [key, key.replace("_", ""), key.replace("_", "").upper(), *listed_names(row.get("display_name") or "")]
    if key.startswith("bambu_"):
        model = key.removeprefix("bambu_")
        names += [f"bambu_lab_{model}", f"Bambu Lab {model.replace('_', ' ')}", f"bambulab_{model}"]
    if key.startswith("prusa_"):
        model = key.removeprefix("prusa_")
        names += [f"original_prusa_{model}", f"Prusa Research {model}"]
    return names


def _corpus() -> list[tuple[str, str]]:
    return [(name, key) for key, row in _rows().items() for name in _names_for(key, row)]


def _misses(answer) -> list[str]:
    out = []
    for name, key in _corpus():
        got = answer(name)
        if got != key:
            out.append(f"{name!r} -> {got!r} (its row is {key!r})")
    return out


class TestEveryDoorAgrees:
    def test_the_catalogue_matcher(self):
        """The compatibility and material doors.  A spelling is resolved
        against the roster the compatibility door lists (a printer's own row
        is fetched once it is named).  A/B: with the catalogue's own names
        left out of ``printer_key_candidates`` this fails."""
        from kiln.design_intelligence import list_compatibility_printers

        keys = list_compatibility_printers()
        assert _misses(lambda n: resolve_printer_key(n, keys)) == []

    def test_the_safety_profiles(self, served_roster):
        """The ceilings every print is checked against.  A miss here was
        the generic profile -- 250C hotend, a 100C bed an A1 mini cannot
        reach, a 200mm cube -- for a printer Kiln has curated limits for.
        A/B: with the Bambu Lab vendor form removed this fails; and with the
        served door sealed (the session default) every name misses, because
        the door asks the catalogue and nothing answers."""
        from kiln import safety_profiles

        def profile_of(name):
            profile = safety_profiles.get_profile(name)
            return getattr(profile, "printer_id", None) or getattr(profile, "id", None)

        assert _misses(profile_of) == []

    def test_the_bed_fit_and_the_motion_gate(self, served_roster):
        """The build volume and the head-motion facts.  A/B: with the shared
        candidates not appended to the bed-fit candidates this fails.  The
        bed is on the served record, so every roster row has one here."""
        from kiln.motion_facts import motion_facts_for
        from kiln.printers.bed_fit import resolve_build_volume_printer_id

        with_motion = {k for k, v in _rows().items() if isinstance(v.get("motion"), dict)}
        assert _misses(resolve_build_volume_printer_id) == []

        def motion_row(name):
            if _key_of(name) not in with_motion:
                return _key_of(name)
            facts = motion_facts_for(name)
            return facts.printer_id if facts is not None else None

        assert _misses(motion_row) == []

    def test_the_slicer_profile(self):
        """The bundled slicer profile a slice runs with.  A/B: with the
        catalogue fallback removed from ``map_printer_hint_to_profile_id``
        this fails on five rows its hand-written table never listed: the
        AnkerMake M5 by its id, four industrial machines by id and by name."""
        from kiln.printer_profile_ids import map_printer_hint_to_profile_id

        assert _misses(map_printer_hint_to_profile_id) == []

    def test_the_declared_model_check(self):
        """The check a stated printer model passes when it is written down.
        A/B: with the catalogue's own names left out this fails on the
        industrial machines' own names."""
        from kiln.printer_profile_ids import resolve_declared_model

        assert _misses(lambda n: resolve_declared_model(n)[0]) == []


def _key_of(name: str) -> str:
    return dict((n, k) for n, k in _corpus())[name]


@pytest.fixture
def served_roster(monkeypatch, tmp_path):
    """The servers answer every ROSTER id with a synthetic record.

    A printer's limits and spec sheet are served per printer; the safety
    and bed-fit doors ask the catalogue by the roster
    id a spelling names (and the catalogue's own resolver, pinned in
    kiln-pro, answers the rest).  Public CI has no kiln-pro and no sign-in,
    so the servers are stood in for here: a record for an exact roster id,
    nothing for any other spelling.  Every number is made up; only the id
    is the printer's.
    """
    import json

    from kiln import _pro_catalogue_bridge as bridge
    from kiln import printer_intelligence as pi
    from kiln import safety_profiles as sp
    from kiln.printers import bed_fit

    roster = set(_rows())

    def served(key: str):
        if key not in roster:
            return None, None
        record = {
            "printer_id": key, "matched_by": "exact", "display_name": key,
            "safety": {
                "max_hotend_temp": 240.0, "max_bed_temp": 80.0, "max_chamber_temp": None,
                "max_feedrate": 10000.0, "min_safe_z": 0.0, "max_volumetric_flow": None,
                "build_volume": [200, 200, 200], "notes": "Synthetic served record.",
            },
            "intel": {
                "firmware": "marlin", "extruder_type": "direct_drive", "hotend_type": "all_metal",
                "has_enclosure": False, "has_chamber_sensor": None, "has_abl": False,
                "has_input_shaping": False, "build_volume_mm": [200, 200, 200],
                "max_hotend_temp": 240, "max_bed_temp": 80, "materials": {}, "nozzle_clumping_probe": None,
            },
        }
        return json.loads(json.dumps(record)), None

    def reset() -> None:
        sp._cache.clear()
        sp._roster.clear()
        sp._variant_data.clear()
        sp._loaded = False
        pi._reset_caches()
        bed_fit._printer_intelligence_cache = None
        bridge.forget()

    monkeypatch.setattr(bridge, "available", lambda: False)
    monkeypatch.setattr(bridge, "KEEP_DIR", tmp_path / "printer_catalogue")
    monkeypatch.setattr(bridge, "_served", served)
    reset()
    yield
    reset()


class TestTheNamesThemselves:
    def test_no_name_is_shared_by_two_rows(self):
        """A name two rows share names neither, and is dropped -- so a new
        printer whose listed name collides with another's is caught here,
        by name, instead of silently answering for one of them."""
        shared = [name for name, key in catalog_keys._catalogue_names().items() if key is None]
        assert shared == []

    @pytest.mark.parametrize(
        ("display", "names"),
        [
            ("Prusa MK4 / MK4S", ["Prusa MK4", "Prusa MK4S"]),
            ("Creality Ender 3 / Ender 3 Pro", ["Creality Ender 3", "Creality Ender 3 Pro"]),
            (
                "Elegoo Neptune 3 / 3 Pro / 3 Plus",
                ["Elegoo Neptune 3", "Elegoo Neptune 3 Pro", "Elegoo Neptune 3 Plus"],
            ),
            ("Rat Rig V-Core 3 / V-Core 3.1", ["Rat Rig V-Core 3", "Rat Rig V-Core 3.1"]),
            ("Bambu Lab X1 Carbon", ["Bambu Lab X1 Carbon"]),
            ("", []),
        ],
    )
    def test_a_display_name_lists_whole_names(self, display, names):
        assert listed_names(display) == names

    @pytest.mark.parametrize(
        ("spelling", "row"),
        [
            ("bambu_lab_a1", "bambu_a1"),
            ("Bambu Lab P1S", "bambu_p1s"),
            ("bambulab_a1_mini", "bambu_a1_mini"),
            ("Bambu Lab X1 Carbon", "bambu_x1c"),
            ("Original Prusa MK4", "prusa_mk4"),
            ("Prusa MK4S", "prusa_mk4"),
            ("Creality K1C", "k1c"),
            ("ender 3 v3 ke", "ender3_v3_ke"),
        ],
    )
    def test_how_owners_write_it(self, spelling, row):
        keys = list(_rows())
        assert resolve_printer_key(spelling, keys) == row

    @pytest.mark.parametrize("spelling", ["Bambu Lab X1", "prusa_mk2", "voron_trident_300", "a printer", "default"])
    def test_a_name_no_row_gives_is_no_row(self, spelling):
        """Spelling, never family: the plain X1 is not the X1 Carbon, an MK2
        is not an MK2.5S, a Trident 300 is not the row's bed size."""
        assert resolve_printer_key(spelling, list(_rows())) is None

    @pytest.mark.parametrize(("spelling", "row"), [("prusa_mk3", "prusa_mk3"), ("Original Prusa i3 MK3", "prusa_mk3"),
                                                   ("I3MK3", "prusa_mk3"), ("mk3s", "prusa_mk3s")])
    def test_the_mk3_and_the_mk3s_are_each_their_own_row(self, spelling, row):
        """Prusa's own firmware builds the two from one source with a
        different filament sensor and multi-material unit; each is its row."""
        assert resolve_printer_key(spelling, list(_rows())) == row

    def test_a_name_another_row_owns_as_its_key_stays_that_rows(self, monkeypatch):
        """A listed name that is itself another row's key belongs to that
        row, and a name two rows list names neither."""
        catalogue = {
            # Lists "Alpha One Pro", which is the next row's own key.
            "alpha_one": {"display_name": "Alpha One / Alpha One Pro"},
            "alpha_one_pro": {"display_name": "Maker Alpha One Pro"},
            # Both list "Maker Gamma".
            "beta": {"display_name": "Maker Beta / Gamma"},
            "delta": {"display_name": "Maker Delta / Gamma"},
        }
        monkeypatch.setattr("kiln.printers.bed_fit._load_printer_intelligence", lambda: catalogue)
        monkeypatch.setattr(catalog_keys, "_names_cache", None)
        assert "alpha_one" not in printer_key_candidates("Alpha One Pro")
        assert resolve_printer_key("Alpha One Pro", list(catalogue)) == "alpha_one_pro"
        assert resolve_printer_key("Maker Gamma", list(catalogue)) is None
        assert not {"beta", "delta"} & set(printer_key_candidates("Maker Gamma"))
        assert resolve_printer_key("Maker Beta", list(catalogue)) == "beta"


class TestAVendorNameStaysWithItsVendor:
    """A name written with a maker is that maker's printer or no printer; it
    is never moved to another maker's row.  The trap: "Prusa Research A1"
    with its vendor stripped is "a1", which is the Bambu row's shorthand."""

    @pytest.mark.parametrize(
        "spelling", ["Prusa Research A1", "Original Prusa A1", "Bambu Lab MK4", "bambulab_mini"],
    )
    def test_a_model_under_the_wrong_maker_is_no_row(self, spelling):
        assert resolve_printer_key(spelling, list(_rows())) is None

    def test_creality_is_the_one_vendor_whose_keys_carry_no_maker(self):
        assert resolve_printer_key("Creality K1C", list(_rows())) == "k1c"


class TestOneTypoIsForgiven:
    """An install that reports ``elegoo_centuri_carbon_2`` is not held to the
    generic floor for a printer Kiln has a row for.  One letter off in a word
    of the maker's own row is that row -- when the name says its maker and no
    other row is as close.  A changed digit or a short model code is a
    different printer, never a typo, and a misspelling is never written onto a
    row as an alias.

    A/B: with no typo step in ``printer_key_candidates``, every test here
    that expects a row fails; the ones expecting ``None`` are the guard that
    the rule did not grow into a guess."""

    @pytest.mark.parametrize(
        ("spelling", "row"),
        [
            ("elegoo_centuri_carbon_2", "elegoo_centauri_carbon_2"),
            ("Elegoo Centuri Carbon 2", "elegoo_centauri_carbon_2"),
            ("bambu_lab_x1_carbn", "bambu_x1c"),
            ("Bambu Lab X1 Carbno", "bambu_x1c"),
            ("voron_tridnet", "voron_trident"),
            ("elegoo_orangestrom_giga", "elegoo_orangestorm_giga"),
        ],
    )
    def test_one_letter_off_under_its_maker_is_its_row(self, spelling, row):
        assert resolve_printer_key(spelling, list(_rows())) == row
        # The shared candidates are what the safety, bed-fit and motion
        # doors, and the catalogue's served lookup, all try.
        assert row in printer_key_candidates(spelling)

    def test_the_setup_door_records_it_as_that_printer(self):
        from kiln.printer_declaration import declare_printer

        declared = declare_printer("Elegoo", "Centuri Carbon 2")
        assert declared.in_catalogue is True
        assert declared.make == "Elegoo"

    @pytest.mark.parametrize(
        "spelling",
        [
            "centuri carbon 2",  # no maker: the typo cannot be pinned to one
            "Sovol Centuri Carbon 2",  # another maker's name for it
            "Elegoo Centauri Carbon 3",  # a changed digit is another printer
            "Elegoo Centauri Carbon S",  # an added suffix is another printer
            "FlashForge Adventurer 5X",  # a short code: the AD5X is not the AD5M
            "creality_k1d",
            "Prusa MK5",
            "elegoo_neptune_4_plus",  # "Plus" for "Pro" is a bigger bed
            "elegoo_cntauri_carbn_2",  # two typos
        ],
    )
    def test_anything_more_than_one_letter_in_a_word_is_no_row(self, spelling):
        assert resolve_printer_key(spelling, list(_rows())) is None

    def test_a_typo_two_rows_are_equally_close_to_names_neither(self, monkeypatch):
        catalogue = {
            "acme_rocket": {"display_name": "Acme Rocket"},
            "acme_pocket": {"display_name": "Acme Pocket"},
            "zenith_rocket": {"display_name": "Zenith Rocket"},
        }
        monkeypatch.setattr("kiln.printers.bed_fit._load_printer_intelligence", lambda: catalogue)
        monkeypatch.setattr(catalog_keys, "_names_cache", None)
        keys = list(catalogue)
        # One letter from Rocket and one from Pocket: either printer, so neither.
        assert resolve_printer_key("Acme Locket", keys) is None
        assert not {"acme_rocket", "acme_pocket"} & set(printer_key_candidates("Acme Locket"))
        # One letter from Rocket only, under its own maker: that row.
        assert resolve_printer_key("Acme Rockett", keys) == "acme_rocket"
        # Zenith's Rocket is never the answer to a typo under Acme's name.
        assert resolve_printer_key("Zenith Rockett", keys) == "zenith_rocket"


# --- the typo pass stays cheap ---


class TestTheTypoPassCannotCostALookup:
    def test_a_huge_spelling_is_answered_at_once(self):
        """The typo pass tried every run of leading words as a maker, so its
        work grew with the square of the spelling's length: 2.9 s for an
        8,000-word string, and a caller on the hosted API chooses that string
        (the compatibility doors resolve a printer the caller names).  The
        suite only ever fed it printer names."""
        import time

        spelling = "bambu " + "x " * 8000
        started = time.perf_counter()
        assert resolve_printer_key(spelling, list(_rows())) is None
        assert time.perf_counter() - started < 1.0  # was 2.9 s on an idle machine

    def test_names_still_resolve_when_the_typo_index_cannot_be_built(self, monkeypatch):
        """The typo index is built beside the names, and a failure building
        it propagated out of every printer lookup.  A convenience must never
        cost the exact names."""

        def broken(*_args, **_kwargs):
            raise RuntimeError("no makers")

        monkeypatch.setattr(catalog_keys, "_build_typo_index", broken)
        monkeypatch.setattr(catalog_keys, "_names_cache", None)
        assert resolve_printer_key("Bambu Lab A1", list(_rows())) == "bambu_a1"
        assert resolve_printer_key("elegoo_centuri_carbon_2", list(_rows())) is None
