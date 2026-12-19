"""On an install without kiln-pro, a troubleshooting answer made on this
computer says why the step-by-step fixes and the plastic's storage and
drying advice are not in it, and names no plan.

Both come from Kiln's servers for any signed-in account (the tools run there
through :mod:`kiln.served_public`).  When that ask misses, the answer made
here still answers for a material Kiln knows, carries one sentence for the
miss's cause and the miss's fields, and never the paid-plan pitch: no plan
holds this advice back.  The diagnostic then says one general keep-it-dry
line with no figure in it.  Where the advice is in the answer, its storage
block and the diagnostic's ``Storage:`` line come through unchanged.
"""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest

import kiln.design_intelligence as di
from kiln import served_public
from kiln.design_intelligence import (
    _KEEP_FILAMENT_DRY,
    _reset_knowledge_base,
    get_print_diagnostic,
    troubleshoot_print_issue,
)
from kiln.served_answer import Miss

#: Stand-ins for the storage block Kiln's servers send: made-up values, so
#: the test shows what is carried, never what any plastic needs.  The block
#: Kiln's servers send holds three keys; an answer that also carries drying
#: figures still reads right.
_STAND_IN_STORAGE = {
    "humidity_sensitive": False,
    "max_humidity_pct": 11,
    "storage_method": "A made-up box",
}
_STAND_IN_STORAGE_WITH_FIGURES = {
    **_STAND_IN_STORAGE,
    "humidity_sensitive": True,
    "drying_temp_c": 22,
    "drying_time_hours": 3,
}


@pytest.fixture(autouse=True)
def _fresh_knowledge_base():
    _reset_knowledge_base()
    yield
    _reset_knowledge_base()


@pytest.fixture
def plain_install():
    """kiln-pro not in the process, and no overlay merged."""
    with (
        patch.object(di, "_kiln_pro_in_process", return_value=False),
        patch.object(di, "_engineering_overlay_loaded", return_value=False),
        patch.object(di, "_load_pro_overlay_if_available", return_value=None),
    ):
        yield


def _served(block):
    """The troubleshooting overlay merged, carrying *block* for PETG."""
    real = di._load_pro_overlay_if_available

    def overlay(kind):
        if kind == "material_troubleshooting":
            return {"petg": {"storage_requirements": dict(block)}}
        return real(kind)

    return (
        patch.object(di, "_load_pro_overlay_if_available", side_effect=overlay),
        patch.object(di, "_engineering_overlay_loaded", return_value=True),
    )


_NOTE_START = (
    "Kiln's step-by-step fixes for this print problem, and how to store and dry "
    "this plastic, come from Kiln's servers"
)


