"""A version keeps the AI app it was made with.

Written once, when the version is first kept on this computer, as the app's
word from the closed list.  A later save, a push or a pull by another app
leaves it as it was, and the next version states its own.
"""

from __future__ import annotations

import json

import pytest

from kiln import agent_host
from kiln.design_recipe import (
    MADE_WITH_KEY,
    PART_FACT_KEYS,
    DesignRecipe,
    create_new_version,
    load_recipe,
    save_recipe,
)


@pytest.fixture
def driven_by(monkeypatch):
    """Set which app is driving this Kiln; ``""`` is a person or a service."""
    def _set(word: str) -> None:
        monkeypatch.setattr(agent_host, "connected_app", lambda: word)
        agent_host._making_app.set("")

    _set("")
    return _set


def _recipe(**over) -> DesignRecipe:
    base = dict(
        name="bracket", version=1, created="2026-01-01T00:00:00+00:00",
        parts=[], source_scad="cube(10);", parameters={},
    )
    return DesignRecipe.from_dict({**base, **over})


def _kept(folder, number: int) -> dict:
    return json.loads((folder / f".kiln_recipe.v{number}.json").read_text())


def _stamp(folder, number: int):
    return (_kept(folder, number).get("provenance") or {}).get(MADE_WITH_KEY)


def test_a_version_a_person_makes_names_no_app(tmp_path, driven_by):
    save_recipe(_recipe(), str(tmp_path))
    assert _stamp(tmp_path, 1) is None
    assert "provenance" not in _kept(tmp_path, 1)  # nothing is added to say so


@pytest.mark.parametrize("word", ["codex", "claude-code", "grok", "other"])
def test_a_version_an_app_makes_names_it(tmp_path, driven_by, word):
    driven_by(word)
    save_recipe(_recipe(), str(tmp_path))
    assert _stamp(tmp_path, 1) == word
    assert _stamp(tmp_path, 1) in agent_host.APPS
    assert (json.loads((tmp_path / ".kiln_recipe.json").read_text())["provenance"])[MADE_WITH_KEY] == word


def test_the_rest_of_what_the_version_says_is_kept(tmp_path, driven_by):
    driven_by("codex")
    save_recipe(_recipe(provenance={"change_summary": "thicker wall", "material": "PETG"}), str(tmp_path))
    assert _kept(tmp_path, 1)["provenance"] == {
        "change_summary": "thicker wall", "material": "PETG", MADE_WITH_KEY: "codex",
    }


def test_writing_a_version_again_never_changes_who_made_it(tmp_path, driven_by):
    driven_by("codex")
    save_recipe(_recipe(), str(tmp_path))
    driven_by("claude-code")
    again = load_recipe(str(tmp_path / ".kiln_recipe.json"))
    again.notes = "looked at it"
    save_recipe(again, str(tmp_path))
    assert _stamp(tmp_path, 1) == "codex"
    driven_by("")
    save_recipe(load_recipe(str(tmp_path / ".kiln_recipe.json")), str(tmp_path))
    assert _stamp(tmp_path, 1) == "codex"


def test_a_version_made_by_a_person_is_not_claimed_by_an_app_later(tmp_path, driven_by):
    save_recipe(_recipe(), str(tmp_path))
    driven_by("claude-code")
    save_recipe(load_recipe(str(tmp_path / ".kiln_recipe.json")), str(tmp_path))
    assert _stamp(tmp_path, 1) is None
    # not even when the recipe in hand says so
    forged = load_recipe(str(tmp_path / ".kiln_recipe.json"))
    forged.provenance = {MADE_WITH_KEY: "grok"}
    save_recipe(forged, str(tmp_path))
    assert _stamp(tmp_path, 1) is None


def test_the_next_version_states_its_own(tmp_path, driven_by):
    driven_by("codex")
    save_recipe(_recipe(provenance={"material": "PETG"}), str(tmp_path))
    head = str(tmp_path / ".kiln_recipe.json")
    first = load_recipe(head)

    driven_by("claude-code")
    second = create_new_version(first, head, changes={"edge": "chamfer"})
    assert MADE_WITH_KEY not in (second.provenance or {})  # not carried from the parent
    save_recipe(second, str(tmp_path))
    assert (_stamp(tmp_path, 1), _stamp(tmp_path, 2)) == ("codex", "claude-code")

    driven_by("")
    third = create_new_version(load_recipe(head), head, changes={"edge": "by hand"})
    save_recipe(third, str(tmp_path))
    assert _stamp(tmp_path, 3) is None
    assert _kept(tmp_path, 3)["provenance"] == {"material": "PETG"}


def test_a_new_version_cannot_be_handed_another_apps_name(tmp_path, driven_by):
    driven_by("claude-code")
    save_recipe(_recipe(provenance={MADE_WITH_KEY: "grok"}), str(tmp_path))
    assert _stamp(tmp_path, 1) == "claude-code"
    driven_by("")
    save_recipe(_recipe(version=2, created="2026-01-02T00:00:00+00:00", provenance={MADE_WITH_KEY: "grok"}), str(tmp_path))
    assert _stamp(tmp_path, 2) is None


def test_it_is_one_versions_own_and_goes_with_a_push():
    from kiln.history_vault import _without_local_paths

    assert MADE_WITH_KEY not in PART_FACT_KEYS
    sidecars = [{"version_id": "v1", "recipe_dict": {"name": "x", "provenance": {MADE_WITH_KEY: "codex"}}}]
    assert _without_local_paths(sidecars)[0]["recipe_dict"]["provenance"][MADE_WITH_KEY] == "codex"


def test_an_app_that_cannot_be_read_names_none(tmp_path, monkeypatch):
    def _broken():
        raise RuntimeError("no host")

    monkeypatch.setattr(agent_host, "connected_app", _broken)
    save_recipe(_recipe(), str(tmp_path))
    assert _stamp(tmp_path, 1) is None


