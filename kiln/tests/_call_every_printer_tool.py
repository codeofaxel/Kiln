"""Run as a program: call every tool that names a printer, at one that is saved, and print what each answered.

    python tests/_call_every_printer_tool.py <part> <of parts> <what the printer is doing> [<tool>,<tool>...]

One JSON line a tool.  A process of its own, because these tools stop, start,
lock and rename printers.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import re
import sys
import tempfile
import time
import warnings
import webbrowser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
#: An input that names a printer.
PRINTER = re.compile(r"^(?:printer_name|printer|printer_id|machine_name|machine|target_printer|printer_names|printers)$")
#: What a person's own ask gives the tools that do something to the printer; one that names no printer drives the one in use.
AS_ASKED: dict[str, dict[str, Any]] = {
    "calibrate_direct": {}, "send_gcode": {"commands": "G28"}, "set_fan": {"percent": 50}, "set_printer_light": {"mode": "on"},
    "delete_file": {"file_path": "part.gcode"}, "set_temperature": {"tool_temp": 200, "bed_temp": 50}, "set_speed_profile": {"percent": 110},
    "load_filament": {"temperature": 210}, "unload_filament": {"temperature": 210}, "purge_filament": {"temperature": 210},
    "wipe_nozzle": {"temperature": 210}, "skip_print_objects": {"object_ids": [1]}, "roll_back_machine_firmware": {"component": "klipper"},
    "firmware_resume_print": {"job_id": "j", "hotend_temp_c": 210, "bed_temp_c": 60, "file_name": "part.gcode", "z_height_mm": 5, "layer_number": 25},
}
#: Tools this sweep leaves alone, and why.
LEFT_ALONE = {
    "restart_server": "restarts Kiln", "upgrade_kiln": "installs a newer Kiln", "trim_serve_processes": "stops other Kilns",
    "await_print_completion": "waits for the print to end",
}
EACH_TOOL_S = 20.0


def needed(name: str, schema: dict[str, Any], files: dict[str, str]) -> Any:
    """The plainest value *name* takes."""
    for option in schema.get("anyOf") or []:
        if "type" not in schema and option.get("type") not in (None, "null"):
            return needed(name, option, files)
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    if kind != "string":
        return {"integer": 1, "number": 1.0, "boolean": False, "array": [], "object": {}}.get(str(kind), "x")
    low = name.lower()
    if low in ("file_name", "remote_path", "filename"):
        return "part.gcode"
    if "gcode" in low or low in ("file_path", "local_path"):
        return files["gcode"]
    if any(word in low for word in ("path", "stl", "mesh")):
        return files["stl"]
    return "PLA" if "material" in low or "filament" in low else "x"


def said(answer: Any) -> str:
    """The words in a tool's answer, in any shape the MCP library hands it back."""
    answer = answer[0] if isinstance(answer, tuple) else answer
    blocks = getattr(answer, "content", answer)
    return "".join(getattr(b, "text", "") for b in blocks) if isinstance(blocks, list) else str(blocks)


def main(part: int, parts: int, doing: str, only: list[str]) -> None:
    home = tempfile.mkdtemp(prefix="kiln-every-tool-")
    os.environ.update(HOME=home, USERPROFILE=home, KILN_SANDBOX="1", KILN_OFFLINE="1", KILN_NO_UPDATE_CHECK="1",
                      KILN_EMERGENCY_PERSIST="0")
    for inherited in ("KILN_PRINTER_HOST", "KILN_DB_PATH"):
        os.environ.pop(inherited, None)
    sys.path[:0] = [str(ROOT), str(ROOT / "src")]
    sys.modules["kiln_pro"] = None  # type: ignore[assignment]
    warnings.filterwarnings("ignore")
    logging.disable(logging.CRITICAL)
    webbrowser.open = lambda *_a, **_k: False  # type: ignore[assignment]
    waits = time.sleep
    time.sleep = lambda seconds: waits(min(seconds, 0.05))  # the same tries, closer together

    from tests._a_klipper_printer import NAME, saved_in, turned_on

    printer = turned_on(doing)
    kept = Path(home) / ".kiln"
    kept.mkdir(mode=0o700, exist_ok=True)
    saved_in(kept / "config.yaml", printer)
    files = {"gcode": str(Path(home) / "part.gcode"), "stl": str(Path(home) / "part.stl")}
    Path(files["gcode"]).write_text("G28\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2 E1 F1200\n" * 20, encoding="utf-8")
    Path(files["stl"]).write_text(
        "solid part\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 20 0 0\nvertex 0 20 0\nendloop\nendfacet\nendsolid part\n",
        encoding="utf-8",
    )

    from kiln import emergency, server, terms

    terms.record_acceptance(method="test")
    server.ensure_runtime_config()
    server.register_configured_printers()

    pool = concurrent.futures.ThreadPoolExecutor(8)

    def call(tool: str, arguments: dict[str, Any]) -> None:
        printer.asked.clear(), printer.told.clear()  # type: ignore[attr-defined]
        emergency._coordinator = None  # a stop pressed by the tool before holds nothing back here
        done = pool.submit(lambda: asyncio.run(asyncio.wait_for(server.mcp.call_tool(tool, arguments), EACH_TOOL_S)))
        try:
            answer = said(done.result(timeout=EACH_TOOL_S + 5))
        except BaseException as exc:  # noqa: BLE001 -- a tool that raised is an answer to report
            answer = f"Traceback {type(exc).__name__}: {exc}"
        # A pause's hold sends to the printer from a thread of its own, first a moment
        # after the pause has answered.  Each finishes the round it is in and sends no
        # more, so what a hold sends is heard under the tool that paused.
        held = server._pause_keepalive
        with held._lock:
            holds = list(held._entries.values())
        for hold in holds:
            hold["stop_event"].set()
            hold["thread"].join(EACH_TOOL_S)
        heard = {"asked": printer.asked[:3], "told": printer.told[:]}  # type: ignore[attr-defined]
        print(json.dumps({"tool": tool, **heard, "said": answer}), flush=True)

    tools = sorted(server.mcp._tool_manager.list_tools(), key=lambda tool: tool.name)
    named = [t for t in tools if t.name in AS_ASKED or any(PRINTER.match(p) for p in t.parameters.get("properties") or {})]
    print(json.dumps({"tools": [tool.name for tool in named]}), flush=True)
    call("printer_status", {"printer_name": "nobody"})
    for index, tool in enumerate(named):
        if index % parts != part or tool.name in LEFT_ALONE or (only and tool.name not in only):
            continue
        inputs = tool.parameters.get("properties") or {}
        arguments = {name: needed(name, inputs[name], files) for name in tool.parameters.get("required") or []}
        for name, schema in inputs.items():
            if PRINTER.match(name):
                arguments[name] = [NAME] if name.endswith("s") and "array" in json.dumps(schema) else NAME
        arguments.update(AS_ASKED.get(tool.name, {}))
        call(tool.name, arguments)
    os._exit(0)


if __name__ == "__main__":
    main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4].split(",") if len(sys.argv) > 4 else [])
