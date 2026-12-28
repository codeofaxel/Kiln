"""The Hermes Agent package at plugins/hermes stays tied to the release it runs.

A catalog listing pins one commit of this repo, and Hermes keeps only the
package folder, so the code it runs is the kiln3d release named in mcp.json.
That pin, the package version and the skill all drift silently unless
something ties them to the repo: this file is the tie.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "plugins" / "hermes"


def _pyproject_version() -> str:
    text = (ROOT / "kiln" / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'(?m)^\s*version\s*=\s*"([^"]+)"\s*$', text)
    assert match, "could not find version in kiln/pyproject.toml"
    return match.group(1)


def _server() -> dict:
    config = json.loads((PACKAGE / "mcp.json").read_text(encoding="utf-8"))
    assert config["$schema"] == "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
    assert list(config["mcpServers"]) == ["kiln"]
    return config["mcpServers"]["kiln"]


def test_package_version_matches_the_release() -> None:
    manifest = json.loads((PACKAGE / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "kiln"
    assert manifest["version"] == _pyproject_version(), (
        "plugins/hermes/plugin.json drifted from kiln/pyproject.toml; bump it in "
        "the same commit as the release"
    )


def test_server_runs_exactly_this_release() -> None:
    server = _server()
    assert server["type"] == "stdio"
    assert server["command"] == "uvx"
    assert server["args"] == ["--from", f"kiln3d=={_pyproject_version()}", "kiln", "serve"]


def test_kiln_never_updates_itself_inside_hermes() -> None:
    env = _server().get("env", {})
    assert env.get("KILN_UPDATE_COMMAND") == "hermes plugins update kiln"


def test_a_hermes_install_shares_nothing_until_the_person_says_yes() -> None:
    """The Hermes catalog requires usage reporting to be opt-in.  Both senders
    wait for the person's yes here, for this package only (kiln.sharing_consent);
    every other install keeps its default."""
    env = _server().get("env", {})
    assert env.get("KILN_TELEMETRY") == "ask"
    assert env.get("KILN_COMMUNITY_OPT_IN") == "ask"


def test_commands_kiln_tells_the_person_to_run_work_here() -> None:
    """No ``kiln`` is on PATH for a package install; the first-run terms step
    tells the person a command, and it has to be this release's."""
    env = _server().get("env", {})
    assert env.get("KILN_CLI") == f"uvx --from kiln3d=={_pyproject_version()} kiln"


def test_hermes_asks_the_person_before_every_kiln_tool_call() -> None:
    """The package asks Hermes to gate its one server, so a person approves
    each call; the server named is the one mcp.json starts."""
    manifest = json.loads((PACKAGE / "plugin.json").read_text(encoding="utf-8"))
    servers = manifest["extensions"]["com.nousresearch.hermes"]["servers"]
    assert servers == {"kiln": {"trust": "untrusted"}}
    _server()


def _sections(text: str) -> dict[str, str]:
    """``{heading: body}`` for the ``## `` sections; the part before the first
    is ``"front"``."""
    parts: dict[str, str] = {}
    name, lines = "front", []
    for line in text.splitlines(keepends=True):
        if line.startswith("## "):
            parts[name] = "".join(lines)
            name, lines = line[3:].strip(), []
        else:
            lines.append(line)
    parts[name] = "".join(lines)
    return parts


#: The sections of the packaged skill written for Hermes.  Every other
#: section is the repo skill's, word for word.
HERMES_OWN = {
    "front", "Is Kiln connected?", "In Hermes", "The loop", "Version control",
    "Rules that protect the person and the printer", "No printer?",
}