def test_a_server_names_the_app_each_call_is_made_for(tmp_path, driven_by):
    """A server answering many apps has no app of its own; it names the
    app for one call, and only for that call."""
    named = agent_host.name_the_making_app("chatgpt")
    try:
        assert agent_host.making_app() == "chatgpt"
        save_recipe(_recipe(), str(tmp_path))
    finally:
        agent_host.forget_the_making_app(named)
    assert _stamp(tmp_path, 1) == "chatgpt"
    assert agent_host.making_app() == ""
    save_recipe(_recipe(version=2, created="2026-01-02T00:00:00+00:00"), str(tmp_path))
    assert _stamp(tmp_path, 2) is None


@pytest.mark.parametrize("said", ["", None, "my own agent", "admin", 7])
def test_a_word_off_the_list_names_no_making_app(said, driven_by):
    named = agent_host.name_the_making_app(said)
    try:
        assert agent_host.making_app() == ""
    finally:
        agent_host.forget_the_making_app(named)


def test_one_calls_app_is_not_another_calls():
    import contextvars

    def _call(word):
        agent_host.name_the_making_app(word)
        return agent_host.making_app()

    assert contextvars.copy_context().run(_call, "codex") == "codex"
    assert contextvars.copy_context().run(_call, "grok") == "grok"
    assert agent_host._making_app.get() == ""


def test_a_version_filed_under_another_name_is_not_first_kept(tmp_path, driven_by):
    """A version another computer made can sit here under its id, or only
    as the design's current recipe, with no numbered file.  Writing it
    again is not making it."""
    made = "2026-03-03T00:00:00+00:00"
    pulled = _recipe(version=2, created=made, provenance={MADE_WITH_KEY: "grok"}).to_dict()
    for name in (".kiln_recipe.0123abcd.json", ".kiln_recipe.json"):
        (tmp_path / name).write_text(json.dumps(pulled))

    driven_by("claude-code")
    save_recipe(load_recipe(str(tmp_path / ".kiln_recipe.json")), str(tmp_path))
    assert _stamp(tmp_path, 2) == "grok"
    assert json.loads((tmp_path / ".kiln_recipe.json").read_text())["provenance"][MADE_WITH_KEY] == "grok"


def test_a_pulled_version_that_names_no_app_stays_that_way(tmp_path, driven_by):
    made = "2026-03-04T00:00:00+00:00"
    (tmp_path / ".kiln_recipe.feedbeef.json").write_text(json.dumps(_recipe(version=3, created=made).to_dict()))
    driven_by("codex")
    save_recipe(_recipe(version=3, created=made), str(tmp_path))
    assert _stamp(tmp_path, 3) is None


def test_a_number_clash_does_not_rename_the_author(tmp_path, driven_by):
    """Two computers gave two versions the same number.  The one written
    second takes the next number; each keeps its own author."""
    driven_by("grok")
    save_recipe(_recipe(version=2, created="2026-03-05T00:00:00+00:00"), str(tmp_path))
    mine = _recipe(version=2, created="2026-03-06T00:00:00+00:00", provenance={MADE_WITH_KEY: "codex"})
    (tmp_path / ".kiln_recipe.abc123.json").write_text(json.dumps(mine.to_dict()))
    driven_by("claude-code")
    save_recipe(mine, str(tmp_path))
    stamps = {
        json.loads(p.read_text())["created"]: (json.loads(p.read_text()).get("provenance") or {}).get(MADE_WITH_KEY)
        for p in tmp_path.glob(".kiln_recipe.v*.json")
    }
    assert stamps == {"2026-03-05T00:00:00+00:00": "grok", "2026-03-06T00:00:00+00:00": "codex"}


def test_a_word_off_the_list_in_a_kept_file_is_not_written_back(tmp_path, driven_by):
    made = "2026-03-07T00:00:00+00:00"
    odd = _recipe(created=made, provenance={MADE_WITH_KEY: "Dana's own agent <b>", "material": "PLA"}).to_dict()
    (tmp_path / ".kiln_recipe.v1.json").write_text(json.dumps(odd))
    driven_by("codex")
    save_recipe(_recipe(created=made, provenance=dict(odd["provenance"])), str(tmp_path))
    assert _kept(tmp_path, 1)["provenance"] == {"material": "PLA"}


def test_a_version_that_says_no_time_is_known_by_its_number(tmp_path, driven_by):
    driven_by("codex")
    save_recipe(_recipe(created=""), str(tmp_path))
    assert _stamp(tmp_path, 1) == "codex"
    driven_by("claude-code")
    save_recipe(_recipe(created=""), str(tmp_path))
    assert _stamp(tmp_path, 1) == "codex"

    by_hand = _recipe(version=2, created="").to_dict()
    (tmp_path / ".kiln_recipe.v2.json").write_text(json.dumps(by_hand))
    save_recipe(_recipe(version=2, created=""), str(tmp_path))
    assert _stamp(tmp_path, 2) is None

    save_recipe(_recipe(version=3, created=""), str(tmp_path))  # no file yet: this is the make
    assert _stamp(tmp_path, 3) == "claude-code"


def test_a_versions_own_file_is_read_before_the_current_recipe(tmp_path, driven_by):
    driven_by("codex")
    save_recipe(_recipe(), str(tmp_path))
    head = json.loads((tmp_path / ".kiln_recipe.json").read_text())
    head.pop("provenance", None)  # a copy of the head that lost what the version says
    (tmp_path / ".kiln_recipe.json").write_text(json.dumps(head))
    driven_by("claude-code")
    save_recipe(_recipe(), str(tmp_path))
    assert _stamp(tmp_path, 1) == "codex"