@pytest.mark.parametrize(
    ("miss", "cause_words", "fix_words"),
    [
        (Miss("offline"), "this computer is offline", "Reconnect to the internet and ask again"),
        (Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED"), "Kiln is signed out", "Sign in and ask again"),
        (Miss("unanswered", "SERVER_UNREACHABLE"), "Kiln's servers didn't answer", "Wait a minute and ask again"),
        (Miss("refused", "SOME_REFUSAL", "Not today."), "Kiln's servers said no", "Not today."),
    ],
)
def test_a_missed_ask_is_said_once_with_its_cause(plain_install, miss, cause_words, fix_words):
    with served_public.here_after(miss):
        result = troubleshoot_print_issue("petg", "stringing")
    assert result is not None, "a material Kiln knows is answered, not called unknown"
    out = result.to_dict()
    assert out["material"] == "petg"
    assert out["matched_issues"] == []
    assert out["storage_requirements"] is None
    assert out["upgrade_hint"] == ""
    assert "kiln3d.com/pricing" not in str(out)
    assert out["fixes_note"].startswith(_NOTE_START)
    assert "free with any Kiln account" in out["fixes_note"]
    assert cause_words in out["fixes_note"]
    assert fix_words in out["fixes_note"]
    assert out["why"] == miss.cause
    assert out["why_code"] == miss.code


@pytest.mark.parametrize("miss", [Miss("offline"), Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED")])
def test_the_diagnostic_says_it_too_with_a_general_line_and_no_figure(plain_install, miss):
    with served_public.here_after(miss):
        out = get_print_diagnostic("petg", symptom="stringing").to_dict()
    assert out["fixes_note"].startswith(_NOTE_START)
    assert out["why"] == miss.cause
    assert out["storage_requirements"] is None
    assert _KEEP_FILAMENT_DRY in out["combined_guidance"]
    assert not any(line.startswith("Storage:") for line in out["combined_guidance"])
    assert not re.search(r"\d", _KEEP_FILAMENT_DRY)


def test_an_unknown_material_is_still_unknown(plain_install):
    assert troubleshoot_print_issue("unobtainium", "stringing") is None
    assert get_print_diagnostic("unobtainium", symptom="stringing") is None


def test_a_spelling_of_a_known_material_is_placed(plain_install):
    result = troubleshoot_print_issue("PETG", "stringing")
    assert result is not None and result.material == "petg"


def test_the_material_list_is_not_empty_on_a_plain_install(plain_install):
    known = di.list_troubleshooting_materials()
    assert "petg" in known and "pla" in known


def test_a_served_tool_adds_no_second_note(plain_install):
    """``served_public.say_once`` adds nothing to an answer already carrying
    its miss, so the cause is said once, not twice."""
    miss = Miss("offline")
    with served_public.here_after(miss):
        out = troubleshoot_print_issue("petg", "stringing").to_dict()
    said = served_public.say_once("troubleshoot_print_issue", out, miss)
    assert served_public.NOTE_KEY not in said


def test_called_directly_it_names_where_the_advice_comes_from(plain_install):
    out = troubleshoot_print_issue("petg", "stringing").to_dict()
    assert out["upgrade_hint"] == ""
    assert out["fixes_note"].startswith(_NOTE_START)
    assert "free with any Kiln account" in out["fixes_note"]
    assert "why" not in out


@pytest.mark.parametrize(
    ("block", "line"),
    [
        (
            _STAND_IN_STORAGE,
            "Storage: A made-up box. Max humidity 11%. "
            "Dry a spool that has taken on moisture at the temperature its maker gives.",
        ),
        (
            _STAND_IN_STORAGE_WITH_FIGURES,
            "Storage: A made-up box. Max humidity 11%. Dry at 22C for 3 hours if wet.",
        ),
    ],
    ids=["storage_advice", "with_drying_figures"],
)
def test_where_the_advice_merged_it_comes_through_unchanged(block, line):
    loader, merged = _served(block)
    with loader, merged:
        out = troubleshoot_print_issue("petg", "stringing").to_dict()
        diag = get_print_diagnostic("petg", symptom="stringing").to_dict()
    assert "fixes_note" not in out and "why" not in out
    assert "fixes_note" not in diag
    assert out["storage_requirements"] == block
    assert diag["storage_requirements"] == block
    lines = [g for g in diag["combined_guidance"] if g.startswith("Storage:")]
    assert lines == [line]
    assert "N/A" not in lines[0]
    if "drying_temp_c" not in block:
        assert re.findall(r"\d+", lines[0]) == ["11"], "the only figure is the humidity limit"
    assert _KEEP_FILAMENT_DRY not in diag["combined_guidance"]


def test_placing_a_name_asks_only_for_the_troubleshooting_advice():
    """A name the advice does not hold is placed against the bundled material
    list; no other material record is asked for on the way."""
    asked: list[str] = []

    def overlay(kind):
        asked.append(kind)
        return None

    with patch.object(di, "_load_pro_overlay_if_available", side_effect=overlay):
        assert troubleshoot_print_issue("unobtainium", "stringing") is None
        assert troubleshoot_print_issue("petg", "stringing") is not None
        assert "petg" in di.list_troubleshooting_materials()
    assert set(asked) == {"material_troubleshooting"}
