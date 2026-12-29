"""``repair_guide`` -- the maker's own repair guide, one step at a time, at every door.

What the person gets: the maker's power-off warning first, then the maker's
steps in the maker's words with every one of the maker's pictures for the step
(credited, shown in the chat through ``kiln.pictures_to_show``, never kept),
the maker's own check at the end; and, when no guide comes back, the maker's
own site and why.

Every guide here is made up: an invented maker, model, page and wording,
carrying only what the test needs.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

import kiln._pro_guide_bridge as guide_bridge
from kiln import pictures_to_show
from kiln.plugins import repair_guide_tools as rg

#: The real probe, kept before the autouse fixture stubs it, for the tests of the probe itself.
_REAL_PROBE = rg._probe_picture

PICTURES = pictures_to_show.PICTURES_KEY
MODEL = "example_one"
SLUG = "made-up-guide"
PAGE = "https://example.com/guide"
PICTURE = "https://example.com/one.png"
SECOND = "https://example.com/two.png"
POWER_OFF = "Switch the printer off at the wall."
CAUTION = "Mind the edge."
CODE = "1234-5678"

GUIDE: dict[str, Any] = {
    "vendor": "example printers",
    "maker_page_url": PAGE,
    "maker_page_title": "Changing the widget",
    "topic": "belts",
    "power_off_warning": POWER_OFF,
    "warnings": ["Work on a flat table."],
    "steps": [
        {"n": 1, "title": "Open the lid", "do": "Lift the lid.", "image_url": PICTURE, "image_alt": "the lid, open"},
        {"n": 2, "title": "Swap the widget", "do": "Swap the widget.", "warning": CAUTION},
        {"n": 3, "title": "Close the lid", "do": "Close the lid.", "verify": "The lid clicks."},
    ],
}
#: Kiln's note as a served guide carries it for a job people do with the printer on.
POWERED_NOTE = "Kiln's note, not the maker's: this job may need the printer on. Before you open it, turn it off and unplug it."
POWERED = {**GUIDE, "topic": "lubrication", "power_off_warning": None, "power_note_by": "kiln",
           "warnings": [POWERED_NOTE, "It is hot."]}
#: A first step with two pictures.
TWO_PICTURES = {**GUIDE, "steps": [
    {"n": 1, "title": "Open the lid", "do": "Lift the lid.",
     "images": [{"url": PICTURE, "alt": "the lid"}, {"url": SECOND, "alt": "the hinge"}]},
]}


class _Served:
    """What Kiln's servers answer: whatever the test put here, whoever asks."""

    def __init__(self) -> None:
        self.guide: dict[str, Any] | None = GUIDE
        self.choices: list[dict[str, Any]] | None = None
        self.coverage: dict[str, Any] = {"maker": "Example Printers", "count": 1, "topics": ["belts"]}
        self.for_code: dict[str, Any] | None = None
        self.asked: dict[str, Any] = {}

    def __call__(self, tool: str, **_question: Any) -> dict[str, Any]:
        self.asked = dict(_question)
        if tool == "fault_reading":
            return {"success": True, "reading": None, "guide": self.for_code}
        found = self.guide and {"slug": SLUG, "guide": self.guide, "start_at_step": 1}
        answer = {"success": True, "found": found, "coverage": self.coverage}
        if self.choices:
            answer["choices"] = self.choices
        return json.loads(json.dumps(answer))


@pytest.fixture
def signed_out(monkeypatch):
    """A plain install that has not signed in."""
    monkeypatch.setattr(guide_bridge, "_reader", lambda: None)


@pytest.fixture
def served(signed_out, monkeypatch) -> _Served:
    """A plain install Kiln's servers answer."""
    import kiln.server as srv

    answers = _Served()
    monkeypatch.setattr(srv, "_pro_api_call", answers)
    return answers


@pytest.fixture(autouse=True)
def _pictures_live(monkeypatch):
    """No network in the suite: every picture probes as live unless a test says otherwise."""
    rg._picture_status_cache.clear()
    monkeypatch.setattr(rg, "_probe_picture", lambda url: "live")


@pytest.fixture(autouse=True)
def _no_auth(monkeypatch):
    import kiln.server as srv

    monkeypatch.setattr(srv, "_check_auth", lambda *a, **k: None)


def _step(n: int, printer_id: str = MODEL) -> dict[str, Any]:
    return rg.repair_guide(printer_id, topic="belts", step=n, power_off_confirmed=True)


# ---------------------------------------------------------------------------
# 1. a guide arrives: the walkthrough
# ---------------------------------------------------------------------------


class TestPlan:
    def test_the_plan_is_the_header_and_the_titles_and_serves_no_step(self, served):
        served.guide = {**GUIDE, "applies_also_to": "Also for the Two.", "tools": ["a spoon"], "interval": "yearly", "parts": ["a widget"]}
        out = rg.repair_guide(MODEL, topic="belts", plan_only=True)
        assert out["success"] is True and out["maker"] == "Example Printers" and out["guide"] == SLUG
        assert out["maker_page_title"] == "Changing the widget" and out["maker_page_url"] == PAGE
        assert out["applies_also_to"] == "Also for the Two." and out["tools"] == ["a spoon"]
        assert out["interval"] == "yearly" and out["parts"] == ["a widget"]
        assert out["printer_must_be_off"] is True and out["step_zero"]["text"] == POWER_OFF
        assert out["steps"] == [{"step": s["n"], "title": s["title"]} for s in GUIDE["steps"]]
        # Nothing of a step's body is served by the plan.
        assert "do" not in out and "image_url" not in out
        # The person hears plain words; the argument name is for the agent only.
        assert "power_off_confirmed" not in out["how_to_step"] and "say so" in out["how_to_step"]
        assert "power_off_confirmed=True" in out["agent_note"]

    def test_the_plan_says_the_pictures_are_the_makers_and_never_kept(self, served):
        out = rg.repair_guide(MODEL, topic="belts", plan_only=True)
        assert "Example Printers" in out["image_note"] and "never keeps" in out["image_note"]


