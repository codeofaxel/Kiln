"""A line of OpenSCAD's own settings is read once, however many it holds."""

from __future__ import annotations

import time

import pytest

from kiln.parametric import _SPECIAL_ONLY_RE, parse_openscad_parameters


@pytest.mark.parametrize("line", ["$fn = 64;", "$fn=64; $fa = 2;", "$fs=  0.4 ; // smooth"])
def test_a_line_of_settings_is_still_one(line: str) -> None:
    assert _SPECIAL_ONLY_RE.match(line)


@pytest.mark.parametrize("line", ["$fn = 64; cube(3);", "size = 4;", "$fn = ;x", "$fn;"])
def test_any_other_line_is_not(line: str) -> None:
    assert not _SPECIAL_ONLY_RE.match(line)


def test_a_line_that_repeats_a_setting_comes_back_at_once() -> None:
    line = "$x = a;" * 26 + "!"
    started = time.process_time()
    parse_openscad_parameters(line + "\nsize = 4;\n")
    assert time.process_time() - started < 1.0