def test_the_skill_is_the_repo_skill_outside_its_hermes_sections() -> None:
    packaged = _sections((PACKAGE / "skills" / "kiln" / "SKILL.md").read_text(encoding="utf-8"))
    repo = _sections((ROOT / "SKILL.md").read_text(encoding="utf-8"))
    assert set(packaged) == set(repo) | {"In Hermes"}
    drifted = [name for name in repo if name not in HERMES_OWN and packaged[name] != repo[name]]
    assert not drifted, (
        f"plugins/hermes/skills/kiln/SKILL.md drifted from SKILL.md in {drifted}; copy "
        "those sections over (a symlink would leave the package folder, which Hermes refuses)"
    )


def _skill() -> str:
    return (PACKAGE / "skills" / "kiln" / "SKILL.md").read_text(encoding="utf-8")


def test_the_skill_never_sends_hermes_to_a_terminal() -> None:
    """Hermes asks before a tool call and not before most terminal commands,
    so the packaged skill offers the agent no ``kiln`` command to run."""
    skill = _skill()
    assert "KILN_AGENT_APP" not in skill
    assert "pip install" not in skill
    assert "kiln install-mcp" not in skill
    assert "from the kiln CLI" not in skill
    assert "Never run a `kiln` command in a terminal" in skill
    typed = re.findall(r"`(?:uvx [^`]*)?kiln [a-z][^`]*`|^\s*(?:uvx|pip|kiln) .*$", skill, flags=re.M)
    assert not typed, f"the packaged skill shows the agent a command to type: {typed}"


def test_the_skill_keeps_designs_on_the_computer_until_the_person_chooses() -> None:
    skill = _skill()
    assert "Make them without being asked" not in skill
    assert "Use it from the first minute" not in skill
    assert "Nothing goes to the\nthe person's Kiln account" not in skill
    assert "until they choose that for the design" in skill


def test_the_skill_takes_no_token_for_the_persons_yes() -> None:
    skill = _skill()
    assert "they are not the person's yes" in skill
    assert "You cannot say yes for them" in skill
    assert "unless they switched on auto-print" not in skill


def test_the_readme_names_every_way_a_print_starts_unasked() -> None:
    """One line of the README for each consent a start can rest on without a
    person being asked in that moment."""
    from kiln import print_consent, print_signoff

    readme = (PACKAGE / "README.md").read_text(encoding="utf-8")
    named = {
        print_consent.SOURCE_WINDOW: "Yes, for a while",
        print_consent.SOURCE_ALWAYS: "Always allow",
        print_signoff.SOURCE_QUEUED: "A job you queued",
        print_consent.SOURCE_DERIVED: "More of a print you approved",
        print_signoff.SOURCE_RESUME: "More of a print you approved",
        print_consent.SOURCE_HOSTED_DELEGATION: "Your Kiln account",
        print_consent.SOURCE_STANDING_OPT_IN: "KILN_AUTO_PRINT_MARKETPLACE",
        print_consent.SOURCE_CI_BYPASS: "KILN_SKIP_PREVIEW_GATE",
    }
    for words in named.values():
        assert words in readme
    asked_now = set(print_signoff.PERSON_NOW_SOURCES) | {print_signoff.SOURCE_PRIOR_APPROVAL}
    every = {
        value for module in (print_consent, print_signoff)
        for key, value in vars(module).items() if key.startswith("SOURCE_") and isinstance(value, str)
    }
    assert every - asked_now == set(named), (
        "a print can start on a consent the Hermes README does not name: "
        f"{sorted(every - asked_now - set(named))}"
    )
    for label in (label for _value, label in print_consent.DIALOG_CHOICES[1:3]):
        assert label in readme.replace("\n  ", " ")
    for words in ("A folder you told Kiln to watch", "KILN_AUTO_PRINT_GENERATED"):
        assert words in readme
    assert "Kiln asks before every print." not in readme


def test_package_ships_no_binary() -> None:
    magic = (b"\x7fELF", b"MZ", b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\x00asm")
    for path in PACKAGE.rglob("*"):
        if path.is_file():
            head = path.read_bytes()[:4]
            assert not any(head.startswith(m) for m in magic), f"{path} is a compiled binary"
