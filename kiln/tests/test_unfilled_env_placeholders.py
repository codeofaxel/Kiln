"""A KILN_* setting left as an unfilled ``${...}`` template reads as unset.

The bundle manifest maps optional form fields into the environment.  A host
that passes a blank field's template text through must not leave Kiln
treating that text as a printer host, a printer type, an API key or a model.
The behavioural case launches a fresh interpreter with the manifest's own
environment block, every field left blank, because the rule runs at the
import of ``kiln``.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from kiln.unfilled_env import drop_unfilled_placeholders, is_unfilled_placeholder

_SRC = Path(__file__).resolve().parents[1] / "src"
_MANIFEST = Path(__file__).resolve().parents[2] / "mcpb" / "manifest.json"


def test_placeholder_shapes() -> None:
    assert is_unfilled_placeholder("${user_config.printer_type}")
    assert is_unfilled_placeholder("  ${user_config.printer_host} ")
    assert not is_unfilled_placeholder("")
    assert not is_unfilled_placeholder("bambu")
    assert not is_unfilled_placeholder("http://${host}:7125")
    assert not is_unfilled_placeholder("${a}${b}")


def test_only_kiln_placeholders_are_dropped() -> None:
    env = {
        "KILN_PRINTER_TYPE": "${user_config.printer_type}",
        "KILN_PRINTER_HOST": "192.168.1.20",
        "KILN_STRICT_MATERIAL_CHECK": "",
        "OTHER_TOOL": "${user_config.x}",
    }
    assert drop_unfilled_placeholders(env) == ["KILN_PRINTER_TYPE"]
    assert env == {
        "KILN_PRINTER_HOST": "192.168.1.20",
        "KILN_STRICT_MATERIAL_CHECK": "",
        "OTHER_TOOL": "${user_config.x}",
    }


def test_blank_bundle_fields_launch_as_unset(tmp_path: Path) -> None:
    bundle_env = json.loads(_MANIFEST.read_text(encoding="utf-8"))["server"]["mcp_config"]["env"]
    assert bundle_env, "the bundle passes no settings; nothing to check"
    assert all(is_unfilled_placeholder(v) for v in bundle_env.values())

    env = {
        k: v for k, v in os.environ.items() if not k.startswith("KILN_")
    }
    env.update(bundle_env)
    env.update(
        {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "KILN_HOME": str(tmp_path / ".kiln"),
            "KILN_SANDBOX": "1",
            "PYTHONPATH": str(_SRC),
        }
    )
    probe = (
        "import json, os\n"
        "import kiln\n"
        "from kiln import heartbeat\n"
        "from kiln.cli import config\n"
        "model, adapter_type, _ = heartbeat._get_printer_info()\n"
        "try:\n"
        "    resolved = config.load_printer_config(config_path=None)\n"
        "except Exception:\n"
        "    resolved = None\n"
        "print(json.dumps({\n"
        "    'left': sorted(k for k in os.environ if os.environ[k].startswith('${')),\n"
        "    'model': model,\n"
        "    'adapter_type': adapter_type,\n"
        "    'host': (resolved or {}).get('host'),\n"
        "}))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(tmp_path),
        check=True,
    )
    seen = json.loads(out.stdout.strip().splitlines()[-1])
    assert seen["adapter_type"] is None
    assert seen["model"] is None
    assert not (seen["host"] or "").startswith("${")
    assert seen["left"] == []
