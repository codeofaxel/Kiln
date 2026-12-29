"""A printer that goes through a list of readings, one a look, and writes down what it is told to do."""

from __future__ import annotations

from typing import Any

from kiln.printers.base import (
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterState,
    PrinterStatus,
    PrintResult,
)


class APrinterDay(PrinterAdapter):
    """Goes through *days*, one reading each, and stays on the last.

    A real adapter underneath, so every rule that stands between Kiln and a
    printer stands here too.  A day is a state, a whole reading, or an error
    the read raises; ``told`` is what the printer was asked to do.
    """

    name = "moonraker"
    capabilities = PrinterCapabilities()

    def __init__(self, *days: Any, job: JobProgress | None = None, host: str = "http://voron.local:7125") -> None:
        self.host = host
        self.days, self.told = list(days), []
        self.job = job or JobProgress(file_name="part.gcode", completion=40.0)

    def get_state(self) -> PrinterState:
        day = self.days.pop(0) if len(self.days) > 1 else self.days[0]
        if isinstance(day, Exception):
            raise day
        if isinstance(day, PrinterState):
            return day
        if day is PrinterStatus.OFFLINE:
            return PrinterState(state=day, connected=False)
        return PrinterState(
            state=day, connected=True, tool_temp_actual=215.0, tool_temp_target=215.0,
            bed_temp_actual=60.0, bed_temp_target=60.0,
        )

    def get_job(self) -> JobProgress:
        return self.job

    def pause_print(self) -> PrintResult:
        self.told.append("pause")
        return PrintResult(success=True, message="paused")

    def _told(self, what: str) -> Any:
        def told(*_a: Any, **_k: Any) -> PrintResult:
            self.told.append(what)
            return PrintResult(success=True, message=what)

        return told

    def cancel_print(self) -> PrintResult:
        said = self._told("cancel")()
        self.days = [PrinterStatus.IDLE]  # the print is over: an idle printer from here on
        return said

    def emergency_stop(self) -> PrintResult:
        return self._told("emergency stop")()

    def _start_print_impl(self, *_a: Any, **_k: Any) -> PrintResult:
        return self._told("start")()

    def _resume_print_impl(self, *_a: Any, **_k: Any) -> PrintResult:
        return self._told("resume")()

    def send_gcode(self, commands: Any) -> bool:
        return self._told(f"gcode {commands}")().success

    def set_tool_temp(self, target: float) -> bool:
        return self._told(f"hotend {target:g}")().success

    def set_bed_temp(self, target: float) -> bool:
        return self._told(f"bed {target:g}")().success

    def _load_filament_impl(self, *_a: Any, **_k: Any) -> Any:
        return self._told("load")()

    def _unload_filament_impl(self, *_a: Any, **_k: Any) -> Any:
        return self._told("unload")()

    def _purge_filament_impl(self, *_a: Any, **_k: Any) -> Any:
        return self._told("purge")()

    def list_files(self) -> Any:
        return []

    def upload_file(self, *_a: Any, **_k: Any) -> Any:
        return self._told("upload")()

    def delete_file(self, *_a: Any, **_k: Any) -> Any:
        return self._told("delete")()