class TestMoreThanOneGuideComesBack:
    def test_the_person_is_shown_the_list_and_asked(self, served):
        served.choices = [{"guide": "made-up-a"}, {"guide": "made-up-b"}]
        served.guide = None
        out = rg.repair_guide(MODEL, topic="belts", plan_only=True)
        assert out["success"] is True and out["guide"] is None and out["choices"] == served.choices
        assert "guide=" in out["kiln_note"] and "steps" not in out and "step_zero" not in out

    def test_the_persons_choice_is_asked_for_by_name(self, served, monkeypatch):
        from click.testing import CliRunner

        import kiln.server as srv
        from kiln.cli.main import cli

        asked = []
        monkeypatch.setattr(srv, "_pro_api_call", lambda tool, **kw: asked.append(kw.get("guide")) or served(tool, **kw))
        assert rg.repair_guide(MODEL, guide=SLUG, step=1, power_off_confirmed=True)["do"] == "Lift the lid."
        result = CliRunner().invoke(cli, ["machine", "repair-guide", "--guide", SLUG, "--printer-id", MODEL, "--plan", "--json"])
        assert result.exit_code == 0, result.output
        assert asked == [SLUG, SLUG]


@pytest.fixture
def shop(served, monkeypatch, tmp_path):
    """The printer the guide is for, set up on this computer as ``shop``."""
    from types import SimpleNamespace

    from kiln import persistence, server, tiers_and_terms
    from kiln.persistence import KilnDB

    printers = {
        name: SimpleNamespace(name="x", serial=f"01P00A00000{name}", host="10.0.0.5", _kiln_registered_name=name)
        for name in ("shop",)
    }
    registry = SimpleNamespace(list_names=lambda: sorted(printers), get=lambda name: printers[name])
    monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: registry)
    monkeypatch.setattr(server, "_get_registry", lambda: registry)
    monkeypatch.setattr("kiln.printer_model_resolver.resolve_printer_model_for", lambda _name: MODEL)
    db = KilnDB(str(tmp_path / "kiln.db"))
    monkeypatch.setattr(persistence, "get_db", lambda: db)
    tiers_and_terms.reset_spoken_keys()
    yield SimpleNamespace(printers=printers, db=db)
    tiers_and_terms.reset_spoken_keys()
    db.close()


class TestAPrinterBeingRepairedMayBeOutOfUse:
    """Opening a repair guide asks once whether the printer is out of use, in
    the words the person hears and with the call each answer makes."""

    @pytest.mark.parametrize("opened", [{"plan_only": True}, {"step": 0}], ids=["the plan", "step zero"])
    def test_the_question_its_answers_and_what_each_records(self, shop, opened):
        out = rg.run_repair_guide(printer_id=MODEL, topic="belts", **opened)
        asked = out["ask_the_person"]
        assert asked["question"] == "Is your shop out of use, or needing maintenance?"
        assert asked["record"] == {
            "It's out of use": 'set_machine_repair(machine_name="shop", status="needed", kind="other")',
            "It needs maintenance": 'set_machine_repair(machine_name="shop", status="needed", kind="belts")',
            "It's fine": "Nothing is recorded.",
        }
        assert asked["about"] == "printer_mark" and asked["printer"] == "shop" and "never pick an answer" in asked["rule"]

    def test_each_answer_is_a_mark_the_record_takes(self, shop):
        from kiln import machine_repairs

        asked = rg.run_repair_guide(printer_id=MODEL, topic="belts")["ask_the_person"]
        for call in list(asked["record"].values())[:2]:
            said = eval(call, {"set_machine_repair": lambda **how: how})  # noqa: S307 -- the call as an agent makes it
            marked = machine_repairs.mark(said["machine_name"], said["status"], kind=said["kind"], db=shop.db)
            assert marked["condition"]["state"] == "needs_repair"

    def test_it_is_asked_once_a_session_and_never_once_a_step_is_reached(self, shop):
        assert "ask_the_person" not in rg.run_repair_guide(
            printer_id=MODEL, topic="belts", step=1, power_off_confirmed=True)
        assert "ask_the_person" in rg.run_repair_guide(printer_id=MODEL, topic="belts")
        assert "ask_the_person" not in rg.run_repair_guide(printer_id=MODEL, topic="belts", plan_only=True)

    def test_a_guide_that_repairs_nothing_asks_nothing(self, shop, served):
        served.guide = POWERED
        assert "ask_the_person" not in rg.run_repair_guide(printer_id=MODEL, topic="lubrication")

    def test_a_printer_already_marked_is_not_asked_about(self, shop):
        from kiln import machine_repairs

        machine_repairs.mark("shop", "needed", kind="belts", db=shop.db)
        assert "ask_the_person" not in rg.run_repair_guide(printer_id=MODEL, topic="belts")

    def test_a_printer_kiln_cannot_name_for_certain_is_not_asked_about(self, shop, monkeypatch):
        from types import SimpleNamespace

        shop.printers["shed"] = SimpleNamespace(name="x", serial="01P00A00000shed", host="10.0.0.6", _kiln_registered_name="shed")
        assert "ask_the_person" not in rg.run_repair_guide(printer_id=MODEL, topic="belts"), "one of two of its model"
        shop.printers.clear()
        assert "ask_the_person" not in rg.run_repair_guide(printer_id=MODEL, topic="belts"), "none set up here"

    def test_kilns_own_servers_ask_nothing(self, shop, monkeypatch):
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        assert "ask_the_person" not in rg.run_repair_guide(printer_id=MODEL, topic="belts")

    def test_a_printer_saved_as_default_is_called_your_printer(self, shop):
        shop.printers["default"] = shop.printers.pop("shop")
        shop.printers["default"]._kiln_registered_name = "default"
        asked = rg.run_repair_guide(printer_id=MODEL, topic="belts")["ask_the_person"]
        assert asked["question"] == "Is your printer out of use, or needing maintenance?"


