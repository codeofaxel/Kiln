"""A mailed price is for one country, and Kiln asks which.

Every door that prices or times a mailed print (the ``fulfillment_quote``,
``compare_print_options`` and ``estimate_timeline`` tools; ``kiln order
quote``, ``kiln order timeline`` and ``kiln compare-cost``) answers a call
that names no country with the question, code ``COUNTRY_NEEDED``, before the
model is read, turned or sent.  Checked on a plain install signed out, signed
in and offline, and where the order service is installed.  A price or a
timeline the terminal prints says which country it is for.  A price comes
only from the print service's own quote: no tool and no command estimates one.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from tests import _order_service as order_service
from tests._models_stand import TETRAHEDRON_STL, models_stand  # noqa: F401 -- fixture, autouse
from tests._signed_in import sign_in

QUESTION = "Which country should it ship to? The price depends on it."

#: What a print service's quote carries, as the doors read it.
_QUOTE = {
    "quote_id": "q-1", "provider": "craftcloud", "material": "PLA", "quantity": 1, "unit_price": 10.99,
    "total_price": 10.99, "currency": "USD", "lead_time_days": 5,
    "shipping_options": [{"id": "s-1", "name": "Standard", "price": 13.03}],
}


@pytest.fixture(params=["signed out", "signed in", "offline"])
def plain_install(request, monkeypatch, tmp_path) -> list[str]:
    """No order service, in each state a person's install is in.  Returns the
    addresses the install asked."""
    import httpx

    order_service.remove(monkeypatch)
    monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path / "home"))
    if request.param != "signed out":
        sign_in(monkeypatch, tmp_path)
    asked: list[str] = []

    def _send(method: str, url: str, **_kw: Any) -> Any:
        asked.append(url)
        raise httpx.ConnectError("no route to host") if request.param == "offline" else AssertionError(url)

    monkeypatch.setattr(httpx, "request", _send)
    return asked


@pytest.fixture
def unread(monkeypatch) -> None:
    """The model may not be sized, turned or read."""
    from kiln import arrival, fulfillment_service
    from kiln.plugins import fulfillment_tools

    def _touched(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the model was read before the country was known")

    monkeypatch.setattr(arrival, "size_not_chosen", _touched)
    monkeypatch.setattr(fulfillment_service, "file_to_price", _touched)
    monkeypatch.setattr(fulfillment_tools, "file_to_price", _touched)
    monkeypatch.setattr(fulfillment_tools, "_size_not_chosen", _touched)


@pytest.fixture
def model(tmp_path) -> str:
    path = tmp_path / "part.stl"
    path.write_bytes(TETRAHEDRON_STL)
    return str(path)


def _call(name: str, **args: Any) -> dict[str, Any]:
    """A registered tool, called the way an AI app calls it."""
    from kiln import server

    reply = asyncio.run(server.mcp.call_tool(name, args))
    content = getattr(reply, "content", None) or (reply[0] if isinstance(reply, tuple) else reply)
    return json.loads(content[0].text)


def _terminal(*args: str, typed: str | None = None, at_terminal: bool = False, monkeypatch=None) -> Any:
    from kiln.cli import main as cli_main

    if at_terminal:
        monkeypatch.setattr(cli_main, "_sharing_confirmable", lambda: True)
    return CliRunner().invoke(cli_main.cli, list(args), input=typed)


def _served_quotes(monkeypatch) -> list[str]:
    """Kiln's servers answer every quote; returns the countries they were asked for."""
    from kiln import _pro_order_bridge as bridge

    countries: list[str] = []

    def _quote(_file, _material, _quantity=1, shipping_country="", **_kw):
        countries.append(shipping_country)
        return bridge.Answer(body={"success": True, "quote": dict(_QUOTE)})

    monkeypatch.setattr(bridge, "quote", _quote)
    return countries


