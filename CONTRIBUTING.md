# Contributing to Kiln

Thanks for your interest in contributing to Kiln! Here's how to get started.

## Development Setup

```bash
# Clone the repo
git clone https://github.com/codeofaxel/Kiln.git
cd Kiln

# Create a virtualenv (recommended)
python3 -m venv .venv && source .venv/bin/activate

# Install both packages in editable mode with dev extras
pip3 install -e "./kiln[dev,bambu]"
pip3 install -e "./octoprint-cli[dev]"

# Install the commit-time gate as a commit-msg hook (stdlib only, no extra
# tooling).  It refuses private editorial language and private-tier leaks
# in the staged files and the commit message — the same checks CI runs.
cat > .git/hooks/commit-msg <<'EOF'
#!/bin/sh
exec python3 "$(git rev-parse --show-toplevel)/scripts/check_public_language.py" --staged --message-file "$1"
EOF
chmod +x .git/hooks/commit-msg
```

## Running Tests

```bash
# Kiln public (8,673 tests — combined w/ kiln-pro: 11,926)
cd kiln && python3 -m pytest tests/ -q

# OctoPrint CLI (223 tests)
cd octoprint-cli && python3 -m pytest tests/ -q
```

## Linting & Formatting

Ruff handles both linting and formatting; run it before you commit:

```bash
# Check linting
ruff check kiln/ octoprint-cli/

# Auto-format
ruff format kiln/ octoprint-cli/

# Run the repository gates CI will run (both stdlib only)
python3 scripts/check_public_language.py
python3 scripts/audit_moat_comment_leak.py
```

## Code Style

- Follow existing patterns -- look at neighboring code before inventing something new.
- Type hints on all public functions.
- Ruff handles formatting and import sorting. Don't fight the formatter.
- No `# TODO` in critical paths (print submission, temperature control, G-code execution, auth).

## Contributor License Agreement

Before we can merge your first pull request, you'll need to sign Kiln's Contributor License Agreement (CLA):

1. Open your pull request as usual.
2. The CLA assistant bot comments on it with a link.
3. Sign in with GitHub and agree. You sign once for this repository, and it covers your later pull requests too.

The agreement is based on the Apache Individual Contributor License Agreement. It gives Hadron Labs Inc, which maintains Kiln, a license to use your contribution, both in this open-source project and in Kiln's paid, hosted service. It is a license, not a transfer: you keep the rights to your own work and can still use it however you like. Read the full text before you start: https://cla-assistant.io/codeofaxel/Kiln

## PR Process

1. **Fork** the repo and create a feature branch from `main`.
2. **Write tests.** New features need tests. Bug fixes need regression tests.
3. **Run the full suite** before opening a PR.
4. **Keep PRs small and focused.** One logical change per PR.
5. **Open a PR against `main`** with a description of *why*, not just *what*.
6. If your PR adds a CLI command or MCP tool, update the relevant docs.
7. **Sign the CLA** when the bot asks (see above). We can't merge a pull request until it's signed.

## Project Structure

This is a monorepo with two independent Python packages:

- **`kiln/`** -- MCP server + CLI (`kiln3d` on PyPI)
- **`octoprint-cli/`** -- Standalone OctoPrint CLI (`kiln3d-octoprint` on PyPI)
- **`docs/`** -- Project docs, safety and threat-model references, brand assets

Each package has its own `pyproject.toml`, test suite, and entry point. PRs that touch both packages should have tests passing for both.

## Safety Rules (Hard Laws)

Kiln controls physical machines. These rules exist to prevent hardware damage and are non-negotiable:

1. **Pre-flight checks are mandatory.** Never bypass `preflight_check()`. Temperature, file existence, and printer state must be validated before every print.
2. **G-code must be validated.** All G-code commands pass through the validator in `gcode.py` before reaching hardware. Commands that home axes, set temperatures, or move steppers can cause physical damage if unchecked.
3. **Temperature limits are enforced.** Validate against the printer's safety profile before sending temperature commands. Never hardcode temperature limits -- use the safety profiles database.
4. **Network calls always fail.** Every HTTP/MQTT request to a printer must be wrapped in try/except. Printers go offline, networks drop, APIs timeout. Return structured errors, never raw exceptions.
5. **No credentials in source code.** API keys, host URLs, and secrets come from environment variables or config files. Never committed to the repo.
6. **Confirmation required for destructive ops.** Cancel, raw G-code, firmware updates -- these require explicit confirmation context.
7. **Normalize external data.** Printer APIs return different JSON shapes. Adapters must convert to internal dataclass types. Never pass raw API responses through to the MCP layer.

## Reporting Bugs

Open a [GitHub issue](https://github.com/codeofaxel/Kiln/issues) using the bug report template.

## Security Issues

Do **not** open a public issue for security vulnerabilities. See [SECURITY.md](SECURITY.md) for responsible disclosure instructions.
