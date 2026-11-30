"""Kiln's own slice of a known maker's filament is weighed by that maker's figure.

When the filament a slice is for names its maker (``Bambu PLA Basic``), the
density handed to the slicer is the maker's own, as Kiln's servers give it
(to the nearest 0.02 g/cm³).  A bare material, or no answer, keeps the
material's general figure exactly as before.  The slice never waits on it.
"""

from __future__ import annotations

from typing import Any

import pytest

from kiln import _pro_file_weight_bridge as bridge
from kiln.slicer_filament import SOURCE_DECLARED, resolve_slice_filament


@pytest.fixture
def asked(monkeypatch) -> list[dict[str, Any]]:
    import kiln.server as srv

    calls: list[dict[str, Any]] = []

    def answer(tool_name, _timeout=None, _asked_by_user=True, _feature=None, **kwargs):
        calls.append({"tool": tool_name, "timeout": _timeout, **kwargs})
        return {"success": True, "known": True, "density_g_cm3": 1.26}

    monkeypatch.setattr(srv, "_pro_api_call", answer)
    monkeypatch.setattr(bridge, "_service_down_until", 0.0)
    return calls


def test_a_named_makers_filament_slices_at_its_figure(asked):
    filament = resolve_slice_filament("Bambu PLA Basic")
    assert filament.density_g_per_cm3 == 1.26 and filament.source == SOURCE_DECLARED
    assert "maker's own figure" in filament.note
    (ask,) = asked
    assert ask["purpose"] == "slice" and ask["material"] == ["Bambu PLA Basic"] and ask["timeout"] == bridge.TIMEOUT_S


def test_a_bare_material_keeps_the_general_figure_and_asks_nothing(asked):
    from kiln.cost_estimator import BUILTIN_MATERIALS

    filament = resolve_slice_filament("PLA")
    assert filament.density_g_per_cm3 == BUILTIN_MATERIALS["PLA"].density_g_per_cm3 and asked == []


def test_no_answer_keeps_the_general_figure_exactly_as_before(monkeypatch):
    import kiln.server as srv
    from kiln.cost_estimator import BUILTIN_MATERIALS

    monkeypatch.setattr(bridge, "_service_down_until", 0.0)

    def silent(*_a, **_k):
        raise TimeoutError("timed out")

    monkeypatch.setattr(srv, "_pro_api_call", silent)
    first = resolve_slice_filament("Bambu PLA Basic")
    assert first.density_g_per_cm3 == BUILTIN_MATERIALS["PLA"].density_g_per_cm3
    assert "maker's own figure" not in first.note