def _question_of(reply: dict[str, Any]) -> None:
    assert reply["success"] is False, reply
    assert reply["error"]["code"] == "COUNTRY_NEEDED"
    assert reply["error"]["message"] == QUESTION


class TestTheTools:
    @pytest.mark.parametrize("country", [None, "", "  "])
    def test_a_quote_with_no_country_is_the_question_and_nothing_is_read_or_sent(
        self, plain_install, unread, model, country,
    ):
        given = {} if country is None else {"shipping_country": country}
        _question_of(_call("fulfillment_quote", file_path=model, material_id="pla", **given))
        assert plain_install == []

    def test_an_installed_order_service_is_not_asked_either(self, monkeypatch, unread, model):
        from kiln import server

        order_service.provide(monkeypatch)
        monkeypatch.setattr(server, "_get_fulfillment", lambda: pytest.fail("the print service was asked"))
        _question_of(_call("fulfillment_quote", file_path=model, material_id="pla"))

    def test_a_country_given_in_any_case_reaches_the_servers_as_its_code(self, monkeypatch, plain_install, model):
        countries = _served_quotes(monkeypatch)
        reply = _call("fulfillment_quote", file_path=model, material_id="pla", shipping_country=" de ")
        assert reply["success"] is True, reply
        assert countries == ["DE"]

    def test_a_comparison_answers_the_local_cost_and_asks_for_the_mailed_half(
        self, monkeypatch, plain_install, unread, model,
    ):
        from kiln import server

        local = MagicMock()
        local.to_dict.return_value = {"total_cost_usd": 1.5, "warnings": []}
        monkeypatch.setattr(server, "_get_cost_estimator", lambda: MagicMock(estimate_from_file=lambda *a, **k: local))
        reply = _call("compare_print_options", file_path=model, fulfillment_material_id="pla")
        assert reply["success"] is True
        assert reply["local"]["available"] is True and reply["local"]["estimate"]["total_cost_usd"] == 1.5
        assert reply["fulfillment"] == {
            "available": False, "quote": None, "error": QUESTION, "code": "COUNTRY_NEEDED",
        }
        nobody_asked_to_mail = _call("compare_print_options", file_path=model)
        assert nobody_asked_to_mail["fulfillment"] == {"available": False, "quote": None, "error": None}
        assert plain_install == []

    def test_the_comparison_says_which_country_its_mailed_price_is_for(self, monkeypatch, model):
        order_service.remove(monkeypatch)
        countries = _served_quotes(monkeypatch)
        reply = _call("compare_print_options", file_path=model, fulfillment_material_id="pla", shipping_country="de")
        assert reply["fulfillment"]["available"] is True, reply["fulfillment"]
        assert reply["fulfillment"]["shipping_country"] == "DE"
        assert countries == ["DE"]

    def test_a_timeline_with_neither_shipping_days_nor_a_country_is_the_question(self, plain_install):
        _question_of(_call("estimate_timeline", technology="FDM"))

    def test_a_timeline_names_its_country_and_needs_none_with_a_quotes_shipping_days(self, plain_install):
        assert _call("estimate_timeline", technology="FDM", country="de")["timeline"]["country"] == "DE"
        assert _call("estimate_timeline", technology="FDM", shipping_days=3)["success"] is True

    def test_no_tool_that_takes_a_country_picks_one_or_requires_it(self):
        from kiln import server
        from kiln.mcp_compat import tool_input_schema

        doors = {}
        for tool in asyncio.run(server.mcp.list_tools()):
            schema = tool_input_schema(tool)
            for name, spec in (schema.get("properties") or {}).items():
                if name in ("country", "shipping_country"):
                    doors[f"{tool.name}.{name}"] = (spec.get("default"), name in (schema.get("required") or []))
        assert {"fulfillment_quote.shipping_country", "compare_print_options.shipping_country",
                "estimate_timeline.country"} <= set(doors)
        assert {door: said for door, said in doors.items() if said != ("", False)} == {}