class TestStepZeroIsTheMakersWarning:
    def test_step_zero_is_the_power_off_sentence_verbatim(self, served):
        out = rg.repair_guide(MODEL, topic="belts", step=0)
        assert out["step"] == 0 and out["text"] == POWER_OFF
        assert out["maker_words"] is True and out["printer_must_be_off"] is True
        assert out["also"] == GUIDE["warnings"] and out["next_step"]["step"] == 1
        assert "power_off_confirmed" not in out["next_step"]["requires"]
        assert "power_off_confirmed=True" in out["next_step"]["agent_note"]

    def test_the_default_call_is_step_zero(self, served):
        out = rg.repair_guide(MODEL, topic="belts")
        assert out["step"] == 0 and out["text"] == POWER_OFF

    @pytest.mark.parametrize("step", [1, 2, 3])
    def test_no_step_is_reached_without_a_persons_power_off_word(self, served, step):
        out = rg.repair_guide(MODEL, topic="belts", step=step)
        assert out["success"] is False and out["error"]["code"] == "POWER_OFF_REQUIRED"
        # The refusal itself serves step 0, so the warning is read before
        # anything is unscrewed however the door was knocked on.
        assert POWER_OFF in out["error"]["message"]
        assert "power_off_confirmed" not in out["error"]["message"]
        assert "power_off_confirmed=True" in out["agent_note"]
        assert out["step_zero"]["text"] == POWER_OFF and out["power_off_required"] is True

    def test_a_job_done_with_the_printer_on_opens_with_kilns_note_and_nothing_to_confirm(self, served):
        served.guide = POWERED
        out = rg.repair_guide(MODEL, topic="lubrication", step=0)
        assert out["printer_must_be_off"] is False and out["maker_words"] is False
        assert out["text"] == POWERED_NOTE and out["also"] == ["It is hot."]
        assert "requires" not in out["next_step"]
        assert "power_off_confirmed" not in json.dumps(out)
        plan = rg.repair_guide(MODEL, topic="lubrication", plan_only=True)
        assert "Power off" not in plan["how_to_step"] and "power_off_confirmed" not in plan["agent_note"]
        # Its steps need no power-off word, and step 0 rides with each one.
        step = rg.repair_guide(MODEL, topic="lubrication", step=1)
        assert step["success"] is True and step["do"] == "Lift the lid."
        assert step["step_zero"]["text"] == POWERED_NOTE

    @pytest.mark.parametrize("power", [
        {"power_off_warning": "Kiln's note, not the maker's: turn it off and unplug it.", "power_note_by": "kiln"},
        {"power_off_warning": None},
    ])
    def test_a_page_with_no_word_about_power_still_asks_and_never_speaks_for_the_maker(self, served, power):
        served.guide = {**GUIDE, **power}
        zero = rg.repair_guide(MODEL, topic="belts", step=0)
        assert zero["printer_must_be_off"] is True and zero["maker_words"] is False
        assert zero["text"].startswith("Kiln's note, not the maker's: ") and "unplug it" in zero["text"]
        assert zero["also"] == GUIDE["warnings"]
        refused = rg.repair_guide(MODEL, topic="belts", step=1)
        assert refused["error"]["code"] == "POWER_OFF_REQUIRED" and zero["text"] in refused["error"]["message"]
        plan = rg.repair_guide(MODEL, topic="belts", plan_only=True)
        for answer in (zero, refused, plan):
            said = json.dumps(answer)
            assert "verbatim" not in said and "runs it" not in said
        assert _step(1)["success"] is True


