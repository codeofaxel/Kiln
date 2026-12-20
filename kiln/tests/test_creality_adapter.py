"""Tests for the Creality brand adapter."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from kiln.printers.base import PrinterError, PrinterStatus
from kiln.printers.creality import (
    CrealityAdapter,
    _candidate_moonraker_urls,
    diagnose_creality_moonraker,
)


def _ok_response(payload: dict) -> MagicMock:
    response = MagicMock()
    response.ok = True
    response.status_code = 200
    response.json.return_value = payload
    return response


class TestCandidateMoonrakerUrls:
    def test_bare_host_tries_creality_moonraker_ports(self) -> None:
        assert _candidate_moonraker_urls("k1-max.local") == [
            "http://k1-max.local:7125",
            "http://k1-max.local:80",
            "http://k1-max.local:4408",
        ]

    def test_explicit_port_stays_exact(self) -> None:
        assert _candidate_moonraker_urls("http://192.168.1.55:7125") == [
            "http://192.168.1.55:7125"
        ]

    def test_scheme_without_port_adds_candidates(self) -> None:
        assert _candidate_moonraker_urls("http://192.168.1.55") == [
            "http://192.168.1.55",
            "http://192.168.1.55:7125",
            "http://192.168.1.55:80",
            "http://192.168.1.55:4408",
        ]


class TestCrealityAdapter:
    def test_resolves_bare_host_to_moonraker_port(self) -> None:
        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value = _ok_response({"result": {"klippy_state": "ready"}})

            adapter = CrealityAdapter("k1-max.local", timeout=5, retries=1)

        assert adapter.name == "creality"
        assert adapter.moonraker_url == "http://k1-max.local:7125"
        mock_get.assert_called_once()

    def test_falls_through_to_7125_when_http_root_is_not_moonraker(self) -> None:
        bad_root = _ok_response({})
        good_moonraker = _ok_response({"result": {"klippy_state": "ready"}})
        with patch("kiln.printers.creality.requests.get", side_effect=[bad_root, good_moonraker]):
            adapter = CrealityAdapter("http://192.168.1.55", timeout=5, retries=1)

        assert adapter.moonraker_url == "http://192.168.1.55:7125"

    def test_connection_failure_raises_actionable_error(self) -> None:
        with patch(
            "kiln.printers.creality.requests.get",
            side_effect=requests.ConnectionError("refused"),
        ), pytest.raises(PrinterError, match=":7125 on the end"):
            CrealityAdapter("k1-max.local", timeout=5, retries=1)

    def test_serial_path_gets_clear_error(self) -> None:
        with pytest.raises(PrinterError, match="type 'serial' or 'octoprint'"):
            CrealityAdapter("/dev/ttyUSB0", timeout=5, retries=1)

    def test_set_safety_profile_updates_delegate(self) -> None:
        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value = _ok_response({"result": {"klippy_state": "ready"}})
            adapter = CrealityAdapter("k1-max.local", timeout=5, retries=1)

        adapter.set_safety_profile("k1_max")

        assert adapter._safety_profile_id == "k1_max"
        assert adapter._backend._safety_profile_id == "k1_max"

    def test_get_cfs_status_discovers_objects_and_slots(self) -> None:
        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value = _ok_response({"result": {"klippy_state": "ready"}})
            adapter = CrealityAdapter("k1-max.local", timeout=5, retries=1)

        with patch(
            "kiln.printers.moonraker.MoonrakerAdapter._get_json",
            side_effect=[
                {"result": {"objects": ["print_stats", "cfs", "filament_switch_sensor runout"]}},
                {
                    "result": {
                        "status": {
                            "cfs": {
                                "boxsInfo": [
                                    {
                                        "boxId": 0,
                                        "materialId": "PLA",
                                        "color": "#FFFFFF",
                                        "remain": 82,
                                    }
                                ]
                            }
                        }
                    }
                },
                {"result": {"CFS_LOAD": "load filament", "G28": "home axes"}},
            ],
        ):
            status = adapter.get_cfs_status()

        assert status["detected"] is True
        assert status["hardware_unverified"] is True
        assert status["active_slot_control_supported"] is False
        assert status["candidate_objects"] == ["cfs"]
        assert status["candidate_commands"] == ["CFS_LOAD"]
        assert status["slots"][0]["material"] == "PLA"


class TestSetFan:
    """set_fan() delegates straight to the Moonraker backend."""

    def _adapter(self) -> CrealityAdapter:
        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value = _ok_response({"result": {"klippy_state": "ready"}})
            return CrealityAdapter("k1-max.local", timeout=5, retries=1)

    def test_delegates_to_backend(self) -> None:
        adapter = self._adapter()
        with patch.object(
            adapter._backend, "_send_gcode",
        ) as mock_send_gcode:
            ok = adapter.set_fan("part", 100)

        assert ok.ok and not ok.confirmed
        mock_send_gcode.assert_called_once_with("M106 S255")

    def test_aux_is_rejected(self) -> None:
        adapter = self._adapter()
        with pytest.raises(PrinterError):
            adapter.set_fan("aux", 100)


class TestCrealityDiagnostics:
    def test_diagnostic_reports_resolved_port(self) -> None:
        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value = _ok_response(
                {"result": {"moonraker_version": "0.9.3", "klippy_state": "ready"}}
            )

            diag = diagnose_creality_moonraker("k1-max.local")

        assert diag.ok is True
        assert diag.resolved_url == "http://k1-max.local:7125"
        assert diag.browser_test_url == "http://k1-max.local:7125/server/info"
        assert diag.klippy_state == "ready"
        mock_get.assert_called_once()

    def test_diagnostic_reports_auth_required(self) -> None:
        response = MagicMock()
        response.ok = False
        response.status_code = 401
        with patch("kiln.printers.creality.requests.get", return_value=response):
            diag = diagnose_creality_moonraker("http://192.168.1.55:7125")

        assert diag.ok is False
        assert diag.auth_required is True
        assert diag.likely_cause == "moonraker_auth_required"
        assert diag.user_message is not None
        assert "api key" in diag.user_message.lower()
        assert diag.checks[0].auth_required is True
        assert "api-key" in " ".join(diag.next_steps).lower()

    def test_diagnostic_connection_failure_explains_lan_ip_and_ports(self) -> None:
        with patch(
            "kiln.printers.creality.requests.get",
            side_effect=requests.ConnectionError("connection refused"),
        ):
            diag = diagnose_creality_moonraker("k1-max.local", model="k1_max")

        assert diag.ok is False
        assert diag.likely_cause == "network_or_port_unreachable"
        assert diag.firmware_lockdown_possible is False
        guidance = " ".join(diag.connection_checklist + diag.next_steps).lower()
        assert "same wi-fi/lan" in guidance
        assert "ip address" in guidance
        assert ":7125/server/info" in guidance
        assert "stock firmware" in guidance
        assert "root or service-enabled" in guidance
        assert "configuration files may be overwritten" in guidance

    def test_diagnostic_non_moonraker_http_marks_firmware_lockdown_possible(self) -> None:
        response = MagicMock()
        response.ok = False
        response.status_code = 404
        with patch("kiln.printers.creality.requests.get", return_value=response):
            diag = diagnose_creality_moonraker("http://192.168.1.55:7125")

        assert diag.ok is False
        assert diag.likely_cause == "firmware_locked_or_wrong_port"
        assert diag.firmware_lockdown_possible is True
        assert diag.checks[0].failure_kind == "moonraker_not_exposed"
        assert diag.user_message is not None
        assert "stock firmware" in diag.user_message.lower()

    def test_diagnostic_ender3_v3_mentions_official_fluidd_port(self) -> None:
        with patch(
            "kiln.printers.creality.requests.get",
            side_effect=requests.ConnectionError("connection refused"),
        ):
            diag = diagnose_creality_moonraker("ender-v3.local", model="Ender-3 V3")

        guidance = " ".join(diag.connection_checklist + diag.next_steps).lower()
        assert "official creality wiki" in guidance
        assert ":4408" in guidance
        assert "/server/info" in guidance

    def test_diagnostic_ender3_v3_plus_mentions_official_fluidd_port(self) -> None:
        """Creality's wiki carries a page named for the Ender-3 V3 Plus with
        the same ':4408' Fluidd instructions it gives the Ender-3 V3, so the
        Plus is an official stock-Fluidd model, not an unknown one."""
        with patch(
            "kiln.printers.creality.requests.get",
            side_effect=requests.ConnectionError("connection refused"),
        ):
            diag = diagnose_creality_moonraker("ender-v3-plus.local", model="Ender-3 V3 Plus")

        guidance = " ".join(diag.connection_checklist + diag.next_steps).lower()
        assert "official creality wiki" in guidance
        assert ":4408" in guidance
        assert "no official stock local moonraker evidence" not in guidance

    def test_diagnostic_legacy_model_points_to_serial_or_octoprint(self) -> None:
        with patch(
            "kiln.printers.creality.requests.get",
            side_effect=requests.ConnectionError("connection refused"),
        ):
            diag = diagnose_creality_moonraker("ender3.local", model="ender3")

        guidance = " ".join(diag.connection_checklist + diag.next_steps).lower()
        assert "marlin-era" in guidance
        assert "serial" in guidance
        assert "octoprint" in guidance


class TestCrealityResumeInheritsHonesty:
    """Creality runs on the Moonraker backend and inherits the base
    resume_print() template, so it honestly degrades when nothing is paused —
    no false 'resumed'.  (This is the case originally flagged.)
    """

    def _adapter(self) -> CrealityAdapter:
        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value = MagicMock(
                ok=True,
                status_code=200,
                json=MagicMock(return_value={"result": {"klippy_state": "ready"}}),
            )
            return CrealityAdapter("k1-max.local", timeout=5, retries=1)

    def test_resume_when_not_paused_is_honest(self):
        adapter = self._adapter()
        adapter.get_state = MagicMock(
            return_value=MagicMock(state=PrinterStatus.IDLE)
        )
        adapter._backend._resume_print_impl = MagicMock()
        result = adapter.resume_print()
        assert result.success is False
        assert "no paused print" in result.message.lower()
        # The gate fired before delegating — no resume command was sent.
        adapter._backend._resume_print_impl.assert_not_called()


# ---------------------------------------------------------------------------
# printer_model property (config echo for telemetry)
# ---------------------------------------------------------------------------


class TestPrinterModelProperty:
    """Moonraker doesn't self-report a vendor model, so the adapter
    exposes the config-declared hint under the attribute name the
    heartbeat and community resolvers read — normalized to Kiln's
    profile key.  None when unconfigured (family grain)."""

    def _adapter(self, model: str | None) -> CrealityAdapter:
        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value = _ok_response(
                {"result": {"klippy_state": "ready"}}
            )
            return CrealityAdapter(
                "k1-max.local", model=model, timeout=5, retries=1
            )

    def test_configured_model_normalized(self):
        assert self._adapter("K1 Max").printer_model == "k1_max"

    def test_already_canonical_passthrough(self):
        assert self._adapter("k1_max").printer_model == "k1_max"

    def test_unconfigured_reports_nothing(self):
        assert self._adapter(None).printer_model is None


class TestReadMachineIdentity:
    """read_machine_identity() is the Moonraker backend's read."""

    def _adapter(self) -> CrealityAdapter:
        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value = _ok_response({"result": {"klippy_state": "ready"}})
            return CrealityAdapter("k1-max.local", timeout=5, retries=1)

    def test_delegates_to_backend(self) -> None:
        from kiln.printers.base import MachineIdentity

        adapter = self._adapter()
        reported = MachineIdentity(
            value="b898bdb4", source="moonraker_system_info.cpu_info.serial_number", kind="host_board_serial",
        )
        with patch.object(adapter._backend, "read_machine_identity", return_value=reported) as read:
            assert adapter.read_machine_identity() is reported
        read.assert_called_once_with()