class TestTheBridge:
    def test_the_bridge_sends_nothing_without_a_country(self, plain_install, model):
        from kiln import _pro_order_bridge as bridge

        answer = bridge.quote(model, "pla")
        assert (answer.miss.code, answer.said) == ("COUNTRY_NEEDED", QUESTION)
        assert plain_install == []

    def test_the_terminals_provider_raises_the_question_never_a_us_price(self, plain_install, model):
        from kiln import _pro_order_bridge as bridge

        request = SimpleNamespace(file_path=model, material_id="pla", quantity=1, shipping_country="")
        with pytest.raises(bridge.ServedRefusal) as refused:
            bridge.ServedProvider().get_quote(request)
        assert str(refused.value) == QUESTION and refused.value.code == "COUNTRY_NEEDED"
        assert plain_install == []

    def test_the_servers_own_question_is_passed_on_as_written(self, monkeypatch, tmp_path, model):
        import httpx

        order_service.remove(monkeypatch)
        monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path / "home"))
        sign_in(monkeypatch, tmp_path)
        body = {"success": False, "code": "COUNTRY_NEEDED", "error": QUESTION}
        monkeypatch.setattr(httpx, "request", lambda *a, **k: SimpleNamespace(status_code=400, json=lambda: body))
        _question_of(_call("fulfillment_quote", file_path=model, material_id="pla", shipping_country="DE"))


class TestTheTerminal:
    @pytest.mark.parametrize("command", [
        ["order", "quote", "{model}", "-m", "pla"], ["order", "timeline", "FDM"],
    ], ids=["quote", "timeline"])
    def test_a_script_is_refused_with_the_question(self, plain_install, unread, model, command):
        argv = [part.format(model=model) for part in command]
        out = _terminal(*argv, "--json")
        assert out.exit_code == 1, out.output
        assert json.loads(out.output)["error"] == {"code": "COUNTRY_NEEDED", "message": QUESTION}
        said = _terminal(*argv)
        assert said.exit_code == 1 and QUESTION in " ".join(said.output.split())
        assert "`--country DE`" in said.output
        assert plain_install == []

    def test_a_person_at_the_terminal_is_asked_and_the_price_names_their_country(
        self, monkeypatch, plain_install, model,
    ):
        countries = _served_quotes(monkeypatch)
        out = _terminal(
            "order", "quote", model, "-m", "pla", typed="Germany\nde\n", at_terminal=True, monkeypatch=monkeypatch,
        )
        assert out.exit_code == 0, out.output
        assert out.output.startswith(QUESTION)
        assert "Type the country's two-letter code, like US or DE." in out.output
        assert countries == ["DE"]
        assert "Ships to" in out.output and "DE" in out.output.split("Ships to", 1)[1].splitlines()[0]

    def test_a_country_on_the_command_line_is_not_asked_again(self, monkeypatch, plain_install, model):
        countries = _served_quotes(monkeypatch)
        out = _terminal("order", "quote", model, "-m", "pla", "--country", "gb", "--json",
                        at_terminal=True, monkeypatch=monkeypatch)
        assert out.exit_code == 0, out.output
        assert QUESTION not in out.output and countries == ["GB"]
        assert json.loads(out.output)["data"]["quote"]["shipping_country"] == "GB"

    def test_a_timeline_asks_too_and_names_the_country(self, monkeypatch, plain_install):
        out = _terminal("order", "timeline", "FDM", typed="au\n", at_terminal=True, monkeypatch=monkeypatch)
        assert out.exit_code == 0, out.output
        assert out.output.startswith(QUESTION) and "Ships to: AU" in out.output
        quoted = _terminal("order", "timeline", "FDM", "--shipping-days", "4", at_terminal=True, monkeypatch=monkeypatch)
        assert quoted.exit_code == 0, quoted.output
        assert QUESTION not in quoted.output and "Ships to" not in quoted.output

    def test_compare_cost_keeps_the_local_cost_and_asks_for_the_mailed_half(self, monkeypatch, plain_install, unread, model):
        local = MagicMock()
        local.to_dict.return_value = {"material": "PLA", "total_cost_usd": 1.5}
        monkeypatch.setattr("kiln.cost_estimator.CostEstimator", lambda: MagicMock(estimate_from_file=lambda *a, **k: local))
        monkeypatch.setattr("kiln._pro_cost_bridge.attach_cost_intelligence", lambda *a, **k: None)
        out = _terminal("compare-cost", model, "--fulfillment-material", "pla", "--json")
        assert out.exit_code == 0, out.output
        data = json.loads(out.output)["data"]
        assert data["local"]["available"] is True
        assert data["fulfillment"] == {"available": False, "error": QUESTION, "code": "COUNTRY_NEEDED"}
        assert plain_install == []

    def test_compare_cost_prints_the_country_its_price_is_for(self, monkeypatch, plain_install, model):
        countries = _served_quotes(monkeypatch)
        out = _terminal("compare-cost", model, "--fulfillment-material", "a0000000-0000-0000-0000-000000000001",
                        typed="fr\n", at_terminal=True, monkeypatch=monkeypatch)
        assert out.exit_code == 0, out.output
        assert countries == ["FR"] and "Ships to:   FR" in out.output

    @pytest.mark.parametrize("rich", [True, False])
    def test_a_price_says_its_country_in_both_layouts(self, monkeypatch, rich):
        from kiln.cli import output

        monkeypatch.setattr(output, "RICH_AVAILABLE", rich and output.RICH_AVAILABLE)
        said = output.format_quote({**_QUOTE, "shipping_country": "DE"})
        assert "DE" in said.split("Ships to", 1)[1].splitlines()[0]


