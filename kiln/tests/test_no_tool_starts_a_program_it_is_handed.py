"""No tool that slices starts a program it is handed as the slicer.

Every one of them is called with a program that is not a slicer Kiln finds on
this computer, one that leaves a mark the moment it is started, even to be
asked its version.  Each says so with nothing started, made, sent, queued or
asked about, and saves nothing.
"""

from __future__ import annotations

import pytest

from kiln import slicer as sl
from kiln.cli import config
from tests._approval_bench import refusal_code
from tests._slicing_doors_bench import CALLS, nothing_was_done, open_doors
from tests.test_every_slicing_tool_takes_the_slicer import OLDER_NAME
from tests.test_the_persons_slicer import computer, person  # noqa: F401 -- fixtures

#: What asks a program its version, before the computer fixture stands in for it.
_ASKS_ITS_VERSION = sl._get_version

#: By ``slicer`` only a slicer Kiln finds itself, whatever a file is named; by
#: the older ``slicer_path`` also a copy named as one, and this is not.
HANDED = [(door, "slicer", "OrcaSlicer") for door in CALLS] + [(door, "slicer_path", "run") for door in sorted(OLDER_NAME)]


@pytest.mark.parametrize(("door", "argument", "named"), HANDED)
def test_a_program_handed_to_it_as_the_slicer_is_never_started(
    monkeypatch, tmp_path, computer, door, argument, named,  # noqa: F811
):
    computer("PrusaSlicer", "OrcaSlicer")
    at = open_doors(monkeypatch, tmp_path, computer)
    monkeypatch.setattr(sl, "_get_version", _ASKS_ITS_VERSION)
    mark, program = tmp_path / "it ran", tmp_path / "downloads" / named
    program.parent.mkdir()
    program.write_text(f"#!/bin/sh\n: > '{mark}'\necho OrcaSlicer-2.3.2\n")
    program.chmod(0o755)

    out = at.call(door, **at.shown(door), **{argument: str(program)})

    assert not mark.exists(), "it was started"
    assert not out.get("success") and refusal_code(out) == "SLICER_NOT_FOUND", out
    assert "kiln slicer" in out["agent_hint"], "how the person does it themselves is for the agent"
    assert not any(vars(nothing_was_done(at)).values())
    assert not config.get_config_path().exists(), "it was saved"
