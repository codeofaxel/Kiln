<!-- mcp-name: io.github.codeofaxel/kiln -->
<p align="center">
  <picture>
    <source media="(max-width: 600px)" srcset="https://raw.githubusercontent.com/codeofaxel/Kiln/main/docs/assets/kiln-hero-phone.webp">
    <img src="docs/assets/kiln-hero.webp" alt="Kiln is in ChatGPT's plugin directory and Claude's connector directory. The open-source MCP server for 3D printing." width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://chatgpt.com/plugins/plugin_asdk_app_6aea99f97ff081918c2b8350f4c0e2cf"><img src="docs/assets/add-to-chatgpt.svg" alt="Add Kiln to ChatGPT" height="62"></a>
  <a href="https://claude.ai/directory/connectors/kiln"><img src="docs/assets/add-to-claude.svg" alt="Add Kiln to Claude" height="62"></a>
</p>

<p align="center">
  Design, check and price parts right in the chat, with nothing to install.<br>
  To print on your own printer, also <a href="#quick-start">install Kiln</a> on the computer next to it.
</p>

<p align="center">
  <a href="https://pypi.org/project/kiln3d/"><img src="https://img.shields.io/pypi/v/kiln3d" alt="PyPI"></a>
  <a href="https://pepy.tech/projects/kiln3d"><img src="https://img.shields.io/pepy/dt/kiln3d" alt="PyPI Downloads"></a>
  <a href="https://pypi.org/project/kiln3d/"><img src="https://img.shields.io/pypi/pyversions/kiln3d" alt="Python"></a>
  <a href="https://github.com/codeofaxel/Kiln/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="License"></a>
  <a href="https://github.com/codeofaxel/Kiln/blob/main/policies/SIGNING.md"><img src="https://img.shields.io/badge/verified%20by-sigstore%20%2B%20SLSA-0f6fdc?logo=sigstore&logoColor=white" alt="Verified by Sigstore + SLSA"></a>
  <a href="https://glama.ai/mcp/servers/codeofaxel/kiln"><img src="https://glama.ai/mcp/servers/codeofaxel/kiln/badge?v=2" alt="Kiln MCP server" width="120"></a>
  <a href="https://mcptoplist.com/server/io.github.codeofaxel%2Fkiln"><img src="https://mcptoplist.com/badge/io.github.codeofaxel%2Fkiln.svg" alt="MCP Toplist"></a>