class TestOneStepPerCall:
    def test_a_step_is_the_makers_words_the_makers_picture_and_the_next_step(self, served):
        out = _step(1)
        assert out["success"] is True and out["step"] == 1
        assert out["title"] == "Open the lid" and out["do"] == "Lift the lid."
        assert out["image_url"] == PICTURE and out["image_alt"] == "the lid, open"
        assert out["image_attribution"] == f"Image: Example Printers, {PAGE}"
        assert out["next_step"] == {"step": 2, "title": "Swap the widget"} and out["done"] is False
        # The header rides with every step, so the printer is named off and the page cited.
        assert out["printer_must_be_off"] is True and out["maker_page_url"] == PAGE
        # No other step's words leak into this one.
        assert "Swap the widget." not in json.dumps(out)

    def test_a_steps_picture_is_handed_over_for_the_person_with_the_makers_credit(self, served):
        assert _step(1)[PICTURES] == [
            {"url": PICTURE, "alt": "the lid, open", "credit": f"Image: Example Printers, {PAGE}", "page_url": PAGE},
        ]

    def test_every_picture_of_a_step_comes_in_the_makers_order(self, served):
        served.guide = TWO_PICTURES
        out = _step(1)
        assert [p["url"] for p in out[PICTURES]] == [PICTURE, SECOND]
        assert out["image_url"] == PICTURE and "every one" in out["agent_note"]

    def test_a_picture_of_another_model_says_so(self, served):
        served.guide = {**GUIDE, "steps": [{"n": 1, "title": "Open the lid", "do": "Lift the lid.", "images": [
            {"url": PICTURE, "alt": "the lid", "shows_model_ids": ["example_two"]}]}]}
        assert "shows the example_two, not your example_one" in _step(1)[PICTURES][0]["note"]
        assert "note" not in _step(1, "example_two")[PICTURES][0]

    def test_a_picture_gone_from_the_makers_site_leaves_the_other_and_says_so(self, served, monkeypatch):
        served.guide = TWO_PICTURES
        monkeypatch.setattr(rg, "_probe_picture", lambda url: "gone" if url == SECOND else "live")
        out = _step(1)
        assert [p["url"] for p in out[PICTURES]] == [PICTURE]
        assert "1 of Example Printers's pictures" in out["kiln_note"]

    def test_the_makers_inline_warning_rides_with_its_step(self, served):
        assert _step(2)["warning"] == CAUTION

    def test_kilns_words_appear_only_where_the_picture_cannot_say_it(self, served):
        assert "kiln_note" not in _step(1)
        unpictured = _step(2)
        assert unpictured["no_image"] is True and "image_url" not in unpictured
        assert "no picture" in unpictured["kiln_note"]

    @pytest.mark.parametrize("words", [None, "", "  "])
    def test_a_step_with_no_words_says_so_and_sends_the_person_to_the_makers_page(self, served, words):
        served.guide = {**GUIDE, "steps": [
            {"n": 1, "title": "Open the lid", "do": words, "warning": CAUTION}, {"n": 2, "title": "Close it", "do": "Close it."}]}
        out = _step(1)
        assert out["no_words"] is True and out["do"] is None and out["warning"] == CAUTION
        assert "no written words for this step" in out["kiln_note"] and PAGE in out["kiln_note"]
        assert "follow the words" not in out["kiln_note"] and "never fill the step in" in out["agent_note"]
        worded = _step(2)
        assert "no_words" not in worded and "follow the words" in worded["kiln_note"]

    def test_the_last_step_ends_with_the_makers_own_check(self, served):
        out = _step(3)
        assert out["done"] is True and out["next_step"] is None and out["verify"] == "The lid clicks."

    def test_a_step_past_the_end_is_refused_by_name(self, served):
        out = _step(9)
        assert out["success"] is False and out["error"]["code"] == "INVALID_INPUT"
        assert "steps 0 to 3" in out["error"]["message"]


class TestAFaultCode:
    @pytest.mark.parametrize("asked", [{"hms_code": f"{CODE} 290420"}, {"topic": CODE}])
    def test_a_code_in_either_place_is_read_as_one(self, served, asked):
        out = rg.repair_guide(MODEL, plan_only=True, **asked)
        assert out["guide"] == SLUG and out["hms_code"] == "12345678" and out["start_at_step"] == 1

    @pytest.mark.parametrize("typed, sent", [
        ("FB2864", "FB2864"), ("[FB2864]", "FB2864"), ("fb2864", "fb2864"), ("FS2843", "FS2843"),
        ("key864", "key864"), ("key843", "key843"), ("E0500", "E0500"), ("12608", "12608"),
        ("Key 864", "Key864"), ("key-864", "key864"), ("FS 2864", "FS2864"), ("  FB2864 ", "FB2864"),
    ])
    def test_a_code_written_another_makers_way_is_asked_about_as_typed(self, served, typed, sent):
        out = rg.repair_guide(MODEL, plan_only=True, hms_code=typed)
        assert out["success"] is True and out["guide"] == SLUG and out["hms_code"] == sent
        assert served.asked["code"] == sent

    def test_a_code_no_guide_answers_is_told_so_not_refused(self, served):
        served.guide = None
        out = rg.repair_guide(MODEL, hms_code="FS2843")
        assert out["success"] is True and out["guide"] is None and out["hms_code"] == "FS2843"
        assert "none for this code" in out["kiln_note"]
        assert "none for this topic" in rg.repair_guide(MODEL, topic="lubrication")["kiln_note"]

    @pytest.mark.parametrize("typed", [
        "", "  ", "[]", "--", "hello", "the screen says FB2864", "serial 2864", "serial: 01P00A123456789",
        "192.168.1.10", "adam@x9.com", "password=hunter2", "aa:bb:cc:11:22:33", "benchy_v2.3mf",
        "28.64 mm", "v2", "3mf", "layer 12", "2 days ago", "PLA-CF 0.4", "FB2864 FS2843", "FB28641234",
        "\u0662\u0668\u0666\u0664", "FB\u00b2864", "\uff26\uff22\uff12\uff18\uff16\uff14", "FB2864\nserial 01P00A",
    ])
    def test_anything_but_a_whole_code_is_asked_what_to_repair_and_nothing_is_sent(self, served, typed):
        out = rg.repair_guide(MODEL, hms_code=typed)
        assert out["success"] is False and out["error"]["code"] == "INVALID_INPUT"
        assert served.asked == {}


class TestNoGuideIsAnswered:
    def test_a_topic_with_no_guide_names_what_the_maker_does_have(self, served):
        served.guide = None
        out = rg.repair_guide(MODEL, topic="nozzle")
        assert out["success"] is True and out["guide"] is None
        assert out["coverage"]["count"] == 1 and out["coverage"]["topics"] == ["belts"]
        assert "none for this topic" in out["kiln_note"]

    def test_nothing_to_repair_is_asked_for(self, served):
        out = rg.repair_guide(MODEL)
        assert out["success"] is False and out["error"]["code"] == "INVALID_INPUT"

    def test_no_printer_is_asked_for(self, served, monkeypatch):
        monkeypatch.setattr("kiln.printer_model_resolver.resolve_printer_model_for", lambda name: None)
        out = rg.repair_guide(topic="belts")
        assert out["success"] is False and out["error"]["code"] == "PRINTER_MODEL_REQUIRED"

    def test_the_named_printers_declared_model_is_used(self, served, monkeypatch):
        seen = []
        monkeypatch.setattr(
            "kiln.printer_model_resolver.resolve_printer_model_for",
            lambda name: seen.append(name) or "A1 mini",
        )
        out = rg.repair_guide(topic="belts", printer_name="shop", plan_only=True)
        assert seen == ["shop"] and out["printer_id"] == "bambu_a1_mini" and out["guide"] == SLUG


