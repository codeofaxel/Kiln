"""Every cost Kiln works out reads one electricity price and one printer draw.

``kiln.cost_estimator`` holds both.  Two answers about one print agree on what
its electricity cost, and no tool, command or function types a number of its
own as the default for either.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from kiln.cost_estimator import PRINTER_WATTS, USD_PER_KWH

SRC = Path(__file__).resolve().parents[1] / "src" / "kiln"
_NAMES = ("electricity_rate", "printer_wattage")
_OPTIONS = ("--electricity-rate", "--printer-wattage")


def test_the_report_and_the_cost_tools_agree_on_ten_hours():
    from kiln.cost_estimator import CostEstimator
    from kiln.print_figures import electricity_usd

    seconds = 10 * 3600
    priced = CostEstimator().estimate_from_length(1000.0, "PLA", estimated_time_seconds=seconds)

    assert electricity_usd(seconds) == pytest.approx(PRINTER_WATTS / 1000 * 10 * USD_PER_KWH)
    assert priced.electricity_cost_usd == pytest.approx(electricity_usd(seconds), abs=0.005)


def test_the_report_says_whose_price_it_is():
    from kiln import print_figures

    source = Path(print_figures.__file__).read_text(encoding="utf-8")
    assert "(electricity at the US average, about ${USD_PER_KWH:.2f} per kWh; yours may differ)" in source


def _typed_defaults(source: str) -> list[int]:
    """The lines that type a number as the default for either."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [*node.args.posonlyargs, *node.args.args]
            pairs = list(zip(args[len(args) - len(node.args.defaults):], node.args.defaults, strict=True))
            pairs += [(a, d) for a, d in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True) if d is not None]
            lines += [d.lineno for a, d in pairs if a.arg.startswith(_NAMES) and isinstance(d, ast.Constant) and d.value is not None]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id.startswith(_NAMES) and isinstance(node.value, ast.Constant):
                lines.append(node.value.lineno)
        elif isinstance(node, ast.Call) and node.args and getattr(node.args[0], "value", None) in _OPTIONS:
            lines += [k.value.lineno for k in node.keywords if k.arg == "default" and isinstance(k.value, ast.Constant)]
    return lines


def test_nothing_types_its_own():
    typed = {
        path.relative_to(SRC).as_posix(): lines
        for path in sorted(SRC.rglob("*.py")) if (lines := _typed_defaults(path.read_text(encoding="utf-8")))
    }
    assert not typed, f"read kiln.cost_estimator's USD_PER_KWH and PRINTER_WATTS instead: {typed}"


def test_the_reader_can_fail():
    assert _typed_defaults("def f(electricity_rate: float = 0.3): ...") == [1]
    assert _typed_defaults("def f(*, printer_wattage=200): ...") == [1]
    assert _typed_defaults("@click.option('--electricity-rate', default=0.2)\ndef f(): ...") == [1]
    assert _typed_defaults("def f(electricity_rate=USD_PER_KWH): ...") == []