class TestNoPriceIsGuessed:
    def test_the_old_estimating_tool_points_at_the_print_services_quote(self):
        from kiln import server

        with pytest.raises(RuntimeError) as told:
            asyncio.run(server.mcp._tool_manager.call_tool("estimate_price", {"technology": "FDM", "volume_cm3": 10}))
        assert str(told.value) == (
            "The estimate_price tool was removed from Kiln. Call fulfillment_quote instead. A price comes from "
            "the print service, for the person's own file and the country it ships to."
        )

    def test_the_terminal_has_no_command_that_estimates_a_price(self):
        from kiln.cli.main import order

        assert "estimate" not in order.commands
        out = _terminal("order", "estimate", "FDM", "--volume", "10")
        assert out.exit_code == 2 and "$" not in out.output

    def test_the_first_steps_name_a_price_only_at_the_quote(self):
        from kiln.consumer import get_onboarding

        steps = get_onboarding().to_dict()["steps"]
        assert [s["tool"] for s in steps if "pric" in f"{s['title']} {s['description']}".lower()] == ["fulfillment_quote"]
        assert [s["step"] for s in steps] == list(range(1, len(steps) + 1))


def test_the_first_steps_kiln_teaches_name_the_country():
    from kiln.consumer import get_onboarding
    from kiln.skill_manifest import generate_manifest

    quoting = [step for step in get_onboarding().to_dict()["steps"] if step["tool"] == "fulfillment_quote"]
    assert quoting and all("shipping_country" in step["example"] for step in quoting)
    taught = [line for line in json.dumps(generate_manifest().to_dict()).split('", "') if line.startswith("fulfillment_quote(")]
    assert taught and all("shipping_country" in line for line in taught), taught


def test_the_module_that_words_ordering_is_the_only_home_of_the_question():
    import kiln

    root = Path(kiln.__file__).parent
    homes = [str(p.relative_to(root)) for p in root.rglob("*.py") if QUESTION in p.read_text(encoding="utf-8")]
    assert homes == ["fulfillment_service.py"]
