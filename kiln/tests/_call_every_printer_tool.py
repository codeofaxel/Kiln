"""Run as a program: call every tool that names a printer, at one that is saved, and print what each answered.

    python tests/_call_every_printer_tool.py <part> <of parts>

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
import warnings
import webbrowser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
#: An input that names a printer.
PRINTER = re.compile(r"^(?:printer_name|printer|printer_id|machine_name|target_printer|printer_names|printers)$")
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


def main(part: int, parts: int) -> None:
    home = tempfile.mkdtemp(prefix="kiln-every-tool-")
    os.environ.update(HOME=home, USERPROFILE=home, KILN_SANDBOX="1", KILN_OFFLINE="1", KILN_NO_UPDATE_CHECK="1")
    os.environ.pop("KILN_PRINTER_HOST", None)
    sys.path[:0] = [str(ROOT), str(ROOT / "src")]
    sys.modules["kiln_pro"] = None  # type: ignore[assignment]
    warnings.filterwarnings("ignore")
    logging.disable(logging.CRITICAL)
    webbrowser.open = lambda *_a, **_k: False  # type: ignore[assignment]

    from tests._a_klipper_printer import NAME, saved_in, turned_on

    printer = turned_on()
    kept = Path(home) / ".kiln"
    kept.mkdir(mode=0o700, exist_ok=True)
    saved_in(kept / "config.yaml", printer)
    files = {"gcode": str(Path(home) / "part.gcode"), "stl": str(Path(home) / "part.stl")}
    Path(files["gcode"]).write_text("G28\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2 E1 F1200\n" * 20, encoding="utf-8")
    Path(files["stl"]).write_text(
        "solid part\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 20 0 0\nvertex 0 20 0\nendloop\nendfacet\nendsolid part\n",
        encoding="utf-8",
    )

    from kiln import server, terms

    terms.record_acceptance(method="test")
    server.ensure_runtime_config()
    server.register_configured_printers()

    pool = concurrent.futures.ThreadPoolExecutor(8)

    def call(tool: str, arguments: dict[str, Any]) -> None:
        printer.asked.clear()  # type: ignore[attr-defined]
        done = pool.submit(lambda: asyncio.run(asyncio.wait_for(server.mcp.call_tool(tool, arguments), EACH_TOOL_S)))
        try:
            answer = said(done.result(timeout=EACH_TOOL_S + 5))
        except BaseException as exc:  # noqa: BLE001 -- a tool that raised is an answer to report
            answer = f"Traceback {type(exc).__name__}: {exc}"
        print(json.dumps({"tool": tool, "asked": printer.asked[:3], "said": answer}), flush=True)  # type: ignore[attr-defined]

    tools = sorted(server.mcp._tool_manager.list_tools(), key=lambda tool: tool.name)
    named = [t for t in tools if any(PRINTER.match(p) for p in t.parameters.get("properties") or {})]
    print(json.dumps({"tools": [tool.name for tool in named]}), flush=True)
    call("printer_status", {"printer_name": "nobody"})
    for index, tool in enumerate(named):
        if index % parts != part or tool.name in LEFT_ALONE:
            continue
        inputs = tool.parameters.get("properties") or {}
        arguments = {name: needed(name, inputs[name], files) for name in tool.parameters.get("required") or []}
        for name, schema in inputs.items():
            if PRINTER.match(name):
                arguments[name] = [NAME] if name.endswith("s") and "array" in json.dumps(schema) else NAME
        call(tool.name, arguments)
    os._exit(0)


if __name__ == "__main__":
    main(int(sys.argv[1]), int(sys.argv[2]))
