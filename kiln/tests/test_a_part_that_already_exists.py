"""An agent is told what to do with a part that already exists.

A person may arrive with a part designed in another app.  Every surface an
agent reads first says the same two sentences, read from ``kiln.front_door``:
the part is brought in, never made again, and Kiln's question tools answer for
a part designed anywhere.  The make story itself says what it said before, so
a surface that reads only that sentence is unchanged.
"""

from __future__ import annotations

import json
import types

import pytest

from kiln.front_door import (
    ANY_PART_LINE,
    BROUGHT_IN_LINE,
    FRONT_DOOR_LINE,
    MAKE_DOOR_TOOLS,
    front_door_line,
)

#: Consent must start within this many characters of the instructions.
SHOWN = 5000


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A signed-out install with one printer registered."""
    from kiln import server

    monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path))
    monkeypatch.delenv("KILN_LICENSE_KEY", raising=False)
    monkeypatch.setattr("kiln.terms.sync_to_account", lambda **k: None)
    monkeypatch.setattr(server, "_get_registry", lambda: types.SimpleNamespace(list_machines=lambda: ["garage"]))
    monkeypatch.setattr(server, "_marketplace_registry", types.SimpleNamespace(connected=[]))
    return server


class TestTheWords:
    def test_the_part_is_brought_in_through_a_real_make_door(self):
        assert "`import_external_mesh`" in BROUGHT_IN_LINE
        assert "import_external_mesh" in MAKE_DOOR_TOOLS
        assert "is not made again" in BROUGHT_IN_LINE
        assert "needs no goal first" in BROUGHT_IN_LINE
        assert "next version" in BROUGHT_IN_LINE

    @pytest.mark.parametrize("line", [BROUGHT_IN_LINE, ANY_PART_LINE])
    def test_no_app_is_named_and_the_prose_is_plain(self, line):
        lowered = line.lower()
        for name in ("blender", "fusion", "claude", "chatgpt", "gemini", "onshape", "solidworks"):
            assert name not in lowered, f"the sentence names no app: {name}"
        assert "—" not in line, "no em dashes in public prose"
        assert "first" not in ANY_PART_LINE.lower(), "it states a fact; it orders no call"

    def test_the_question_line_leaves_out_what_another_tool_already_does(self):
        lowered = ANY_PART_LINE.lower()
        assert "load" not in lowered and "strength" not in lowered and "hole" not in lowered

    def test_the_make_story_says_what_it_said_before(self):
        assert BROUGHT_IN_LINE not in FRONT_DOOR_LINE
        assert BROUGHT_IN_LINE not in front_door_line(True)
        assert BROUGHT_IN_LINE not in front_door_line(False)
        assert ANY_PART_LINE not in front_door_line(True)
        assert FRONT_DOOR_LINE.startswith("MAKE: a make starts with `design_session`")


class TestConnectInstructions:
    def test_the_brought_in_line_is_said_once_after_consent(self, install):
        text = install._build_instructions()
        assert text.count(BROUGHT_IN_LINE) == 1
        at = text.index(BROUGHT_IN_LINE)
        assert text.index("MAKE:") < text.index("CONSENT:") < at, "it must never push consent down"
        assert f"\n\n{BROUGHT_IN_LINE}\n\n" in text, "it is a paragraph of its own"

    def test_the_question_line_is_said_once_after_consent(self, install):
        text = install._build_instructions()
        assert text.count(ANY_PART_LINE) == 1
        assert text.index(ANY_PART_LINE) > text.index("CONSENT:"), "it must never push consent down"

    def test_consent_stays_above_the_cut(self, install):
        assert install._build_instructions().index("CONSENT:") < SHOWN

    def test_consent_stays_above_the_cut_on_an_install_without_the_front_door(self, install, monkeypatch):
        """The longest make paragraph: an install that has only the stub is
        also told which tool is the loop there."""
        monkeypatch.setattr("kiln.front_door.front_door_present", lambda mcp: False)
        text = install._build_instructions()
        assert BROUGHT_IN_LINE in text
        assert text.index("CONSENT:") < SHOWN

    def test_what_a_client_reads_before_the_built_instructions_says_it_too(self, install):
        """The text a client is handed at the handshake, before the server
        has built its own, carries the make story and the same sentence."""
        said = install.mcp.instructions or ""
        assert FRONT_DOOR_LINE in said
        assert BROUGHT_IN_LINE in said


class TestTheMaps:
    def test_get_started_says_both(self, install):
        gs = next(t.fn for t in install.mcp._tool_manager.list_tools() if t.name == "get_started")
        said = json.dumps(gs())
        assert json.dumps(BROUGHT_IN_LINE)[1:-1] in said
        assert json.dumps(ANY_PART_LINE)[1:-1] in said

    def test_the_skill_manifest_rules_say_what_kiln_answers_for_any_part(self):
        """The rule sits right after the one it qualifies.  The brought-in
        sentence is not a rule: an install's instructions carry the rules,
        and it is already said there, in its own paragraph after consent."""
        from kiln.skill_manifest import SkillManifest

        rules = SkillManifest().agent_rules
        assert rules.count(ANY_PART_LINE) == 1 and BROUGHT_IN_LINE not in rules
        first = next(i for i, rule in enumerate(rules) if rule.startswith("Use design_session("))
        assert rules.index(ANY_PART_LINE) == first + 1
