"""From a terminal, `default` reaches the printer Kiln renamed from it, and no other."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from kiln.cli.config import load_printer_config


def _saved(tmp_path: Path, printers: dict, *, active: str, named: str | None) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"active_printer": active, "printers": printers}), encoding="utf-8")
    if named is not None:
        (tmp_path / "printer_named.json").write_text(json.dumps({"name": named}), encoding="utf-8")
    return path


TWO = {
    "garage_k2": {"type": "moonraker", "host": "http://10.0.0.5"},
    "office_mk4": {"type": "prusalink", "host": "http://10.0.0.6", "api_key": "k"},
}


def test_the_word_reaches_the_printer_that_was_renamed_from_it(tmp_path, monkeypatch):
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    path = _saved(tmp_path, TWO, active="office_mk4", named="garage_k2")
    assert load_printer_config("default", config_path=path)["name"] == "garage_k2"
    assert load_printer_config("Default", config_path=path)["name"] == "garage_k2"


def test_the_word_never_reaches_another_printer(tmp_path, monkeypatch):
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    for named in (None, "sold_long_ago"):
        path = _saved(tmp_path, TWO, active="office_mk4", named=named)
        with pytest.raises(ValueError):
            load_printer_config("default", config_path=path)


def test_a_printer_still_saved_under_the_word_is_the_one_it_names(tmp_path, monkeypatch):
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    printers = {**TWO, "default": {"type": "moonraker", "host": "http://10.0.0.7"}}
    path = _saved(tmp_path, printers, active="office_mk4", named="garage_k2")
    assert load_printer_config("default", config_path=path)["host"].endswith("10.0.0.7")