# ---------------------------------------------------------------------------
# 2. no answer: the maker's own site, and why
# ---------------------------------------------------------------------------


class TestSignedOut:
    def test_the_makers_own_site_is_the_answer_where_kiln_knows_it(self, signed_out):
        out = rg.repair_guide("bambu_a1_mini", topic="belts")
        assert out["success"] is True and out["guide"] is None and out["maker"] == "Bambu Lab"
        assert out["maker_index_url"] == "https://wiki.bambulab.com/en/home" and out["coverage"] is None
        # Kiln could not ask, so it says why, and never that the maker publishes none.
        assert rg.NO_GUIDE_SENTENCE not in out["kiln_note"]
        assert "Kiln can't get the guide right now because Kiln is signed out" in out["kiln_note"]
        # No guide to carry the care, so the answer itself does.
        assert "own pages are here: https://wiki.bambulab.com/en/home Before any repair, let the hot end" in out["kiln_note"]
        assert "turn the printer off and unplug it" in out["kiln_note"] and out["why"] == "signed_out"

    def test_a_maker_kiln_has_no_site_for_gets_the_sentence_alone(self, signed_out):
        out = rg.repair_guide("some_unknown_make_zz", topic="nozzle")
        assert rg.NO_GUIDE_SENTENCE not in out["kiln_note"]
        assert out["kiln_note"].startswith("Kiln steps through the maker's own repair guide")
        assert "maker_index_url" not in out

    def test_every_maker_kiln_supports_has_a_landing_page(self, signed_out):
        """No supported printer is left without its maker's front door, and
        a project's own docs stand in for a maker's."""
        import json
        from pathlib import Path

        import kiln

        catalog = json.loads((Path(kiln.__file__).parent / "data" / "printer_intelligence.json").read_text())
        for printer_id in catalog:
            if printer_id.startswith("_") or printer_id == "default":
                continue
            maker, url = rg.maker_index(printer_id)
            assert maker and url, printer_id

    def test_an_unprefixed_creality_id_finds_its_maker(self, signed_out):
        assert rg.maker_index("k1") == ("Creality", "https://wiki.creality.com/en/home")
        assert rg.maker_index("ender3_v2")[0] == "Creality" and rg.maker_index("cr10_se")[0] == "Creality"
        assert rg.maker_index("qidi_q2c") == ("QIDI", "https://wiki.qidi3d.com/en/home")

    def test_an_empty_answer_names_the_page_it_came_with(self, served):
        served.guide, served.coverage = None, {"maker": "Example Printers", "count": 0, "topics": [], "maker_index_url": PAGE}
        assert rg.repair_guide(MODEL, topic="belts")["maker_index_url"] == PAGE
        assert rg.coverage_line(MODEL)[0].endswith(PAGE)

    def test_public_kiln_carries_no_per_model_page_map(self):
        src = inspect.getsource(rg)
        for table in rg.MAKER_LANDING.values():
            assert set(table) == {"_maker", "_prefixes", "_fallback"}
        assert "/maintenance" not in src.split("MAKER_LANDING")[1].split("NO_GUIDE_SENTENCE")[0]

    def test_the_public_map_points_only_at_the_makers_own_hosts(self):
        hosts = {
            "bambu": "https://wiki.bambulab.com/", "prusa": "https://help.prusa3d.com/",
            "elegoo": "https://wiki.elegoo.com/", "qidi": "https://wiki.qidi3d.com/",
            "creality": "https://wiki.creality.com/", "aon3d": "https://docs.aon3d.com/",
            "visionminer": "https://wiki.visionminer.com/",
            "intamsys": "https://help.intamsys.com/", "ankermake": "https://support.eufymake.com/",
            "flashforge": "https://wiki.flashforge.com/", "sovol": "https://wiki.sovol3d.com/",
            "artillery": "https://www.artillery3d.com/", "voron": "https://docs.vorondesign.com/",
            "ratrig": "https://wiki.ratrig.com/", "klipper": "https://www.klipper3d.org/",
            "snapmaker": "https://wiki.snapmaker.com/", "anycubic": "https://wiki.anycubic.com/",
        }
        for vendor, table in rg.MAKER_MAINTENANCE_INDEX.items():
            assert table["_fallback"].startswith(hosts[vendor]), vendor

    def test_public_kiln_carries_no_step_and_fetches_no_picture(self):
        """The plugin asks the maker's server whether a picture is still there
        (a HEAD, no body) and never reads the bytes itself: a picture reaches
        the chat only through ``kiln.pictures_to_show``, on the person's own
        computer."""
        src = inspect.getsource(rg)
        for fetcher in ("requests", "httpx", "base64", ".read()", "urlopen"):
            assert fetcher not in src, f"the plugin must not fetch or proxy pictures ({fetcher})"
        assert src.count("still_there(") == 1

    def test_the_bridge_has_nothing_to_say_signed_out(self, signed_out):
        assert guide_bridge.find_guide(MODEL, topic="belts") is None
        assert guide_bridge.guide_for_code(CODE) is None
        assert guide_bridge.coverage(MODEL) is None


# ---------------------------------------------------------------------------
# 3. the other doors
# ---------------------------------------------------------------------------


