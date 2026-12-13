"""``check_material_environment`` asks Kiln's servers whether a material suits
where a part will live, and relays the answer.

Coverage, with the servers stood in (public tests cannot import kiln-pro):

* what is sent: the material and the sentence, as the person's own ask;
* an answer is relayed key for key, with the pointer to the per-reagent door;
* the plan a chemical verdict is part of is said once in a reply;
* a material Kiln does not rate is said, and judges nothing;
* a request the check cannot read is refused before anything is asked;
* a call that got no answer (offline, signed out, the servers silent, a
  refusal) is worded in the shared voice, says why, and carries no verdict;
* an answer with no verdict in it is a miss, never a pass.
"""

from __future__ import annotations

import errno
import sys
import urllib.error
from typing import Any

import pytest

from kiln import _pro_environment_bridge as bridge
from tests._plan_callers import free_caller  # noqa: F401 -- a fixture

#: The pointer names the plan to a caller whose plan does not include it.
pytestmark = pytest.mark.usefixtures("free_caller")


class _FakeMCP:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, *a, **k):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture(autouse=True)
def _plain_install(monkeypatch):
    """No kiln-pro on this machine, whatever the test runner has on its path."""
    monkeypatch.setattr(bridge, "_local", lambda material, environment: bridge._NOT_HERE)
    monkeypatch.delitem(sys.modules, "kiln_pro", raising=False)


@pytest.fixture
def door():
    from kiln.plugins.design_tools import plugin

    mcp = _FakeMCP()
    plugin.register(mcp)
    return mcp.tools["check_material_environment"]


@pytest.fixture
def served(monkeypatch):
    import kiln.server as srv

    calls: list[tuple[str, dict, dict]] = []
    answers: list[Any] = []

    def fake(tool_name, _timeout=None, _asked_by_user=True, _feature=None, **kwargs):
        calls.append((tool_name, kwargs, {"asked_by_user": _asked_by_user, "feature": _feature}))
        answer = answers.pop(0) if answers else {}
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(srv, "_pro_api_call", fake)
    return calls, answers


WARNED = {
    "success": True, "known": True, "material": "nylon", "environment": "wiped with bleach",
    "per_category_ratings": {"chemicals_chlorine_bleach": "avoid"},
    "warnings": ["chemicals_chlorine_bleach rating is 'avoid', which is not suitable."],
    "overall_verdict": "not_recommended", "upgrade_hint": "",
}
NOT_JUDGED = {
    "success": True, "known": True, "material": "pp", "environment": "holds vinegar",
    "per_category_ratings": {"chemicals_acids": "no_warning_on_file"},
    "warnings": ["Kiln has no warning on file for vinegar on pp. The verdict for vinegar is part of Kiln Business: https://kiln3d.com/pricing"],
    "overall_verdict": "conditional", "upgrade_hint": "",
    "chemical_verdicts_gated": {"classes": ["acids"], "required_tier": "business", "upgrade_url": "https://kiln3d.com/pricing"},
}


class TestWhatIsSent:
    def test_the_material_and_the_sentence_as_the_persons_own_ask(self, door, served):
        calls, answers = served
        answers.append(WARNED)
        door(material="nylon", environment="wiped with bleach")
        assert calls == [(
            "environment_check",
            {"material": "nylon", "environment": "wiped with bleach"},
            {"asked_by_user": True, "feature": bridge.SIGN_IN_NAME},
        )]

    @pytest.mark.parametrize("material, environment", [("", "sun"), ("x" * 65, "sun"), ("petg", "y" * 2001), ("petg", 7)])
    def test_a_request_the_check_cannot_read_asks_nothing(self, door, served, material, environment):
        calls, _ = served
        out = door(material=material, environment=environment)
        assert calls == []
        assert out["success"] is False and out["code"] == "INVALID_INPUT"
        assert "x" * 65 not in out["error"] and "y" * 30 not in out["error"]


