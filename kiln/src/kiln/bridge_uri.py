"""Windows ``kiln://`` protocol-handler entry point — the thing a browser click
actually launches.

``python -m kiln.bridge_uri "kiln://bridge/enable"`` is what the registry
command runs. It is its own module so that a click reaches the bridge
quickly: it imports nothing but the standard library at the top; the bridge
commands are pulled in inside :func:`main`, and they in turn import only the
bridge, never ``kiln.server``.

The handler runs under ``pythonw`` with no console, so an unknown URI exits 0
and says nothing, and a failure inside the enable is written to
``~/.kiln/bridge.log`` (the file ``kiln bridge status`` points at) and still
exits 0.
"""
from __future__ import annotations

import logging
import os
import sys

_LOG_FILE = os.path.expanduser("~/.kiln/bridge.log")


def _log_failure(uri: str, exc: BaseException) -> None:
    """Append the traceback to the bridge log, through a handler of its own
    so the line is written even when the root logger already has handlers."""
    try:
        os.makedirs(os.path.dirname(_LOG_FILE), exist_ok=True)
        handler = logging.FileHandler(_LOG_FILE, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        log = logging.getLogger(__name__)
        log.addHandler(handler)
        try:
            log.error("kiln:// handler failed for %r", uri, exc_info=exc)
        finally:
            log.removeHandler(handler)
            handler.close()
    except Exception:  # noqa: BLE001 -- there is nowhere left to say so
        pass


def main(uri: str) -> None:
    try:
        from kiln.cli.bridge_commands import _enable_bridge, parse_bridge_uri

        if parse_bridge_uri(uri) == "enable":
            _enable_bridge()
    except Exception as exc:  # noqa: BLE001 -- windowless: log it, never a dialog
        _log_failure(uri, exc)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "")
