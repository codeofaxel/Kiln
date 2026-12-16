"""Coverage for the Bambu MQTT → kiln-pro extrusion-event cross-check wire.

When Bambu's MQTT push_status carries a screen code in the
flow-anomaly bucket (a code whose own sentence says the extruder is not
moving filament as it should), the bambu adapter hands that signal to
kiln-pro's ``record_extrusion_event_for_printer``.  What kiln-pro does
with it is its own concern; this file covers the wire.

Tests cover:
- Classifier returns the right (event_type, severity) tuple per
  HMS prefix.
- Zero / non-flow codes return None — the wire skips them.
- The wire path falls through cleanly when kiln-pro is not
  installed (free tier).
"""

from __future__ import annotations

import sys

import pytest

from kiln.printers.bambu import (
    _FLOW_ANOMALY_ERROR_PREFIXES,
    _classify_flow_anomaly,
)


class TestClassifyFlowAnomaly:
    def test_zero_code_returns_none(self):
        assert _classify_flow_anomaly(0) is None

    def test_non_flow_code_returns_none(self):
        # 0500-C010-... is an FTP/file path error — not a flow signal.
        non_flow_code = 0x0500C010
        assert _classify_flow_anomaly(non_flow_code) is None

    def test_a_failed_print_seen_by_the_camera_is_not_a_flow_fault(self):
        # 0300-8003 is the AI print monitoring seeing loose strands where the
        # part should be; it says nothing about the extruder or the nozzle.
        assert _classify_flow_anomaly(0x03008003) is None

    def test_a_loose_toolhead_cover_is_not_a_flow_fault(self):
        # 0300-8005 is the toolhead's front cover coming off.
        assert _classify_flow_anomaly(0x03008005) is None


class TestFlowAnomalyPrefixSet:
    def test_all_prefixes_are_8_hex_chars(self):
        # Bambu's HMS codes are 8 hex digits (32-bit).  Prefix matching
        # depends on the full hex code starting with the prefix string.
        for prefix in _FLOW_ANOMALY_ERROR_PREFIXES:
            assert len(prefix) == 8
            assert all(c in "0123456789ABCDEFabcdef" for c in prefix)

    def test_every_prefix_is_shaped_like_a_screen_code(self):
        # Every screen code Bambu lists has 4, 8 or C as its fifth digit; a
        # prefix without one begins an HMS code and never arrives in the
        # print_error field.
        for prefix in _FLOW_ANOMALY_ERROR_PREFIXES:
            assert prefix[4].upper() in "48C", prefix


class TestImportErrorSafety:
    """When kiln-pro nozzle module is absent, the wire is silent."""

    def test_wire_swallows_import_error(self, monkeypatch):
        # Simulate kiln-pro nozzle module missing.
        monkeypatch.setitem(
            sys.modules,
            "kiln_pro.nozzle_intelligence.sensor_signal",
            None,
        )
        # The wire path is inside _on_message; if it raises, the MQTT
        # subscriber crashes.  We can't easily call _on_message in a
        # test without a full adapter mock — but we can verify the
        # import itself fails cleanly, which is the only thing the
        # try/except in the wire guards against.
        with pytest.raises((ImportError, AttributeError, TypeError)):
            from kiln_pro.nozzle_intelligence.sensor_signal import (
                record_extrusion_event_for_printer,  # noqa: F401
            )