class TestCliDoor:
    def test_kiln_repair_runs_the_same_tool(self, served):
        from click.testing import CliRunner

        from kiln.cli.main import cli

        result = CliRunner().invoke(cli, ["machine", "repair-guide", "belts", "--printer-id", MODEL, "--plan", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output[result.output.index("{"):])
        assert payload["status"] == "success"
        assert payload["data"]["guide"] == SLUG and payload["data"]["step_zero"]["text"] == POWER_OFF

    def test_kiln_repair_step_needs_the_power_off_flag_and_exits_nonzero_without_it(self, served):
        from click.testing import CliRunner

        from kiln.cli.main import cli

        refused = CliRunner().invoke(cli, ["machine", "repair-guide", "belts", "--printer-id", MODEL, "--step", "1"])
        assert refused.exit_code == 1 and "power off" in refused.output.lower()
        assert "power_off_confirmed" not in refused.output
        done = CliRunner().invoke(
            cli, ["machine", "repair-guide", CODE, "--printer-id", MODEL, "--step", "1", "--power-off-confirmed", "--json"],
        )
        assert done.exit_code == 0, done.output
        payload = json.loads(done.output[done.output.index("{"):])
        assert payload["data"]["step"] == 1 and payload["data"]["image_attribution"].startswith("Image: Example Printers, ")

    def test_the_cli_door_calls_the_shared_runtime_config(self):
        from kiln.cli import main as cli_main

        assert "ensure_runtime_config()" in inspect.getsource(cli_main.repair_guide_cmd.callback)


class _DoctorAdapter:
    name = "bambu"

    def declared_printer_model(self):
        return "bambu_a1_mini"


class TestDoctorDoor:
    def test_the_line_counts_the_makers_guides(self, served):
        detail, warn = rg.coverage_line(MODEL)
        assert warn is False and detail.startswith("Example Printers: 1 guide(s) for this model")
        assert "belts" in detail and "kiln machine repair-guide" in detail

    def test_the_line_is_honest_signed_out(self, signed_out):
        detail, warn = rg.coverage_line("bambu_a1_mini")
        assert warn is True and "https://wiki.bambulab.com/en/home" in detail
        # Not asked, so no claim either way about the maker's guides, and no
        # plan named: the guides are not a paid feature.
        assert rg.NO_GUIDE_SENTENCE not in detail and "Kiln Pro" not in detail
        assert "Kiln can't check which of the maker's guides it can step through right now (Kiln is signed out)" in detail

    def test_the_line_is_honest_for_a_maker_with_nothing(self, served):
        served.coverage = {"count": 0, "topics": []}
        assert rg.coverage_line("some_unknown_make_zz") == (rg.NO_GUIDE_SENTENCE, True)

    def test_the_line_points_a_bare_maker_at_its_own_site(self, served):
        served.coverage = {"count": 0, "topics": []}
        detail, warn = rg.coverage_line("voron_trident")
        assert warn is True and detail.startswith(rg.NO_GUIDE_SENTENCE)
        assert "https://docs.vorondesign.com/" in detail

    def test_kiln_doctor_reports_the_capability(self, served, monkeypatch):
        from click.testing import CliRunner

        from kiln.cli.main import cli

        monkeypatch.setattr("kiln.cli.main.load_printer_config",
                            lambda *a, **k: {"name": "default", "type": "bambu", "host": "192.168.1.6"})
        monkeypatch.setattr("kiln.cli.main._make_adapter", lambda *a, **k: _DoctorAdapter())
        output = CliRunner().invoke(cli, ["doctor", "--json"]).output
        data = json.loads(output[output.index("{"):])
        check = next((c for c in data["checks"] if c["name"] == "repair_guides"), None)
        assert check is not None, [c["name"] for c in data["checks"]]
        assert check["warn"] is False and check["detail"].startswith("Example Printers: 1 guide(s)")


class TestTroubleshootCrossLink:
    def test_a_code_with_a_guide_adds_one_sentence_naming_the_door(self, served):
        import kiln.server as srv

        served.for_code = {"slug": SLUG, "start_at_step": 2}
        out = srv.troubleshoot_printer("bambu_a1_mini", hms_code=CODE)
        assert out["hms_code"] == "1234_5678"
        line = out["repair_guide_next_step"]
        assert line.startswith("Kiln can walk you through the maker's guide")
        assert "repair_guide(" in line and "step=2" in line and "power-off" in line

    def test_no_sentence_signed_out(self, signed_out):
        import kiln.server as srv

        assert "repair_guide_next_step" not in srv.troubleshoot_printer("bambu_a1_mini", hms_code=CODE)

    def test_no_sentence_for_a_code_with_no_guide(self, served):
        import kiln.server as srv

        assert "repair_guide_next_step" not in srv.troubleshoot_printer("bambu_a1_mini", hms_code=CODE)


class TestRegistration:
    def test_classified_read_only_in_tool_safety(self):
        data = json.loads((Path(inspect.getfile(rg)).parent.parent / "data" / "tool_safety.json").read_text())
        assert data["classifications"]["repair_guide"] == {"level": "safe"}

    def test_the_plugin_registers_one_read_only_tool(self):
        seen: list[tuple[Any, Any]] = []

        class _Mcp:
            def tool(self, **kwargs):
                def register(fn):
                    seen.append((fn, kwargs.get("annotations")))
                    return fn
                return register

        rg.plugin.register(_Mcp())
        assert [fn.__name__ for fn, _ in seen] == ["repair_guide"]
        annotations = seen[0][1]
        # 2.x names the field read_only_hint (wire alias readOnlyHint); 1.x readOnlyHint.
        read_only = getattr(annotations, "read_only_hint", None)
        if read_only is None:
            read_only = getattr(annotations, "readOnlyHint", None)
        assert read_only is True

    def test_the_plugin_is_discovered_beside_homing_tools(self):
        from kiln import plugin_loader

        names = {m for _f, m, _p in __import__("pkgutil").iter_modules(
            [str(Path(inspect.getfile(plugin_loader)).parent / "plugins")])}
        assert {"homing_tools", "repair_guide_tools"} <= names

    def test_the_tool_never_talks_to_the_printer(self):
        # A table read, not a printer command: no adapter, no engagement gate,
        # no rate limit, no confirmation -- and so nothing to refuse while
        # a print runs.  Pinned so a future edit that reaches for the
        # adapter has to say why.
        src = inspect.getsource(rg)
        assert "_resolve_control_target" not in src and "send_gcode" not in src


def test_no_sentence_for_a_person_names_a_field(served, monkeypatch):
    served.guide = TWO_PICTURES
    said = []
    for probe in (lambda u: "gone", lambda u: "gone" if u == PICTURE else "unverified", lambda u: "not_showable", lambda u: "refused"):
        rg._picture_status_cache.clear()
        monkeypatch.setattr(rg, "_probe_picture", probe)
        said.append(_step(1)["kiln_note"])
    served.guide, served.coverage = None, {"maker": "Example Printers", "count": 0, "topics": [], "maker_index_url": PAGE}
    guide_bridge._coverage.clear()
    said.append(rg.repair_guide(MODEL, topic="belts")["kiln_note"])
    for text in said:
        assert "_url" not in text and "header" not in text and PAGE in text, text


class TestAPictureIsConfirmedBeforeItIsShown:
    """Never feed a dead link with confidence.  The maker's server is asked
    once per picture; gone means the step says so and points at the maker's
    page, unreachable means the picture stays, marked."""

    def test_a_live_picture_is_served_with_its_attribution(self, served):
        step = _step(1)
        assert step["image_url"] == PICTURE and step["image_status"] == "live" and "kiln_note" not in step

    def test_a_gone_picture_is_not_offered_and_the_step_says_so(self, served, monkeypatch):
        monkeypatch.setattr(rg, "_probe_picture", lambda url: "gone")
        step = _step(1)
        assert "image_url" not in step and "image_attribution" not in step
        assert step["no_image"] is True and step["picture_gone"] is True
        assert "no longer at the address" in step["kiln_note"] and PAGE in step["kiln_note"]
        # The maker's words are untouched: no prose stands in for the photo.
        assert step["do"] == "Lift the lid."

    def test_an_unreachable_server_keeps_the_picture_but_says_it_is_unverified(self, served, monkeypatch):
        monkeypatch.setattr(rg, "_probe_picture", lambda url: "unverified")
        step = _step(1)
        assert step["image_url"] and step["image_status"] == "unverified" and "could not reach" in step["kiln_note"]

    def test_the_probe_is_asked_once_per_picture(self, served, monkeypatch):
        calls = []
        rg._picture_status_cache.clear()
        monkeypatch.setattr(rg, "_probe_picture", lambda url: calls.append(url) or "live")
        for _ in range(3):
            rg.repair_guide(MODEL, topic="belts", step=1, power_off_confirmed=True)
        assert len(calls) == 1

    def test_a_picture_that_could_not_be_checked_is_asked_about_again_later(self, monkeypatch):
        clock, answers = [1000.0], ["unverified", "live"]
        rg._picture_status_cache.clear()
        monkeypatch.setattr(rg.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(rg, "_probe_picture", lambda url: answers.pop(0))
        assert rg.picture_status("https://example.com/a.png") == "unverified"
        assert rg.picture_status("https://example.com/a.png") == "unverified"  # held for now
        clock[0] += rg._UNVERIFIED_RETRY_S + 1
        assert rg.picture_status("https://example.com/a.png") == "live"

    def test_a_step_with_many_pictures_asks_about_them_side_by_side(self, monkeypatch):
        """Each stand-in probe waits until a second one is running, so asking
        one after another fails instead of only being slow."""
        import threading

        together = threading.Barrier(2, timeout=5)

        def probe(url):
            together.wait()
            return "gone" if url.endswith("1.png") else "live"

        rg._picture_status_cache.clear()
        monkeypatch.setattr(rg, "_probe_picture", probe)
        assert rg._picture_statuses([f"https://example.com/{n}.png" for n in range(4)]) == ["live", "gone", "live", "live"]

    def _site(self, monkeypatch, answer):
        """A maker's site that gives *answer*; the paths it was asked for."""
        import http.client
        import socket

        from kiln import web_trust

        asked = []

        class Response:
            status = answer

            def getheader(self, _name):
                return None

            def read(self, _n):
                return b""

        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))])
        # The probe takes its certificate lists from here; the stand-in connection below reads none.
        monkeypatch.setattr(web_trust, "web_context", lambda: None)
        monkeypatch.setattr(http.client.HTTPSConnection, "__init__", lambda self, *a, **k: None)
        monkeypatch.setattr(http.client.HTTPSConnection, "close", lambda self: None)
        monkeypatch.setattr(http.client.HTTPSConnection, "request",
                            lambda self, method, path, headers: asked.append((method, path, headers)))
        monkeypatch.setattr(http.client.HTTPSConnection, "getresponse", lambda self: Response())
        return asked

    def test_only_404_and_410_mean_gone(self, monkeypatch):
        for code, expected in ((404, "gone"), (410, "gone"), (402, "refused"), (403, "refused"), (429, "refused"), (500, "unverified")):
            self._site(monkeypatch, code)
            assert _REAL_PROBE("https://example.com/x.jpeg") == expected, code

    def test_a_picture_named_in_the_makers_own_language_is_still_probed(self, monkeypatch):
        """A maker may name pictures in Chinese; the probe must ask for them, not crash."""
        asked = self._site(monkeypatch, 200)
        assert _REAL_PROBE("https://example.com/喷嘴/3.png") == "live"
        assert [a[:2] for a in asked] == [("HEAD", "/%E5%96%B7%E5%98%B4/3.png")]

    def test_no_network_is_unverified_never_gone(self, monkeypatch):
        import socket

        def boom(*_a, **_k):
            raise OSError("no route to host")
        monkeypatch.setattr(socket, "getaddrinfo", boom)
        assert _REAL_PROBE("https://example.com/x.jpeg") == "unverified"

    def test_an_address_off_the_public_web_never_reaches_the_answer(self, served):
        """Pictures, the guide's page and the maker's page alike."""
        odd = ["file:///etc/hosts", "javascript:alert(1)", "http://192.168.1.1/admin", "https://printer.local/x.png"]
        served.guide = {**GUIDE, "maker_page_url": odd[2], "steps": [
            {"n": 1, "title": "one", "do": "Do it.", "warning": CAUTION, "images": [{"url": u, "alt": "x"} for u in [*odd, PICTURE]]},
            {"n": 2, "title": "two", "do": "Do it.", "images": [{"url": u, "alt": "x"} for u in odd]},
        ]}
        mixed, none = _step(1), _step(2)
        assert [p["url"] for p in mixed[PICTURES]] == [PICTURE] and mixed["image_url"] == PICTURE
        assert "left out 4" in mixed["kiln_note"] and mixed["warning"] == CAUTION
        assert none["no_image"] is True and "picture_gone" not in none and "left out 4" in none["kiln_note"]
        for out in (mixed, none):
            assert out["maker_page_url"] is None
            assert not [u for u in odd if u in json.dumps(out)]

    def test_the_probe_can_be_switched_off_for_air_gapped_installs(self, monkeypatch):
        monkeypatch.setenv("KILN_REPAIR_GUIDE_PROBE", "0")
        monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))
        assert _REAL_PROBE("https://example.com/x.jpeg") == "unverified"