</p>

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-codeofaxel-kiln-b878fcbf/badge.svg)](https://www.tensorblock.co/mcp/servers/github-codeofaxel-kiln-b878fcbf)

---

**Spawn an object into existence.**

Kiln is how AI agents make real things, safely. Describe what you want to exist, and your agent designs it, checks it will print, and prints it on your own 3D printer, or has it printed and shipped to you. Every version is kept, Git-style, so you can try the risky idea and keep the one that worked.

**The open-source MCP server for 3D printing.** Bring the AI app you already use. Kiln is tuned for 78 printers from 17 brands, including Bambu Lab, Creality, Prusa, Elegoo, QIDI, Voron and Sovol. It's also compatible with most others that run Klipper, OctoPrint or Duet, or print over USB. You approve every print, or let one printer run on its own for as long as you choose.

```bash
curl -fsSL https://www.kiln3d.com/install.sh | sh
```

<p align="center">
  <img src="docs/assets/kiln-jar-film.webp" alt="The jar turning on Kiln's 3D stage, then a timelapse of it being printed, then a hand turning the lid onto the finished jar" width="720">
</p>

<p align="center">
  <em>From the screen to your hand. First print of this design, and the lid screwed on.</em><br>
  <a href="https://kiln3d.com/?utm_source=github&utm_medium=readme#demo">Watch the film →</a>
</p>

> **Reading this as an AI agent?** [**kiln3d.com/agents**](https://kiln3d.com/agents?utm_source=github&utm_medium=readme) is written for you.

## Quick Start

**1. Install and connect.** On a Mac or Linux, paste the line at the top of this page into a terminal. On Windows, paste this into PowerShell:

```powershell
irm https://www.kiln3d.com/install.ps1 | iex
```

It installs Kiln, connects it to the AI apps on your computer, and offers to add OpenSCAD, the free program Kiln designs with. It shows what it will change before it changes anything, keeps a copy of every file it edits, and asks you to accept Kiln's terms yourself. Restart your AI app afterwards. Run the same line again to update.

**2. Ask.** Paste a sentence like this into your AI app:

> Make me a small jar with a screw-on lid

**3. Add your printer** when you're ready to print. Ask your AI to do it, or run `kiln setup`. You also need a slicer: PrusaSlicer, OrcaSlicer, Bambu Studio or Creality Print. `kiln doctor` checks the whole setup and says what to fix.

### Works with

[ChatGPT](https://kiln3d.com/chatgpt?utm_source=github&utm_medium=readme) · [Claude](https://kiln3d.com/claude?utm_source=github&utm_medium=readme) · [Gemini](https://kiln3d.com/gemini?utm_source=github&utm_medium=readme) · [GitHub Copilot](https://kiln3d.com/copilot?utm_source=github&utm_medium=readme) · [Grok](https://kiln3d.com/grok?utm_source=github&utm_medium=readme) · [Qwen](https://kiln3d.com/qwen?utm_source=github&utm_medium=readme) · [Codex](https://kiln3d.com/codex?utm_source=github&utm_medium=readme) · [Cursor](https://kiln3d.com/cursor?utm_source=github&utm_medium=readme) · [Kimi Code](https://kiln3d.com/kimi?utm_source=github&utm_medium=readme) · [OpenCode](https://kiln3d.com/opencode?utm_source=github&utm_medium=readme) · [Devin Desktop](https://kiln3d.com/devin?utm_source=github&utm_medium=readme) · [Amp](https://kiln3d.com/amp?utm_source=github&utm_medium=readme) · [Claude Duet](https://kiln3d.com/claude-duet?utm_source=github&utm_medium=readme) · [Dots](https://kiln3d.com/dots?utm_source=github&utm_medium=readme) · [Hermes Agent](https://kiln3d.com/hermes?utm_source=github&utm_medium=readme) · [OpenClaw](https://kiln3d.com/openclaw?utm_source=github&utm_medium=readme)

ChatGPT, Claude, Gemini, Grok, Cursor, Amp, Claude Duet, Dots and Hermes Agent can use Kiln online with nothing installed. Kiln is in [ChatGPT's plugin directory](https://chatgpt.com/plugins/plugin_asdk_app_6aea99f97ff081918c2b8350f4c0e2cf) and [Claude's connector directory](https://claude.ai/directory/connectors/kiln). Each app's page has the address and the steps, and says what was seen working there. To print on your own printer, install Kiln on the computer next to it.

<details>
<summary><strong>Other ways to install</strong></summary>

- **Claude Desktop, in one click.** [Download `kiln.mcpb`](https://github.com/codeofaxel/Kiln/releases/latest/download/kiln.mcpb) and double-click it. It needs [uv](https://docs.astral.sh/uv/getting-started/installation/), and you accept the terms once with `uvx --from kiln3d kiln accept-terms`.
- **Claude, as a plugin.** Also in Claude's plugin directory as "Kiln for 3D printing": the connector plus four guides for making, printing, fixing and versioning parts.
- **Claude Code, as a plugin.** `claude plugin marketplace add codeofaxel/Kiln`, then `claude plugin install kiln@kiln`. It needs uv too.
- **Python 3.11 or newer.** `pip install kiln3d`, then `kiln accept-terms`, `kiln install-openscad` and `kiln install-mcp`.
- **Any other MCP app.** `kiln install-mcp --print` gives you the lines to paste, or use these:

```json
{
  "mcpServers": {
    "kiln": { "command": "uvx", "args": ["kiln3d", "serve"] }
  }
}
```

Windows, WSL 2 and Linux step by step: [kiln3d.com/install](https://kiln3d.com/install?utm_source=github&utm_medium=readme). To take Kiln back out of every app: `kiln uninstall-mcp`.
</details>

## What it does

- **Designs from a sentence.** Or from a photo, a sketch, a CAD file, or a model you already have. It needs no other AI service and no API key.
- **Prints in color.** A colored model from Blender or any other app prints in its colors (GLB, glTF, OBJ), and a one-spool printer gets the swaps planned for you.
- **Checks it first.** Overhangs, thin walls, bed fit, and a plastic your printer can't melt are caught before any filament is used.
- **Prints by name.** Ask for a saved design, a file in Downloads, or a past print. Kiln never guesses between two.
- **Follows a print to the end.** Your AI reports as it goes, and calls a print finished only when Kiln saw it finish.
- **Helps when something breaks.** Error codes in plain words, and the maker's own repair guides in the chat. Many have the exact screw or part marked, and a screw count so none are left over.
- **Adds words, logos and photos** to a part, with a color for each word.
- **Picks a stopped print back up** at the exact layer it reached. (Pro)
- **Has it made for you.** No printer? Kiln gets a price from Craftcloud's network of print shops and follows the order to your door.

Your agent gets <!-- KILN_MCP_TOOL_COUNT:OLD --> 888 tools for all of this and finds the right one by itself. The commands, settings and full guide are in **[the docs](https://www.kiln3d.com/docs?utm_source=github&utm_medium=readme)**.

## Version control for 3D printing

A printed part goes through versions the way code does, and usually ends up as `bracket_final_v2_REAL.stl`. Kiln keeps every version for you. Try the risky idea on a branch, compare two versions side by side, merge the one that printed, and undo anything. Your agent does it in plain words: *"try 4 mm walls on a branch, and keep the 3 mm one."*

<p align="center">
  <img src="docs/assets/git-for-3d-gear-sweep.gif" alt="A line sweeps across a spur gear: on one side the solid first version, on the other the second version with five spokes, a recessed web and a keyed bore" width="640">
</p>

[See how version control works →](https://kiln3d.com/version-control?utm_source=github&utm_medium=readme)

## Supported Printers

| Works with | Printers |
|---|---|
| **Bambu Lab** | X1C, X1E, P1S, P1P, P2S, A1, A1 Mini, A2L, H2S, H2D, H2D Pro, H2C, H3C, P3C, X2D |
| **Creality** | K1 and K2 families, Hi, SPARKX i7, Ender-3 V3 and V4, Ender-5 Max, CR-10 SE |
| **Prusa Link** | MK4, XL, Mini+, Core One, Core One L |
| **Elegoo** | Centauri Carbon, Neptune 4, OrangeStorm Giga |
| **Klipper (Moonraker)** | Voron, RatRig, Sovol, QIDI and more |
| **OctoPrint** | Any printer connected to it |
| **Duet** | Duet 2 and Duet 3, in beta |
| **USB cable** | Marlin printers like the Ender 3, Prusa MK3 and CR-10 |

<!-- BEGIN SUPPORTED PRINTERS (auto-generated by scripts/generate_supported_printers.py) -->
Kiln ships **tuned profiles for 78 models across 17 brands** — Creality, Bambu Lab, QIDI, Prusa Research, Elegoo, Sovol, Voron, AON3D, Anycubic, Artillery, AnkerMake, FlashForge, INTAMSYS, RatRig, Snapmaker, SparkX, Vision Miner. [See the full searchable list →](https://kiln3d.com/printers?utm_source=github&utm_medium=readme)
<!-- END SUPPORTED PRINTERS -->

[What each kind of printer needs →](https://www.kiln3d.com/docs?utm_source=github&utm_medium=readme#supported-printers)

## Safety

- **You say go.** A print starts on your yes: in your AI app's own box, with a code Kiln shows on your screen, or at the terminal. You can also say yes for a while, up to a day, or on Kiln Pro always allow one printer you name. Stopping, pausing and watching never need a yes.
- **You see it first.** Before a start, Kiln looks at the bed, shows what will print, and names the design, version, material and colors.
- **Every printer has its limits.** Kiln holds each one to its own top temperatures, raw G-code included, and blocks dangerous commands.
- **Your network, your printer.** Local control never needs an account. Sharing (anonymous results, a daily usage report, a cleaned printer status) is on until you run `kiln sharing off`.

More in [SAFETY.md](docs/SAFETY.md).

## Pricing

Printing on your own printer is **free forever**. Paid plans add depth:

| Plan | Price | What you get |
|------|-------|----------|
| **Free** | $0 | Unlimited printing, one printer at a time. Design, checks, slicing, repair guides, every version kept on your computer, and 3 designs kept online with their history. |
| **Pro** | $49/mo | Printing from anywhere, resuming a stopped print, changing a print while it runs, unlimited decorations, every design kept online, signed releases, and selling prints of your own designs. |
| **Business** | $199/mo | Client and custom-order work, 3 printers + 3 seats, fleet tools, assembly manuals, checking customer drawings, team reviews, approval gates, webhooks. |
| **Enterprise** | Contact us | Large fleets, SSO/SCIM, sign-offs, audit trail, encrypted G-code at rest, 99.9% SLA, on-prem/VPC. |

When Kiln has a part made for you, it charges an orchestration fee of **5% of the print price or $1, whichever is more**, capped at $200 per order (a Free account's first order free, a Pro account's first 3 orders each calendar month free; no fee on Business and Enterprise). The print service is the merchant of record.

Founding members get half off for life while spots last, and students get half off for 12 months. Everything, line by line: **[kiln3d.com/pricing](https://kiln3d.com/pricing?utm_source=github&utm_medium=readme)**. Already subscribed? Run `kiln signin`.

## Development

```bash
git clone https://github.com/codeofaxel/Kiln.git && cd Kiln
python3 -m venv .venv && source .venv/bin/activate
pip install -e "./kiln[dev]"
cd kiln && python3 -m pytest tests/ -v
```

[CONTRIBUTING.md](CONTRIBUTING.md) covers the rest, including adding a printer. This repo also holds `octoprint-cli`, a small standalone tool for OctoPrint-only setups. `docker compose up` runs Kiln's server against your own printer; settings, keys and plugins are in [DEPLOYMENT.md](docs/DEPLOYMENT.md).

If Kiln made your printing more fun, or saved you a headache, a ⭐ helps the next maker find it. Tips are welcome too: `kiln3d.sol` (Solana) or `kiln3d.eth` (Ethereum).

## License

Kiln is a project of **Hadron Labs Inc.**

[AGPL-3.0](LICENSE), open source with copyleft. [Commercial licensing](policies/COMMERCIAL_LICENSE.md) is available for companies that need proprietary use. By contributing, you agree to the [Contributor License Agreement](policies/CONTRIBUTOR_LICENSE_AGREEMENT.md).

Also listed on [Smithery](https://smithery.ai/servers/codeofaxel/kiln) and LobeHub: [![MCP Badge](https://lobehub.com/badge/mcp/codeofaxel-kiln)](https://lobehub.com/mcp/codeofaxel-kiln)

## Trademarks

[OctoPrint is a registered trademark](https://octoprint.org). Other product and company names are trademarks of their respective owners; Kiln is not affiliated with or endorsed by them.