class TestEverythingMoonrakerCanDoReachesACrealityPrinter:
    """A Creality printer is driven through Moonraker, so every printer
    ability the Moonraker connection has must pass through.  Copying a
    printer's own files did not: a Creality printer answered that nothing
    could be copied while Moonraker could copy every file."""

    def test_every_ability_moonraker_adds_the_creality_connection_passes_through(self) -> None:
        from kiln.printers.base import PrinterAdapter
        from kiln.printers.moonraker import MoonrakerAdapter

        def own(cls: type) -> set[str]:
            return {name for name in vars(cls) if not name.startswith("__")}

        abilities = {name for name in own(MoonrakerAdapter) if hasattr(PrinterAdapter, name)}
        creality = set().union(*(own(cls) for cls in CrealityAdapter.__mro__ if cls not in (PrinterAdapter, object)))
        assert abilities - creality == set()

    def test_a_creality_printers_files_are_copied_through_moonraker(self) -> None:
        import io

        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value = _ok_response({"result": {"klippy_state": "ready"}})
            adapter = CrealityAdapter("k1-max.local", timeout=5, retries=1)
        backend = MagicMock()
        backend.list_folder.return_value = ["entry"]
        backend.read_small_file.return_value = b"7"
        backend.fetch_file.return_value = 3
        adapter._backend = backend
        out = io.BytesIO()

        assert adapter.list_folder({"path": "logs"}) == ["entry"]
        assert adapter.read_small_file({"path": "logs/a"}, 64) == b"7"
        assert adapter.fetch_file({"path": "logs/a"}, out, 1024) == 3
        backend.fetch_file.assert_called_once_with({"path": "logs/a"}, out, 1024)