# --- the last step and the repair record ---


class TestTheLastStepPointsAtTheRepairRecord:
    """A guide walked to its end offers to record the repair through
    set_machine_repair."""

    def test_the_last_step_offers_the_mark_with_the_suggested_kind(self, served):
        out = rg.repair_guide(MODEL, topic="belts", step=3, power_off_confirmed=True, printer_name="shop")
        assert out["done"] is True
        record = out["record_the_repair"]
        assert record["tool"] == "set_machine_repair" and record["status"] == "done"
        assert record["kind"] == "belts" and record["machine_name"] == "shop"
        # And the terminal's own words for the same mark.
        assert record["command"] == "kiln machine repair shop done --kind belts"
        # The person's word, never Kiln's: the agent asks before it marks.
        assert "ask" in record["agent_note"]

    def test_no_other_step_carries_it(self, served):
        assert "record_the_repair" not in _step(1)

    def test_the_suggested_kinds_are_the_records_own_words(self):
        from kiln.machine_repairs import KINDS

        assert set(rg.REPAIR_KIND_OF_TOPIC.values()) <= set(KINDS)

    def test_routine_care_offers_no_mark(self, served):
        """A lubrication or a bed level is care, not a repair."""
        served.guide = POWERED
        out = _step(3)
        assert out["done"] is True and "record_the_repair" not in out


