"""The one-line installer: connect Kiln to every AI app, take it back exactly.

Two halves are covered here.  The Python half (:mod:`kiln.cli.app_wiring`
behind ``kiln install-mcp`` / ``kiln uninstall-mcp``) is driven through the
real commands against a scratch home seeded with each app's settings.  The
shell half (``install.sh`` at the repository root) is run for real with
stand-in ``uv`` and ``kiln`` programs, so the tests see exactly which
commands it runs, with which arguments, and where their input comes from.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import tomllib
from click.testing import CliRunner

REPO = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO / "install.sh"
INSTALL_PS1 = REPO / "install.ps1"
SRC = REPO / "kiln" / "src"

# A child process gets this interpreter's whole import path: a scratch HOME
# would otherwise hide a per-user site-packages.
CHILD_PYTHONPATH = os.pathsep.join([str(SRC), *(p for p in sys.path if p)])

posix_only = pytest.mark.skipif(os.name == "nt", reason="install.sh is the macOS/Linux installer")


# ---------------------------------------------------------------------------
# A scratch computer
# ---------------------------------------------------------------------------


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A scratch home where no AI app is on PATH: only folders count."""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    monkeypatch.setenv("APPDATA", str(h / "AppData" / "Roaming"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setenv("KILN_AUTH_HOME", str(h))
    monkeypatch.delenv("KIMI_CODE_HOME", raising=False)

    from kiln.cli import install_mcp

    monkeypatch.setattr(install_mcp, "_DEFAULT_CLIENTS", install_mcp._clients_from_registry())
    # The machine's own /Applications must not leak into a scratch home.
    monkeypatch.setattr(install_mcp, "QWEN_APP_PATHS", (), raising=False)
    return h


@pytest.fixture()
def kiln_bin(tmp_path: Path) -> Path:
    b = tmp_path / "tools" / "bin" / "kiln"
    b.parent.mkdir(parents=True)
    b.write_text("#!/bin/sh\n", encoding="utf-8")
    b.chmod(0o755)
    return b


def _desktop_settings(h: Path) -> Path:
    from kiln.cli.app_wiring import APPS

    return next(a for a in APPS if a.id == "claude_desktop").settings_path()


def _seed(h: Path) -> dict[str, Path]:
    """Seed a computer with every situation the plan has a word for."""
    desktop = _desktop_settings(h)
    desktop.parent.mkdir(parents=True)  # app present, no settings yet -> add
    files = {
        # A sibling server and a second copy of Kiln under another name.
        "claude_code": h / ".claude.json",
        # Kiln's hosted connector under the name kiln -> update.
        "cursor": h / ".cursor" / "mcp.json",
        # A sibling table -> add, keeping the sibling byte for byte.
        "codex": h / ".codex" / "config.toml",
        # Comments: not JSON this reader accepts -> can't read, never written.
        "gemini": h / ".gemini" / "settings.json",
    }
    files["claude_code"].write_text(
        json.dumps(
            {
                "numStartups": 7,
                "mcpServers": {
                    "filesystem": {"command": "/usr/bin/fs-mcp", "args": []},
                    "kiln-old": {"command": "/old/venv/bin/kiln", "args": ["serve"]},
                },
            }
        ),
        encoding="utf-8",
    )
    for key in ("cursor", "codex", "gemini"):
        files[key].parent.mkdir(parents=True)
    files["cursor"].write_text(
        '{"mcpServers": {"kiln": {"url": "https://api.kiln3d.com/mcp"}}}',
        encoding="utf-8",
    )
    files["codex"].write_text(
        'model = "gpt-5.5"\n\n[mcp_servers.docs]\nurl = "https://developers.openai.com/mcp"\n',
        encoding="utf-8",
    )
    files["gemini"].write_text('{\n  // mine\n  "theme": "dark"\n}\n', encoding="utf-8")
    (h / ".grok").mkdir()  # app present, nothing yet -> add
    files["claude_desktop"] = desktop
    return files


def _snapshot(root: Path) -> dict[str, str]:
    """Every file and folder under ``root``, with file contents hashed.

    Left out: the update check's own file, and ``.kiln`` when it holds only
    that.  A check an earlier test began can end during this one."""
    out: dict[str, str] = {}
    late = root / ".kiln" / "update_check.json"
    for p in sorted(root.rglob("*")):
        if p == late or (p == late.parent and list(p.iterdir()) == [late]):
            continue
        rel = str(p.relative_to(root))
        out[rel] = "dir" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _install(*args: str):
    from kiln.cli.install_mcp import install_mcp

    return CliRunner().invoke(install_mcp, list(args))


def _uninstall(*args: str):
    from kiln.cli.install_mcp import uninstall_mcp

    return CliRunner().invoke(uninstall_mcp, list(args))


# ---------------------------------------------------------------------------
# The plan, per app
# ---------------------------------------------------------------------------


def test_plan_names_each_app_and_what_will_happen(home: Path, kiln_bin: Path) -> None:
    """Every app gets one line saying add / update / leave / not found /
    skip, a second copy of Kiln is named as a duplicate to remove, and a
    hosted connector being replaced is said out loud."""
    _seed(home)
    result = _install("--dry-run", "--command", str(kiln_bin))
    assert result.exit_code == 0, result.output
    lines = {re.sub(r"\s+", " ", ln.strip()) for ln in result.output.splitlines() if ln.strip()}

    def line_for(display: str) -> str:
        plan_lines = [ln for ln in lines if ln[:1] in "+~·!-"]
        return next(ln for ln in plan_lines if f" {display} " in f" {ln} ")

    assert line_for("Claude Code").startswith("+ add")
    assert "- remove duplicate 'kiln-old' (another copy of Kiln)" in lines
    assert line_for("Claude Desktop").startswith("+ add")
    assert line_for("Codex").startswith("+ add")
    assert line_for("Cursor").startswith("· online")
    assert "uses Kiln online, so it stays that way" in line_for("Cursor")
    assert line_for("Gemini CLI").startswith("! skip")
    assert line_for("Grok Build").startswith("+ add")
    assert line_for("OpenClaw").startswith("· not found")
    assert "Dry run: nothing was changed." in result.output


def test_running_again_leaves_everything(home: Path, kiln_bin: Path) -> None:
    """The second run with nothing new to do writes nothing at all."""
    _seed(home)
    assert _install("--command", str(kiln_bin)).exit_code == 0
    snap = _snapshot(home)

    result = _install("--command", str(kiln_bin))

    assert result.exit_code == 0, result.output
    assert "Everything was already set up.  Nothing changed." in result.output
    assert _snapshot(home) == snap


def test_an_update_keeps_the_way_back_to_before_the_first_install(
    home: Path,
    kiln_bin: Path,
    tmp_path: Path,
) -> None:
    """An update rewrites Kiln's entry, but the receipt keeps the state from
    before the FIRST install, so uninstall still returns there."""
    files = _seed(home)
    old = {"mcpServers": {"kiln": {"command": "/old/venv/bin/kiln", "args": ["serve"]}}}
    files["cursor"].write_text(json.dumps(old), encoding="utf-8")
    assert _install("--command", str(kiln_bin), "--only", "cursor").exit_code == 0
    newer = tmp_path / "newer" / "kiln"
    newer.parent.mkdir()
    newer.write_text("#!/bin/sh\n", encoding="utf-8")

    result = _install("--command", str(newer), "--only", "cursor")
    assert result.exit_code == 0, result.output
    assert "~ update" in result.output
    assert _uninstall("--receipt-only").exit_code == 0

    assert json.loads(files["cursor"].read_text(encoding="utf-8")) == old


def test_every_registry_app_is_reachable_by_name(home: Path, kiln_bin: Path) -> None:
    """``--only`` takes every app in the registry, dashes or underscores,
    and the health audit reads every MCP-settings app the installer writes."""
    from kiln.cli.app_wiring import APPS
    from kiln.cli.mcp_config_audit import audit_all_mcp_clients

    for app in APPS:
        result = _install("--dry-run", "--command", str(kiln_bin), "--only", app.id.replace("_", "-"))
        assert result.exit_code == 0, result.output
        assert app.display in result.output
    for app in APPS:
        if app.fmt in ("json", "toml"):
            app.settings_path().parent.mkdir(parents=True, exist_ok=True)
            app.settings_path().write_text("", encoding="utf-8")
    audited = {r.client for r in audit_all_mcp_clients()}
    assert {a.display for a in APPS if a.fmt in ("json", "toml")} <= audited


# ---------------------------------------------------------------------------
# Merge, never clobber
# ---------------------------------------------------------------------------


def test_install_merges_and_never_writes_what_it_cannot_read(home: Path, kiln_bin: Path) -> None:
    files = _seed(home)
    gemini_before = files["gemini"].read_bytes()

    result = _install("--command", str(kiln_bin))

    assert result.exit_code == 0, result.output
    entry = {"command": str(kiln_bin), "args": ["serve"]}
    code = json.loads(files["claude_code"].read_text(encoding="utf-8"))
    assert code["numStartups"] == 7
    assert code["mcpServers"] == {
        "filesystem": {"command": "/usr/bin/fs-mcp", "args": []},
        "kiln": entry,
    }
    assert json.loads(files["cursor"].read_text(encoding="utf-8"))["mcpServers"] == {
        "kiln": {"url": "https://api.kiln3d.com/mcp"},
    }  # Kiln online stays; no second Kiln beside it
    codex = files["codex"].read_text(encoding="utf-8")
    assert codex.startswith('model = "gpt-5.5"\n\n[mcp_servers.docs]\nurl = "https://developers.openai.com/mcp"\n')
    assert tomllib.loads(codex)["mcp_servers"]["kiln"] == entry
    assert tomllib.loads((home / ".grok/config.toml").read_text(encoding="utf-8")) == {
        "mcp_servers": {"kiln": entry},
    }
    assert files["gemini"].read_bytes() == gemini_before
    # Each edited file was backed up before it changed.
    backups = {p.name.split("-")[0] for p in (home / ".kiln/install/backups").iterdir()}
    assert backups == {"claude_code", "codex"}


def test_a_toml_file_kiln_cannot_edit_safely_is_left_untouched(home: Path, kiln_bin: Path) -> None:
    """Codex/Grok also accept servers written as one inline table.  A table
    header added beside it would make the file unreadable, so the change
    must be refused and the file left exactly as it was."""
    settings = home / ".codex" / "config.toml"
    settings.parent.mkdir()
    original = 'mcp_servers = { docs = { url = "https://example.com/mcp" } }\n'
    settings.write_text(original, encoding="utf-8")

    result = _install("--command", str(kiln_bin), "--only", "codex")

    assert settings.read_text(encoding="utf-8") == original
    assert "nothing was written" in result.output.lower()
    assert not (home / ".kiln/install/receipt.json").exists()


# ---------------------------------------------------------------------------
# Uninstall takes back exactly what the receipt says
# ---------------------------------------------------------------------------


def test_uninstall_restores_every_file(home: Path, kiln_bin: Path) -> None:
    """Untouched since install: each file comes back byte for byte, and
    files and folders Kiln created are gone."""
    _seed(home)
    (home / ".openclaw").mkdir()  # present, so Kiln creates its settings file
    before = _snapshot(home)

    assert _install("--command", str(kiln_bin)).exit_code == 0
    assert (home / ".openclaw/openclaw.json").exists()
    result = _uninstall("--receipt-only")

    assert result.exit_code == 0, result.output
    after = {k: v for k, v in _snapshot(home).items() if not k.startswith(".kiln")}
    assert after == before


def test_uninstall_keeps_what_the_app_changed_since(home: Path, kiln_bin: Path) -> None:
    """An app rewrites its own settings all the time.  Uninstall reverses
    Kiln's entries one by one: Kiln's entry goes, the duplicate it removed
    comes back, and the app's own later change stays."""
    files = _seed(home)
    assert _install("--command", str(kiln_bin)).exit_code == 0
    data = json.loads(files["claude_code"].read_text(encoding="utf-8"))
    data["numStartups"] = 8
    files["claude_code"].write_text(json.dumps(data), encoding="utf-8")

    result = _uninstall("--receipt-only")

    assert result.exit_code == 0, result.output
    after = json.loads(files["claude_code"].read_text(encoding="utf-8"))
    assert after == {
        "numStartups": 8,
        "mcpServers": {
            "filesystem": {"command": "/usr/bin/fs-mcp", "args": []},
            "kiln-old": {"command": "/old/venv/bin/kiln", "args": ["serve"]},
        },
    }


def test_uninstall_leaves_an_entry_someone_changed_after_kiln(home: Path, kiln_bin: Path) -> None:
    files = _seed(home)
    files["cursor"].write_text("{}", encoding="utf-8")
    assert _install("--command", str(kiln_bin), "--only", "cursor").exit_code == 0
    mine = {"mcpServers": {"kiln": {"command": "/my/own/kiln", "args": ["serve", "--x"]}}}
    files["cursor"].write_text(json.dumps(mine), encoding="utf-8")

    result = _uninstall("--receipt-only")

    assert json.loads(files["cursor"].read_text(encoding="utf-8")) == mine
    assert "left 'kiln' alone" in result.output


# ---------------------------------------------------------------------------
# A dry run changes nothing
# ---------------------------------------------------------------------------


def test_dry_run_changes_nothing(home: Path, kiln_bin: Path) -> None:
    _seed(home)
    before = _snapshot(home)
    assert _install("--dry-run", "--command", str(kiln_bin)).exit_code == 0
    assert _snapshot(home) == before
    assert _install("--command", str(kiln_bin)).exit_code == 0
    installed = _snapshot(home)
    assert _uninstall("--dry-run").exit_code == 0
    assert _snapshot(home) == installed
    assert before != installed


@posix_only
def test_the_whole_cli_dry_run_writes_nothing_into_kiln_home(tmp_path: Path) -> None:
    """Run as a real process, ``kiln`` counts each invocation in ~/.kiln.
    A dry run promises to change nothing, so it must not."""
    h = tmp_path / "home"
    (h / ".cursor").mkdir(parents=True)
    # Telemetry is left on (turning it off would hide the very write this
    # pins); a dead proxy keeps anything from leaving the machine.
    env = {
        "HOME": str(h),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": CHILD_PYTHONPATH,
        "KILN_AUTH_HOME": str(h),
        **_NO_NETWORK,
    }
    before = _snapshot(h)
    proc = subprocess.run(
        [sys.executable, "-m", "kiln", "install-mcp", "--dry-run", "--command", "/opt/kiln/bin/kiln"],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Cursor" in proc.stdout
    assert _snapshot(h) == before


# ---------------------------------------------------------------------------
# install.sh, run for real with stand-in uv and kiln
# ---------------------------------------------------------------------------

_STUB_UV = r"""#!/bin/sh
echo "uv $*" >> "$STUB_LOG"
case "$1 $2" in
  "tool dir") echo "$STUB_BIN" ;;
  "tool install") mkdir -p "$STUB_BIN"; cp "$STUB_KILN" "$STUB_BIN/kiln"; chmod +x "$STUB_BIN/kiln" ;;
  "tool list") [ -x "$STUB_BIN/kiln" ] && echo "kiln3d v0" ;;
  "tool uninstall") rm -f "$STUB_BIN/kiln" ;;
  "tool run")
    case " $* " in *" python "*)
      case " $* " in *" $STUB_NO_DOWNLOAD "*) echo "error: no route to host" >&2; exit 1 ;; esac
      case " $* " in *" --added "*) printf '%s' "$STUB_ALSO_SAYS" ;; esac
      while [ "$1" != python ]; do shift; done; shift; exec "$STUB_KILN_PYTHON" "$@" ;;
    esac
    shift 2; while [ "$1" != kiln ]; do shift; done; shift; exec "$STUB_KILN" "$@" ;;
esac
"""

# Records each call and whether its input is a terminal.  ``install-mcp``
# and ``uninstall-mcp`` run the real commands from this checkout.
_STUB_KILN = r"""#!/bin/sh
if [ -t 0 ]; then tty=tty; else tty=notty; fi
echo "kiln $* [$tty]" >> "$STUB_LOG"
case "$1" in
  install-mcp|uninstall-mcp) exec "$STUB_PYTHON" -m kiln "$@" ;;
  install-openscad) if [ "$2" = --check ] && [ -n "$STUB_NO_OPENSCAD" ]; then exit 1; fi; exit 0 ;;
esac
exit 0
"""


_NO_NETWORK = {
    "HTTPS_PROXY": "http://127.0.0.1:9",
    "HTTP_PROXY": "http://127.0.0.1:9",
    "https_proxy": "http://127.0.0.1:9",
    "http_proxy": "http://127.0.0.1:9",
}


def _stubs(tmp_path: Path) -> dict[str, str]:
    h = tmp_path / "home"
    h.mkdir(exist_ok=True)
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    (stub_dir / "uv").write_text(_STUB_UV, encoding="utf-8")
    (stub_dir / "uv").chmod(0o755)
    kiln = tmp_path / "stub-kiln"
    kiln.write_text(_STUB_KILN, encoding="utf-8")
    kiln.chmod(0o755)
    return {
        "HOME": str(h),
        "PATH": f"{stub_dir}:/usr/bin:/bin",
        "PYTHONPATH": CHILD_PYTHONPATH,
        "KILN_AUTH_HOME": str(h),
        "STUB_LOG": str(tmp_path / "calls.log"),
        "STUB_BIN": str(h / ".local" / "bin"),
        "STUB_KILN": str(kiln),
        "STUB_PYTHON": sys.executable,
        # What a download has to ask for to fail; never asked for by default.
        "STUB_NO_DOWNLOAD": "nothing",
        # Lines the release prints beside its own when asked what comes along.
        "STUB_ALSO_SAYS": "",
        "KILN_TELEMETRY": "false",
        **_NO_NETWORK,
    }


def _run_piped(env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    """``cat install.sh | sh -s -- args``, with no terminal attached."""
    script = INSTALL_SH.read_text(encoding="utf-8")
    return subprocess.run(
        ["sh", "-s", "--", *args],
        input=script,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        start_new_session=True,
    )


def _calls(env: dict[str, str]) -> list[str]:
    log = Path(env["STUB_LOG"])
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _a_copy_with_the_cad_part(env: dict[str, str]) -> None:
    """A Kiln already installed, holding Kiln's CAD part and a package of the
    person's own.  The stand-in uv keeps its tools beside its programs, and
    runs the release in an environment that holds this checkout's Kiln."""
    release = Path(env["STUB_LOG"]).with_name("release")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(release)], check=True, timeout=120)
    packages = next(release.glob("lib/python*/site-packages"))
    (packages / "kiln.pth").write_text(f"{SRC}\n", encoding="utf-8")
    env["STUB_KILN_PYTHON"] = str(release / "bin" / "python")
    site = Path(env["STUB_BIN"]) / "kiln3d" / "lib" / "python3.12" / "site-packages"
    for name, extra in {
        "kiln3d": 'Provides-Extra: step\nRequires-Dist: cadquery-ocp-novtk<8.1,>=7.9; extra == "step"\n',
        "cadquery-ocp-novtk": "",
        "acme-private": "",
    }.items():
        info = site / f"{name.replace('-', '_')}-2.0.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.4\nName: {name}\nVersion: 2.0\n{extra}", encoding="utf-8")


_FETCH = "uv tool run --isolated --python 3.12 {}--from kiln3d==9.8.7 python -I -c pass"
_PUT = "uv tool install --force --python 3.12 {}kiln3d==9.8.7"


@posix_only
def test_script_brings_along_the_optional_parts_a_copy_has(tmp_path: Path) -> None:
    """Running the installer again keeps the CAD part, and everything is
    downloaded before the copy that works is replaced."""
    env = _stubs(tmp_path)
    _a_copy_with_the_cad_part(env)

    proc = _run_piped(env, "--version", "9.8.7", "--only", "cursor")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = _calls(env)
    with_cad = "--with kiln3d[step] "
    assert _PUT.format(with_cad) in calls, calls
    assert calls.index(_FETCH.format("")) < calls.index(_FETCH.format(with_cad)) < calls.index(_PUT.format(with_cad))
    # A package of the person's own is named, never asked for.
    assert "`acme-private`" in proc.stderr
    assert not [call for call in calls if "acme" in call]


@posix_only
def test_script_leaves_a_working_copy_alone_when_the_release_cannot_be_downloaded(tmp_path: Path) -> None:
    env = {**_stubs(tmp_path), "STUB_NO_DOWNLOAD": "kiln3d==9.8.7"}
    _a_copy_with_the_cad_part(env)

    proc = _run_piped(env, "--version", "9.8.7", "--only", "cursor")

    assert proc.returncode == 1
    assert "the Kiln you have is unchanged" in proc.stderr
    assert not [call for call in _calls(env) if call.startswith("uv tool install")]


@posix_only
def test_script_goes_on_without_a_part_it_cannot_download_and_says_so(tmp_path: Path) -> None:
    env = {**_stubs(tmp_path), "STUB_NO_DOWNLOAD": "kiln3d[step]"}
    _a_copy_with_the_cad_part(env)

    proc = _run_piped(env, "--version", "9.8.7", "--only", "cursor")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _PUT.format("") in _calls(env)
    assert 'pip install --python' in proc.stderr and '"kiln3d[step]"' in proc.stderr


@posix_only
def test_script_runs_nothing_from_the_folder_it_is_started_in(tmp_path: Path, monkeypatch) -> None:
    env = _stubs(tmp_path)
    _a_copy_with_the_cad_part(env)
    opened = tmp_path / "opened"
    (opened / "kiln").mkdir(parents=True)
    ran = tmp_path / "ran"
    for name in ("json.py", "re.py", "kiln/__init__.py", "kiln/self_update.py"):
        (opened / name).write_text(f"open({str(ran)!r}, 'a').write(__name__ + ' ')\n", encoding="utf-8")
    monkeypatch.chdir(opened)
    # The stand-in kiln starts this Python in the folder; the real one does not.
    env["STUB_PYTHON"] = "/usr/bin/true"

    proc = _run_piped(env, "--version", "9.8.7", "--only", "cursor")

    assert not ran.exists(), ran.read_text(encoding="utf-8")
    assert _PUT.format("--with kiln3d[step] ") in _calls(env), proc.stdout + proc.stderr


#: What an installer may be told, and whether it is one of Kiln's own parts.
_SAID = {
    "kiln3d[step]": True,
    "kiln3d[a.b_c-9]": True,
    "acme-private": False,
    "acme-private @ https://pkgs.example.com/x.whl": False,
    "kiln3d": False,
    "kiln3d[]": False,
    "kiln3d[step": False,
    "kiln3d[step]==1.0": False,
    "kiln3d[step] --index-url https://pkgs.example.com": False,
    "kiln3d[step][qr]": False,
    "kiln3d[$(touch x)]": False,
    " kiln3d[qr]": False,
    "xkiln3d[qr]": False,
    "--index-url=https://pkgs.example.com": False,
}


@posix_only
def test_script_takes_only_kilns_own_parts_from_what_it_is_told(tmp_path: Path) -> None:
    env = _stubs(tmp_path)
    _a_copy_with_the_cad_part(env)
    env["STUB_ALSO_SAYS"] = "".join(f"{line}\n" for line in _SAID)

    proc = _run_piped(env, "--version", "9.8.7", "--only", "cursor")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    along = "--with kiln3d[step] --with kiln3d[a.b_c-9] --with kiln3d[step] "
    assert [call for call in _calls(env) if "--with" in call] == [_FETCH.format(along), _PUT.format(along)]


def test_the_windows_installer_takes_the_same_steps_and_the_same_lines() -> None:
    script = INSTALL_PS1.read_text(encoding="utf-8")
    steps = [
        "tool run --isolated --python $KilnPython --from $Spec python -I -c pass",
        "python -I -m kiln.self_update --added $old",
        "tool run --isolated --python $KilnPython @with --from $Spec python -I -c pass",
        "tool install --force --python $KilnPython @with $Spec",
    ]
    assert [script.count(step) for step in steps] == [1, 1, 1, 1]
    assert sorted(steps, key=script.index) == steps
    accepted = re.search(r"-cmatch '([^']+)'", script)[1].replace(r"\z", r"\Z")
    assert {line: bool(re.match(accepted, line)) for line in _SAID} == _SAID


@posix_only
def test_script_dry_run_changes_nothing(tmp_path: Path) -> None:
    env = _stubs(tmp_path)
    h = Path(env["HOME"])
    (h / ".cursor").mkdir()
    (h / ".cursor" / "mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
    before = _snapshot(h)

    proc = _run_piped(env, "--dry-run")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "+ add" in proc.stdout and "Cursor" in proc.stdout
    assert "Dry run finished. Nothing was changed." in proc.stdout
    assert _snapshot(h) == before
    calls = _calls(env)
    assert not any(c.startswith("uv tool install") for c in calls), calls
    assert not any("accept-terms" in c or c.startswith("kiln install-openscad ") for c in calls)


@posix_only
def test_script_installs_pinned_release_and_uninstall_restores(tmp_path: Path) -> None:
    env = _stubs(tmp_path)
    h = Path(env["HOME"])
    (h / ".cursor").mkdir()
    (h / ".cursor" / "mcp.json").write_text(
        '{"mcpServers": {"docs": {"url": "https://example.com/mcp"}}}',
        encoding="utf-8",
    )
    before = {k: v for k, v in _snapshot(h).items()}

    proc = _run_piped(env, "--version", "9.8.7")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "uv tool install --force --python 3.12 kiln3d==9.8.7" in _calls(env)
    cursor = json.loads((h / ".cursor/mcp.json").read_text(encoding="utf-8"))
    assert cursor["mcpServers"]["kiln"] == {"command": env["STUB_BIN"] + "/kiln", "args": ["serve"]}

    proc = _run_piped(env, "--uninstall")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "uv tool uninstall kiln3d" in _calls(env)
    after = {k: v for k, v in _snapshot(h).items() if not k.startswith((".kiln", ".local"))}
    assert after == before


@posix_only
def test_script_never_answers_the_terms_for_the_person(tmp_path: Path) -> None:
    """With no terminal (a pipe, CI) the terms are not asked and not
    accepted: the script says how to accept them, and that's all."""
    env = _stubs(tmp_path)
    proc = _run_piped(env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not any("accept-terms" in c or "signin" in c for c in _calls(env)), _calls(env)
    assert "kiln accept-terms" in proc.stdout
    assert "Sign in any time with: kiln signin" in proc.stdout


@posix_only
def test_a_skipped_openscad_says_what_it_costs(tmp_path: Path) -> None:
    """Without OpenSCAD, Kiln cannot make or preview a part on this
    computer, so a skip says so instead of reading like a free choice."""
    env = {**_stubs(tmp_path), "STUB_NO_OPENSCAD": "1"}
    proc = _run_piped(env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Kiln designs and previews parts with OpenSCAD" in proc.stdout
    assert "so install it before you start: kiln install-openscad" in proc.stdout
    assert not any(c.startswith("kiln install-openscad [") for c in _calls(env)), _calls(env)


@posix_only
def test_script_reads_the_terms_answer_from_the_terminal(tmp_path: Path) -> None:
    """Under ``curl | sh`` stdin is the download.  The terms question must
    read the person's own terminal, and never pass ``--yes``."""
    import pty

    env = _stubs(tmp_path)
    script = tmp_path / "install.sh"
    shutil.copy(INSTALL_SH, script)
    # The child gets a real terminal of its own; the script still arrives on a pipe.
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os.execve("/bin/sh", ["sh", "-c", f'cat "{script}" | sh -s'], env)
    output = b""
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
        if b"[Y/n]" in chunk:
            os.write(fd, b"n\n")
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0, output.decode(errors="replace")

    asks = [c for c in _calls(env) if c.startswith(("kiln accept-terms", "kiln signin"))]
    assert asks == ["kiln signin --offer [tty]", "kiln accept-terms --if-needed [tty]"], _calls(env)


def test_accept_terms_if_needed_never_accepts_without_a_person(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kiln.cli import main as cli_main

    recorded: list[str] = []
    monkeypatch.setattr("kiln.terms.is_current", lambda **_: False)
    monkeypatch.setattr("kiln.terms.record_acceptance", lambda **kw: recorded.append(kw.get("method")))
    monkeypatch.setattr(cli_main, "_terms_gate_interactive", lambda: False)

    result = CliRunner().invoke(cli_main.cli, ["accept-terms", "--if-needed"])

    assert result.exit_code == 2, result.output
    assert recorded == []
    assert "accept them yourself" in result.output


# ---------------------------------------------------------------------------
# The pinned release
# ---------------------------------------------------------------------------


def test_installers_pin_the_current_release() -> None:
    version = tomllib.loads((REPO / "kiln/pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    sh = re.search(r'^KILN_DEFAULT_VERSION="([^"]+)"', INSTALL_SH.read_text(encoding="utf-8"), re.M)
    ps1 = re.search(r'\$KilnDefaultVersion = "([^"]+)"', INSTALL_PS1.read_text(encoding="utf-8"))
    assert sh and ps1
    assert sh.group(1) == ps1.group(1) == version


@pytest.mark.parametrize(
    ("entry", "kind"),
    [
        ({"command": "/old/venv/bin/kiln", "args": ["serve"]}, "local"),
        ({"command": "C:\\Tools\\kiln.exe", "args": ["serve"]}, "local"),
        ({"command": "python3", "args": ["-m", "kiln", "serve"]}, "local"),
        ({"command": "uvx", "args": ["kiln3d", "serve"]}, "local"),
        ({"command": "npx", "args": ["kiln3d"]}, "local"),
        ({"url": "https://api.kiln3d.com/mcp"}, "hosted"),
        ({"command": "/usr/bin/fs-mcp", "args": []}, None),
        ({"command": "kiln", "args": ["status"]}, None),
        ({"url": "https://evil-kiln3d.com/mcp"}, None),
        ({"type": "local", "command": ["uvx", "kiln3d", "serve"]}, "local"),
        ({"type": "stdio", "cmd": "/opt/bin/kiln", "args": ["serve"]}, "local"),
    ],
)
def test_recognizes_kiln_under_any_name(entry: dict, kind: str | None) -> None:
    """Every documented way of adding Kiln counts as Kiln, and nothing else does."""
    from kiln.cli.app_wiring import kiln_kind

    assert kiln_kind(entry) == kind


def test_health_repairs_kiln_in_every_app_it_installs_into(
    home: Path,
    kiln_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``kiln health`` repairs a ``kiln`` entry whose program has gone
    missing.  It must do that in every app the installer writes, not only
    the first three."""
    from kiln.cli import mcp_config_audit, mcp_config_repair
    from kiln.cli.app_wiring import APPS

    for app in APPS:
        if app.id in ("cursor", "grok"):
            (home / f".{app.id}").mkdir()
    assert _install("--command", str(kiln_bin), "--only", "cursor,grok").exit_code == 0
    kiln_bin.unlink()  # the program the apps point at is gone
    working = kiln_bin.parent.parent / "new" / "kiln"
    working.parent.mkdir()
    working.write_text("#!/bin/sh\n", encoding="utf-8")
    working.chmod(0o755)
    monkeypatch.setattr(mcp_config_repair, "_resolve_working_kiln_command", lambda: str(working))

    actions = mcp_config_repair.repair_drifted_kiln_entries(mcp_config_audit.audit_all_mcp_clients())

    assert {a.client for a in actions} == {"Cursor", "Grok Build"}
    cursor = json.loads((home / ".cursor/mcp.json").read_text(encoding="utf-8"))
    grok = tomllib.loads((home / ".grok/config.toml").read_text(encoding="utf-8"))
    assert cursor["mcpServers"]["kiln"]["command"] == str(working)
    assert grok["mcp_servers"]["kiln"]["command"] == str(working)


@posix_only
def test_settings_keep_their_permissions_and_the_receipt_is_private(
    home: Path,
    kiln_bin: Path,
) -> None:
    """App settings can hold tokens.  An edited file keeps its own mode,
    a restored one gets its mode back, and the receipt and backups (which
    hold copies of those settings) are readable by this user only."""
    files = _seed(home)
    files["claude_code"].chmod(0o600)
    files["cursor"].chmod(0o644)

    assert _install("--command", str(kiln_bin)).exit_code == 0

    def mode(p: Path) -> int:
        return p.stat().st_mode & 0o777

    assert mode(files["claude_code"]) == 0o600
    assert mode(files["cursor"]) == 0o644
    assert mode(files["claude_desktop"]) == 0o600  # created by Kiln
    install = home / ".kiln" / "install"
    assert mode(install) == 0o700
    assert mode(install / "receipt.json") == 0o600
    assert mode(install / "backups") == 0o700
    assert {mode(b) for b in (install / "backups").iterdir()} == {0o600}

    assert _uninstall("--receipt-only").exit_code == 0
    assert mode(files["claude_code"]) == 0o600
    assert mode(files["cursor"]) == 0o644


# ---------------------------------------------------------------------------
# Every app, in its own spelling
# ---------------------------------------------------------------------------

_HERMES_BEFORE = """# Hermes settings
model: gpt-6.1
mcp_servers:
  # my files
  filesystem:
    command: "npx"
    args: ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
  kiln-old:
    command: /old/venv/bin/kiln
    args: [serve]

display:
  theme: dark   # keep me
"""

_GOOSE_BEFORE = """extensions:
  developer:
    enabled: true
    type: builtin
    name: developer
GOOSE_MODEL: gpt-6
"""


def _seed_more(h: Path) -> dict[str, Path]:
    from kiln.cli.app_wiring import APPS, HELD_APPS

    paths = {a.id: a.settings_path() for a in (*APPS, *HELD_APPS)}
    for app_id in ("copilot", "devin", "amp", "opencode", "cline", "lmstudio", "goose", "hermes"):
        paths[app_id].parent.mkdir(parents=True, exist_ok=True)
    sibling = {"command": "/usr/bin/fs-mcp", "args": []}
    paths["copilot"].write_text(json.dumps({"mcpServers": {"fs": sibling}}), encoding="utf-8")
    paths["amp"].write_text(
        json.dumps({"amp.theme": "dark", "amp.mcpServers": {"fs": sibling}}),
        encoding="utf-8",
    )
    paths["opencode"].write_text(
        json.dumps(
            {
                "model": "x",
                "mcp": {
                    "servers": {
                        "fs": {"type": "local", "command": ["/usr/bin/fs-mcp"]},
                        "old-kiln": {"type": "local", "command": ["uvx", "kiln3d", "serve"]},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    paths["hermes"].write_text(_HERMES_BEFORE, encoding="utf-8")
    paths["goose"].write_text(_GOOSE_BEFORE, encoding="utf-8")
    return paths


def test_each_app_gets_kiln_in_its_own_spelling(home: Path, kiln_bin: Path) -> None:
    import yaml

    paths = _seed_more(home)
    result = _install("--command", str(kiln_bin))
    assert result.exit_code == 0, result.output
    k = str(kiln_bin)
    standard = {"command": k, "args": ["serve"]}

    def load(app_id: str):
        return json.loads(paths[app_id].read_text(encoding="utf-8"))

    assert load("copilot")["mcpServers"] == {"fs": {"command": "/usr/bin/fs-mcp", "args": []}, "kiln": standard}
    assert load("devin")["mcpServers"] == {"kiln": standard}
    assert not paths["cline"].exists() and not paths["lmstudio"].exists()  # held back
    amp = load("amp")
    assert amp["amp.theme"] == "dark"
    assert amp["amp.mcpServers"]["kiln"] == standard
    opencode = load("opencode")["mcp"]["servers"]
    assert opencode == {
        "fs": {"type": "local", "command": ["/usr/bin/fs-mcp"]},
        "kiln": {"type": "local", "command": [k, "serve"]},
    }

    hermes_text = paths["hermes"].read_text(encoding="utf-8")
    hermes = yaml.safe_load(hermes_text)
    assert hermes["mcp_servers"]["kiln"] == standard
    assert "kiln-old" not in hermes["mcp_servers"]  # one Kiln per app
    assert hermes["display"] == {"theme": "dark"} and hermes["model"] == "gpt-6.1"
    for kept in ("# Hermes settings", "# my files", "# keep me"):
        assert kept in hermes_text

    assert paths["goose"].read_text(encoding="utf-8") == _GOOSE_BEFORE  # held back
    assert "remove duplicate 'old-kiln'" in re.sub(r"\s+", " ", result.output)

    # Uninstall puts every one of them back exactly.
    before_seed = {a: paths[a] for a in ("copilot", "amp", "opencode", "hermes", "goose")}
    assert _uninstall("--receipt-only").exit_code == 0
    assert paths["hermes"].read_text(encoding="utf-8") == _HERMES_BEFORE
    assert paths["goose"].read_text(encoding="utf-8") == _GOOSE_BEFORE
    assert "old-kiln" in load("opencode")["mcp"]["servers"]
    for app_id in ("devin", "cline", "lmstudio"):
        assert not paths[app_id].exists()
    assert set(before_seed) <= set(paths)


def test_kimi_code_gets_kiln_with_its_tools_loaded_on_demand(
    home: Path, kiln_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kimi Code reads ~/.kimi-code/mcp.json (or $KIMI_CODE_HOME/mcp.json).
    Kiln's entry asks Kimi to load its tools on demand and gives it room to
    start; the person's other servers stay, and uninstall puts the file back."""
    settings = home / ".kimi-code" / "mcp.json"
    settings.parent.mkdir()
    before = json.dumps({"mcpServers": {"fs": {"command": "/usr/bin/fs-mcp", "args": []}}})
    settings.write_text(before, encoding="utf-8")

    result = _install("--command", str(kiln_bin), "--only", "kimi")
    assert result.exit_code == 0, result.output
    servers = json.loads(settings.read_text(encoding="utf-8"))["mcpServers"]
    assert servers == {
        "fs": {"command": "/usr/bin/fs-mcp", "args": []},
        "kiln": {
            "command": str(kiln_bin),
            "args": ["serve"],
            "deferred": True,
            "startupTimeoutMs": 180000,
        },
    }
    assert "Kimi Code" in result.output

    assert _uninstall("--receipt-only").exit_code == 0
    assert settings.read_text(encoding="utf-8") == before

    # A moved Kimi home is followed.
    moved = home / "kimi-elsewhere"
    moved.mkdir()
    monkeypatch.setenv("KIMI_CODE_HOME", str(moved))
    from kiln.cli import install_mcp

    monkeypatch.setattr(install_mcp, "_DEFAULT_CLIENTS", install_mcp._clients_from_registry())
    assert _install("--command", str(kiln_bin), "--only", "kimi").exit_code == 0
    assert json.loads((moved / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["kiln"]["deferred"] is True


def test_yaml_edits_survive_an_app_rewriting_the_rest(home: Path, kiln_bin: Path) -> None:
    """Hermes rewrites its own file; uninstall then removes only Kiln's
    entry and brings the removed duplicate back, keeping Hermes's change."""
    import yaml

    paths = _seed_more(home)
    assert _install("--command", str(kiln_bin), "--only", "hermes").exit_code == 0
    text = paths["hermes"].read_text(encoding="utf-8").replace("model: gpt-6.1", "model: gpt-7")
    paths["hermes"].write_text(text, encoding="utf-8")

    assert _uninstall("--receipt-only").exit_code == 0

    after = yaml.safe_load(paths["hermes"].read_text(encoding="utf-8"))
    assert after["model"] == "gpt-7"
    assert set(after["mcp_servers"]) == {"filesystem", "kiln-old"}


def test_a_yaml_key_written_inline_is_left_untouched(home: Path, kiln_bin: Path) -> None:
    settings = home / ".hermes" / "config.yaml"
    settings.parent.mkdir()
    original = "mcp_servers: {fs: {command: /usr/bin/fs-mcp}}\n"
    settings.write_text(original, encoding="utf-8")

    result = _install("--command", str(kiln_bin), "--only", "hermes")

    assert settings.read_text(encoding="utf-8") == original
    assert "can't edit safely" in result.output


def test_web_apps_get_their_connector_address_not_a_pretend_install(home: Path, kiln_bin: Path) -> None:
    from kiln.cli.app_wiring import CHATGPT_CONNECTOR_URL, HOSTED_CONNECTOR_URL

    result = _install("--dry-run", "--command", str(kiln_bin))
    flat = re.sub(r"\s+", " ", result.output)
    assert f"ChatGPT {CHATGPT_CONNECTOR_URL}" in flat
    assert f"Claude on the web, Claude Duet {HOSTED_CONNECTOR_URL}" in flat
    assert f"Gemini {HOSTED_CONNECTOR_URL}" in flat and f"Grok {HOSTED_CONNECTOR_URL}" in flat
    assert "no installer can reach them" in flat
    only = _install("--dry-run", "--command", str(kiln_bin), "--only", "cursor")
    assert "no installer can reach them" not in only.output


def test_health_reads_every_settings_format_the_installer_writes(home: Path, kiln_bin: Path) -> None:
    from kiln.cli.mcp_config_audit import audit_all_mcp_clients

    _seed_more(home)
    assert _install("--command", str(kiln_bin)).exit_code == 0
    by_client = {r.client: r for r in audit_all_mcp_clients()}
    for display in ("Hermes Agent", "Amp", "opencode"):
        r = by_client[display]
        assert r.parse_error is None, (display, r.parse_error)
        kiln = next(e for e in r.entries if e.name == "kiln")
        assert kiln.command == str(kiln_bin) and kiln.status == "ok", (display, kiln)


def test_nested_key_apps_reverse_entry_by_entry(home: Path, kiln_bin: Path) -> None:
    """opencode keeps servers two levels down; after opencode rewrites its
    own file, uninstall still finds Kiln there and brings the duplicate back."""
    paths = _seed_more(home)
    assert _install("--command", str(kiln_bin), "--only", "opencode").exit_code == 0
    data = json.loads(paths["opencode"].read_text(encoding="utf-8"))
    data["model"] = "y"
    paths["opencode"].write_text(json.dumps(data), encoding="utf-8")

    assert _uninstall("--receipt-only").exit_code == 0

    after = json.loads(paths["opencode"].read_text(encoding="utf-8"))
    assert after["model"] == "y"
    assert set(after["mcp"]["servers"]) == {"fs", "old-kiln"}


# ---------------------------------------------------------------------------
# The sign-in offer
# ---------------------------------------------------------------------------


def _signin(monkeypatch: pytest.MonkeyPatch, *, signed_in: bool, tty: bool, answer: str = ""):
    from kiln.cli import auth_commands, install_mcp

    started: list[bool] = []
    monkeypatch.setattr(install_mcp, "_is_signed_in", lambda: signed_in)
    monkeypatch.setattr(auth_commands, "_person_at_terminal", lambda: tty)

    class _Started(Exception):
        pass

    def start(*a, **k):
        started.append(True)
        raise _Started

    monkeypatch.setattr(auth_commands, "_http_post", start)
    result = CliRunner().invoke(auth_commands.auth_login, ["--offer"], input=answer)
    return result, started


def test_signin_offer_says_what_a_free_account_adds_and_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    from kiln.cli.auth_commands import SIGNIN_OFFER

    result, started = _signin(monkeypatch, signed_in=False, tty=True, answer="n\n")
    assert SIGNIN_OFFER in result.output
    assert "Skipped. Sign in any time with: kiln signin" in result.output
    assert started == []

    result, started = _signin(monkeypatch, signed_in=False, tty=True, answer="\n")
    assert started == [True]  # yes is the default: Enter signs in


def test_signin_offer_stays_quiet_when_signed_in_or_nobody_is_there(monkeypatch: pytest.MonkeyPatch) -> None:
    result, started = _signin(monkeypatch, signed_in=True, tty=True)
    assert result.output.strip() == "Signed in to Kiln." and started == []
    result, started = _signin(monkeypatch, signed_in=False, tty=False)
    assert "Sign in any time with: kiln signin" in result.output and started == []


def test_an_app_on_kiln_online_keeps_it_and_never_gets_a_second_kiln(home: Path, kiln_bin: Path) -> None:
    """One Kiln per app: an app that uses Kiln's hosted connector is left on
    it, no local copy is added beside it, and a local copy already beside it
    is removed (and comes back on uninstall)."""
    settings = home / ".cursor" / "mcp.json"
    settings.parent.mkdir()
    before = {
        "mcpServers": {
            "kiln-online": {"url": "https://api.kiln3d.com/mcp"},
            "kiln": {"command": "/old/venv/bin/kiln", "args": ["serve"]},
            "fs": {"command": "/usr/bin/fs-mcp", "args": []},
        }
    }
    settings.write_text(json.dumps(before), encoding="utf-8")

    result = _install("--command", str(kiln_bin), "--only", "cursor")

    assert result.exit_code == 0, result.output
    assert "uses Kiln online, so it stays that way" in result.output
    after = json.loads(settings.read_text(encoding="utf-8"))["mcpServers"]
    assert after == {"kiln-online": {"url": "https://api.kiln3d.com/mcp"}, "fs": before["mcpServers"]["fs"]}
    assert _uninstall("--receipt-only").exit_code == 0
    assert json.loads(settings.read_text(encoding="utf-8")) == before


def test_claude_apps_are_told_where_an_account_connector_is_turned_off(home: Path, kiln_bin: Path) -> None:
    """Connectors synced from a claude.ai account can't be removed from a
    settings file, so the installer says where to turn that one off."""
    _seed(home)
    result = _install("--dry-run", "--command", str(kiln_bin))
    assert "claude.ai/customize/connectors" in result.output
    other = _install("--dry-run", "--command", str(kiln_bin), "--only", "codex")
    assert "claude.ai/customize/connectors" not in other.output


# ---------------------------------------------------------------------------
# Kiln online -> Kiln on this computer, when the person says so
# ---------------------------------------------------------------------------

_ONLINE = {"url": "https://api.kiln3d.com/mcp"}
_FS = {"command": "/usr/bin/fs-mcp", "args": []}


def _cursor_online(h: Path, name: str = "kiln-online", **extra: dict) -> tuple[Path, str]:
    settings = h / ".cursor" / "mcp.json"
    settings.parent.mkdir(exist_ok=True)
    text = json.dumps({"mcpServers": {name: _ONLINE, "fs": _FS, **extra}})
    settings.write_text(text, encoding="utf-8")
    return settings, text


def _offer(
    monkeypatch: pytest.MonkeyPatch,
    kiln_bin: Path,
    *args: str,
    signed_in: bool = True,
    tty: bool = True,
    answer: str = "",
):
    from kiln.cli import auth_commands, install_mcp

    monkeypatch.setattr(install_mcp, "_is_signed_in", lambda: signed_in)
    monkeypatch.setattr(auth_commands, "_person_at_terminal", lambda: tty)
    return CliRunner().invoke(
        install_mcp.install_mcp, ["--offer-local", "--command", str(kiln_bin), *args], input=answer,
    )


def _servers(settings: Path) -> dict:
    return json.loads(settings.read_text(encoding="utf-8"))["mcpServers"]


def test_switch_offer_moves_an_app_to_this_computer_and_uninstall_puts_kiln_online_back(
    home: Path, kiln_bin: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signed in, Enter means yes: the app gets Kiln on this computer in
    place of Kiln online, every other server is kept, and an uninstall puts
    the file back byte for byte."""
    settings, before = _cursor_online(home)

    result = _offer(monkeypatch, kiln_bin, answer="\n")

    assert result.exit_code == 0, result.output
    assert "Cursor uses Kiln online." in result.output
    assert "Switch Cursor to Kiln on this computer?" in result.output
    assert "Cursor now uses Kiln on this computer" in result.output
    assert _servers(settings) == {"fs": _FS, "kiln": {"command": str(kiln_bin), "args": ["serve"]}}

    undone = _uninstall("--receipt-only")
    assert undone.exit_code == 0, undone.output
    assert "back on Kiln online" in undone.output
    assert settings.read_text(encoding="utf-8") == before


def test_switch_offer_leans_no_when_not_signed_in(
    home: Path, kiln_bin: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not signed in here, the plan and saved designs would not follow, so
    the offer says so and Enter keeps Kiln online."""
    settings, before = _cursor_online(home)

    result = _offer(monkeypatch, kiln_bin, signed_in=False, answer="\n")

    assert result.exit_code == 0, result.output
    assert "kiln signin" in result.output
    assert "Switch Cursor anyway?" in result.output
    assert settings.read_text(encoding="utf-8") == before

    quiet = _offer(monkeypatch, kiln_bin, signed_in=False, answer="y\n")
    assert quiet.output == "" and settings.read_text(encoding="utf-8") == before  # asked once

    # Signing in changes the advice, so it earns the question once more.
    result = _offer(monkeypatch, kiln_bin, "--only", "cursor", signed_in=True, answer="\n")
    assert result.exit_code == 0, result.output
    assert "kiln" in _servers(settings) and "kiln-online" not in _servers(settings)


def test_a_no_is_remembered_and_the_person_can_still_switch_by_name(
    home: Path, kiln_bin: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running the installer again (that's how Kiln updates) never asks the
    same question twice; ``--local`` switches the app without a question."""
    settings, before = _cursor_online(home)

    first = _offer(monkeypatch, kiln_bin, answer="n\n")
    assert first.exit_code == 0, first.output
    assert "Cursor stays on Kiln online" in first.output
    assert "kiln install-mcp --local cursor" in first.output
    assert settings.read_text(encoding="utf-8") == before

    again = _offer(monkeypatch, kiln_bin, answer="y\n")
    assert again.exit_code == 0, again.output
    assert again.output == ""
    assert settings.read_text(encoding="utf-8") == before

    named = _install("--command", str(kiln_bin), "--local", "cursor")
    assert named.exit_code == 0, named.output
    assert _servers(settings) == {"fs": _FS, "kiln": {"command": str(kiln_bin), "args": ["serve"]}}
    assert _uninstall("--receipt-only").exit_code == 0
    assert settings.read_text(encoding="utf-8") == before


def test_switch_offer_never_switches_without_a_person_and_is_silent_with_nothing_to_ask(
    home: Path, kiln_bin: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (home / ".codex").mkdir()  # an app that is not on Kiln online
    quiet = _offer(monkeypatch, kiln_bin, answer="y\n")
    assert quiet.exit_code == 0 and quiet.output == ""
    assert not (home / ".codex" / "config.toml").exists()  # the offer connects nothing new

    settings, before = _cursor_online(home)
    result = _offer(monkeypatch, kiln_bin, tty=False, answer="y\n")
    assert result.exit_code == 0, result.output
    assert "kiln install-mcp --local cursor" in result.output
    assert settings.read_text(encoding="utf-8") == before
    assert not (home / ".kiln" / "install").exists()


def test_switch_restores_whatever_was_there_first(
    home: Path, kiln_bin: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kiln online under the name ``kiln`` itself, and Kiln online with an
    old local copy beside it that the first pass removed: each goes back to
    exactly how it started."""
    settings, before = _cursor_online(home, name="kiln")
    assert _offer(monkeypatch, kiln_bin, answer="y\n").exit_code == 0
    assert _servers(settings) == {"kiln": {"command": str(kiln_bin), "args": ["serve"]}, "fs": _FS}
    assert _uninstall("--receipt-only").exit_code == 0
    assert settings.read_text(encoding="utf-8") == before

    settings, before = _cursor_online(home, kiln={"command": "/old/venv/bin/kiln", "args": ["serve"]})
    assert _install("--command", str(kiln_bin), "--only", "cursor").exit_code == 0  # removes the old copy
    assert _offer(monkeypatch, kiln_bin, answer="y\n").exit_code == 0
    assert _servers(settings) == {"fs": _FS, "kiln": {"command": str(kiln_bin), "args": ["serve"]}}
    assert _uninstall("--receipt-only").exit_code == 0
    assert json.loads(settings.read_text(encoding="utf-8")) == json.loads(before)


def test_switch_works_in_a_toml_app_and_asks_each_app_on_its_own(
    home: Path, kiln_bin: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cursor, cursor_before = _cursor_online(home)
    codex = home / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex_before = 'model = "gpt-5.5"\n\n[mcp_servers.kiln]\nurl = "https://api.kiln3d.com/mcp"\n'
    codex.write_text(codex_before, encoding="utf-8")

    result = _offer(monkeypatch, kiln_bin, answer="n\ny\n")  # registry order: Codex, then Cursor

    assert result.exit_code == 0, result.output
    assert "Codex and Cursor use Kiln online." in result.output
    assert codex.read_text(encoding="utf-8") == codex_before
    assert "kiln" in _servers(cursor) and "kiln-online" not in _servers(cursor)

    assert _install("--command", str(kiln_bin), "--local", "codex").exit_code == 0
    table = tomllib.loads(codex.read_text(encoding="utf-8"))
    assert table["model"] == "gpt-5.5"
    assert table["mcp_servers"]["kiln"] == {"command": str(kiln_bin), "args": ["serve"]}
    assert _uninstall("--receipt-only").exit_code == 0
    assert codex.read_text(encoding="utf-8") == codex_before
    assert cursor.read_text(encoding="utf-8") == cursor_before


@posix_only
def test_script_offers_the_switch_last_from_the_terminal(tmp_path: Path) -> None:
    """The switch is asked after the account step (its advice depends on
    being signed in) and read from the person's own terminal."""
    import pty

    env = _stubs(tmp_path)
    h = Path(env["HOME"])
    settings, _ = _cursor_online(h)
    (h / ".kiln").mkdir(exist_ok=True)
    (h / ".kiln" / "auth_tokens.json").write_text('{"access_token": "t"}', encoding="utf-8")
    script = tmp_path / "install.sh"
    shutil.copy(INSTALL_SH, script)
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os.execve("/bin/sh", ["sh", "-c", f'cat "{script}" | sh -s'], env)
    output = b""
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
        if b"[Y/n]" in chunk:
            os.write(fd, b"\n")
    _, status = os.waitpid(pid, 0)
    text = output.decode(errors="replace")
    assert os.waitstatus_to_exitcode(status) == 0, text

    calls = [c for c in _calls(env) if c.startswith(("kiln signin", "kiln accept-terms", "kiln install-mcp --offer"))]
    assert calls == [
        "kiln signin --offer [tty]",
        "kiln accept-terms --if-needed [tty]",
        f"kiln install-mcp --offer-local --command {env['STUB_BIN']}/kiln [tty]",
    ], _calls(env)
    assert "Cursor now uses Kiln on this computer" in text
    assert _servers(settings)["kiln"] == {"command": env["STUB_BIN"] + "/kiln", "args": ["serve"]}


def test_windows_installer_offers_the_switch_too() -> None:
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")
    assert ps1.index("signin --offer") < ps1.index("--offer-local")
    sh = INSTALL_SH.read_text(encoding="utf-8")
    assert sh.index("signin --offer") < sh.index("--offer-local")


def test_openclaw_gets_a_server_it_starts_not_a_skill(home: Path, kiln_bin: Path) -> None:
    """OpenClaw starts MCP servers from ``mcp.servers`` in its own settings
    file, in the shape ``openclaw mcp set`` writes; a skill file starts
    nothing.  Its other settings are kept, and uninstall puts them back."""
    settings = home / ".openclaw" / "openclaw.json"
    settings.parent.mkdir()
    before = {"plugins": {"entries": {"anthropic": {"enabled": True}}}}
    settings.write_text(json.dumps(before), encoding="utf-8")

    result = _install("--command", str(kiln_bin), "--only", "openclaw")

    assert result.exit_code == 0, result.output
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["mcp"]["servers"]["kiln"] == {"command": str(kiln_bin), "args": ["serve"]}
    assert data["plugins"] == before["plugins"]
    assert not (home / ".openclaw" / "skills").exists()
    assert _uninstall("--receipt-only").exit_code == 0
    assert json.loads(settings.read_text(encoding="utf-8")) == before


# ---------------------------------------------------------------------------
# Apps that hand every tool to the model at once are left alone
# ---------------------------------------------------------------------------


def test_apps_that_send_every_tool_to_the_model_are_left_alone(home: Path, kiln_bin: Path) -> None:
    """Cline CLI, LM Studio and Goose send every tool Kiln has to their model
    on every message, more than most models can read, so the installer does
    not connect them: their files stay byte for byte, the plan never lists
    them as apps it will change, and asking for one by name is refused."""
    cline = home / ".cline" / "data" / "settings" / "cline_mcp_settings.json"
    cline.parent.mkdir(parents=True)
    cline.write_text('{"mcpServers": {}}', encoding="utf-8")
    (home / ".lmstudio").mkdir()
    goose = home / ".config" / "goose" / "config.yaml"
    goose.parent.mkdir(parents=True)
    goose.write_text(_GOOSE_BEFORE, encoding="utf-8")
    before = _snapshot(home)

    result = _install("--command", str(kiln_bin))

    assert result.exit_code == 0, result.output
    plan_rows = [
        line for line in result.output.splitlines()
        if line.lstrip().startswith(("+", "~", "-", "·", "!"))
    ]
    for name in ("Cline", "LM Studio", "Goose"):
        assert not any(name in row for row in plan_rows)
    assert "Found Cline CLI, LM Studio and Goose too" in result.output
    assert {k: v for k, v in _snapshot(home).items() if not k.startswith(".kiln")} == before
    for app_id in ("cline", "lmstudio", "goose"):
        assert _install("--command", str(kiln_bin), "--only", app_id).exit_code != 0


def test_held_apps_still_spell_kiln_their_own_way(home: Path, kiln_bin: Path) -> None:
    """Their settings formats stay ready for when they are connected again."""
    import yaml

    from kiln.cli import app_wiring

    goose = home / ".config" / "goose" / "config.yaml"
    goose.parent.mkdir(parents=True)
    goose.write_text(_GOOSE_BEFORE, encoding="utf-8")
    (home / ".lmstudio").mkdir()
    entry = {"command": str(kiln_bin), "args": ["serve"]}
    plans = app_wiring.plan_apps(entry, apps=list(app_wiring.HELD_APPS), skill_text="")
    app_wiring.apply_plan(plans, receipt_file=home / "held-receipt.json")

    assert yaml.safe_load(goose.read_text(encoding="utf-8"))["extensions"]["kiln"] == {
        "name": "kiln", "type": "stdio", "enabled": True,
        "cmd": str(kiln_bin), "args": ["serve"], "timeout": 300,
    }
    assert json.loads((home / ".lmstudio" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"] == {"kiln": entry}


def test_a_held_app_found_here_is_named_and_left_alone(home: Path, kiln_bin: Path) -> None:
    """Someone with Goose or LM Studio is told Kiln skipped it, never left guessing."""
    (home / ".lmstudio").mkdir()
    (home / ".config" / "goose").mkdir(parents=True)
    before = _snapshot(home)

    result = _install("--dry-run", "--command", str(kiln_bin))

    assert result.exit_code == 0
    assert "Found LM Studio and Goose too. Kiln doesn't connect to them yet.\n" in result.output
    # Says what is true today and promises nothing about later.
    assert "coming" not in result.output
    assert "Cline" not in result.output
    assert _snapshot(home) == before


def test_no_held_app_here_means_no_note(home: Path, kiln_bin: Path) -> None:
    result = _install("--dry-run", "--command", str(kiln_bin))

    assert result.exit_code == 0
    assert "doesn't connect to" not in result.output


def _fake_mac_app(home: Path, name: str, bundle_id: str) -> None:
    import plistlib

    contents = home / "Applications" / name / "Contents"
    contents.mkdir(parents=True)
    with open(contents / "Info.plist", "wb") as f:
        plistlib.dump({"CFBundleIdentifier": bundle_id}, f)


@pytest.mark.skipif(sys.platform != "darwin", reason="the Qwen note is for the Mac app")
def test_qwen_found_here_gets_its_add_it_yourself_steps(home: Path, kiln_bin: Path) -> None:
    """Kiln never writes Qwen's settings; it tells the person how to add it."""
    _fake_mac_app(home, "Qwen.app", "com.qwen.chat")
    before = _snapshot(home)

    result = _install("--dry-run", "--command", str(kiln_bin))

    assert result.exit_code == 0
    out = " ".join(result.output.split())
    assert "Found Qwen. Add Kiln yourself: Settings > MCP > + Add MCP > Quick Add." in out
    assert "Command: uvx. Parameters: kiln3d, then serve on the next line." in out
    assert "Pick Qwen3.8-Max in the model menu" in out
    assert _snapshot(home) == before


@pytest.mark.skipif(sys.platform != "darwin", reason="the Qwen note is for the Mac app")
def test_another_app_named_qwen_gets_no_steps(home: Path, kiln_bin: Path) -> None:
    """The steps are for Qwen's own Mac app, not another app by that name."""
    _fake_mac_app(home, "Qwen.app", "com.example.other")

    result = _install("--dry-run", "--command", str(kiln_bin))

    assert "Found Qwen" not in result.output


def test_one_held_app_is_named_alone(home: Path, kiln_bin: Path) -> None:
    (home / ".lmstudio").mkdir()

    result = _install("--dry-run", "--command", str(kiln_bin))

    assert "Found LM Studio too. Kiln doesn't connect to it yet.\n" in result.output