class TestWhatIsRelayed:
    @pytest.mark.parametrize("answer", [WARNED, NOT_JUDGED])
    def test_the_answer_key_for_key(self, door, served, answer):
        _, answers = served
        answers.append(dict(answer))
        out = door(material=answer["material"], environment=answer["environment"])
        assert out["success"] is True and "known" not in out
        for key in bridge.REPLY_KEYS:
            assert out.get(key) == answer.get(key), key
        assert "check_chemical_resistance" in out["cited_chemical_resistance"]

    def test_nothing_else_an_answer_carries_travels_on(self, door, served):
        _, answers = served
        answers.append({**WARNED, "extra": "x", "status": "ok"})
        out = door(material="nylon", environment="wiped with bleach")
        assert "extra" not in out and "status" not in out

    def test_the_plan_is_said_once_when_the_answer_says_it(self, door, served):
        _, answers = served
        answers.append(dict(NOT_JUDGED))
        out = door(material="pp", environment="holds vinegar")
        assert "Kiln Business" not in out["cited_chemical_resistance"]
        assert "pricing" not in out["cited_chemical_resistance"]

    def test_the_pointer_names_the_plan_when_the_answer_did_not(self, door, served):
        _, answers = served
        answers.append(dict(WARNED))
        out = door(material="nylon", environment="wiped with bleach")
        assert "Kiln Business" in out["cited_chemical_resistance"]

    def test_a_material_kiln_does_not_rate_is_said_and_judges_nothing(self, door, served):
        _, answers = served
        answers.append({"success": True, "known": False})
        out = door(material="unobtanium", environment="outdoor sun")
        assert out["success"] is False and "unobtanium" in out["error"]
        assert "overall_verdict" not in out

    def test_the_servers_own_refusal_of_a_request_is_relayed(self, door, served):
        _, answers = served
        answers.append({"success": False, "code": "INVALID_INPUT", "error": "A material name is at most 64 characters."})
        out = door(material="petg", environment="sun")
        assert out == {"success": False, "code": "INVALID_INPUT", "error": "A material name is at most 64 characters."}


def _offline() -> BaseException:
    return urllib.error.URLError(OSError(errno.ENETUNREACH, "Network is unreachable"))


class TestAMissIsSaid:
    @pytest.mark.parametrize(
        "answer, why",
        [
            (_offline(), "offline"),
            ({"success": False, "code": "KILN_ACCOUNT_NOT_PAIRED", "error": "sign in"}, "signed_out"),
            ({"success": False, "code": "SERVER_UNREACHABLE", "error": "no answer"}, "unanswered"),
            ({"success": False, "code": "RATE_LIMITED", "error": "Too many requests right now."}, "refused"),
        ],
    )
    def test_each_cause_is_worded_and_carries_no_verdict(self, door, served, monkeypatch, answer, why):
        from kiln import served_answer

        monkeypatch.setattr(served_answer, "_route_to", lambda host: False)
        _, answers = served
        answers.append(answer)
        out = door(material="pp", environment="holds vinegar")
        assert out["success"] is False and out["checked"] is False
        assert out["code"] == "ENVIRONMENT_CHECK_UNAVAILABLE" and out["why"] == why
        assert out["retryable"] is (why in ("offline", "unanswered"))
        assert "overall_verdict" not in out and "per_category_ratings" not in out and "warnings" not in out
        assert "treat the part as unchecked for that environment, never as recommended" in out["error"]

    @pytest.mark.parametrize(
        "answer",
        [
            {},
            {"success": True},
            {"success": True, "known": True},
            {"success": True, "known": True, "per_category_ratings": {}, "warnings": [], "overall_verdict": "fine"},
            {"success": True, "known": True, "per_category_ratings": [], "warnings": [], "overall_verdict": "recommended"},
            "recommended",
            None,
        ],
    )
    def test_an_answer_with_no_verdict_in_it_is_a_miss_never_a_pass(self, door, served, answer):
        _, answers = served
        answers.append(answer)
        out = door(material="pp", environment="holds vinegar")
        assert out["success"] is False and out["checked"] is False
        assert "overall_verdict" not in out

    def test_a_miss_still_answers_the_rule_check_its_own_way(self, door, served):
        """The rule check is another ask; with no environment answer the
        reply is the environment miss and nothing is called met."""
        _, answers = served
        answers.append({"success": False, "code": "SERVER_UNREACHABLE", "error": "no answer"})
        out = door(material="abs", environment="indoors", requirements=["rohs"])
        assert out["success"] is False and "rule_checks" not in out


class TestTheRoster:
    def test_the_courier_is_a_hosted_door_that_words_its_misses(self):
        from kiln.served_answer import HOSTED_DOORS

        how, what = HOSTED_DOORS["kiln._pro_environment_bridge"]
        assert how == "served_answer" and "never that it is recommended" in what

    def test_public_kiln_holds_no_environment_table(self):
        from pathlib import Path

        import kiln

        data = Path(kiln.__file__).parent / "data"
        assert not list(data.rglob("environment_compatibility*.json"))