class TestWhatTheServersSayAboutScrews:
    def test_it_rides_with_its_step_and_the_check_with_the_last_step_only(self, served):
        screws, check = {"say": "Keep these screws together."}, {"say": "Look at your bench."}
        served.guide = {**GUIDE, "steps": [
            {**GUIDE["steps"][0], "screws": screws, "before_power_on": check}, GUIDE["steps"][1],
            {**GUIDE["steps"][2], "before_power_on": check}]}
        first, last = _step(1), _step(3)
        assert first["screws"] == screws and "before_power_on" not in first
        assert last["before_power_on"] == check and last["done"] is True and "screws" not in last


def test_the_printer_is_named_from_the_catalog_never_a_generic_row(served, monkeypatch):
    import kiln.printer_intelligence as pi

    generic = pi.get_printer_intel("default")
    monkeypatch.setattr(pi, "get_printer_intel", lambda _pid: generic)
    assert _step(1, "bambu_a1")["printer"] == "Bambu Lab A1"


class TestAGuideReadOnThisComputer:
    """Where the guides are on this computer nothing is asked of the servers,
    and the person gets the same answer."""

    def _here(self, monkeypatch, found):
        import kiln.server as srv

        asked = []

        class _Reader:
            def find_guide(self, *_a, **_k):
                return found

            def guide_for_caller(self, _slug, printer_id=""):
                asked.append(printer_id)
                return {**GUIDE, "source_url": PAGE}

            def section_of(self, _slug):
                return None

        monkeypatch.setattr(guide_bridge, "_reader", lambda: _Reader())
        monkeypatch.setattr(srv, "_pro_api_call", lambda *a, **k: pytest.fail("asked the servers"))
        return asked

    def test_one_guide_is_stepped_through_for_the_persons_model(self, monkeypatch):
        asked = self._here(monkeypatch, (SLUG, {}, 1))
        out = _step(1)
        assert out["do"] == "Lift the lid." and out["maker_page_url"] == PAGE and asked == [MODEL]

    def test_several_are_listed_for_the_person(self, monkeypatch):
        self._here(monkeypatch, [("made-up-a", {}), ("made-up-b", {})])
        out = rg.repair_guide(MODEL, topic="belts")
        assert [c["guide"] for c in out["choices"]] == ["made-up-a", "made-up-b"]
